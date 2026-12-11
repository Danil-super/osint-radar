"""Import public numbering ranges; never store queried subscriber numbers."""
from __future__ import annotations
import csv
import hashlib
import io
import re
import sqlite3
import tempfile
from contextlib import closing
from dataclasses import dataclass
from datetime import date, datetime, timezone
from pathlib import Path

REGISTRY_URL = 'https://opendata.digital.gov.ru/registry/numeric/downloads'
STANDARD_FAMILIES = frozenset('3489')

@dataclass(frozen=True)
class Range:
    code: str
    first: int
    last: int
    operator: str
    region: str
    source: str
    published: str
    sha256: str = ''
    imported_utc: str = ''

@dataclass(frozen=True)
class Lookup:
    status: str
    ranges: tuple[Range, ...] = ()
    more: bool = False


def clean(value: str | None) -> str:
    return ' '.join((value or '').split())


def field_name(name: str) -> str:
    return re.sub(r'[^а-яa-z0-9]', '', name.lower().replace('ё', 'е'))


def digits(value: str, max_len: int, *, exact: bool = False) -> int:
    value = value.strip()
    if not re.fullmatch(r'[0-9]{1,' + str(max_len) + r'}', value) or (exact and len(value) != max_len):
        raise ValueError('Некорректное числовое поле диапазона')
    return int(value)


def import_registry(db: Path, files: list[Path], published: str = '', *,
                    require_standard_families: bool = False) -> int:
    """Rebuild an SQLite snapshot atomically. Reject malformed or empty files."""
    if not files:
        raise ValueError('Укажите хотя бы один CSV-файл')
    if published:
        published = date.fromisoformat(published).isoformat()
    db = db.resolve()
    db.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=db.parent, suffix='.sqlite3', delete=False) as t:
        temp = Path(t.name)
    total = 0
    hashes: set[str] = set()
    families: set[str] = set()
    try:
        with closing(sqlite3.connect(temp)) as con:
            con.executescript('''
                CREATE TABLE sources (id INTEGER PRIMARY KEY, name TEXT NOT NULL, sha256 TEXT NOT NULL,
                    published TEXT NOT NULL, imported_utc TEXT NOT NULL);
                CREATE TABLE ranges (code TEXT NOT NULL, first INTEGER NOT NULL, last INTEGER NOT NULL,
                    operator TEXT NOT NULL, region TEXT NOT NULL, source_id INTEGER NOT NULL REFERENCES sources(id));
                CREATE INDEX range_lookup ON ranges(code, first, last);
            ''')
            for path in files:
                data = path.read_bytes()
                digest = hashlib.sha256(data).hexdigest()
                if digest in hashes:
                    raise ValueError(f'{path.name}: повторная выгрузка с тем же SHA-256')
                hashes.add(digest)
                try:
                    decoded = data.decode('utf-8-sig')
                except UnicodeDecodeError:
                    decoded = data.decode('cp1251')
                reader = csv.reader(io.StringIO(decoded, newline=''), delimiter=';', strict=True)
                header = next(reader, None)
                if not header:
                    raise ValueError(f'{path.name}: отсутствует заголовок')
                names = [field_name(x) for x in header]
                if len(set(names)) != len(names):
                    raise ValueError(f'{path.name}: неоднозначные повторяющиеся заголовки')
                def col(*aliases: str, optional: bool = False) -> int | None:
                    for alias in aliases:
                        if alias in names:
                            return names.index(alias)
                    if optional:
                        return None
                    raise ValueError(f'{path.name}: отсутствует столбец {aliases[0]}')
                code_idx = col('авсdef', 'abcdef', 'авсdefкод', 'abcdefкод', 'код', 'code')
                first_idx = col('от', 'начало', 'first')
                last_idx = col('до', 'конец', 'last')
                operator_idx = col('оператор', 'operator')
                region_idx = col('регион', 'region')
                gar_idx = col('территориягар', optional=True)
                capacity_idx = col('емкость', 'capacity', optional=True)
                source_id = con.execute('INSERT INTO sources(name,sha256,published,imported_utc) VALUES (?,?,?,?)',
                    (path.name, digest, published, datetime.now(timezone.utc).isoformat())).lastrowid
                count = 0
                for line, row in enumerate(reader, 2):
                    if not any(x.strip() for x in row):
                        continue
                    if len(row) != len(header):
                        raise ValueError(f'{path.name}:{line}: число столбцов не совпадает с заголовком')
                    try:
                        code = str(digits(row[code_idx], 3, exact=True)).zfill(3)
                        first, last = digits(row[first_idx], 7), digits(row[last_idx], 7)
                        if first > last:
                            raise ValueError('начало диапазона больше конца')
                        if capacity_idx is not None and row[capacity_idx].strip():
                            capacity = digits(row[capacity_idx], 8)
                            if capacity != last - first + 1:
                                raise ValueError('емкость не равна длине диапазона')
                        operator, region = clean(row[operator_idx]), clean(row[region_idx])
                        if region in ('', '-', '—') and gar_idx is not None:
                            region = clean(row[gar_idx])
                        if not operator or operator in ('-', '—'):
                            raise ValueError('отсутствует оператор диапазона')
                    except ValueError as exc:
                        raise ValueError(f'{path.name}:{line}: {exc}') from None
                    con.execute('INSERT INTO ranges VALUES (?,?,?,?,?,?)', (code, first, last, operator, region, source_id))
                    families.add(code[0])
                    count += 1
                if not count:
                    raise ValueError(f'{path.name}: нет диапазонов')
                total += count
            missing = STANDARD_FAMILIES - families
            if require_standard_families and missing:
                raise ValueError('Отсутствуют группы кодов: ' + ', '.join(sorted(missing)))
            con.commit()
        temp.replace(db)
    finally:
        temp.unlink(missing_ok=True)
    return total


def lookup(db: Path, national: str) -> Lookup:
    if not re.fullmatch(r'[0-9]{10}', national):
        raise ValueError('Ожидается десятизначный национальный номер')
    if not db.is_file():
        return Lookup('not_loaded')
    try:
        with closing(sqlite3.connect(db.resolve().as_uri() + '?mode=ro', uri=True)) as con:
            rows = con.execute('''SELECT DISTINCT r.code,r.first,r.last,r.operator,r.region,s.name,s.published,s.sha256,s.imported_utc
                FROM ranges r JOIN sources s ON r.source_id=s.id
                WHERE r.code=? AND r.first<=? AND r.last>=?
                ORDER BY r.first,r.last,r.operator,r.region,s.name,s.sha256 LIMIT 4''',
                (national[:3], int(national[3:]), int(national[3:]))).fetchall()
    except sqlite3.Error:
        return Lookup('error')
    return Lookup('found' if rows else 'not_found', tuple(Range(*row) for row in rows[:3]), len(rows) > 3)
