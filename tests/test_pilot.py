import io
import json
from contextlib import redirect_stdout
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch, Mock
import unittest
from urllib.error import HTTPError

from osint_radar.__main__ import main
from osint_radar.bot import (
    COMMANDS, MAX_RESPONSE_BYTES, NoRedirect, RateLimit, Telegram,
    TelegramError, handle_update, run,
)
from osint_radar.core import Metadata
from osint_radar.demo import demo_report
from osint_radar.pipeline import analyze, render_text
from osint_radar.readiness import preflight
from osint_radar.registry import import_registry

NUMBER = '+79991000042'

class FakeAPI:
    def __init__(self):
        self.messages = []

    def send(self, chat, text):
        self.messages.append((chat, text))

class PilotTests(unittest.TestCase):
    def setUp(self):
        self.tmp = TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.db = self.root / 'db.sqlite3'

    def update(self, text='/help', **extra):
        return {'message': {'chat': {'id': 42, 'type': 'private'}, 'text': text, **extra}}

    def reply(self, text, **extra):
        api = FakeAPI()
        handle_update(self.update(text, **extra), api, self.db, RateLimit(), {42})
        return api.messages

    def test_command_menu(self):
        self.assertEqual(len({name for name, _ in COMMANDS}), len(COMMANDS))
        for name, _ in COMMANDS:
            self.assertTrue(self.reply('/' + name))

    def test_check_prompt(self):
        self.assertIn('Введите один номер', self.reply('/check')[0][1])

    def test_check_with_number(self):
        message = self.reply('/check ' + NUMBER)[0][1]
        self.assertIn('Источников с завершенной проверкой', message)
        self.assertNotIn(NUMBER, message)

    def test_unknown_command_not_a_query(self):
        with patch('osint_radar.bot.make_report') as report:
            self.assertIn('Неизвестная команда', self.reply('/unknown ' + NUMBER)[0][1])
            report.assert_not_called()

    def test_no_forwarded_or_contacts(self):
        self.assertEqual(self.reply(NUMBER, forward_origin={'type': 'hidden_user'}), [])
        api = FakeAPI()
        handle_update({'message': {'chat': {'id': 42, 'type': 'private'}, 'contact': {'phone_number': NUMBER}}}, api, self.db, RateLimit(), {42})
        self.assertFalse(api.messages)

    def test_malformed_chat(self):
        api = FakeAPI()
        for chat in (None, {}, {'type': 'private'}, {'type': 'private', 'id': True}):
            handle_update({'message': {'chat': chat, 'text': NUMBER}}, api, self.db, RateLimit(), {42, 1})
        self.assertFalse(api.messages)

    def test_status_no_paths(self):
        message = self.reply('/status')[0][1]
        self.assertIn('не загружен', message)
        self.assertNotIn(str(self.db), message)

    def test_safety_not_verdict(self):
        with patch('osint_radar.bot.make_report') as report:
            self.assertIn('не оценка конкретного номера', self.reply('/safety')[0][1])
            report.assert_not_called()

    def test_privacy_discloses_telegram(self):
        self.assertIn('истории чата', self.reply('/privacy')[0][1])

    def test_metadata_possible(self):
        with patch('osint_radar.core.library_metadata', return_value=Metadata(True, 'test', False, possible=True)):
            report = analyze(NUMBER, self.db)
        self.assertEqual(report.results[0].status, 'invalid')
        self.assertIn('Допустимая длина по метаданным: да', render_text(report))
        self.assertIn('Источников с завершенной проверкой: 1/3', render_text(report))

    def test_demo_isolated(self):
        before = b'unchanged'
        self.db.write_bytes(before)
        with patch.dict('os.environ', {'REGISTRY_DB': str(self.db)}):
            report = demo_report()
        self.assertEqual(self.db.read_bytes(), before)
        self.assertIn('Демонстрационный оператор', render_text(report))
        self.assertNotIn(NUMBER, json.dumps(report.to_dict(), ensure_ascii=False))

    def test_demo_cli(self):
        output = io.StringIO()
        with patch('sys.argv', ['radar', '--db', str(self.db), 'demo', '--json']), redirect_stdout(output):
            self.assertEqual(main(), 0)
        result = json.loads(output.getvalue())
        self.assertTrue(result['demo'])
        self.assertTrue(result['synthetic_registry'])
        self.assertFalse(self.db.exists())

    def test_preflight_secrets_not_returned(self):
        token = '123456789:TEST_TOKEN_SECRET'
        ids = '12345678987654'
        report = preflight(self.db, {'BOT_TOKEN': token, 'ALLOWED_CHAT_IDS': ids})
        encoded = json.dumps(report)
        self.assertNotIn(token, encoded)
        self.assertNotIn(ids, encoded)
        self.assertFalse(report['ready_for_pilot_configuration'])
        self.assertEqual(report['checks']['bot_token'], 'valid_format')
        self.assertEqual(report['checks']['telegram_live'], 'not_checked')

    def test_preflight_ready_and_future_date(self):
        csv = self.root / 'fixture.csv'
        csv.write_text('АВС/ DEF;От;До;Емкость;Оператор;Регион\n' +
                       ''.join(f'{code};1000000;1000099;100;Synthetic;Test\n' for code in (301,401,800,999)), encoding='utf-8')
        env = {'BOT_TOKEN': '123:test', 'ALLOWED_CHAT_IDS': '42'}
        import_registry(self.db, [csv], '2000-01-01')
        with patch('osint_radar.readiness.doctor', wraps=__import__('osint_radar.sources', fromlist=['doctor']).doctor) as d:
            baseline = d(self.db)
            baseline['ready'] = True
            d.return_value = baseline
            report = preflight(self.db, env)
        self.assertTrue(report['ready_for_pilot_configuration'])
        self.assertTrue(any('90 дней' in line for line in report['warnings']))
        import_registry(self.db, [csv], '2999-01-01')
        baseline = __import__('osint_radar.sources', fromlist=['doctor']).doctor(self.db)
        baseline['ready'] = True
        with patch('osint_radar.readiness.doctor', return_value=baseline):
            self.assertFalse(preflight(self.db, env)['ready_for_pilot_configuration'])

    def test_preflight_invalid_config(self):
        report = preflight(self.db, {'BOT_TOKEN': 'x', 'ALLOWED_CHAT_IDS': '-42'})
        self.assertEqual(report['checks']['bot_token'], 'invalid_format')
        self.assertEqual(report['checks']['allowed_chat_ids'], 'invalid_format')

    def test_preflight_cli_blocks_missing(self):
        with patch.dict('os.environ', {}, clear=True), patch('sys.argv', ['radar', '--db', str(self.db), 'preflight']), redirect_stdout(io.StringIO()):
            self.assertEqual(main(), 2)

class TransportTests(unittest.TestCase):
    def api_with(self, content):
        api = Telegram('123:test')
        response = Mock()
        response.__enter__ = Mock(return_value=response)
        response.__exit__ = Mock(return_value=False)
        response.read.return_value = content
        api._opener = Mock()
        api._opener.open.return_value = response
        return api

    def test_response_success(self):
        api = self.api_with(b'{"ok":true,"result":{}}')
        self.assertEqual(api.call('getMe'), {})

    def test_response_invalid(self):
        for content in (b'[]', b'{"ok":true}', b'not-json', b'{}', b'\xff'):
            with self.subTest(content=content), self.assertRaises(TelegramError):
                self.api_with(content).call('getMe')

    def test_rate_limit_json(self):
        api = self.api_with(b'{"ok":false,"error_code":429,"parameters":{"retry_after":8}}')
        with self.assertRaises(TelegramError) as raised:
            api.call('getUpdates')
        self.assertEqual(raised.exception.status, 429)
        self.assertEqual(raised.exception.retry_after, 8)

    def test_response_size(self):
        with self.assertRaises(TelegramError):
            self.api_with(b'x' * (MAX_RESPONSE_BYTES + 1)).call('getUpdates')

    def test_redirect_denied(self):
        self.assertIsNone(NoRedirect().redirect_request(None, None, 302, '', {}, 'https://example.invalid'))

    def test_startup_commands_and_fatal_poll(self):
        from pathlib import Path
        api = Mock()
        api.call.side_effect = [{}, {'url': ''}, True, TelegramError(409)]
        with patch('osint_radar.bot.Telegram', return_value=api), patch.dict('os.environ', {'BOT_TOKEN':'123:test','ALLOWED_CHAT_IDS':'42'}, clear=True):
            self.assertEqual(run(Path('no-db')), 2)
        self.assertEqual([x.args[0] for x in api.call.call_args_list], ['getMe','getWebhookInfo','setMyCommands','getUpdates'])
        self.assertEqual(api.call.call_args_list[-1].args[1]['limit'], 20)

if __name__ == '__main__':
    unittest.main()
