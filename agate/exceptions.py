"""
This module contains various exceptions raised by agate.
"""


class DataTypeError(TypeError):  # pragma: no cover
    """
    A calculation was attempted with an invalid :class:`.DataType`.
    """
    pass


class UnsupportedAggregationError(TypeError):  # pragma: no cover
    """
    An :class:`.Aggregation` was attempted which is not supported.

    For example, if a :class:`.Percentiles` is applied to a :class:`.TableSet`.
    """
    pass


class CastError(Exception):  # pragma: no cover
    """
    A column value can not be cast to the correct type.
    """
    pass


class FieldSizeLimitError(Exception):  # pragma: no cover
    """
    A field in a CSV file exceeds the maximum length.

    This length may be the default or one set by the user.
    """
    def __init__(self, limit, line_number):
        super().__init__(
            'CSV contains a field longer than the maximum length of %i characters on line %i. Try raising the maximum '
            'with the field_size_limit parameter, or try setting quoting=csv.QUOTE_NONE.' % (limit, line_number)
        )


class VersionConflictError(Exception):
    """
    A correction batch contains two versions of the same business key that
    become effective on the same date, or a :code:`move` targets a slot that
    is already taken.

    The entire correction batch is rejected and no state changes are applied.
    All colliding :code:`(key, effective_date)` pairs are listed in
    :attr:`conflicts`.
    """
    def __init__(self, conflicts):
        self.conflicts = sorted(conflicts, key=lambda item: (str(item[0]), item[1]))

        detail = ', '.join('%s @ %s' % (key, day) for key, day in self.conflicts)

        super().__init__(
            'Correction batch rejected: the same business key has more than one effective version on each of the '
            'following (key, effective date) slots: %s. No changes were applied.' % detail
        )


class CorrectionError(ValueError):
    """
    A correction batch is structurally invalid.

    For example, an unknown operation, a row missing its business key or
    effective date, or a :code:`move`/:code:`delete` targeting a version that
    does not exist. The entire batch is rejected and no state changes are
    applied.
    """
    pass
