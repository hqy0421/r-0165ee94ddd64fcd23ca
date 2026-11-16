from datetime import date

from agate import STATUS_DELETED, STATUS_MATCHED, STATUS_MISSING_DATE, STATUS_NOT_FOUND, Table, VersionedDimension
from agate.data_types import Boolean, Date, Number, Text
from agate.exceptions import CorrectionError, VersionConflictError
from agate.testcase import AgateTestCase


def make_dimension(deleted_column='is_deleted'):
    rows = (
        ('C1', date(2025, 1, 1), False, 'gold', 1),
        ('C1', date(2025, 6, 1), False, 'platinum', 2),
        ('C2', date(2025, 1, 1), False, 'silver', 3),
        ('C2', date(2025, 3, 1), True, 'silver', 3),
        ('C2', date(2025, 9, 1), False, 'bronze', 4),
        ('C3', date(2025, 2, 1), None, 'iron', 5),
    )

    table = Table(rows, ('cust', 'eff', 'is_deleted', 'tier', 'rank'),
                  (Text(), Date(), Boolean(), Text(), Number()))

    return VersionedDimension(table, 'cust', 'eff', deleted_column=deleted_column)


def make_orders():
    rows = (
        ('o1', 'C1', date(2025, 2, 1), 10),
        ('o2', 'C1', date(2025, 6, 1), 20),       # boundary: left-closed
        ('o3', 'C1', date(2025, 5, 31), 30),
        ('o4', 'C2', date(2025, 2, 1), 40),
        ('o5', 'C2', date(2025, 3, 1), 50),       # deletion starts
        ('o6', 'C2', date(2025, 8, 1), 60),       # still deleted
        ('o7', 'C2', date(2025, 9, 1), 70),       # restored
        ('o8', 'C9', date(2025, 1, 1), 80),       # unknown key
        ('o9', 'C1', None, 90),                   # missing date
        ('o10', 'C3', date(2025, 3, 1), 100),     # null flag treated as live
    )

    return Table(rows, ('oid', 'cust', 'biz_date', 'amount'),
                 (Text(), Text(), Date(), Number()))


class TestVersionedDimensionConstruction(AgateTestCase):
    def test_intervals_are_half_open(self):
        intervals = make_dimension().intervals()

        self.assertColumnNames(intervals, ['cust', 'eff', 'valid_to', 'is_deleted', 'tier', 'rank'])
        self.assertColumnTypes(intervals, [Text, Date, Date, Boolean, Text, Number])
        self.assertRows(intervals, [
            ('C1', date(2025, 1, 1), date(2025, 6, 1), False, 'gold', 1),
            ('C1', date(2025, 6, 1), None, False, 'platinum', 2),
            ('C2', date(2025, 1, 1), date(2025, 3, 1), False, 'silver', 3),
            ('C2', date(2025, 3, 1), date(2025, 9, 1), True, 'silver', 3),
            ('C2', date(2025, 9, 1), None, False, 'bronze', 4),
            ('C3', date(2025, 2, 1), None, False, 'iron', 5),
        ])

    def test_default_deleted_column_name(self):
        table = Table((('C1', date(2025, 1, 1), 'gold'),), ('cust', 'eff', 'tier'),
                      (Text(), Date(), Text()))
        dimension = VersionedDimension(table, 'cust', 'eff')

        names = dimension.intervals().column_names

        self.assertIn('is_deleted', names)
        self.assertEqual(dimension.intervals().rows[0]['is_deleted'], False)

    def test_custom_interval_flag_name(self):
        intervals = make_dimension().intervals(deleted_column='tombstone')

        self.assertIn('tombstone', intervals.column_names)
        self.assertNotIn('is_deleted', intervals.column_names)

    def test_duplicate_slot_rejected_at_construction(self):
        table = Table(
            (('C1', date(2025, 1, 1), 'a'), ('C1', date(2025, 1, 1), 'b')),
            ('cust', 'eff', 'tier'), (Text(), Date(), Text())
        )

        with self.assertRaises(VersionConflictError) as manager:
            VersionedDimension(table, 'cust', 'eff')

        self.assertEqual(manager.exception.conflicts, [('C1', date(2025, 1, 1))])

    def test_bad_columns(self):
        table = Table((('C1', date(2025, 1, 1), 'gold'),), ('cust', 'eff', 'tier'),
                      (Text(), Date(), Text()))

        with self.assertRaises(CorrectionError):
            VersionedDimension(table, 'missing', 'eff')

        with self.assertRaises(CorrectionError):
            VersionedDimension(table, 'cust', 'missing')

        text_dates = Table((('C1', '2025-01-01', 'gold'),), ('cust', 'eff', 'tier'),
                           (Text(), Text(), Text()))

        with self.assertRaises(CorrectionError):
            VersionedDimension(text_dates, 'cust', 'eff')

    def test_missing_key_and_date_rejected(self):
        table = Table(
            ((None, date(2025, 1, 1), 'gold'), ('C2', None, 'silver')),
            ('cust', 'eff', 'tier'), (Text(), Date(), Text())
        )

        with self.assertRaises(CorrectionError):
            VersionedDimension(table, 'cust', 'eff')

    def test_native_types_preserved_in_canonical_table(self):
        dimension = make_dimension()

        self.assertIsInstance(dimension.table.columns['rank'].data_type, Number)
        self.assertIsInstance(dimension.table.columns['eff'].data_type, Date)
        self.assertEqual(dimension.table.rows[0]['rank'], 1)


class TestAsOf(AgateTestCase):
    def setUp(self):
        self.dimension = make_dimension()

    def test_matched_before_boundary(self):
        result = self.dimension.as_of('C1', date(2025, 5, 31))

        self.assertEqual(result['status'], STATUS_MATCHED)
        self.assertEqual(result['tier'], 'gold')

    def test_matched_is_left_closed(self):
        result = self.dimension.as_of('C1', date(2025, 6, 1))

        self.assertEqual(result['tier'], 'platinum')

    def test_deleted_period_returns_no_attributes(self):
        for day in (date(2025, 3, 1), date(2025, 8, 31)):
            result = self.dimension.as_of('C2', day)

            self.assertEqual(result['status'], STATUS_DELETED)
            self.assertIsNone(result['tier'])
            self.assertIsNone(result['rank'])

    def test_later_version_restores_attributes(self):
        result = self.dimension.as_of('C2', date(2025, 9, 1))

        self.assertEqual(result['status'], STATUS_MATCHED)
        self.assertEqual(result['tier'], 'bronze')

    def test_unknown_key(self):
        result = self.dimension.as_of('ZZ', date(2025, 1, 1))

        self.assertEqual(result['status'], STATUS_NOT_FOUND)
        self.assertIsNone(result['tier'])

    def test_before_first_version(self):
        result = self.dimension.as_of('C1', date(2024, 12, 31))

        self.assertEqual(result['status'], STATUS_NOT_FOUND)

    def test_missing_date(self):
        result = self.dimension.as_of('C1', None)

        self.assertEqual(result['status'], STATUS_MISSING_DATE)

    def test_datetime_normalized_to_date(self):
        from datetime import datetime

        result = self.dimension.as_of('C1', datetime(2025, 6, 1, 12, 0))

        self.assertEqual(result['status'], STATUS_MATCHED)
        self.assertEqual(result['tier'], 'platinum')

    def test_status_name_collision_suffixed(self):
        table = Table((('C1', date(2025, 1, 1), 'ok'),), ('cust', 'eff', 'status'),
                      (Text(), Date(), Text()))
        dimension = VersionedDimension(table, 'cust', 'eff')
        result = dimension.as_of('C1', date(2025, 2, 1))

        self.assertEqual(result['status2'], STATUS_MATCHED)
        self.assertEqual(result['status'], 'ok')


class TestEnrich(AgateTestCase):
    def setUp(self):
        self.dimension = make_dimension()
        self.orders = make_orders()

    def test_wide_table_keeps_every_order_and_explains_status(self):
        wide = self.dimension.enrich(self.orders, 'cust', 'biz_date')

        self.assertEqual(len(wide.rows), len(self.orders.rows))
        self.assertColumnNames(wide, ['oid', 'cust', 'biz_date', 'amount', 'tier', 'rank', 'dim_status'])
        self.assertColumnTypes(wide, [Text, Text, Date, Number, Text, Number, Text])

        by_oid = {row['oid']: row for row in wide.rows}

        self.assertEqual(by_oid['o1']['tier'], 'gold')
        self.assertEqual(by_oid['o2']['tier'], 'platinum')
        self.assertEqual(by_oid['o3']['tier'], 'gold')
        self.assertEqual(by_oid['o4']['tier'], 'silver')
        self.assertEqual(by_oid['o5']['dim_status'], STATUS_DELETED)
        self.assertIsNone(by_oid['o5']['tier'])
        self.assertEqual(by_oid['o6']['dim_status'], STATUS_DELETED)
        self.assertEqual(by_oid['o7']['tier'], 'bronze')
        self.assertEqual(by_oid['o8']['dim_status'], STATUS_NOT_FOUND)
        self.assertEqual(by_oid['o9']['dim_status'], STATUS_MISSING_DATE)
        self.assertEqual(by_oid['o10']['dim_status'], STATUS_MATCHED)

    def test_include_intervals(self):
        wide = self.dimension.enrich(self.orders, 'cust', 'biz_date', include_intervals=True)

        self.assertIn('dim_valid_from', wide.column_names)
        self.assertIn('dim_valid_to', wide.column_names)

        row = [r for r in wide.rows if r['oid'] == 'o1'][0]

        self.assertEqual(row['dim_valid_from'], date(2025, 1, 1))
        self.assertEqual(row['dim_valid_to'], date(2025, 6, 1))

        missing = [r for r in wide.rows if r['oid'] == 'o8'][0]

        self.assertIsNone(missing['dim_valid_from'])
        self.assertIsNone(missing['dim_valid_to'])

    def test_attribute_column_collision_suffixed(self):
        orders = Table(
            (('o1', 'C1', date(2025, 2, 1), 'raw'),),
            ('oid', 'cust', 'biz_date', 'tier'), (Text(), Text(), Date(), Text())
        )
        wide = self.dimension.enrich(orders, 'cust', 'biz_date')

        self.assertIn('tier2', wide.column_names)
        self.assertEqual(wide.rows[0]['tier'], 'raw')
        self.assertEqual(wide.rows[0]['tier2'], 'gold')

    def test_custom_status_column(self):
        wide = self.dimension.enrich(self.orders, 'cust', 'biz_date', status_column='reason')

        self.assertIn('reason', wide.column_names)
        self.assertNotIn('dim_status', wide.column_names)

    def test_original_order_table_untouched(self):
        original_names = tuple(self.orders.column_names)

        self.dimension.enrich(self.orders, 'cust', 'biz_date')

        self.assertEqual(tuple(self.orders.column_names), original_names)
        self.assertEqual(len(self.orders.rows), 10)

    def test_invalid_order_date_type(self):
        orders = Table((('o1', 'C1', 'nope'),), ('oid', 'cust', 'biz_date'),
                       (Text(), Text(), Text()))

        with self.assertRaises(CorrectionError):
            self.dimension.enrich(orders, 'cust', 'biz_date')
