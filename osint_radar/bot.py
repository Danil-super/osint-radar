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
from urllib.request import Request, urlopen
from . import __version__
from .core import InvalidNumber, make_report
from .sources import catalog_text

LOG = logging.getLogger('osint_radar')
HELP = (f'OSINT Radar v{__version__}\n\nВведите один номер +7XXXXXXXXXX или 8XXXXXXXXXX. '
        'Я проверю формат и сведения о номерном диапазоне по локальным источникам.\n\n'
        'Бот не определяет личность владельца, адрес или местоположение. '
        'Номера не сохраняются приложением и не передаются сторонним поисковым сервисам. '
        'Сообщения обрабатываются Telegram; не отправляйте конфиденциальные данные.\n\n'
        '/help — справка; /sources — источники.')
SOURCES = catalog_text()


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


class Telegram:
    def __init__(self, token: str):
        if not re.fullmatch(r'[0-9]+:[A-Za-z0-9_-]+', token):
            raise ValueError('Некорректный BOT_TOKEN. Получите токен через @BotFather.')
        self._token = token

    def call(self, method: str, payload: dict | None = None):
        request = Request(f'https://api.telegram.org/bot{self._token}/{method}',
                          data=json.dumps(payload or {}).encode('utf-8'),
                          headers={'Content-Type': 'application/json'}, method='POST')
        try:
            with urlopen(request, timeout=40) as response:
                data = json.load(response)
        except HTTPError as exc:
            try:
                data = json.load(exc)
                retry = int(data.get('parameters', {}).get('retry_after', 0))
            except (ValueError, TypeError, AttributeError, OSError):
                retry = 0
            raise TelegramError(exc.code, retry) from None
        except (URLError, OSError, ValueError):
            raise TelegramError() from None
        if not isinstance(data, dict) or not data.get('ok'):
            status = data.get('error_code', 0) if isinstance(data, dict) else 0
            raise TelegramError(status) from None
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
    if not isinstance(msg, dict) or msg.get('chat', {}).get('type') != 'private':
        return
    chat = msg['chat']['id']
    if not allowed or chat not in allowed:
        return
    text = msg.get('text')
    if not isinstance(text, str) or not limiter.allow(chat):
        return
    command = text.split(maxsplit=1)[0].split('@')[0] if text.strip() else ''
    if command in ('/start', '/help'):
        api.send(chat, HELP)
        return
    if command == '/sources':
        api.send(chat, SOURCES)
        return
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
        if webhook.get('url'):
            LOG.error('Для токена уже настроен webhook. Используйте отдельного бота или отключите webhook самостоятельно.')
            return 2
    except (ValueError, TelegramError):
        LOG.error('Ошибка настройки или соединения с Telegram; проверьте токен и сеть.')
        return 2
    limiter = RateLimit()
    offset = None
    LOG.info('Бот запущен; номера не журналируются приложением.')
    while True:
        params = {'timeout': 25, 'allowed_updates': ['message']}
        if offset is not None:
            params['offset'] = offset
        try:
            updates = api.call('getUpdates', params)
            for update in updates:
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
