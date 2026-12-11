from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch
from osint_radar.core import InvalidNumber, Metadata, make_report, normalize
from osint_radar.registry import import_registry, lookup
from osint_radar.bot import RateLimit, handle_update, parse_allowed, run

HEADER = 'АВС/ DEF;От;До;Емкость;Оператор;Регион;Территория ГАР\n'
# Synthetic test data only; no actual subscriber information.
ROW = '999;1000000;1000099;100;Тестовый оператор;Тестовый регион;\n'
NUMBER = '+79991000042'

class CoreTests(unittest.TestCase):
    def setUp(self):
        self.temp = TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.db = self.root / 'registry.sqlite3'
        self.csv = self.root / 'synthetic.csv'
        self.csv.write_text(HEADER + ROW, encoding='utf-8-sig')
        self.addCleanup(self.temp.cleanup)

    def test_normalize_international(self):
        self.assertEqual(normalize('+7 (999) 100-00-42'), NUMBER)

    def test_normalize_domestic(self):
        self.assertEqual(normalize('8 999 100 00 42'), NUMBER)

    def test_reject_invalid(self):
        for value in ('+7999', '+12345678901', 'call +79991000042', '+7'+'9'*11, '89991000042 ext 1', '+７９９９１００００４２', NUMBER + ' ' + NUMBER):
            with self.subTest(value=value), self.assertRaises(InvalidNumber):
                normalize(value)

    def test_import_lookup(self):
        self.assertEqual(import_registry(self.db, [self.csv], '2026-01-01'), 1)
        result = lookup(self.db, NUMBER[2:])
        self.assertEqual(result.status, 'found')
        self.assertEqual(result.ranges[0].operator, 'Тестовый оператор')
        self.assertEqual(result.ranges[0].published, '2026-01-01')

    def test_boundaries(self):
        import_registry(self.db, [self.csv])
        for national in ('9991000000', '9991000099'):
            self.assertEqual(lookup(self.db, national).status, 'found')
        for national in ('9990999999', '9991000100'):
            self.assertEqual(lookup(self.db, national).status, 'not_found')

    def test_missing_database(self):
        self.assertEqual(lookup(self.db, NUMBER[2:]).status, 'not_loaded')
        self.assertFalse(self.db.exists())

    def test_corrupt_database(self):
        self.db.write_text('broken')
        self.assertEqual(lookup(self.db, NUMBER[2:]).status, 'error')

    def test_import_atomic_on_bad_file(self):
        import_registry(self.db, [self.csv])
        self.csv.write_text(HEADER + '999;900;100;0;Test;Test;\n')
        with self.assertRaises(ValueError):
            import_registry(self.db, [self.csv])
        self.assertEqual(lookup(self.db, NUMBER[2:]).status, 'found')

    def test_cp1251_and_gar(self):
        self.csv.write_bytes((HEADER + '999;1000000;1000099;100;Тест;-;Территория\n').encode('cp1251'))
        import_registry(self.db, [self.csv])
        self.assertEqual(lookup(self.db, NUMBER[2:]).ranges[0].region, 'Территория')

    def test_overlap(self):
        self.csv.write_text(HEADER + ROW + '999;1000042;1000050;9;Другой;Другой регион;\n')
        import_registry(self.db, [self.csv])
        with patch('osint_radar.core.library_metadata', return_value=Metadata(False)):
            self.assertIn('несколько совпадений', make_report(NUMBER, self.db))

    def test_report_mask_and_missing_data(self):
        with patch('osint_radar.core.library_metadata', return_value=Metadata(False)):
            report = make_report(NUMBER, self.db)
        self.assertNotIn(NUMBER, report)
        self.assertIn('Реестр диапазонов не загружен', report)
        self.assertIn('Текущий оператор: не проверен', report)
        self.assertIn('Россия и Казахстан', report)

    def test_report_library_metadata(self):
        with patch('osint_radar.core.library_metadata', return_value=Metadata(True, 'test', True, 'RU', 'Мобильный', 'Тестовый', 'Регион')):
            report = make_report(NUMBER, self.db)
        self.assertIn('Тип связи: Мобильный', report)
        self.assertIn('Текущий оператор: не проверен', report)

    def test_optional_library_real(self):
        try:
            import phonenumbers  # noqa: F401
        except ImportError:
            self.skipTest('phonenumbers не установлен')
        from osint_radar.core import library_metadata
        result = library_metadata(NUMBER)
        self.assertTrue(result.available)
        self.assertIsInstance(result.valid, bool)

class FakeAPI:
    def __init__(self):
        self.messages = []
    def send(self, chat, text):
        self.messages.append((chat, text))

class BotTests(unittest.TestCase):
    def update(self, chat_type='private', text='/start', chat=42):
        return {'message': {'chat': {'id': chat, 'type': chat_type}, 'text': text}}

    def test_private_only(self):
        api = FakeAPI()
        handle_update(self.update('group'), api, Path('no-db'), RateLimit(), {42})
        self.assertFalse(api.messages)

    def test_allowlist(self):
        api = FakeAPI()
        handle_update(self.update(), api, Path('no-db'), RateLimit(), {43})
        self.assertFalse(api.messages)

    def test_fail_closed(self):
        for allowed in (None, set()):
            api = FakeAPI()
            handle_update(self.update(), api, Path('no-db'), RateLimit(), allowed)
            self.assertFalse(api.messages)

    def test_parse_allowed(self):
        self.assertEqual(parse_allowed('42, 43,42'), {42,43})
        for raw in ('', ' ', '42,', '-42', '0', 'abc', '42,x'):
            with self.subTest(raw=raw), self.assertRaises(ValueError):
                parse_allowed(raw)

    def test_startup_requires_allowlist(self):
        with patch.dict('os.environ', {'BOT_TOKEN':'123:test','ALLOWED_CHAT_IDS':''}, clear=True), patch('osint_radar.bot.Telegram') as transport:
            self.assertEqual(run(Path('no-db')), 2)
            transport.assert_not_called()

    def test_start(self):
        api = FakeAPI()
        handle_update(self.update(), api, Path('no-db'), RateLimit(), {42})
        self.assertIn('OSINT Radar', api.messages[0][1])

    def test_query_response(self):
        api = FakeAPI()
        handle_update(self.update(text=NUMBER), api, Path('no-db'), RateLimit(), {42})
        self.assertNotIn(NUMBER, api.messages[0][1])
        self.assertIn('Текущий оператор: не проверен', api.messages[0][1])

    def test_rate_limit(self):
        limiter = RateLimit(3, 2)
        self.assertTrue(limiter.allow(42, 0))
        self.assertFalse(limiter.allow(42, 2))
        self.assertTrue(limiter.allow(42, 3))
        self.assertTrue(limiter.allow(43, 3))
        self.assertTrue(limiter.allow(44, 3))
        self.assertEqual(len(limiter.last), 2)

if __name__ == '__main__':
    unittest.main()
