import hashlib
import io
import json
from contextlib import redirect_stdout, redirect_stderr
from datetime import date
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from osint_radar.__main__ import main
from osint_radar.freshness import publication_age
from osint_radar.registry import import_registry, lookup
from osint_radar.snapshot import (
    digest, maintenance_lock, previous_path, update_snapshot, rollback_snapshot
)
from osint_radar.sources import registry_health
from osint_radar.pipeline import analyze, render_text
from osint_radar.core import Metadata

HEADER = 'АВС/ DEF;От;До;Емкость;Оператор;Регион\n'

class SnapshotTests(unittest.TestCase):
    def setUp(self):
        self.tmp = TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.db = self.root / 'registry.sqlite3'
        self.csv = self.root / 'synthetic.csv'
        self.write()

    def write(self, size=100, operator='Synthetic', codes=(301,401,800,999)):
        self.csv.write_text(HEADER + ''.join(
            f'{code};1000000;{1000000 + size - 1};{size};{operator};Test\n'
            for code in codes
        ), encoding='utf-8')

    def reviewed_update(self, published='2026-01-01', **kwargs):
        report = update_snapshot(self.db, [self.csv], published)
        return update_snapshot(self.db, [self.csv], published, apply=True,
                               review_id=report['review_id'], **kwargs)

    def test_preview_no_mutation(self):
        missing = self.root / 'not_created' / 'registry.sqlite3'
        result = update_snapshot(missing, [self.csv], '2026-01-01')
        self.assertEqual(result['action'], 'preview')
        self.assertFalse(missing.parent.exists())
        self.assertFalse(previous_path(missing).exists())
        self.assertEqual(len(result['review_id']), 64)
        self.assertEqual(result['candidate']['quality']['covered_number_slots'], 400)

    def test_first_apply_and_backup(self):
        first = self.reviewed_update()
        self.assertEqual(first['action'], 'applied')
        self.assertFalse(first['backup_created'])
        self.assertFalse(previous_path(self.db).exists())
        before = digest(self.db)
        self.write(size=150, operator='Synthetic new')
        second = self.reviewed_update()
        self.assertTrue(second['backup_created'])
        self.assertEqual(digest(previous_path(self.db)), before)
        self.assertEqual(lookup(self.db, '9991000001').ranges[0].operator, 'Synthetic new')
        self.assertEqual(second['coverage_changes'][-1]['delta'], 50)

    def test_same_input_keeps_backup(self):
        self.reviewed_update()
        self.write(150)
        self.reviewed_update()
        before = digest(self.db)
        backup = digest(previous_path(self.db))
        report = self.reviewed_update()
        self.assertEqual(report['action'], 'unchanged')
        self.assertEqual(digest(self.db), before)
        self.assertEqual(digest(previous_path(self.db)), backup)

    def test_apply_requires_review(self):
        with self.assertRaisesRegex(ValueError, 'review-id'):
            update_snapshot(self.db, [self.csv], apply=True)
        self.assertFalse(self.db.exists())

    def test_changed_input_invalidates_review(self):
        review = update_snapshot(self.db, [self.csv])
        self.write(101)
        with self.assertRaisesRegex(ValueError, 'изменились'):
            update_snapshot(self.db, [self.csv], apply=True, review_id=review['review_id'])
        self.assertFalse(self.db.exists())

    def test_changed_baseline_invalidates_review(self):
        self.reviewed_update()
        self.write(150)
        review = update_snapshot(self.db, [self.csv])
        self.write(130)
        self.reviewed_update()
        current = digest(self.db)
        self.write(150)
        with self.assertRaisesRegex(ValueError, 'изменились'):
            update_snapshot(self.db, [self.csv], apply=True, review_id=review['review_id'])
        self.assertEqual(digest(self.db), current)

    def test_coverage_regression_blocks_apply(self):
        self.reviewed_update()
        before = digest(self.db)
        self.write(80)
        review = update_snapshot(self.db, [self.csv], '2026-01-01')
        self.assertEqual(len(review['regressions']), 4)
        self.assertEqual(review['coverage_changes'][0]['change_percent'], -20.0)
        with self.assertRaisesRegex(ValueError, 'снижение'):
            update_snapshot(self.db, [self.csv], '2026-01-01', apply=True, review_id=review['review_id'])
        self.assertEqual(digest(self.db), before)
        result = update_snapshot(self.db, [self.csv], '2026-01-01', apply=True,
                                 review_id=review['review_id'], accept_regression=True)
        self.assertEqual(result['action'], 'applied')
        self.assertEqual(digest(previous_path(self.db)), before)

    def test_exact_ten_percent_drop_is_not_blocked(self):
        self.reviewed_update()
        self.write(90)
        review = update_snapshot(self.db, [self.csv], '2026-01-01')
        self.assertFalse(review['regressions'])

    def test_older_publication_blocks_apply(self):
        self.reviewed_update('2026-02-01')
        before = digest(self.db)
        self.write(110)
        report = update_snapshot(self.db, [self.csv], '2026-01-01')
        self.assertTrue(any('раньше' in s for s in report['regressions']))
        with self.assertRaises(ValueError):
            update_snapshot(self.db, [self.csv], '2026-01-01', apply=True, review_id=report['review_id'])
        self.assertEqual(digest(self.db), before)

    def test_future_date_block_cannot_be_overridden(self):
        review = update_snapshot(self.db, [self.csv], '2999-01-01')
        self.assertTrue(review['blockers'])
        with self.assertRaises(ValueError):
            update_snapshot(self.db, [self.csv], '2999-01-01', apply=True,
                            review_id=review['review_id'], accept_regression=True)
        self.assertFalse(self.db.exists())

    def test_missing_groups_rejected(self):
        self.write(codes=(999,))
        with self.assertRaisesRegex(ValueError, 'Отсутствуют группы'):
            update_snapshot(self.db, [self.csv])
        self.assertFalse(self.db.exists())

    def test_corrupt_baseline_rejected(self):
        self.db.write_bytes(b'broken')
        with self.assertRaisesRegex(ValueError, 'повреждена'):
            update_snapshot(self.db, [self.csv])
        self.assertEqual(self.db.read_bytes(), b'broken')

    def test_rollback_restores_previous_and_keeps_copy(self):
        self.reviewed_update()
        before = digest(self.db)
        self.write(150)
        self.reviewed_update()
        review = rollback_snapshot(self.db)
        self.assertNotEqual(digest(self.db), before)
        result = rollback_snapshot(self.db, apply=True, review_id=review['review_id'])
        self.assertEqual(result['action'], 'restored')
        self.assertEqual(digest(self.db), before)
        self.assertEqual(digest(previous_path(self.db)), before)
        review = rollback_snapshot(self.db)
        self.assertTrue(review['unchanged'])
        self.assertEqual(rollback_snapshot(self.db, apply=True, review_id=review['review_id'])['action'], 'unchanged')

    def test_rollback_recovers_corruption(self):
        self.reviewed_update()
        before = digest(self.db)
        self.write(150)
        self.reviewed_update()
        self.db.write_bytes(b'broken')
        report = rollback_snapshot(self.db)
        rollback_snapshot(self.db, apply=True, review_id=report['review_id'])
        self.assertEqual(digest(self.db), before)

    def test_rollback_rejects_bad_backup(self):
        self.reviewed_update()
        self.write(150)
        self.reviewed_update()
        before = digest(self.db)
        previous_path(self.db).write_bytes(b'broken')
        with self.assertRaises(ValueError):
            rollback_snapshot(self.db)
        self.assertEqual(digest(self.db), before)

    def test_rollback_rejects_changed_backup(self):
        self.reviewed_update()
        self.write(150)
        self.reviewed_update()
        review = rollback_snapshot(self.db)
        self.write(200)
        self.reviewed_update()
        before = digest(self.db)
        with self.assertRaises(ValueError):
            rollback_snapshot(self.db, apply=True, review_id=review['review_id'])
        self.assertEqual(digest(self.db), before)

    def test_lock_blocks_other_cli_writers(self):
        review = update_snapshot(self.db, [self.csv])
        lock = self.db.with_name(self.db.name + '.maintenance.lock')
        with maintenance_lock(self.db):
            self.assertTrue(lock.exists())
            with self.assertRaisesRegex(ValueError, 'занята'):
                update_snapshot(self.db, [self.csv], apply=True, review_id=review['review_id'])
            with patch('sys.argv', ['radar', '--db', str(self.db), 'import-registry', str(self.csv)]), redirect_stderr(io.StringIO()):
                self.assertEqual(main(), 2)
        self.assertFalse(lock.exists())
        self.assertFalse(self.db.exists())

    def test_replacement_failure_retains_live_database(self):
        self.reviewed_update()
        before = digest(self.db)
        self.write(150)
        review = update_snapshot(self.db, [self.csv], '2026-01-01')
        from osint_radar.snapshot import atomic_copy
        def fail_on_active(source, target, mode):
            if target == self.db:
                raise OSError('synthetic write failure')
            atomic_copy(source, target, mode)
        with patch('osint_radar.snapshot.atomic_copy', side_effect=fail_on_active):
            with self.assertRaises(OSError):
                update_snapshot(self.db, [self.csv], '2026-01-01', apply=True, review_id=review['review_id'])
        self.assertEqual(digest(self.db), before)
        self.assertEqual(digest(previous_path(self.db)), before)

    def test_cli_update_preview_apply(self):
        args = ['radar', '--db', str(self.db), 'update-registry', str(self.csv)]
        output = io.StringIO()
        with patch('sys.argv', args), redirect_stdout(output):
            self.assertEqual(main(), 0)
        review = json.loads(output.getvalue())['review_id']
        output = io.StringIO()
        with patch('sys.argv', args + ['--apply','--review-id',review]), redirect_stdout(output):
            self.assertEqual(main(), 0)
        self.assertEqual(json.loads(output.getvalue())['action'], 'applied')

    def test_source_age_boundaries(self):
        today = date(2026, 4, 1)
        self.assertEqual(publication_age('2026-01-01', today), {'status': 'recent', 'age_days': 90})
        self.assertEqual(publication_age('2025-12-31', today)['status'], 'stale')
        self.assertEqual(publication_age('2026-04-02', today)['status'], 'future')
        self.assertEqual(publication_age('', today)['status'], 'unknown')
        self.assertEqual(publication_age('invalid', today)['status'], 'invalid')

    def test_freshness_and_source_hash_in_report(self):
        import_registry(self.db, [self.csv], '2000-01-01')
        health = registry_health(self.db)
        self.assertEqual(health['freshness'][0]['status'], 'stale')
        with patch('osint_radar.core.library_metadata', return_value=Metadata(False)):
            report = render_text(analyze('+79991000042', self.db))
        self.assertIn(hashlib.sha256(self.csv.read_bytes()).hexdigest(), report)
        self.assertIn('старше 90 дней', report)
        self.assertNotIn('+79991000042', report)

if __name__ == '__main__':
    unittest.main()
