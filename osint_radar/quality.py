"""Audit public range snapshots without exposing subscriber records."""
from __future__ import annotations

import sqlite3
from pathlib import Path
from tempfile import TemporaryDirectory
from .registry import STANDARD_FAMILIES, import_registry


def range_quality(con: sqlite3.Connection) -> dict:
    """One ordered sweep: union size, overlapping rows, and exact duplicates.

    The counts describe published intervals, not assigned or active numbers.
    The input DB connection must use a consistent read transaction.
    """
    distinct_codes = 0
    covered = 0
    overlap_rows = 0
    exact_duplicate_rows = 0
    code_families: dict[str, int] = {}
    last_code = None
    last_end = -1
    last_bounds = None
    for code, first, last in con.execute(
        'SELECT code,first,last FROM ranges ORDER BY code,first,last'
    ):
        if (not isinstance(code, str) or len(code) != 3 or
            not code.isascii() or not code.isdigit() or
            type(first) is not int or type(last) is not int or
            not 0 <= first <= last <= 9_999_999):
            raise sqlite3.DatabaseError('invalid numbering range')
        if code != last_code:
            distinct_codes += 1
            last_end = -1
            last_bounds = None
        if first <= last_end:
            overlap_rows += 1
        if last_bounds == (first, last):
            exact_duplicate_rows += 1
        additional = max(0, last - max(first, last_end + 1) + 1)
        covered += additional
        code_families[code[0]] = code_families.get(code[0], 0) + additional
        last_code = code
        last_end = max(last_end, last)
        last_bounds = (first, last)
    missing = sorted(STANDARD_FAMILIES - code_families.keys())
    return {
        'distinct_codes': distinct_codes,
        'covered_number_slots': covered,
        'covered_slots_by_family': code_families,
        'overlapping_rows': overlap_rows,
        'duplicate_interval_rows': exact_duplicate_rows,
        'missing_standard_families': missing,
        'standard_families_present': not missing,
    }


def preview(files: list[Path], published: str = '', *,
            require_standard_families: bool = False) -> dict:
    """Build and audit a temporary DB. Never write to the configured registry."""
    from .sources import registry_health
    with TemporaryDirectory(prefix='radar-preview-') as root:
        db = Path(root) / 'preview.sqlite3'
        import_registry(db, files, published,
                        require_standard_families=require_standard_families)
        result = registry_health(db)
        if result['status'] != 'ok':
            raise ValueError('Предварительная проверка базы не пройдена')
        return result
