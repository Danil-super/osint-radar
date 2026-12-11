import csv
import hashlib
import io
import json
from contextlib import redirect_stdout, redirect_stderr
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from osint_radar.__main__ import main
from osint_radar.quality import preview
from osint_radar.registry import import_registry
from osint_radar.sources import registry_health

HEADER = 'АВС/ DEF;От;До;Емкость;Оператор;Регион\n'

class QualityTests(unittest.TestCase):
    def setUp(self):
        self.temp = TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.db = self.root / 'registry.sqlite3'
        self.csv = self.root / 'synthetic.csv'

    def write(self, rows, header=HEADER):
        self.csv.write_text(header + ''.join(rows), encoding='utf-8-sig')

    def test_overlap_union_and_duplicates(self):
        self.write([
            '999;1000000;1000099;100;A;R\n',
            '999;1000050;1000150;101;B;R\n',
            '999;1000050;1000150;101;C;R\n',
            '999;1000070;1000079;10;D;R\n',
            '999;1000200;1000209;10;A;R\n',
            '301;2000000;2000009;10;E;R\n',
        ])
        self.assertEqual(import_registry(self.db, [self.csv]), 6)
        health = registry_health(self.db)
        q = health['quality']
        self.assertEqual(q['covered_number_slots'], 171)
        self.assertEqual(q['covered_slots_by_family'], {'3': 10, '9': 161})
        self.assertEqual(q['overlapping_rows'], 3)
        self.assertEqual(q['duplicate_interval_rows'], 1)
        self.assertEqual(q['distinct_codes'], 2)
        self.assertEqual(q['missing_standard_families'], ['4', '8'])
        self.assertFalse(q['standard_families_present'])
        self.assertTrue(health['warnings'])

    def test_full_families(self):
        self.write([f'{code};1000000;1000009;10;Synthetic;Test\n' for code in (301, 401, 800, 999)])
        import_registry(self.db, [self.csv], require_standard_families=True)
        q = registry_health(self.db)['quality']
        self.assertTrue(q['standard_families_present'])
        self.assertEqual(q['covered_number_slots'], 40)

    def test_capacity_error_preserves_old_snapshot(self):
        self.write(['999;1000000;1000099;100;A;R\n'])
        import_registry(self.db, [self.csv])
        original = self.db.read_bytes()
        self.write(['999;1000000;1000099;99;B;R\n'])
        with self.assertRaisesRegex(ValueError, 'емкость'):
            import_registry(self.db, [self.csv])
        self.assertEqual(self.db.read_bytes(), original)

    def test_missing_families_preserve_old_snapshot(self):
        self.write(['999;1000000;1000099;100;A;R\n'])
        import_registry(self.db, [self.csv])
        original = hashlib.sha256(self.db.read_bytes()).hexdigest()
        with self.assertRaisesRegex(ValueError, 'Отсутствуют группы'):
            import_registry(self.db, [self.csv], require_standard_families=True)
        self.assertEqual(hashlib.sha256(self.db.read_bytes()).hexdigest(), original)

    def test_duplicate_source_rejected(self):
        self.write(['999;1000000;1000099;100;A;R\n'])
        copy = self.root / 'copy.csv'
        copy.write_bytes(self.csv.read_bytes())
        with self.assertRaisesRegex(ValueError, 'SHA-256'):
            import_registry(self.db, [self.csv, copy])
        self.assertFalse(self.db.exists())

    def test_quoted_delimiter(self):
        self.write(['999;1000000;1000099;100;A;"Регион; область"\n'])
        self.assertEqual(import_registry(self.db, [self.csv]), 1)

    def test_duplicate_header_rejected(self):
        self.write(['999;1000000;1000099;100;A;R;R\n'], HEADER.rstrip() + ';Регион\n')
        with self.assertRaisesRegex(ValueError, 'заголовки'):
            import_registry(self.db, [self.csv])

    def test_bad_quoted_csv_rejected(self):
        self.write(['999;1000000;1000099;100;A;"unfinished\n'])
        with self.assertRaises(csv.Error):
            import_registry(self.db, [self.csv])
        self.assertFalse(self.db.exists())

    def test_preview_does_not_change_live_db(self):
        self.write(['999;1000000;1000099;100;A;R\n'])
        import_registry(self.db, [self.csv])
        before = self.db.read_bytes()
        self.write(['999;1000000;1000199;200;B;R\n'])
        result = preview([self.csv])
        self.assertEqual(result['quality']['covered_number_slots'], 200)
        self.assertEqual(self.db.read_bytes(), before)

    def test_cli_preview_and_audit(self):
        self.write(['999;1000000;1000099;100;A;R\n'])
        output = io.StringIO()
        with patch('sys.argv', ['radar', '--db', str(self.db), 'import-registry', str(self.csv), '--dry-run']), redirect_stdout(output):
            self.assertEqual(main(), 0)
        self.assertEqual(json.loads(output.getvalue())['range_count'], 1)
        self.assertFalse(self.db.exists())
        import_registry(self.db, [self.csv])
        output = io.StringIO()
        with patch('sys.argv', ['radar', '--db', str(self.db), 'audit-registry']), redirect_stdout(output):
            self.assertEqual(main(), 0)
        self.assertEqual(json.loads(output.getvalue())['quality']['covered_number_slots'], 100)

    def test_cli_strict_family_failure(self):
        self.write(['999;1000000;1000099;100;A;R\n'])
        import_registry(self.db, [self.csv])
        with patch('sys.argv', ['radar', '--db', str(self.db), 'doctor', '--require-standard-families']), redirect_stdout(io.StringIO()):
            self.assertEqual(main(), 2)

    def test_cli_bad_csv_exit_code(self):
        self.write(['999;1000000;1000099;100;A;"unfinished\n'])
        with patch('sys.argv', ['radar', '--db', str(self.db), 'import-registry', str(self.csv)]), redirect_stderr(io.StringIO()):
            self.assertEqual(main(), 2)
        self.assertFalse(self.db.exists())

if __name__ == '__main__':
    unittest.main()
