"""Offline demonstration; never changes the configured database."""
from pathlib import Path
from tempfile import TemporaryDirectory
from .pipeline import Report, analyze
from .registry import import_registry


def demo_report() -> Report:
    with TemporaryDirectory(prefix='radar-demo-') as tmp:
        root = Path(tmp)
        csv = root / 'synthetic.csv'
        csv.write_text(
            'АВС/ DEF;От;До;Емкость;Оператор;Регион\n'
            '999;1000000;1000099;100;Демонстрационный оператор;Демонстрационный регион\n',
            encoding='utf-8',
        )
        db = root / 'synthetic.sqlite3'
        import_registry(db, [csv])
        return analyze('+79991000042', db)
