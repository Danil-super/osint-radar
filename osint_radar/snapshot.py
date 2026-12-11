"""Reviewed updates and rollback for public, immutable numbering snapshots.

Only administrative CLI commands write snapshots. All normal lookups are
read-only. The lock coordinates CLI writers, not external database editors.
"""
from __future__ import annotations

import hashlib
import json
import os
import shutil
import stat
from contextlib import contextmanager, nullcontext
from pathlib import Path
from tempfile import NamedTemporaryFile, TemporaryDirectory

from .registry import import_registry
from .sources import registry_health

COVERAGE_DROP_PERCENT = 10


def digest(path: Path) -> str:
    with path.open('rb') as stream:
        return hashlib.file_digest(stream, 'sha256').hexdigest()


def stable_id(value: object) -> str:
    encoded = json.dumps(value, ensure_ascii=False, sort_keys=True,
                         separators=(',', ':')).encode('utf-8')
    return hashlib.sha256(encoded).hexdigest()


def previous_path(db: Path) -> Path:
    return db.with_name(db.name + '.previous.sqlite3')


@contextmanager
def maintenance_lock(db: Path):
    """Exclusive local CLI-writer lock. A stale lock requires manual review."""
    db = db.resolve()
    db.parent.mkdir(parents=True, exist_ok=True)
    lock = db.with_name(db.name + '.maintenance.lock')
    try:
        fd = os.open(lock, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    except FileExistsError:
        raise ValueError('База занята другой операцией обслуживания или остался файл блокировки.') from None
    try:
        os.close(fd)
        yield
    finally:
        lock.unlink(missing_ok=True)


def atomic_copy(source: Path, target: Path, mode: int = 0o644) -> None:
    """Stage in the destination directory, then replace the name atomically."""
    with NamedTemporaryFile(dir=target.parent, prefix='.radar-', suffix='.sqlite3', delete=False) as handle:
        temp = Path(handle.name)
    try:
        shutil.copyfile(source, temp)
        temp.chmod(mode)
        with temp.open('rb') as handle:
            os.fsync(handle.fileno())
        temp.replace(target)
    finally:
        temp.unlink(missing_ok=True)


def snapshot_mode(db: Path) -> int:
    # Public data only. Preserve existing read permissions, remove executable
    # bits and non-owner write permissions; always permit owner read/write.
    return (stat.S_IMODE(db.stat().st_mode) & 0o044) | 0o600 if db.is_file() else 0o644


def candidate_id(health: dict) -> str:
    sources = sorted(
        (item['name'], item['sha256'], item['published'])
        for item in health['files']
    )
    return stable_id({'schema': 1, 'sources': sources})


def compare(current: dict, candidate: dict) -> tuple[list[dict], list[str]]:
    """Compare union coverage, never counts of people or active numbers."""
    old = current.get('quality', {}).get('covered_slots_by_family', {})
    new = candidate['quality']['covered_slots_by_family']
    changes = []
    regressions = []
    for family in sorted(old.keys() | new.keys()):
        before, after = old.get(family, 0), new.get(family, 0)
        changes.append({
            'family': family,
            'before': before, 'after': after, 'delta': after - before,
            'change_percent': round((after - before) * 100 / before, 2) if before else None,
        })
        if before and after * 100 < before * (100 - COVERAGE_DROP_PERCENT):
            regressions.append(f'Покрытие группы {family}xx уменьшилось более чем на {COVERAGE_DROP_PERCENT}%.')
    old_dates = sorted(item['published'] for item in current.get('files', []) if item['published'])
    new_dates = sorted(item['published'] for item in candidate['files'] if item['published'])
    if old_dates and new_dates and new_dates[-1] < old_dates[-1]:
        regressions.append('Дата новой выгрузки раньше даты действующего снимка.')
    return changes, regressions


def update_snapshot(db: Path, files: list[Path], published: str = '', *,
                    apply: bool = False, review_id: str = '',
                    accept_regression: bool = False) -> dict:
    """Preview by default. Apply only the reviewed input and baseline.

    Builds a candidate from public CSVs once per invocation. On apply the
    candidate is audited before touching the active snapshot. A healthy
    active snapshot is copied to the previous slot before replacement.
    """
    db = db.resolve()
    if apply and not review_id:
        raise ValueError('Для замены нужен --review-id из предварительного отчета.')
    with (maintenance_lock(db) if apply else nullcontext()):
        baseline = digest(db) if db.is_file() else 'missing'
        current = registry_health(db)
        if current['status'] not in ('ok', 'not_loaded'):
            raise ValueError('Действующая база повреждена; сначала восстановите исправный снимок.')
        with TemporaryDirectory(prefix='radar-update-') as tmp:
            candidate = Path(tmp) / 'candidate.sqlite3'
            import_registry(candidate, files, published, require_standard_families=True)
            health = registry_health(candidate)
            if health['status'] != 'ok':
                raise ValueError('Проверка нового снимка не пройдена.')
            identity = candidate_id(health)
            review = stable_id({'candidate_id': identity, 'baseline_sha256': baseline})
            changes, regressions = compare(current, health)
            future = any(item['status'] == 'future' for item in health['freshness'])
            blockers = ['Дата публикации новой выгрузки находится в будущем.'] if future else []
            same = current['status'] == 'ok' and candidate_id(current) == identity
            result = {
                'action': 'preview', 'candidate_id': identity, 'review_id': review,
                'baseline_sha256': baseline, 'candidate': health,
                'coverage_changes': changes, 'regressions': regressions,
                'blockers': blockers, 'unchanged': same, 'backup_created': False,
                'limitations': [
                    'Сравниваются позиции номерного ресурса, а не активные абоненты.',
                    'Хеши подтверждают совпадение проверенных файлов, но не происхождение данных.',
                    'Порог потери покрытия — внутренний критерий предупреждения.',
                ],
            }
            if not apply:
                return result
            if review_id != review:
                raise ValueError('Выгрузка или действующая база изменились; повторите предварительную проверку.')
            if blockers:
                raise ValueError('Новый снимок не прошел обязательные проверки.')
            if regressions and not accept_regression:
                raise ValueError('Обнаружено снижение покрытия или даты; изучите отчет перед подтверждением.')
            if same:
                result['action'] = 'unchanged'
                return result
            # Recheck the live bytes immediately before replacing. The CLI
            # lock prevents other compliant writers during this operation.
            now = digest(db) if db.is_file() else 'missing'
            if now != baseline:
                raise ValueError('Действующая база изменилась во время проверки.')
            mode = snapshot_mode(db)
            if current['status'] == 'ok':
                atomic_copy(db, previous_path(db), mode)
                result['backup_created'] = True
            atomic_copy(candidate, db, mode)
            result['action'] = 'applied'
            return result


def rollback_snapshot(db: Path, *, apply: bool = False, review_id: str = '') -> dict:
    """Restore the previous healthy snapshot without deleting the backup."""
    db = db.resolve()
    if apply and not review_id:
        raise ValueError('Для восстановления нужен --review-id из предварительного отчета.')
    with (maintenance_lock(db) if apply else nullcontext()):
        previous = previous_path(db)
        if registry_health(previous)['status'] != 'ok':
            raise ValueError('Исправная предыдущая база отсутствует.')
        old_digest = digest(previous)
        baseline = digest(db) if db.is_file() else 'missing'
        review = stable_id({'restore_sha256': old_digest, 'baseline_sha256': baseline})
        result = {
            'action': 'preview', 'review_id': review,
            'restore_sha256': old_digest, 'baseline_sha256': baseline,
            'snapshot': registry_health(previous),
            'unchanged': old_digest == baseline,
        }
        if not apply:
            return result
        if review_id != review:
            raise ValueError('База или резервная копия изменились; повторите предварительную проверку.')
        if result['unchanged']:
            result['action'] = 'unchanged'
            return result
        # The old backup remains available even if copying fails.
        atomic_copy(previous, db, snapshot_mode(db))
        result['action'] = 'restored'
        return result
