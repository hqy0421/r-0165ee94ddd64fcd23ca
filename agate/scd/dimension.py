"""
Versioned (slowly changing) dimensions built on top of immutable agate tables.

A :class:`VersionedDimension` stores attribute versions of a business key,
each stamped with an effective date. Versions are interpreted as half-open
intervals -- a version is effective on ``[valid_from, valid_to)`` -- so an
order is always attributed the version that was actually in force on the
order's business date, never today's version.

Every operation returns a *new* object. The source tables passed in, and any
table previously produced, are never modified.
"""

from bisect import bisect_right
from collections import OrderedDict
from datetime import date, datetime

from agate.data_types import Boolean, Date, Text
from agate.exceptions import CorrectionError, VersionConflictError
from agate.mapped_sequence import MappedSequence
from agate.rows import Row
from agate.table import Table

#: The order row has no business date; no version can be selected.
STATUS_MISSING_DATE = 'missing_date'

#: No version of the key is effective on the business date.
STATUS_NOT_FOUND = 'version_not_found'

#: The effective version is a deletion marker; old attributes must not carry
#: over into this period.
STATUS_DELETED = 'deleted'

#: A live version is effective on the business date.
STATUS_MATCHED = 'matched'

_STATUSES = (STATUS_MATCHED, STATUS_DELETED, STATUS_MISSING_DATE, STATUS_NOT_FOUND)

#: Name of the canonical (internal) deletion flag column.
DELETED_COLUMN = '_deleted'


def _as_date(value, column_name, row_index):
    """
    Validate that an effective/business date is a real
    :class:`datetime.date`. A :class:`datetime.datetime` is normalized to its
    calendar day so it compares cleanly against date values.
    """
    if value is None:
        return None

    if isinstance(value, datetime):
        return value.date()

    if isinstance(value, date):
        return value

    raise CorrectionError(
        'Column "%s" must use the agate Date type; got %r in row %i.' % (column_name, value, row_index)
    )


def _as_deleted(value):
    """
    Coerce a source deletion flag to a canonical boolean. Nulls mean "live".
    """
    if value is None:
        return False

    if isinstance(value, bool):
        return value

    return Boolean().cast(value)


class VersionedDimension:
    """
    A date-versioned dimension table with half-open effective intervals and
    deletion markers.

    The source table must contain one row per version of a business key. Each
    version has an effective date; the dimension derives its exclusive end
    date (``valid_to``) from the next version of the same key. A version whose
    deletion flag is true is a *tombstone*: from its effective date onward the
    key has no usable attributes until a later, live version restores them.

    Objects are immutable. :meth:`apply_corrections` returns a new dimension;
    the previous one (and every table derived from it) stays valid.

    :param table:
        An agate :class:`.Table` containing the version rows.
    :param key_column:
        Name of the business key column.
    :param valid_from_column:
        Name of the column holding the effective date. Must use
        :class:`.Date`.
    :param deleted_column:
        Optional name of a column flagging deletion-marker versions. Its
        values are cast with :class:`.Boolean`; nulls are treated as live.
        The column is removed from the attribute set and represented by the
        canonical flag.
    """

    def __init__(self, table, key_column, valid_from_column, deleted_column=None):
        if key_column not in table.column_names:
            raise CorrectionError('Key column "%s" is not in the source table.' % key_column)

        if valid_from_column not in table.column_names:
            raise CorrectionError('Effective-date column "%s" is not in the source table.' % valid_from_column)

        if not isinstance(table.columns[valid_from_column].data_type, Date):
            raise CorrectionError(
                'Effective-date column "%s" must use the agate Date type.' % valid_from_column
            )

        if deleted_column is not None and deleted_column not in table.column_names:
            raise CorrectionError('Deletion-flag column "%s" is not in the source table.' % deleted_column)

        self._key_column = key_column
        self._valid_from_column = valid_from_column
        self._deleted_column = deleted_column
        self._attribute_names = [
            name for name in table.column_names
            if name not in (key_column, valid_from_column, deleted_column)
        ]

        canonical_names = [key_column, valid_from_column, DELETED_COLUMN] + self._attribute_names
        canonical_types = [
            table.columns[key_column].data_type,
            table.columns[valid_from_column].data_type,
            Boolean(),
        ] + [table.columns[name].data_type for name in self._attribute_names]

        rows = []
        seen = set()
        conflicts = []

        for i, source_row in enumerate(table.rows):
            key = source_row[key_column]
            valid_from = source_row[valid_from_column]

            if key is None:
                raise CorrectionError('Row %i has no business key in column "%s".' % (i, key_column))

            valid_from = _as_date(valid_from, valid_from_column, i)

            if valid_from is None:
                raise CorrectionError(
                    'Row %i has no effective date in column "%s".' % (i, valid_from_column)
                )

            slot = (key, valid_from)

            if slot in seen:
                conflicts.append(slot)
            else:
                seen.add(slot)

            deleted = _as_deleted(source_row[deleted_column]) if deleted_column is not None else False

            rows.append(Row(
                (key, valid_from, deleted) + tuple(source_row[name] for name in self._attribute_names),
                canonical_names
            ))

        if conflicts:
            raise VersionConflictError(conflicts)

        self._table = Table(rows, canonical_names, canonical_types, _is_fork=True)
        self._index = self._build_index(self._table)

    # ------------------------------------------------------------------
    # Construction helpers
    # ------------------------------------------------------------------
    def _build_index(self, table):
        """
        Index the canonical rows as ``key -> (dates, rows)`` with rows sorted
        by effective date so lookups are binary searches and unaffected keys
        are never touched.
        """
        grouped = OrderedDict()

        for row in table.order_by(self._valid_from_column).rows:
            grouped.setdefault(row[self._key_column], []).append(row)

        index = {}

        for key, rows in grouped.items():
            rows.sort(key=lambda row: row[self._valid_from_column])
            dates = [row[self._valid_from_column] for row in rows]
            index[key] = (dates, rows)

        return index

    # ------------------------------------------------------------------
    # Introspection
    # ------------------------------------------------------------------
    @property
    def key_column(self):
        """The business key column name."""
        return self._key_column

    @property
    def valid_from_column(self):
        """The effective-date column name."""
        return self._valid_from_column

    @property
    def deleted_column(self):
        """The source deletion-flag column name, or ``None``."""
        return self._deleted_column

    @property
    def attribute_names(self):
        """Column names carried as versioned attributes, in source order."""
        return tuple(self._attribute_names)

    @property
    def table(self):
        """
        The canonical version table. Columns are the key, the effective date,
        the internal deletion flag and the attribute columns.
        """
        return self._table

    @property
    def keys(self):
        """All business keys known to the dimension."""
        return tuple(self._index.keys())

    def intervals(self, deleted_column=None):
        """
        Return the versions as a half-open interval table.

        Columns are the business key, ``valid_from``, ``valid_to`` (``None``
        for the open-ended last version), the deletion flag and the attribute
        columns. The flag column is named after the source deletion column, or
        :code:`"is_deleted"` when none was configured.

        :param deleted_column:
            Override the output name of the deletion flag column.
        """
        flag_name = deleted_column or self._deleted_column or 'is_deleted'

        names = [
            self._key_column,
            self._valid_from_column,
            'valid_to',
            flag_name,
        ] + self._attribute_names
        types = [
            self._table.columns[self._key_column].data_type,
            Date(),
            Date(),
            Boolean(),
        ] + [self._table.columns[name].data_type for name in self._attribute_names]

        rows = []

        for key, (dates, version_rows) in self._index.items():
            for i, version_row in enumerate(version_rows):
                valid_to = dates[i + 1] if i + 1 < len(dates) else None

                rows.append(Row(
                    (
                        key,
                        dates[i],
                        valid_to,
                        version_row[DELETED_COLUMN],
                    ) + tuple(version_row[name] for name in self._attribute_names),
                    names
                ))

        return Table(rows, names, types, _is_fork=True)

    # ------------------------------------------------------------------
    # Point-in-time lookup
    # ------------------------------------------------------------------
    def as_of(self, key, business_date, status_column='status'):
        """
        Return the version effective for ``key`` on ``business_date``.

        :param status_column:
            Name of the status entry in the returned sequence. Renamed with a
            ``2`` suffix if an attribute already uses that name.
        :returns:
            A :class:`.MappedSequence` of the attribute values (all ``None``
            unless a live version matches) with a final status entry whose
            value is one of the :data:`STATUS_MATCHED`,
            :data:`STATUS_DELETED`, :data:`STATUS_MISSING_DATE` and
            :data:`STATUS_NOT_FOUND` constants.
        """
        status, version_row = self._lookup(key, business_date)
        attributes = self._attributes(version_row) if status == STATUS_MATCHED else {}
        values = dict.fromkeys(self._attribute_names)
        values.update(attributes)

        taken = set(self._attribute_names)
        status_name = status_column

        while status_name in taken:
            status_name = '%s2' % status_name

        values[status_name] = status
        names = tuple(self._attribute_names + [status_name])

        return MappedSequence(tuple(values[name] for name in names), names)

    def _lookup(self, key, business_date):
        """
        Find the version row effective on the date via binary search.
        """
        if business_date is None:
            return STATUS_MISSING_DATE, None

        business_date = _as_date(business_date, 'business_date', -1)
        entry = self._index.get(key)

        if entry is None:
            return STATUS_NOT_FOUND, None

        dates, version_rows = entry
        position = bisect_right(dates, business_date) - 1

        if position < 0:
            return STATUS_NOT_FOUND, None

        version_row = version_rows[position]

        if version_row[DELETED_COLUMN]:
            return STATUS_DELETED, version_row

        return STATUS_MATCHED, version_row

    def _attributes(self, version_row):
        return {name: version_row[name] for name in self._attribute_names}

    # ------------------------------------------------------------------
    # Wide table generation
    # ------------------------------------------------------------------
    def enrich(self, orders_table, order_key_column, order_date_column, status_column='dim_status',
               include_intervals=False, valid_from_output='dim_valid_from', valid_to_output='dim_valid_to'):
        """
        Attach the historically correct attributes to every order row.

        This is a point-in-time (temporal) left join: every order row is
        retained. Orders without a business date, without any version of the
        key, or falling inside a deletion period keep their original columns,
        receive null attributes, and are explained in the status column.

        Native column types and original values are preserved; the result is a
        normal agate :class:`.Table` that supports every standard analysis.

        :param orders_table:
            The order/fact table.
        :param order_key_column:
            Column in the order table holding the business key.
        :param order_date_column:
            Column in the order table holding the order's business date. Must
            use :class:`.Date`.
        :param status_column:
            Name of the appended status column.
        :param include_intervals:
            Also append the matched interval's ``valid_from``/``valid_to``.
        :param valid_from_output:
            Output name of the matched effective date.
        :param valid_to_output:
            Output name of the matched exclusive end date.
        """
        if order_key_column not in orders_table.column_names:
            raise CorrectionError('Order key column "%s" is not in the order table.' % order_key_column)

        if order_date_column not in orders_table.column_names:
            raise CorrectionError('Order date column "%s" is not in the order table.' % order_date_column)

        if not isinstance(orders_table.columns[order_date_column].data_type, Date):
            raise CorrectionError('Order date column "%s" must use the agate Date type.' % order_date_column)

        def unique(name, taken):
            candidate = name

            while candidate in taken:
                candidate = '%s2' % candidate

            taken.add(candidate)
            return candidate

        taken = set(orders_table.column_names)
        attr_outputs = OrderedDict(
            (name, unique(name, taken)) for name in self._attribute_names
        )
        status_name = unique(status_column, taken)
        valid_from_name = unique(valid_from_output, taken) if include_intervals else None
        valid_to_name = unique(valid_to_output, taken) if include_intervals else None

        names = list(orders_table.column_names) + list(attr_outputs.values())

        if include_intervals:
            names += [valid_from_name, valid_to_name]

        names.append(status_name)

        types = list(orders_table.column_types)
        types += [self._table.columns[name].data_type for name in self._attribute_names]

        if include_intervals:
            types += [Date(), Date()]

        types.append(Text())

        rows = []

        for order_row in orders_table.rows:
            key = order_row[order_key_column]
            business_date = order_row[order_date_column]
            status, version_row = self._lookup(key, business_date)

            data = list(order_row)

            if status == STATUS_MATCHED:
                data += [version_row[name] for name in self._attribute_names]
            else:
                data += [None] * len(self._attribute_names)

            if include_intervals:
                if status in (STATUS_MATCHED, STATUS_DELETED):
                    data += [
                        version_row[self._valid_from_column],
                        self._valid_to(version_row, key),
                    ]
                else:
                    data += [None, None]

            data.append(status)
            rows.append(Row(data, names))

        return Table(rows, names, types, _is_fork=True)

    def _valid_to(self, version_row, key):
        dates, _ = self._index[key]
        current = version_row[self._valid_from_column]
        position = dates.index(current)

        return dates[position + 1] if position + 1 < len(dates) else None

    # ------------------------------------------------------------------
    # Correction entry point: version backfill / re-date / delete
    # ------------------------------------------------------------------
    def apply_corrections(self, corrections_table, operation_column='operation',
                          old_valid_from_column='old_valid_from', deleted_column=None):
        """
        Apply a batch of dimension corrections and return a **new** dimension.

        Each correction row carries an operation:

        ``upsert``
            Version backfill or correction: insert, or replace, the version of
            the key effective on the row's date. A true deletion flag inserts
            a tombstone.
        ``move``
            Re-date an existing version: the version currently effective on
            the row's ``old_valid_from`` moves to the row's effective date,
            carrying its attributes and flag with it.
        ``delete``
            Turn the version effective on the row's date into a tombstone.
            Its attributes are preserved, but no longer apply from that date
            until a later live version restores the key.

        The batch is atomic. Structural problems raise
        :class:`.CorrectionError`; any two corrections landing on the same
        ``(key, effective date)`` slot -- or a move onto a slot already taken
        by a version not itself being moved or deleted -- raise
        :class:`.VersionConflictError` listing every collision. In either case
        this dimension is left untouched.

        :param corrections_table:
            A table whose rows include the key column, the effective-date
            column, the operation column and every attribute column.
        :param operation_column:
            Name of the column holding ``upsert``/``move``/``delete``.
        :param old_valid_from_column:
            Name of the column holding the current effective date for
            ``move`` corrections.
        :param deleted_column:
            Name of the deletion flag column in the correction table.
            Defaults to the deletion flag column configured on this
            dimension, if any.
        """
        if deleted_column is None:
            deleted_column = self._deleted_column

        if len(corrections_table.rows) == 0:
            return self

        for name in (self._key_column, self._valid_from_column, operation_column):
            if name not in corrections_table.column_names:
                raise CorrectionError('Correction table is missing required column "%s".' % name)

        for name in self._attribute_names:
            if name not in corrections_table.column_names:
                raise CorrectionError(
                    'Correction table is missing attribute column "%s"; full versions must be supplied.' % name
                )

        if deleted_column is not None and deleted_column not in corrections_table.column_names:
            raise CorrectionError('Correction deletion-flag column "%s" is not in the table.' % deleted_column)

        operations = ('upsert', 'move', 'delete')

        # Mutable working copy of the committed versions, keyed by
        # (business key, effective date).
        working = {}

        for row in self._table.rows:
            slot = (row[self._key_column], row[self._valid_from_column])
            working[slot] = self._row_dict(row)

        planned = []
        target_claims = {}
        structural_errors = []

        for i, row in enumerate(corrections_table.rows):
            operation = row[operation_column]
            key = row[self._key_column]
            valid_from = row[self._valid_from_column]

            if operation not in operations:
                structural_errors.append(
                    'Row %i: unknown operation %r (expected one of %s).' % (i, operation, ', '.join(operations))
                )
                continue

            if key is None:
                structural_errors.append('Row %i: missing business key.' % i)
                continue

            valid_from = _as_date(valid_from, self._valid_from_column, i)

            if valid_from is None:
                structural_errors.append('Row %i: missing effective date.' % i)
                continue

            target = (key, valid_from)

            if operation == 'move':
                if old_valid_from_column not in corrections_table.column_names:
                    structural_errors.append(
                        'Row %i: move requires column "%s".' % (i, old_valid_from_column)
                    )
                    continue

                old_date = _as_date(row[old_valid_from_column], old_valid_from_column, i)

                if old_date is None:
                    structural_errors.append('Row %i: move is missing its old effective date.' % i)
                    continue

                if old_date == valid_from:
                    structural_errors.append(
                        'Row %i: move for key %r has identical old and new effective dates (%s).'
                        % (i, key, valid_from)
                    )
                    continue

                source = (key, old_date)
                planned.append(('move', source, target, i))
            else:
                planned.append((operation, None, target, i))

            target_claims.setdefault(target, []).append(i)

        if structural_errors:
            raise CorrectionError('Correction batch rejected:\n- ' + '\n- '.join(structural_errors))

        # Two corrections in the same batch may not claim one slot.
        conflicts = [slot for slot, claimers in target_claims.items() if len(claimers) > 1]

        # Validate moves/deletes against committed state and find moves onto
        # occupied, non-vacated slots.
        vacated = {source for operation, source, _, _ in planned if operation == 'move'}
        deleted_targets = {target for operation, _, target, _ in planned if operation == 'delete'}

        for operation, source, target, i in planned:
            if operation == 'move':
                if source not in working:
                    structural_errors.append(
                        'Row %i: cannot move version of key %r effective %s -- it does not exist.'
                        % (i, source[0], source[1])
                    )
                elif target in working and target not in vacated and target not in deleted_targets:
                    conflicts.append(target)
            elif operation == 'delete' and target not in working:
                structural_errors.append(
                    'Row %i: cannot delete version of key %r effective %s -- it does not exist.'
                    % (i, target[0], target[1])
                )

        if structural_errors:
            raise CorrectionError('Correction batch rejected:\n- ' + '\n- '.join(structural_errors))

        if conflicts:
            raise VersionConflictError(set(conflicts))

        # All checks passed -- apply the batch onto the working copy.

        # Phase 1: moves. Pop every source first so two versions swapping
        # slots cannot overwrite each other, then write all targets.
        moved = {}

        for operation, source, target, i in planned:
            if operation == 'move':
                moved[i] = working.pop(source)

        for operation, source, target, i in planned:
            if operation == 'move':
                version = moved[i]
                # The payload carries its own effective date; update it so the
                # rebuilt row actually lands on the new slot.
                version[self._valid_from_column] = target[1]
                working[target] = version

        # Phase 2: deletions turn existing versions into tombstones.
        for operation, source, target, i in planned:
            if operation == 'delete':
                version = working[target]
                version[DELETED_COLUMN] = True
                working[target] = version

        # Phase 3: upserts insert or replace full version rows.
        for operation, source, target, i in planned:
            if operation == 'upsert':
                row = corrections_table.rows[i]
                working[target] = {
                    self._key_column: target[0],
                    self._valid_from_column: target[1],
                    DELETED_COLUMN: _as_deleted(row[deleted_column]) if deleted_column is not None else False,
                }

                for name in self._attribute_names:
                    working[target][name] = row[name]

        return self._rebuild(working)

    def _row_dict(self, row):
        return {name: row[name] for name in self._table.column_names}

    def _rebuild(self, working):
        """
        Rebuild an identically shaped dimension from a working version map.
        """
        names = [self._key_column, self._valid_from_column, DELETED_COLUMN] + self._attribute_names
        types = [self._table.columns[name].data_type for name in names]
        rows = [
            Row(tuple(version[name] for name in names), names)
            for version in working.values()
        ]
        rebuilt = Table(rows, names, types, _is_fork=True)

        dimension = VersionedDimension.__new__(VersionedDimension)
        dimension._key_column = self._key_column
        dimension._valid_from_column = self._valid_from_column
        dimension._deleted_column = self._deleted_column
        dimension._attribute_names = list(self._attribute_names)
        dimension._table = rebuilt
        dimension._index = dimension._build_index(rebuilt)

        return dimension

    def filter_keys(self, keys):
        """
        Return a new dimension containing only the given business keys. Used
        to keep recomputation scoped to affected keys.
        """
        key_set = set(keys)

        if key_set == set(self._index.keys()):
            return self

        filtered = self._table.where(lambda row: row[self._key_column] in key_set)

        dimension = VersionedDimension.__new__(VersionedDimension)
        dimension._key_column = self._key_column
        dimension._valid_from_column = self._valid_from_column
        dimension._deleted_column = self._deleted_column
        dimension._attribute_names = list(self._attribute_names)
        dimension._table = filtered
        dimension._index = dimension._build_index(filtered)

        return dimension
