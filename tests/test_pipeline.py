import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from osint_radar.bot import split_message
from osint_radar.core import Metadata, InvalidNumber
from osint_radar.pipeline import analyze, render_text
from osint_radar.registry import import_registry
from osint_radar.sources import catalog, doctor, registry_health

NUMBER = '+79991000042'  # synthetic fixture, no network requests
HEADER = 'АВС/ DEF;От;До;Емкость;Оператор;Регион;ИНН;Территория ГАР\n'
ROW = '999;1000000;1000099;100;Тестовый оператор;-;0000000000;Тестовый регион\n'

class PipelineTests(unittest.TestCase):
    def setUp(self):
        self.temp = TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.db = self.root / 'registry.sqlite3'
        self.csv = self.root / 'synthetic.csv'
        self.csv.write_text(HEADER + ROW, encoding='utf-8-sig')

    def test_catalog(self):
        sources = catalog()
        self.assertEqual(len(sources), 3)
        self.assertEqual(len({s['id'] for s in sources}), 3)
        self.assertEqual(sources[-1]['mode'], 'not_integrated')
        self.assertFalse(sources[-1]['required'])

    def test_structured_masked_report(self):
        import_registry(self.db, [self.csv], '2026-01-01')
        with patch('osint_radar.core.library_metadata', return_value=Metadata(True, 'test', True, 'RU', 'Мобильный', 'Тестовый', 'Регион')):
            report = analyze(NUMBER, self.db)
        data = report.to_dict()
        self.assertEqual(data['schema_version'], 1)
        self.assertEqual([r['status'] for r in data['results']], ['ok', 'ok', 'not_configured'])
        self.assertNotIn(NUMBER, json.dumps(data, ensure_ascii=False))
        self.assertNotIn(NUMBER, render_text(report))
        self.assertTrue(all(r['source_url'].startswith('https://') for r in data['results']))
        self.assertIn('Тестовый регион', render_text(report))

    def test_independent_failure(self):
        import_registry(self.db, [self.csv])
        with patch('osint_radar.core.library_metadata', side_effect=RuntimeError(NUMBER)):
            report = analyze(NUMBER, self.db)
        self.assertEqual([r.status for r in report.results], ['error', 'ok', 'not_configured'])
        self.assertNotIn(NUMBER, json.dumps(report.to_dict()))

    def test_missing_data_is_not_negative_result(self):
        with patch('osint_radar.core.library_metadata', return_value=Metadata(False)):
            report = analyze(NUMBER, self.db)
        self.assertEqual([r.status for r in report.results], ['unavailable', 'not_loaded', 'not_configured'])
        self.assertFalse(doctor(self.db)['ready'])

    def test_no_match(self):
        import_registry(self.db, [self.csv])
        with patch('osint_radar.core.library_metadata', return_value=Metadata(False)):
            self.assertEqual(analyze('+79991000100', self.db).results[1].status, 'not_found')

    def test_invalid_input_never_reaches_sources(self):
        with patch('osint_radar.core.library_metadata') as lib:
            with self.assertRaises(InvalidNumber):
                analyze('invalid input', self.db)
            lib.assert_not_called()

    def test_conflicting_region(self):
        import_registry(self.db, [self.csv])
        with patch('osint_radar.core.library_metadata', return_value=Metadata(True, 'test', True, 'KZ')):
            self.assertIn('требуют дополнительной сверки', render_text(analyze(NUMBER, self.db)))

    def test_health_provenance(self):
        import hashlib
        import_registry(self.db, [self.csv], '2026-01-01')
        health = registry_health(self.db)
        self.assertEqual(health['status'], 'ok')
        self.assertEqual(health['range_count'], 1)
        self.assertEqual(health['code_families'], {'9': 1})
        self.assertEqual(health['files'][0]['sha256'], hashlib.sha256(self.csv.read_bytes()).hexdigest())
        self.assertEqual(health['files'][0]['published'], '2026-01-01')
        self.assertEqual(health['files'][0]['range_count'], 1)

    def test_health_corrupt(self):
        self.db.write_text('broken database')
        self.assertEqual(registry_health(self.db)['status'], 'error')
        self.assertFalse(doctor(self.db)['ready'])

    def test_health_missing(self):
        self.assertEqual(registry_health(self.db)['status'], 'not_loaded')
        self.assertFalse(self.db.exists())

    def test_message_length(self):
        text = 'А' * 5000 + '🙂' * 2000
        parts = split_message(text)
        self.assertEqual(''.join(parts), text)
        self.assertTrue(all(0 < len(part.encode('utf-16-le')) // 2 <= 3500 for part in parts))

if __name__ == '__main__':
    unittest.main()
