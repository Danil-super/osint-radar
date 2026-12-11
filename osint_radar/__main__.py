from __future__ import annotations
import argparse
import logging
import json
import os
import sys
from pathlib import Path
from .core import InvalidNumber
from .pipeline import analyze, render_text
from .sources import catalog, doctor
from .registry import import_registry


def main() -> int:
    parser = argparse.ArgumentParser(description='OSINT Radar — проверка метаданных номера +7')
    parser.add_argument('--db', type=Path, default=Path(os.environ.get('REGISTRY_DB', 'data/registry.sqlite3')))
    sub = parser.add_subparsers(dest='command', required=True)
    check = sub.add_parser('check', help='локальная проверка (номер вводится интерактивно)')
    check.add_argument('--json', action='store_true', help='маскированный структурированный отчет')
    sub.add_parser('sources', help='каталог источников в JSON')
    health = sub.add_parser('doctor', help='диагностика локальных источников без сетевых запросов')
    health.add_argument('--strict', action='store_true', help='код 2, если локальные источники не готовы')
    loader = sub.add_parser('import-registry', help='импорт CSV; новая выборка заменяет предыдущую')
    loader.add_argument('files', nargs='+', type=Path)
    loader.add_argument('--published', default='', help='дата выгрузки ГГГГ-ММ-ДД, если известна')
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
    elif args.command == 'import-registry':
        try:
            total = import_registry(args.db, args.files, args.published)
        except (OSError, ValueError) as exc:
            print(f'Импорт не выполнен: {exc}', file=sys.stderr)
            return 2
        print(f'Импортировано диапазонов: {total}')
    elif args.command == 'bot':
        from .bot import run
        logging.basicConfig(level=logging.INFO, format='%(asctime)s %(levelname)s %(message)s')
        return run(args.db)
    return 0

if __name__ == '__main__':
    sys.exit(main())
