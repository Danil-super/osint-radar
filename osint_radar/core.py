"""Input validation, offline metadata, and transparent reporting."""
from __future__ import annotations
import re
from dataclasses import dataclass
from pathlib import Path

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
    possible: bool | None = None


def library_metadata(number: str) -> Metadata:
    try:
        import phonenumbers as pn
        from phonenumbers import carrier, geocoder
    except ImportError:
        return Metadata(False)
    parsed = pn.parse(number, None)
    possible = pn.is_possible_number(parsed)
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
        return Metadata(True, pn.__version__, False, possible=possible)
    return Metadata(True, pn.__version__, True, pn.region_code_for_number(parsed) or '',
                    types.get(pn.number_type(parsed), 'Не определен'),
                    carrier.name_for_number(parsed, 'ru') or '',
                    geocoder.description_for_number(parsed, 'ru') or '', possible=possible)


def make_report(raw: str, db: Path) -> str:
    """Compatibility entry point used by the Telegram interface."""
    from .pipeline import analyze, render_text
    return render_text(analyze(raw, db))
