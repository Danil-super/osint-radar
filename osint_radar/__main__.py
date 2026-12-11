from __future__ import annotations
import argparse
import logging
import os
import sys
from pathlib import Path
from .core import InvalidNumber, make_report
from .registry import import_registry


def main() -> int:
    parser = argparse.ArgumentParser(description='OSINT Radar — проверка метаданных номера +7')
    parser.add_argument('--db', type=Path, default=Path(os.environ.get('REGISTRY_DB', 'data/registry.sqlite3')))
    sub = parser.add_subparsers(dest='command', required=True)
    sub.add_parser('check', help='локальная проверка (номер вводится интерактивно)')
    loader = sub.add_parser('import-registry', help='импорт CSV; новая выборка заменяет предыдущую')
    loader.add_argument('files', nargs='+', type=Path)
    loader.add_argument('--published', default='', help='дата выгрузки ГГГГ-ММ-ДД, если известна')
    sub.add_parser('bot', help='запуск Telegram-бота')
    args = parser.parse_args()
    if args.command == 'check':
        try:
            from getpass import getpass
            print(make_report(getpass('Номер (+7 или 8): '), args.db))
        except InvalidNumber as exc:
            print(exc, file=sys.stderr)
            return 2
        except (EOFError, KeyboardInterrupt):
            return 130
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
