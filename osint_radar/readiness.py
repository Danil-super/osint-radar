"""Deployment preflight, with no Telegram or external network requests."""
from __future__ import annotations

import os
import re
from collections.abc import Mapping
from datetime import date, datetime, timezone
from pathlib import Path

from . import __version__
from .bot import parse_allowed
from .sources import doctor


def preflight(db: Path, env: Mapping[str, str] | None = None) -> dict:
    if env is None:
        env = os.environ
    # No raw token, chat identifiers, or environment contents in the result.
    token = env.get('BOT_TOKEN', '').strip()
    token_status = 'valid_format' if re.fullmatch(r'[0-9]+:[A-Za-z0-9_-]+', token) else ('missing' if not token else 'invalid_format')
    raw_ids = env.get('ALLOWED_CHAT_IDS', '')
    try:
        parse_allowed(raw_ids)
        allow_status = 'valid_format'
    except ValueError:
        allow_status = 'missing' if not raw_ids.strip() else 'invalid_format'
    local = doctor(db)
    snapshot = local['sources']['numbering_registry']
    quality = snapshot.get('quality', {})
    warnings = list(snapshot.get('warnings', []))
    blockers = []
    if not local['ready']:
        blockers.append('Основные локальные источники недоступны.')
    if not quality.get('standard_families_present', False):
        blockers.append('Нужны группы диапазонов 3xx, 4xx, 8xx и 9xx.')
    if quality.get('overlapping_rows'):
        warnings.append('До пилота оператор должен сверить пересекающиеся диапазоны.')
    today = datetime.now(timezone.utc).date()
    for entry in snapshot.get('files', []):
        if not entry.get('published'):
            continue
        try:
            published = date.fromisoformat(entry['published'])
            if published > today:
                blockers.append('Дата публикации выгрузки находится в будущем.')
            elif (today - published).days > 90:
                warnings.append('Выгрузка старше 90 дней; проверьте наличие обновления.')
        except (ValueError, TypeError):
            blockers.append('Некорректная дата публикации выгрузки.')
    if token_status != 'valid_format':
        blockers.append('BOT_TOKEN отсутствует или имеет неверный формат.')
    if allow_status != 'valid_format':
        blockers.append('ALLOWED_CHAT_IDS отсутствует или имеет неверный формат.')
    return {
        'version': __version__,
        'ready_for_pilot_configuration': not blockers,
        'checks': {
            'local_sources_ready': local['ready'],
            'standard_families_present': quality.get('standard_families_present', False),
            'bot_token': token_status,
            'allowed_chat_ids': allow_status,
            'telegram_live': 'not_checked',
            'bdpn': 'not_configured',
            'number_reputation': 'not_checked',
        },
        'blockers': list(dict.fromkeys(blockers)),
        'warnings': list(dict.fromkeys(warnings)),
        'limitations': [
            'Проверяется только локальная конфигурация; токен не проверен сервером Telegram.',
            'Не подтверждены полнота и происхождение CSV; требуется проверка человеком.',
            'Порог 90 дней — внутреннее предупреждение, не нормативное требование.',
        ],
    }
