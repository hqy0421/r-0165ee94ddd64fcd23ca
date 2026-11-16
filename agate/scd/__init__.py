"""
Slowly changing dimension (SCD) support.

This subpackage provides date-versioned dimension tables with half-open
effective intervals, deletion markers, point-in-time enrichment of historical
orders and two-source correction entry points. See
:class:`agate.scd.VersionedDimension` and
:class:`agate.scd.HistoricalLinker`.
"""

from agate.scd.coordinator import HistoricalLinker
from agate.scd.dimension import (DELETED_COLUMN, STATUS_DELETED, STATUS_MATCHED, STATUS_MISSING_DATE, STATUS_NOT_FOUND,
                                 VersionedDimension)

__all__ = [
    'DELETED_COLUMN',
    'HistoricalLinker',
    'STATUS_DELETED',
    'STATUS_MATCHED',
    'STATUS_MISSING_DATE',
    'STATUS_NOT_FOUND',
    'VersionedDimension',
]
