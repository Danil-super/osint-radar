"""Independent offline providers and a single structured, masked report."""
from __future__ import annotations

from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable

from . import core, registry
from .sources import BY_ID, Status
from .freshness import publication_age, STALE_AFTER_DAYS

@dataclass(frozen=True)
class Fact:
    key: str
    label: str
    value: str

@dataclass(frozen=True)
class SourceResult:
    source_id: str
    status: Status
    facts: tuple[Fact, ...] = ()
    notes: tuple[str, ...] = ()

@dataclass(frozen=True)
class Report:
    schema_version: int
    masked_number: str
    checked_utc: str
    results: tuple[SourceResult, ...]
    warnings: tuple[str, ...]

    def to_dict(self) -> dict:
        return {
            'schema_version': self.schema_version,
            'masked_number': self.masked_number,
            'checked_utc': self.checked_utc,
            'results': [{**asdict(result), 'source_url': BY_ID[result.source_id].url,
                         'limitation': BY_ID[result.source_id].limitation} for result in self.results],
            'warnings': list(self.warnings),
        }


def fact(key: str, label: str, value: str, limit: int = 250) -> Fact:
    return Fact(key, label, ' '.join((value or 'не определено').split())[:limit])


def library_provider(number: str, db: Path) -> SourceResult:
    meta = core.library_metadata(number)
    if not meta.available:
        return SourceResult('phonenumbers', 'unavailable', notes=('Проверка по метаданным: phonenumbers не установлен.',))
    facts = (
        fact('version', 'Версия phonenumbers', meta.version),
        fact('valid', 'Проверка метаданных', 'диапазон соответствует метаданным' if meta.valid else 'номер не подтвержден метаданными'),
        fact('region_code', 'Код страны/территории', meta.region_code),
        fact('type', 'Тип связи', meta.kind),
        fact('region_description', 'Описание номерного диапазона', meta.region_description),
    )
    if meta.possible is not None:
        facts += (fact('possible', 'Допустимая длина по метаданным', 'да' if meta.possible else 'нет'),)
    if meta.original_carrier:
        facts += (fact('original_carrier', 'Оператор по метаданным библиотеки', meta.original_carrier),)
    return SourceResult('phonenumbers', 'ok' if meta.valid else 'invalid', facts)


def registry_provider(number: str, db: Path) -> SourceResult:
    found = registry.lookup(db, number[2:])
    if found.status != 'found':
        messages = {
            'not_loaded': 'Реестр диапазонов не загружен.',
            'not_found': 'В загруженной выборке диапазон не найден.',
            'error': 'Реестр недоступен или поврежден.',
        }
        return SourceResult('numbering_registry', found.status, notes=(messages[found.status],))
    facts = []
    notes = []
    if len(found.ranges) > 1 or found.more:
        notes.append('Найдено несколько совпадений; данные требуют сверки.')
    for i, item in enumerate(found.ranges, 1):
        facts.extend((
            fact(f'operator_{i}', 'Оператор по загруженному реестру', item.operator),
            fact(f'region_{i}', 'Регион выделения диапазона', item.region),
            fact(f'file_{i}', 'Файл реестра', item.source, 100),
            fact(f'published_{i}', 'Дата выгрузки', item.published or 'не указана', 30),
            fact(f'sha256_{i}', 'SHA-256 файла источника', item.sha256, 64),
        ))
    states = {publication_age(item.published)['status'] for item in found.ranges}
    if 'unknown' in states:
        notes.append('Дата публикации части сведений неизвестна.')
    if 'stale' in states:
        notes.append(f'Часть сведений старше {STALE_AFTER_DAYS} дней; требуется сверка актуальности.')
    if 'future' in states or 'invalid' in states:
        notes.append('Дата публикации части сведений некорректна.')
    if found.more:
        notes.append('Показаны только первые 3 совпадения.')
    return SourceResult('numbering_registry', 'ok', tuple(facts), tuple(notes))


def bdpn_provider(number: str, db: Path) -> SourceResult:
    # Intentionally disabled. Do not send numbers to an unverified endpoint.
    return SourceResult('bdpn', 'not_configured', notes=(
        'Текущий оператор: не проверен (нет подтвержденного доступа к БДПН).',
    ))

Provider = Callable[[str, Path], SourceResult]
PROVIDERS: tuple[tuple[str, Provider], ...] = (
    ('phonenumbers', library_provider),
    ('numbering_registry', registry_provider),
    ('bdpn', bdpn_provider),
)


def analyze(raw: str, db: Path) -> Report:
    number = core.normalize(raw)
    results = []
    for source_id, provider in PROVIDERS:
        try:
            result = provider(number, db)
            if result.source_id != source_id:
                raise ValueError('invalid provider identity')
        except Exception:
            # Do not expose input, exception details, paths, or credentials.
            result = SourceResult(source_id, 'error', notes=('Ошибка источника; проверка остальных продолжена.',))
        results.append(result)
    warnings = [
        'Данные описывают диапазоны нумерации, а не владельца или местоположение телефона.',
        'Соответствие формату не подтверждает активность номера или принадлежность абоненту.',
        'После переноса номера оператор может отличаться.',
        'Репутация номера, подмена номера вызывающего абонента и мошенничество не проверены.',
    ]
    lib, ranges, _ = results
    code = next((f.value for f in lib.facts if f.key == 'region_code'), '')
    if ranges.status == 'ok' and (lib.status == 'invalid' or (lib.status == 'ok' and code not in ('RU', '', 'не определено'))):
        warnings.append('Метаданные библиотеки и реестр требуют дополнительной сверки.')
    return Report(1, core.mask(number), datetime.now(timezone.utc).isoformat(timespec='seconds'),
                  tuple(results), tuple(warnings))


STATUS_LABELS = {
    'ok': 'получены сведения', 'invalid': 'не подтвержден метаданными',
    'not_found': 'нет совпадения', 'not_loaded': 'нет локальных данных',
    'unavailable': 'не установлен', 'error': 'ошибка',
    'not_configured': 'не подключен',
}


def render_text(report: Report) -> str:
    lines = ['OSINT RADAR | Проверка номера', f'Номер: {report.masked_number}',
             f'Время проверки (UTC): {report.checked_utc}', '',
             'Код зоны нумерации: +7 (Россия и Казахстан)',
             'Формат: соответствует поддерживаемому шаблону +7 и 10 цифр.']
    available = sum(result.status in ('ok', 'invalid', 'not_found') for result in report.results)
    successful = sum(result.status == 'ok' for result in report.results)
    lines.extend((f'Источников с завершенной проверкой: {available}/{len(report.results)}',
                  f'Источников со сведениями: {successful}/{len(report.results)}'))
    for i, result in enumerate(report.results, 1):
        source = BY_ID[result.source_id]
        lines.extend(('', f'{i}. {source.name}: {STATUS_LABELS[result.status]}'))
        lines.extend(result.notes)
        lines.extend(f'{item.label}: {item.value}' for item in result.facts)
        lines.append(source.url)
    lines += ['', 'Ограничения:', *report.warnings]
    return '\n'.join(lines)
