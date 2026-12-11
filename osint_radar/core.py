"""Input validation, offline metadata, and transparent reporting."""
from __future__ import annotations
import re
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from . import registry

LIB_URL = 'https://github.com/daviddrysdale/python-phonenumbers'
PORTABILITY_URL = 'https://github.com/google/libphonenumber/blob/master/FAQ.md'

class InvalidNumber(ValueError):
    pass


def normalize(raw: str) -> str:
    """MVP accepts +7 or domestic 8, both followed by ten ASCII digits."""
    text = raw.strip()
    if not 10 <= len(text) <= 40 or not re.fullmatch(r'[+0-9 ()-]+', text):
        raise InvalidNumber('Введите один номер: +7XXXXXXXXXX или 8XXXXXXXXXX.')
    value = re.sub(r'[ ()-]', '', text)
    if re.fullmatch(r'8[0-9]{10}', value):
        value = '+7' + value[1:]
    if not re.fullmatch(r'\+7[0-9]{10}', value):
        raise InvalidNumber('Первая версия поддерживает номера +7 и внутренний формат 8XXXXXXXXXX.')
    return value


def mask(normalized: str) -> str:
    return normalized[:5] + ' *** ** **'

@dataclass(frozen=True)
class Metadata:
    available: bool
    version: str = ''
    valid: bool | None = None
    region_code: str = ''
    kind: str = ''
    original_carrier: str = ''
    region_description: str = ''


def library_metadata(number: str) -> Metadata:
    try:
        import phonenumbers as pn
        from phonenumbers import carrier, geocoder
    except ImportError:
        return Metadata(False)
    parsed = pn.parse(number, None)
    valid = pn.is_valid_number(parsed)
    types = {
        pn.PhoneNumberType.FIXED_LINE: 'Стационарный', pn.PhoneNumberType.MOBILE: 'Мобильный',
        pn.PhoneNumberType.FIXED_LINE_OR_MOBILE: 'Стационарный или мобильный',
        pn.PhoneNumberType.TOLL_FREE: 'Бесплатный вызов', pn.PhoneNumberType.PREMIUM_RATE: 'Платный вызов',
        pn.PhoneNumberType.SHARED_COST: 'Разделенная оплата', pn.PhoneNumberType.VOIP: 'VoIP',
        pn.PhoneNumberType.PERSONAL_NUMBER: 'Персональная нумерация', pn.PhoneNumberType.PAGER: 'Пейджер',
        pn.PhoneNumberType.UAN: 'Универсальный номер', pn.PhoneNumberType.VOICEMAIL: 'Голосовая почта',
    }
    if not valid:
        return Metadata(True, pn.__version__, False)
    return Metadata(True, pn.__version__, True, pn.region_code_for_number(parsed) or '',
                    types.get(pn.number_type(parsed), 'Не определен'),
                    carrier.name_for_number(parsed, 'ru') or '',
                    geocoder.description_for_number(parsed, 'ru') or '')


def make_report(raw: str, db: Path) -> str:
    number = normalize(raw)
    national = number[2:]
    metadata = library_metadata(number)
    found = registry.lookup(db, national)
    lines = ['OSINT RADAR | Проверка номера', f'Номер: {mask(number)}',
             f'Время проверки (UTC): {datetime.now(timezone.utc):%Y-%m-%d %H:%M}', '',
             '1. Технические сведения', 'Код зоны нумерации: +7 (Россия и Казахстан)',
             'Формат: соответствует поддерживаемому шаблону +7 и 10 цифр.']
    if not metadata.available:
        lines += ['Проверка по метаданным: phonenumbers не установлен.', 'Тип связи: не определен.']
    else:
        lines += [f'phonenumbers {metadata.version}: ' + ('диапазон соответствует метаданным' if metadata.valid else 'номер не подтвержден метаданными') + '.',
                  f'Код страны/территории: {metadata.region_code or "не определен"}',
                  f'Тип связи: {metadata.kind or "не определен"}',
                  f'Описание номерного диапазона: {metadata.region_description or "не определено"}']
    lines += ['', '2. Оператор и регион диапазона']
    if found.status == 'found':
        if len(found.ranges) > 1 or found.more:
            lines += ['Найдено несколько совпадений; данные требуют сверки.']
        for item in found.ranges:
            lines += [f'Оператор по загруженному реестру: {item.operator[:250]}',
                      f'Регион выделения диапазона: {(item.region or "не указан")[:250]}',
                      f'Источник: {item.source[:100]}; дата выгрузки: {item.published or "не указана"}.']
        if found.more:
            lines += ['Показаны только первые 3 совпадения.']
        if metadata.available and (metadata.valid is False or metadata.region_code not in ('', 'RU')):
            lines += ['Метаданные библиотеки и реестр требуют дополнительной сверки.']
    else:
        lines += [{'not_loaded': 'Реестр диапазонов не загружен.', 'not_found': 'В загруженной выборке диапазон не найден.',
                   'error': 'Реестр недоступен или поврежден.'}[found.status]]
    if metadata.original_carrier:
        lines += [f'Оператор по метаданным библиотеки: {metadata.original_carrier[:200]}']
    lines += ['Текущий оператор: не проверен (нет подтвержденного доступа к БДПН).', '',
              '3. Источники и ограничения', 'Данные описывают диапазоны нумерации, а не владельца или местоположение телефона.',
              'Соответствие формату не подтверждает, что номер активен или закреплен за абонентом.',
              'После переноса номера оператор может отличаться.', LIB_URL, registry.REGISTRY_URL]
    return '\n'.join(lines)
