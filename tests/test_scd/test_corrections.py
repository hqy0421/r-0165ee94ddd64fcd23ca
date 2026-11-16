from datetime import date

from agate import STATUS_DELETED, STATUS_MATCHED, Table, VersionedDimension
from agate.data_types import Boolean, Date, Text
from agate.exceptions import CorrectionError, VersionConflictError
from agate.testcase import AgateTestCase


def corrections(rows):
    return Table(
        rows,
        ('cust', 'eff', 'old_valid_from', 'is_deleted', 'tier', 'operation'),
        (Text(), Date(), Date(), Boolean(), Text(), Text())
    )


def dimension(rows=None):
    rows = rows or (
        ('C1', date(2025, 1, 1), False, 'gold'),
        ('C1', date(2025, 6, 1), False, 'platinum'),
        ('C2', date(2025, 3, 1), True, 'silver'),
    )
    table = Table(rows, ('cust', 'eff', 'is_deleted', 'tier'),
                  (Text(), Date(), Boolean(), Text()))

    return VersionedDimension(table, 'cust', 'eff', deleted_column='is_deleted')


class TestUpsert(AgateTestCase):
    def test_backfill_inserts_version_and_splits_interval(self):
        result = dimension().apply_corrections(corrections((
            ('C1', date(2025, 3, 1), None, False, 'gold-plus', 'upsert'),
        )))

        intervals = result.intervals().where(lambda row: row['cust'] == 'C1')

        self.assertRows(intervals, [
            ('C1', date(2025, 1, 1), date(2025, 3, 1), False, 'gold'),
            ('C1', date(2025, 3, 1), date(2025, 6, 1), False, 'gold-plus'),
            ('C1', date(2025, 6, 1), None, False, 'platinum'),
        ])

    def test_upsert_replaces_existing_slot(self):
        result = dimension().apply_corrections(corrections((
            ('C1', date(2025, 1, 1), None, False, 'diamond', 'upsert'),
        )))

        self.assertEqual(result.as_of('C1', date(2025, 2, 1))['tier'], 'diamond')

    def test_upsert_tombstone_deletes_period(self):
        result = dimension().apply_corrections(corrections((
            ('C1', date(2025, 2, 1), None, True, 'gold', 'upsert'),
        )))

        self.assertEqual(result.as_of('C1', date(2025, 2, 1))['status'], STATUS_DELETED)
        self.assertEqual(result.as_of('C1', date(2025, 1, 31))['status'], STATUS_MATCHED)

    def test_original_dimension_is_immutable(self):
        original = dimension()

        original.apply_corrections(corrections((
            ('C1', date(2025, 3, 1), None, False, 'gold-plus', 'upsert'),
        )))

        self.assertEqual(original.as_of('C1', date(2025, 3, 1))['tier'], 'gold')
        self.assertEqual(len(original.table.rows), 3)


class TestMove(AgateTestCase):
    def test_move_redates_version_with_its_attributes(self):
        result = dimension().apply_corrections(corrections((
            ('C1', date(2025, 4, 1), date(2025, 1, 1), False, 'gold', 'move'),
        )))

        dates = [row['eff'] for row in result.intervals().where(lambda r: r['cust'] == 'C1').rows]

        self.assertEqual(dates, [date(2025, 4, 1), date(2025, 6, 1)])
        self.assertEqual(result.as_of('C1', date(2025, 3, 1))['status'], 'version_not_found')
        self.assertEqual(result.as_of('C1', date(2025, 4, 1))['tier'], 'gold')

    def test_move_into_slot_vacated_by_another_move(self):
        result = dimension().apply_corrections(corrections((
            ('C1', date(2025, 10, 1), date(2025, 1, 1), False, 'gold', 'move'),
            ('C1', date(2025, 1, 1), date(2025, 6, 1), False, 'platinum', 'move'),
        )))

        self.assertEqual(result.as_of('C1', date(2025, 1, 1))['tier'], 'platinum')
        self.assertEqual(result.as_of('C1', date(2025, 10, 1))['tier'], 'gold')

    def test_swap_keeps_both_payloads(self):
        result = dimension().apply_corrections(corrections((
            ('C1', date(2025, 10, 1), date(2025, 1, 1), False, 'gold', 'move'),
            ('C1', date(2025, 1, 1), date(2025, 6, 1), False, 'platinum', 'move'),
        )))

        intervals = result.intervals().where(lambda row: row['cust'] == 'C1')

        self.assertRows(intervals, [
            ('C1', date(2025, 1, 1), date(2025, 10, 1), False, 'platinum'),
            ('C1', date(2025, 10, 1), None, False, 'gold'),
        ])

    def test_move_unknown_source_rejected(self):
        with self.assertRaises(CorrectionError):
            dimension().apply_corrections(corrections((
                ('C1', date(2025, 4, 1), date(2024, 1, 1), False, 'gold', 'move'),
            )))

    def test_move_onto_occupied_slot_conflicts(self):
        with self.assertRaises(VersionConflictError) as manager:
            dimension().apply_corrections(corrections((
                ('C1', date(2025, 6, 1), date(2025, 1, 1), False, 'gold', 'move'),
            )))

        self.assertIn(('C1', date(2025, 6, 1)), manager.exception.conflicts)

    def test_move_with_same_date_rejected(self):
        with self.assertRaises(CorrectionError):
            dimension().apply_corrections(corrections((
                ('C1', date(2025, 1, 1), date(2025, 1, 1), False, 'gold', 'move'),
            )))


class TestDelete(AgateTestCase):
    def test_delete_marks_tombstone_and_keeps_values(self):
        result = dimension().apply_corrections(corrections((
            ('C1', date(2025, 6, 1), None, False, 'platinum', 'delete'),
        )))

        self.assertEqual(result.as_of('C1', date(2025, 7, 1))['status'], STATUS_DELETED)

        stored = result.table.where(lambda row: row['eff'] == date(2025, 6, 1)).rows[0]

        self.assertTrue(stored['_deleted'])
        self.assertEqual(stored['tier'], 'platinum')

    def test_deleted_period_can_be_restored(self):
        deleted = dimension().apply_corrections(corrections((
            ('C1', date(2025, 6, 1), None, False, 'platinum', 'delete'),
        )))
        restored = deleted.apply_corrections(corrections((
            ('C1', date(2025, 8, 1), None, False, 'diamond', 'upsert'),
        )))

        self.assertEqual(restored.as_of('C1', date(2025, 7, 1))['status'], STATUS_DELETED)
        self.assertEqual(restored.as_of('C1', date(2025, 8, 1))['tier'], 'diamond')

    def test_delete_unknown_version_rejected(self):
        with self.assertRaises(CorrectionError):
            dimension().apply_corrections(corrections((
                ('C1', date(2027, 1, 1), None, False, 'x', 'delete'),
            )))


class TestBatchAtomicity(AgateTestCase):
    def test_same_key_same_date_in_batch_rejects_whole_batch(self):
        original = dimension()

        with self.assertRaises(VersionConflictError) as manager:
            original.apply_corrections(corrections((
                ('C9', date(2025, 1, 1), None, False, 'a', 'upsert'),
                ('C9', date(2025, 1, 1), None, False, 'b', 'upsert'),
            )))

        self.assertEqual(manager.exception.conflicts, [('C9', date(2025, 1, 1))])
        self.assertNotIn('C9', original.keys)

    def test_upsert_and_move_claiming_one_slot_rejected(self):
        with self.assertRaises(VersionConflictError):
            dimension().apply_corrections(corrections((
                ('C1', date(2025, 3, 1), None, False, 'new', 'upsert'),
                ('C1', date(2025, 3, 1), date(2025, 6, 1), False, 'platinum', 'move'),
            )))

    def test_unknown_operation_rejected(self):
        with self.assertRaises(CorrectionError):
            dimension().apply_corrections(corrections((
                ('C1', date(2025, 3, 1), None, False, 'new', 'explode'),
            )))

    def test_missing_required_columns_rejected(self):
        bad = Table((('C1', date(2025, 3, 1), 'upsert'),), ('cust', 'eff', 'operation'),
                    (Text(), Date(), Text()))

        with self.assertRaises(CorrectionError):
            dimension().apply_corrections(bad)

    def test_all_conflicts_are_reported_together(self):
        with self.assertRaises(VersionConflictError) as manager:
            dimension().apply_corrections(corrections((
                ('C9', date(2025, 1, 1), None, False, 'a', 'upsert'),
                ('C9', date(2025, 1, 1), None, False, 'b', 'upsert'),
                ('C8', date(2025, 2, 1), None, False, 'a', 'upsert'),
                ('C8', date(2025, 2, 1), None, False, 'b', 'upsert'),
            )))

        self.assertEqual(len(manager.exception.conflicts), 2)

    def test_empty_batch_is_noop(self):
        original = dimension()
        result = original.apply_corrections(corrections(()))

        self.assertIs(result, original)
