=========================
Versioned dimensions (SCD)
=========================

.. automodule:: agate.scd
    :no-members:

These objects maintain a dimension whose attribute versions are stamped with
effective dates. Versions form half-open intervals (``[valid_from,
valid_to)``), so an order is always attributed the version that was in force
on the order's own business date rather than the current version.

.. autosummary::
    :nosignatures:

    agate.VersionedDimension
    agate.HistoricalLinker

VersionedDimension
------------------

.. autoclass:: agate.VersionedDimension
    :members:
    :special-members: __init__

HistoricalLinker
----------------

.. autoclass:: agate.HistoricalLinker
    :members:
    :special-members: __init__

Status constants
----------------

The status column attached by :meth:`.VersionedDimension.enrich` uses these
constants:

.. autosummary::

    agate.STATUS_MATCHED
    agate.STATUS_DELETED
    agate.STATUS_MISSING_DATE
    agate.STATUS_NOT_FOUND

Exceptions
----------

Correction batches are validated atomically. Structural problems raise
:class:`.CorrectionError`; two versions claiming the same
``(key, effective date)`` raise :class:`.VersionConflictError` and the whole
batch is rejected.

.. autosummary::
    :nosignatures:

    agate.CorrectionError
    agate.VersionConflictError
