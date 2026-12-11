from __future__ import annotations
import argparse
import csv
import sqlite3
import logging
import json
import os
import sys
from pathlib import Path
from .core import InvalidNumber
from .pipeline import analyze, render_text
from .sources import catalog, doctor, registry_health
from .quality import preview
from .registry import import_registry
from .snapshot import maintenance_lock, update_snapshot, rollback_snapshot


def main() -> int:
    parser = argparse.ArgumentParser(description='OSINT Radar — проверка метаданных номера +7')
    parser.add_argument('--db', type=Path, default=Path(os.environ.get('REGISTRY_DB', 'data/registry.sqlite3')))
    sub = parser.add_subparsers(dest='command', required=True)
    check = sub.add_parser('check', help='локальная проверка (номер вводится интерактивно)')
    check.add_argument('--json', action='store_true', help='маскированный структурированный отчет')
    sub.add_parser('sources', help='каталог источников в JSON')
    health = sub.add_parser('doctor', help='диагностика локальных источников без сетевых запросов')
    health.add_argument('--strict', action='store_true', help='код 2, если локальные источники не готовы')
    health.add_argument('--require-standard-families', action='store_true', help='дополнительно потребовать группы 3xx, 4xx, 8xx и 9xx')
    sub.add_parser('audit-registry', help='проверка целостности и покрытия локальной базы')
    loader = sub.add_parser('import-registry', help='импорт CSV; новая выборка заменяет предыдущую')
    loader.add_argument('files', nargs='+', type=Path)
    loader.add_argument('--published', default='', help='дата выгрузки ГГГГ-ММ-ДД, если известна')
    loader.add_argument('--dry-run', action='store_true', help='проверить импорт без изменения рабочей базы')
    loader.add_argument('--require-standard-families', action='store_true', help='отклонить импорт без всех четырех групп кодов')
    updater = sub.add_parser('update-registry', help='предварительная проверка и подтверждаемая замена базы')
    updater.add_argument('files', nargs='+', type=Path)
    updater.add_argument('--published', default='')
    updater.add_argument('--apply', action='store_true', help='заменить базу после проверки review-id')
    updater.add_argument('--review-id', default='')
    updater.add_argument('--accept-regression', action='store_true', help='явно подтвердить проверенное снижение покрытия или даты')
    restore = sub.add_parser('rollback-registry', help='предварительная проверка и восстановление предыдущей базы')
    restore.add_argument('--apply', action='store_true')
    restore.add_argument('--review-id', default='')
    sub.add_parser('preflight', help='проверка готовности конфигурации к закрытому пилоту без сети')
    demo = sub.add_parser('demo', help='автономный демонстрационный отчет на синтетической базе')
    demo.add_argument('--json', action='store_true', help='JSON демонстрационного отчета')
    sub.add_parser('bot', help='запуск Telegram-бота')
    args = parser.parse_args()
    if args.command == 'check':
        try:
            from getpass import getpass
            report = analyze(getpass('Номер (+7 или 8): '), args.db)
            print(json.dumps(report.to_dict(), ensure_ascii=False, indent=2) if args.json else render_text(report))
        except InvalidNumber as exc:
            print(exc, file=sys.stderr)
            return 2
        except (EOFError, KeyboardInterrupt):
            return 130
    elif args.command == 'sources':
        print(json.dumps(catalog(), ensure_ascii=False, indent=2))
    elif args.command == 'doctor':
        result = doctor(args.db)
        print(json.dumps(result, ensure_ascii=False, indent=2))
        if args.strict and not result['ready']:
            return 2
        if args.require_standard_families and not result['sources']['numbering_registry'].get('quality', {}).get('standard_families_present', False):
            return 2
    elif args.command == 'audit-registry':
        result = registry_health(args.db)
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0 if result['status'] == 'ok' else 2
    elif args.command == 'import-registry':
        try:
            if args.dry_run:
                result = preview(args.files, args.published, require_standard_families=args.require_standard_families)
                print(json.dumps(result, ensure_ascii=False, indent=2))
                return 0
            with maintenance_lock(args.db):
                total = import_registry(args.db, args.files, args.published,
                                        require_standard_families=args.require_standard_families)
        except (OSError, ValueError, csv.Error, sqlite3.Error) as exc:
            print(f'Импорт не выполнен: {exc}', file=sys.stderr)
            return 2
        print(f'Импортировано диапазонов: {total}')
    elif args.command in ('update-registry', 'rollback-registry'):
        try:
            if args.command == 'update-registry':
                result = update_snapshot(args.db, args.files, args.published,
                                         apply=args.apply, review_id=args.review_id,
                                         accept_regression=args.accept_regression)
            else:
                result = rollback_snapshot(args.db, apply=args.apply, review_id=args.review_id)
        except (OSError, ValueError, csv.Error, sqlite3.Error) as exc:
            print(f'Операция обслуживания не выполнена: {exc}', file=sys.stderr)
            return 2
        print(json.dumps(result, ensure_ascii=False, indent=2))
    elif args.command == 'preflight':
        from .readiness import preflight
        result = preflight(args.db)
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0 if result['ready_for_pilot_configuration'] else 2
    elif args.command == 'demo':
        from .demo import demo_report
        report = demo_report()
        if args.json:
            print(json.dumps({'demo': True, 'synthetic_registry': True, 'report': report.to_dict()}, ensure_ascii=False, indent=2))
        else:
            print('ДЕМОНСТРАЦИЯ — синтетическая база; не фактические данные оператора.\n')
            print(render_text(report))
    elif args.command == 'bot':
        from .bot import run
        logging.basicConfig(level=logging.INFO, format='%(asctime)s %(levelname)s %(message)s')
        return run(args.db)
    return 0

if __name__ == '__main__':
    sys.exit(main())
