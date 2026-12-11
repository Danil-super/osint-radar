"""Catalog and diagnostics for vetted, offline numbering sources."""
from __future__ import annotations

import sqlite3
from contextlib import closing
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Literal

from .registry import REGISTRY_URL
from .quality import range_quality
from .freshness import publication_age, STALE_AFTER_DAYS

LIB_URL = 'https://github.com/daviddrysdale/python-phonenumbers'
BDPN_URL = 'https://nic-t.ru/bdpn/bdpn-proverka-nomera/'

Status = Literal['ok', 'not_found', 'not_loaded', 'unavailable', 'error', 'not_configured', 'invalid']

@dataclass(frozen=True)
class Source:
    id: str
    name: str
    url: str
    mode: str
    purpose: str
    limitation: str
    required: bool

CATALOG = (
    Source('phonenumbers', 'Python phonenumbers', LIB_URL, 'local_library',
           'Формат, страна/территория, тип связи и метаданные диапазона.',
           'Версия метаданных не подтверждает активность номера или текущего оператора.', True),
    Source('numbering_registry', 'Реестр нумерации Минцифры', REGISTRY_URL, 'local_snapshot',
           'Выделенный оператор и регион номерного диапазона.',
           'Точность зависит от происхождения, даты и полноты импортированных CSV.', True),
    Source('bdpn', 'БДПН', BDPN_URL, 'not_integrated',
           'Текущий оператор после переноса номера.',
           'Бесплатный разрешенный машинный доступ не подтвержден; запросы не выполняются.', False),
)
BY_ID = {s.id: s for s in CATALOG}


def catalog() -> list[dict]:
    return [asdict(s) for s in CATALOG]


def catalog_text() -> str:
    return '\n\n'.join(f'{s.name} ({s.mode})\n{s.purpose}\n{s.limitation}\n{s.url}' for s in CATALOG)


def registry_health(db: Path) -> dict:
    """Read-only snapshot diagnostics; no subscriber number is required."""
    if not db.is_file():
        return {'status': 'not_loaded', 'range_count': 0, 'files': [], 'code_families': {}}
    try:
        with closing(sqlite3.connect(db.resolve().as_uri() + '?mode=ro', uri=True)) as con:
            con.execute('BEGIN')
            if con.execute('PRAGMA quick_check').fetchall() != [('ok',)]:
                raise sqlite3.DatabaseError('quick_check failed')
            count = con.execute('SELECT count(*) FROM ranges').fetchone()[0]
            files = [dict(zip(('name', 'sha256', 'published', 'imported_utc', 'range_count'), row))
                     for row in con.execute('''
                        SELECT s.name,s.sha256,s.published,s.imported_utc,count(r.source_id)
                        FROM sources s LEFT JOIN ranges r ON r.source_id=s.id
                        GROUP BY s.id ORDER BY s.name,s.id
                     ''')]
            families = dict(con.execute('SELECT substr(code,1,1),count(*) FROM ranges GROUP BY substr(code,1,1)'))
            if not count or not files or sum(f['range_count'] for f in files) != count:
                raise sqlite3.DatabaseError('empty or inconsistent snapshot')
            if any(not f['range_count'] for f in files):
                raise sqlite3.DatabaseError('empty source')
            quality = range_quality(con)
            warnings = []
            if not quality['standard_families_present']:
                warnings.append('Отсутствуют стандартные группы кодов: ' + ', '.join(quality['missing_standard_families']))
            if quality['overlapping_rows']:
                warnings.append('Обнаружены пересечения диапазонов; необходима сверка с источником.')
            if quality['duplicate_interval_rows']:
                warnings.append('Обнаружены повторяющиеся интервалы; они не увеличивают покрытие.')
            freshness = [{'name': item['name'], 'published': item['published'],
                          **publication_age(item['published'])} for item in files]
            states = {item['status'] for item in freshness}
            if 'unknown' in states:
                warnings.append('Дата публикации одной или нескольких выгрузок неизвестна.')
            if 'stale' in states:
                warnings.append(f'Выгрузка старше {STALE_AFTER_DAYS} дней; проверьте наличие обновления.')
            if 'future' in states or 'invalid' in states:
                warnings.append('Обнаружена некорректная или будущая дата публикации.')
            return {'status': 'ok', 'range_count': count, 'files': files, 'code_families': families,
                    'quality': quality, 'freshness': freshness, 'warnings': warnings}
    except (sqlite3.Error, OSError):
        return {'status': 'error', 'range_count': 0, 'files': [], 'code_families': {}}


def doctor(db: Path) -> dict:
    """Local only. Ready means the two core data sources are available, not live service validation."""
    try:
        import phonenumbers
        from phonenumbers import carrier, geocoder  # noqa: F401
        lib = {'status': 'ok', 'version': phonenumbers.__version__}
    except ImportError:
        lib = {'status': 'unavailable', 'version': None}
    snapshot = registry_health(db)
    return {
        'ready': lib['status'] == 'ok' and snapshot['status'] == 'ok',
        'sources': {
            'phonenumbers': lib,
            'numbering_registry': snapshot,
            'bdpn': {'status': 'not_configured', 'required': False},
        },
        'limitations': [
            'Готовность локальных источников не подтверждает подлинность и полноту CSV.',
            'Проверка Telegram и внешних API не выполняется.',
        ],
    }
