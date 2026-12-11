"""Telegram Bot API long polling, closed pilot by default."""
from __future__ import annotations
import json
import logging
import os
import re
import time
from collections import OrderedDict
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.request import Request, HTTPRedirectHandler, build_opener
from . import __version__
from .core import InvalidNumber, make_report
from .sources import catalog_text
from .guidance import PRIVACY, SAFETY

LOG = logging.getLogger('osint_radar')
COMMANDS = (
    ('start', 'Главное меню'),
    ('check', 'Проверка номера'),
    ('sources', 'Источники и ограничения'),
    ('status', 'Доступность локальных инструментов'),
    ('safety', 'Защита от телефонного мошенничества'),
    ('privacy', 'Обработка данных'),
    ('help', 'Справка'),
)
CHECK_HELP = ('Введите один номер +7XXXXXXXXXX или 8XXXXXXXXXX. '
              'Можно отправить его отдельным сообщением или после /check.')
HELP = (f'OSINT Radar v{__version__}\n\n' + CHECK_HELP + '\n\n' +
        '\n'.join(f'/{name} — {description}' for name, description in COMMANDS if name != 'start') +
        '\n\n' + 'Локальная проверка метаданных номера. Личность и репутация не определяются.')
SOURCES = catalog_text()
MAX_RESPONSE_BYTES = 2 * 1024 * 1024


def status_text(db: Path) -> str:
    """Quick status, not a full integrity scan on every user command."""
    try:
        import phonenumbers
        from phonenumbers import carrier, geocoder  # noqa: F401
        library = 'доступна (версия ' + phonenumbers.__version__ + ')'
    except ImportError:
        library = 'не установлена'
    registry = 'файл найден; целостность не проверялась' if db.is_file() else 'не загружен'
    return ('OSINT Radar | Состояние инструментов\n\n'
            f'phonenumbers: {library}\n'
            f'Реестр диапазонов: {registry}\n'
            'БДПН: не подключена\n'
            'Репутация номера: не проверяется\n\n'
            'Полную диагностику выполняет администратор командой doctor.')


def parse_allowed(raw: str) -> set[int]:
    """Fail closed: only explicit positive private chat IDs."""
    parts = [p.strip() for p in raw.split(',')]
    if not all(re.fullmatch(r'[1-9][0-9]{0,15}', p) for p in parts):
        raise ValueError('Укажите положительные числовые ALLOWED_CHAT_IDS через запятую.')
    return {int(p) for p in parts}


class TelegramError(Exception):
    def __init__(self, status: int = 0, retry_after: int = 0):
        super().__init__(f'Telegram API: код {status or "сетевая ошибка"}')
        self.status = status
        self.retry_after = retry_after


class NoRedirect(HTTPRedirectHandler):
    """Do not forward requests containing a bot token to another URL."""
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


class Telegram:
    def __init__(self, token: str):
        if not re.fullmatch(r'[0-9]+:[A-Za-z0-9_-]+', token):
            raise ValueError('Некорректный BOT_TOKEN. Получите токен через @BotFather.')
        self._token = token
        self._opener = build_opener(NoRedirect())

    def call(self, method: str, payload: dict | None = None):
        request = Request(f'https://api.telegram.org/bot{self._token}/{method}',
                          data=json.dumps(payload or {}).encode('utf-8'),
                          headers={'Content-Type': 'application/json'}, method='POST')
        try:
            with self._opener.open(request, timeout=40) as response:
                raw = response.read(MAX_RESPONSE_BYTES + 1)
                if len(raw) > MAX_RESPONSE_BYTES:
                    raise TelegramError()
                data = json.loads(raw)
        except HTTPError as exc:
            try:
                raw = exc.read(65537)
                data = json.loads(raw) if len(raw) <= 65536 else {}
                retry = int(data.get('parameters', {}).get('retry_after', 0))
            except (ValueError, TypeError, AttributeError, OSError):
                retry = 0
            raise TelegramError(exc.code, retry) from None
        except (URLError, OSError, ValueError):
            raise TelegramError() from None
        if not isinstance(data, dict):
            raise TelegramError()
        if data.get('ok') is not True:
            status = data.get('error_code', 0)
            retry = data.get('parameters', {})
            retry = retry.get('retry_after', 0) if isinstance(retry, dict) else 0
            raise TelegramError(status if type(status) is int else 0,
                                retry if type(retry) is int else 0)
        if 'result' not in data:
            raise TelegramError()
        return data['result']

    def send(self, chat: int, text: str):
        result = None
        for part in split_message(text):
            result = self.call('sendMessage', {'chat_id': chat, 'text': part,
                        'link_preview_options': {'is_disabled': True}, 'protect_content': True})
        return result


def split_message(text: str, limit: int = 3500) -> list[str]:
    """Bound each message conservatively in UTF-16 code units."""
    if limit < 2:
        raise ValueError('limit must be at least 2')
    parts, chars, units = [], [], 0
    for char in text:
        size = 2 if ord(char) > 0xFFFF else 1
        if units + size > limit:
            parts.append(''.join(chars))
            chars, units = [], 0
        chars.append(char)
        units += size
    if chars:
        parts.append(''.join(chars))
    return parts


class RateLimit:
    """Bounded, in-memory cooldown; no query text or persistent chat identifiers."""
    def __init__(self, cooldown: float = 3.0, capacity: int = 4096):
        self.cooldown = cooldown
        self.capacity = capacity
        self.last: OrderedDict[int, float] = OrderedDict()

    def allow(self, chat: int, now: float | None = None) -> bool:
        now = time.monotonic() if now is None else now
        if chat in self.last and now - self.last[chat] < self.cooldown:
            return False
        self.last[chat] = now
        self.last.move_to_end(chat)
        while self.last and (len(self.last) > self.capacity or now - next(iter(self.last.values())) > 60):
            self.last.popitem(last=False)
        return True


def handle_update(update: dict, api: Telegram, db: Path, limiter: RateLimit, allowed: set[int] | None = None) -> None:
    msg = update.get('message')
    if not isinstance(msg, dict):
        return
    chat_data = msg.get('chat')
    if not isinstance(chat_data, dict) or chat_data.get('type') != 'private':
        return
    chat = chat_data.get('id')
    if type(chat) is not int or not allowed or chat not in allowed:
        return
    # Ignore contacts, files, captions, and forwarded messages.
    if 'forward_origin' in msg or 'forward_from' in msg or 'forward_from_chat' in msg:
        return
    text = msg.get('text')
    if not isinstance(text, str) or not limiter.allow(chat):
        return
    text = text.strip()
    if not text:
        return
    if text.startswith('/'):
        parts = text.split(maxsplit=1)
        command = parts[0].split('@', 1)[0].lower()
        if command in ('/start', '/help'):
            api.send(chat, HELP)
            return
        if command == '/sources':
            api.send(chat, SOURCES)
            return
        if command == '/status':
            api.send(chat, status_text(db))
            return
        if command == '/safety':
            api.send(chat, SAFETY)
            return
        if command == '/privacy':
            api.send(chat, PRIVACY)
            return
        if command != '/check':
            api.send(chat, 'Неизвестная команда. Используйте /help.')
            return
        if len(parts) == 1:
            api.send(chat, CHECK_HELP)
            return
        text = parts[1]
    try:
        result = make_report(text, db)
    except InvalidNumber as exc:
        result = str(exc)
    except Exception:
        LOG.error('Не удалось сформировать отчет; исходные данные не записаны в журнал.')
        result = 'Ошибка обработки. Повторите проверку позже.'
    api.send(chat, result)


def run(db: Path) -> int:
    token = os.environ.get('BOT_TOKEN', '').strip()
    if not token:
        LOG.error('Задайте BOT_TOKEN в переменной окружения.')
        return 2
    try:
        allowed = parse_allowed(os.environ.get('ALLOWED_CHAT_IDS', ''))
    except ValueError:
        LOG.error('Для закрытого пилота обязательно задайте ALLOWED_CHAT_IDS.')
        return 2
    try:
        api = Telegram(token)
        api.call('getMe')
        webhook = api.call('getWebhookInfo')
        if not isinstance(webhook, dict):
            raise TelegramError()
        if webhook.get('url'):
            LOG.error('Для токена уже настроен webhook. Используйте отдельного бота или отключите webhook самостоятельно.')
            return 2
    except (ValueError, TelegramError):
        LOG.error('Ошибка настройки или соединения с Telegram; проверьте токен и сеть.')
        return 2
    try:
        api.call('setMyCommands', {'commands': [
            {'command': name, 'description': description} for name, description in COMMANDS
        ], 'scope': {'type': 'all_private_chats'}})
    except TelegramError:
        LOG.warning('Не удалось зарегистрировать меню команд; текстовые команды доступны.')
    limiter = RateLimit()
    offset = None
    LOG.info('Бот запущен; номера не журналируются приложением.')
    while True:
        params = {'timeout': 25, 'limit': 20, 'allowed_updates': ['message']}
        if offset is not None:
            params['offset'] = offset
        try:
            updates = api.call('getUpdates', params)
            if not isinstance(updates, list) or any(not isinstance(item, dict) or type(item.get('update_id')) is not int or item['update_id'] < 0 for item in updates):
                raise TelegramError()
            for update in sorted(updates, key=lambda item: item['update_id']):
                if offset is not None and update['update_id'] < offset:
                    continue
                offset = update['update_id'] + 1
                try:
                    handle_update(update, api, db, limiter, allowed)
                except TelegramError as exc:
                    LOG.warning('Ответ не отправлен: %s', exc)
                    if exc.status == 429:
                        time.sleep(max(1, min(exc.retry_after or 5, 120)))
        except TelegramError as exc:
            if exc.status in (401, 403, 409):
                LOG.error('Остановка polling: %s', exc)
                return 2
            LOG.warning('Ошибка polling: %s', exc)
            time.sleep(max(3, min(exc.retry_after or 5, 120)))
        except KeyboardInterrupt:
            return 0
