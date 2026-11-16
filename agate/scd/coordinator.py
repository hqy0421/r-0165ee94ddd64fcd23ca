"""
Two-source correction coordinator.

A :class:`HistoricalLinker` pairs a :class:`.VersionedDimension` with an
order table and tracks the wide table produced by joining them. Corrections
can arrive from either source -- the dimension (version backfill, re-dating,
deletion) or the orders themselves -- and every correction recomputes only
the business keys it actually touches. Keys not involved are never scanned and
their wide-table rows are reused byte-for-byte.
"""

from agate.exceptions import CorrectionError
from agate.scd.dimension import VersionedDimension
from agate.table import Table


class HistoricalLinker:
    """
    Keep a versioned dimension, an order table and the historical wide table
    in sync across corrections from both sources.

    Instances are immutable: every correction method returns a new linker,
    leaving the previous one (and the snapshots derived from it) intact.

    :param dimension:
        A :class:`.VersionedDimension`.
    :param orders:
        The order/fact :class:`.Table`.
    :param order_key_column:
        Order column holding the business key also used by the dimension.
    :param order_date_column:
        Order column holding the order's business date.
    :param order_id_column:
        Optional column holding a stable order identifier. When given, order
        corrections are diffed by identifier and recomputation is scoped to
        the affected orders. When omitted, order corrections trigger a full
        rebuild.
    :param enrich_kwargs:
        Extra keyword arguments forwarded to
        :meth:`.VersionedDimension.enrich`.
    """

    def __init__(self, dimension, orders, order_key_column, order_date_column, order_id_column=None,
                 **enrich_kwargs):
        if not isinstance(dimension, VersionedDimension):
            raise CorrectionError('The dimension must be a VersionedDimension instance.')

        self._dimension = dimension
        self._orders = orders
        self._order_key_column = order_key_column
        self._order_date_column = order_date_column
        self._order_id_column = order_id_column
        self._enrich_kwargs = enrich_kwargs
        self._wide_table = None

    # ------------------------------------------------------------------
    # Constructors
    # ------------------------------------------------------------------
    @classmethod
    def from_tables(cls, dimension_table, orders, key_column, valid_from_column, order_key_column,
                    order_date_column, deleted_column=None, order_id_column=None, **enrich_kwargs):
        """
        Build a linker directly from a raw version-row table and an order
        table.
        """
        dimension = VersionedDimension(
            dimension_table, key_column, valid_from_column, deleted_column=deleted_column
        )

        return cls(
            dimension, orders, order_key_column, order_date_column,
            order_id_column=order_id_column, **enrich_kwargs
        )

    # ------------------------------------------------------------------
    # Accessors
    # ------------------------------------------------------------------
    @property
    def dimension(self):
        """The current :class:`.VersionedDimension`."""
        return self._dimension

    @property
    def orders(self):
        """The current order table."""
        return self._orders

    @property
    def order_key_column(self):
        return self._order_key_column

    @property
    def order_date_column(self):
        return self._order_date_column

    @property
    def order_id_column(self):
        return self._order_id_column

    @property
    def wide_table(self):
        """
        The historical wide table, built lazily and cached on this instance.
        """
        if self._wide_table is None:
            self._wide_table = self._dimension.enrich(
                self._orders, self._order_key_column, self._order_date_column, **self._enrich_kwargs
            )

        return self._wide_table

    # ------------------------------------------------------------------
    # Source 1: dimension corrections
    # ------------------------------------------------------------------
    def apply_dimension_corrections(self, corrections_table, **correction_kwargs):
        """
        Apply a dimension correction batch (version backfill, re-date or
        delete) and return a new linker whose wide table recomputes only the
        business keys named in the batch.
        """
        key_column = self._dimension.key_column

        if key_column not in corrections_table.column_names:
            raise CorrectionError('Correction table is missing key column "%s".' % key_column)

        affected_keys = {
            row[key_column] for row in corrections_table.rows if row[key_column] is not None
        }

        new_dimension = self._dimension.apply_corrections(corrections_table, **correction_kwargs)

        return self._replace(dimension=new_dimension, affected_keys=affected_keys)

    # ------------------------------------------------------------------
    # Source 2: order corrections
    # ------------------------------------------------------------------
    def apply_order_corrections(self, corrected_orders, order_id_column=None):
        """
        Replace the order table with a corrected version and return a new
        linker whose wide table recomputes only the changed orders.

        The corrected table must have the same column names and types as the
        original. With an order identifier column, inserted, removed and
        changed orders are detected by identifier; every other wide-table row
        is reused unchanged. Without one, the complete history is rebuilt.

        :param corrected_orders:
            A full order :class:`.Table` with the corrections applied.
        :param order_id_column:
            Override the identifier column configured on the linker.
        """
        if corrected_orders.column_names != self._orders.column_names:
            raise CorrectionError(
                'The corrected order table must keep the same column names as the original orders.'
            )

        if [type(column_type) for column_type in corrected_orders.column_types] != \
                [type(column_type) for column_type in self._orders.column_types]:
            raise CorrectionError(
                'The corrected order table must keep the same column types as the original orders.'
            )

        id_column = order_id_column or self._order_id_column

        if id_column is None or id_column not in self._orders.column_names:
            # No stable identifier: a scoped diff is impossible, so rebuild
            # the complete history honestly.
            linker = HistoricalLinker(
                self._dimension, corrected_orders, self._order_key_column, self._order_date_column,
                order_id_column=id_column, **self._enrich_kwargs
            )

            return linker

        old_by_id = self._index_orders(self._orders, id_column)
        new_by_id = self._index_orders(corrected_orders, id_column)

        affected_ids = set()

        for order_id, row in new_by_id.items():
            if order_id not in old_by_id or tuple(row) != tuple(old_by_id[order_id]):
                affected_ids.add(order_id)

        affected_ids.update(order_id for order_id in old_by_id if order_id not in new_by_id)

        affected_keys = set()

        for order_id in affected_ids:
            if order_id in old_by_id:
                affected_keys.add(old_by_id[order_id][self._order_key_column])
            if order_id in new_by_id:
                affected_keys.add(new_by_id[order_id][self._order_key_column])

        affected_keys.discard(None)

        return self._replace(orders=corrected_orders, affected_keys=affected_keys,
                             id_column=id_column)

    # ------------------------------------------------------------------
    # Recomputation
    # ------------------------------------------------------------------
    def recompute(self, keys=None):
        """
        Force a fresh wide table, scoped to the given business keys when
        provided. Rows of every other key are reused from the current wide
        table. With ``keys=None`` the complete history is rebuilt.
        """
        if keys is None:
            return self._dimension.enrich(
                self._orders, self._order_key_column, self._order_date_column, **self._enrich_kwargs
            )

        return self._scoped_enrich(set(keys), self.wide_table)

    def _scoped_enrich(self, affected_keys, previous_wide):
        """
        Enrich only the orders of the affected keys, then splice the rows back
        into the previous wide table preserving the current order sequence.
        Rows belonging to every other key are the same objects as in the
        previous snapshot.
        """
        # Only keys that actually occur in the current orders can change any
        # wide-table row; corrections on keys without orders cost nothing.
        present_keys = {row[self._order_key_column] for row in self._orders.rows}
        affected_keys = set(affected_keys) & present_keys

        if not affected_keys:
            return previous_wide

        scoped_dimension = self._dimension.filter_keys(affected_keys)
        affected_orders = self._orders.where(
            lambda row: row[self._order_key_column] in affected_keys
        )

        refreshed = scoped_dimension.enrich(
            affected_orders, self._order_key_column, self._order_date_column, **self._enrich_kwargs
        )

        order_names = self._orders.column_names
        refreshed_by_order = {}

        for row in refreshed.rows:
            refreshed_by_order[tuple(row[name] for name in order_names)] = row

        # Reuse previous wide rows untouched whenever the order is not in an
        # affected key. Duplicate fingerprints force a safe full rebuild.
        previous_by_order = {}
        ambiguous = set()

        for row in previous_wide.rows:
            fingerprint = tuple(row[name] for name in order_names)

            if fingerprint in previous_by_order:
                ambiguous.add(fingerprint)
            else:
                previous_by_order[fingerprint] = row

        if ambiguous:
            return self._dimension.enrich(
                self._orders, self._order_key_column, self._order_date_column, **self._enrich_kwargs
            )

        names = previous_wide.column_names
        types = previous_wide.column_types
        rows = []

        for order_row in self._orders.rows:
            fingerprint = tuple(order_row)
            previous_row = previous_by_order.get(fingerprint)
            replacement = refreshed_by_order.get(fingerprint)

            if order_row[self._order_key_column] not in affected_keys:
                # Unrelated key: the historical association cannot have
                # changed, so reuse the previous snapshot's row object.
                rows.append(previous_row)
            elif previous_row is not None and replacement is not None \
                    and tuple(previous_row) == tuple(replacement):
                # Affected key, but the recomputed association is identical to
                # the previous snapshot: keep the previous row object.
                rows.append(previous_row)
            elif replacement is not None:
                rows.append(replacement)
            else:
                # The corrected order could not be matched locally; rebuild
                # rather than guess.
                return self._dimension.enrich(
                    self._orders, self._order_key_column, self._order_date_column, **self._enrich_kwargs
                )

        return Table(rows, names, types, _is_fork=True)

    # ------------------------------------------------------------------
    # Internal helpers
    # ------------------------------------------------------------------
    def _index_orders(self, orders, id_column):
        indexed = {}
        duplicates = set()

        for row in orders.rows:
            order_id = row[id_column]

            if order_id in indexed:
                duplicates.add(order_id)

            indexed[order_id] = row

        if duplicates:
            raise CorrectionError(
                'Order identifier column "%s" is not unique; duplicated ids: %s'
                % (id_column, sorted(duplicates, key=str))
            )

        return indexed

    def _replace(self, dimension=None, orders=None, affected_keys=None, id_column=None):
        """
        Construct the successor linker and seed it with a wide table that
        reuses every row not belonging to an affected key.
        """
        if affected_keys is None:
            affected_keys = frozenset()

        new_dimension = dimension or self._dimension
        new_orders = orders or self._orders

        if new_dimension is self._dimension and new_orders is self._orders:
            # Nothing actually changed (for example an empty correction
            # batch): keep the same object so snapshots stay identical.
            return self

        linker = HistoricalLinker(
            new_dimension, new_orders, self._order_key_column, self._order_date_column,
            order_id_column=id_column or self._order_id_column, **self._enrich_kwargs
        )

        # Materialize the previous snapshot first so scoped recomputation has
        # row objects to reuse even when the wide table was never accessed.
        previous_wide = self.wide_table
        scoped = linker._scoped_enrich(affected_keys, previous_wide)

        if scoped is previous_wide:
            # No wide-table row depends on an affected key: keep the
            # previous snapshot object untouched.
            linker._wide_table = previous_wide
        else:
            linker._wide_table = scoped

        return linker
