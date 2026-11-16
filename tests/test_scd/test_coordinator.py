from datetime import date

from agate import (STATUS_DELETED, STATUS_MATCHED, STATUS_MISSING_DATE, STATUS_NOT_FOUND, HistoricalLinker, Table,
                   VersionedDimension)
from agate.data_types import Boolean, Date, Number, Text
from agate.exceptions import CorrectionError
from agate.testcase import AgateTestCase


def corrections(rows):
    return Table(
        rows,
        ('cust', 'eff', 'old_valid_from', 'is_deleted', 'tier', 'operation'),
        (Text(), Date(), Date(), Boolean(), Text(), Text())
    )


def build():
    dimension_table = Table((
        ('C1', date(2025, 1, 1), False, 'gold'),
        ('C1', date(2025, 6, 1), False, 'platinum'),
        ('C2', date(2025, 3, 1), True, 'silver'),
    ), ('cust', 'eff', 'is_deleted', 'tier'), (Text(), Date(), Boolean(), Text()))

    orders = Table((
        ('o1', 'C1', date(2025, 2, 1), 10),
        ('o2', 'C1', date(2025, 7, 1), 20),
        ('o3', 'C2', date(2025, 4, 1), 30),
        ('o4', 'C9', None, 40),
    ), ('oid', 'cust', 'biz_date', 'amount'), (Text(), Text(), Date(), Number()))

    dimension = VersionedDimension(dimension_table, 'cust', 'eff', deleted_column='is_deleted')
    linker = HistoricalLinker(dimension, orders, 'cust', 'biz_date', order_id_column='oid',
                              include_intervals=True)

    return dimension, orders, linker


class TestHistoricalLinker(AgateTestCase):
    def test_wide_table_is_enriched(self):
        _, _, linker = build()
        wide = linker.wide_table

        self.assertIsInstance(wide, Table)
        self.assertEqual(wide.rows[0]['tier'], 'gold')
        self.assertEqual(wide.rows[2]['dim_status'], STATUS_DELETED)
        self.assertEqual(wide.rows[3]['dim_status'], STATUS_MISSING_DATE)

    def test_wide_table_is_cached(self):
        _, _, linker = build()

        self.assertIs(linker.wide_table, linker.wide_table)

    def test_dimension_correction_recomputes_only_affected_keys(self):
        _, _, linker = build()
        before = linker.wide_table

        successor = linker.apply_dimension_corrections(corrections((
            ('C2', date(2025, 9, 1), None, False, 'bronze', 'upsert'),
        )))
        after = successor.wide_table

        # C1 and C9 rows are untouched key rows and are reused as objects.
        self.assertIs(after.rows[0], before.rows[0])
        self.assertIs(after.rows[1], before.rows[1])
        self.assertIs(after.rows[3], before.rows[3])
        self.assertIsNot(after.rows[2], before.rows[2])
        self.assertEqual(after.rows[2]['dim_status'], STATUS_DELETED)

    def test_unrelated_key_is_never_scanned(self):
        dimension, _, linker = build()

        successor = linker.apply_dimension_corrections(corrections((
            ('C8', date(2025, 1, 1), None, False, 'new', 'upsert'),
        )))

        self.assertNotIn('C8', dimension.keys)
        self.assertIn('C8', successor.dimension.keys)
        # No existing order references C8, so every wide row is reused.
        for i, row in enumerate(linker.wide_table.rows):
            self.assertIs(successor.wide_table.rows[i], row)

    def test_order_correction_reattributes_changed_order(self):
        _, _, linker = build()

        corrected_orders = Table((
            ('o1', 'C1', date(2025, 2, 1), 10),
            ('o2', 'C1', date(2025, 2, 15), 20),   # moved before platinum
            ('o3', 'C2', date(2025, 4, 1), 30),
            ('o4', 'C9', None, 40),
        ), ('oid', 'cust', 'biz_date', 'amount'), (Text(), Text(), Date(), Number()))

        successor = linker.apply_order_corrections(corrected_orders)

        self.assertEqual(successor.wide_table.rows[1]['tier'], 'gold')
        # Unchanged order rows are reused as objects.
        self.assertIs(successor.wide_table.rows[0], linker.wide_table.rows[0])
        self.assertIs(successor.wide_table.rows[2], linker.wide_table.rows[2])
        self.assertIs(successor.wide_table.rows[3], linker.wide_table.rows[3])

    def test_order_insertion_and_removal(self):
        _, _, linker = build()

        corrected_orders = Table((
            ('o1', 'C1', date(2025, 2, 1), 10),
            ('o3', 'C2', date(2025, 4, 1), 30),
            ('o5', 'C1', date(2025, 7, 1), 50),
            ('o4', 'C9', None, 40),
        ), ('oid', 'cust', 'biz_date', 'amount'), (Text(), Text(), Date(), Number()))

        successor = linker.apply_order_corrections(corrected_orders)

        self.assertEqual(len(successor.wide_table.rows), 4)
        self.assertEqual([row['oid'] for row in successor.wide_table.rows], ['o1', 'o3', 'o5', 'o4'])
        self.assertEqual(successor.wide_table.rows[2]['tier'], 'platinum')

    def test_order_correction_to_unknown_key_is_retained_with_reason(self):
        _, _, linker = build()

        corrected_orders = Table((
            ('o1', 'C1', date(2025, 2, 1), 10),
            ('o2', 'ZZ', date(2025, 7, 1), 20),
            ('o3', 'C2', date(2025, 4, 1), 30),
            ('o4', 'C9', None, 40),
        ), ('oid', 'cust', 'biz_date', 'amount'), (Text(), Text(), Date(), Number()))

        wide = linker.apply_order_corrections(corrected_orders).wide_table

        self.assertEqual(wide.rows[1]['dim_status'], STATUS_NOT_FOUND)
        self.assertIsNone(wide.rows[1]['tier'])

    def test_duplicate_order_ids_rejected(self):
        _, _, linker = build()

        duplicated = Table((
            ('x', 'C1', date(2025, 2, 1), 1),
            ('x', 'C1', date(2025, 2, 2), 2),
        ), ('oid', 'cust', 'biz_date', 'amount'), (Text(), Text(), Date(), Number()))

        with self.assertRaises(CorrectionError):
            linker.apply_order_corrections(duplicated)

    def test_changed_column_names_rejected(self):
        _, _, linker = build()

        renamed = Table((
            ('o1', 'C1', date(2025, 2, 1), 10),
        ), ('oid', 'cust', 'biz_date', 'money'), (Text(), Text(), Date(), Number()))

        with self.assertRaises(CorrectionError):
            linker.apply_order_corrections(renamed)

    def test_changed_column_types_rejected(self):
        _, _, linker = build()

        retyped = Table((
            ('o1', 'C1', date(2025, 2, 1), '10'),
        ), ('oid', 'cust', 'biz_date', 'amount'), (Text(), Text(), Date(), Text()))

        with self.assertRaises(CorrectionError):
            linker.apply_order_corrections(retyped)

    def test_without_order_id_full_rebuild(self):
        dimension, orders, _ = build()
        linker = HistoricalLinker(dimension, orders, 'cust', 'biz_date')
        linker.wide_table

        corrected_orders = Table((
            ('o1', 'C1', date(2025, 2, 1), 10),
        ), ('oid', 'cust', 'biz_date', 'amount'), (Text(), Text(), Date(), Number()))

        successor = linker.apply_order_corrections(corrected_orders)

        self.assertEqual(len(successor.wide_table.rows), 1)

    def test_recompute_scoped_to_keys(self):
        _, orders, linker = build()
        wide = linker.wide_table

        rebuilt = linker.recompute(keys=['C2'])

        self.assertEqual(len(rebuilt.rows), len(orders))
        self.assertIs(rebuilt.rows[0], wide.rows[0])
        self.assertIs(rebuilt.rows[1], wide.rows[1])

    def test_recompute_all(self):
        _, orders, linker = build()

        rebuilt = linker.recompute()

        self.assertEqual(len(rebuilt.rows), len(orders))

    def test_sources_and_old_snapshots_remain_unchanged(self):
        dimension, orders, linker = build()
        first_wide = linker.wide_table

        linker.apply_dimension_corrections(corrections((
            ('C2', date(2025, 9, 1), None, False, 'bronze', 'upsert'),
        )))

        corrected_orders = Table((
            ('o1', 'C1', date(2025, 2, 1), 10),
        ), ('oid', 'cust', 'biz_date', 'amount'), (Text(), Text(), Date(), Number()))
        linker.apply_order_corrections(corrected_orders)

        self.assertEqual(len(dimension.table.rows), 3)
        self.assertEqual(len(orders.rows), 4)
        self.assertEqual(len(first_wide.rows), 4)
        self.assertEqual(first_wide.rows[0]['tier'], 'gold')

    def test_results_support_standard_agate_analysis(self):
        from agate import TableSet
        from agate.aggregations import Count

        _, _, linker = build()
        wide = linker.wide_table

        grouped = wide.group_by('dim_status')

        self.assertIsInstance(grouped, TableSet)
        self.assertEqual(set(grouped.keys()),
                         {STATUS_MATCHED, STATUS_DELETED, STATUS_MISSING_DATE})

        counted = grouped.aggregate([('orders_count', Count())])

        self.assertEqual(
            {row['dim_status']: row['orders_count'] for row in counted.rows},
            {STATUS_MATCHED: 2, STATUS_DELETED: 1, STATUS_MISSING_DATE: 1}
        )

    def test_from_tables_constructor(self):
        dimension_table = Table((
            ('C1', date(2025, 1, 1), False, 'gold'),
        ), ('cust', 'eff', 'is_deleted', 'tier'), (Text(), Date(), Boolean(), Text()))
        orders = Table((
            ('o1', 'C1', date(2025, 2, 1), 10),
        ), ('oid', 'cust', 'biz_date', 'amount'), (Text(), Text(), Date(), Number()))

        linker = HistoricalLinker.from_tables(
            dimension_table, orders, 'cust', 'eff', 'cust', 'biz_date',
            deleted_column='is_deleted', order_id_column='oid'
        )

        self.assertEqual(linker.wide_table.rows[0]['tier'], 'gold')
