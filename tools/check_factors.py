"""List stored factors the stricter sandbox would refuse. Opens the database read-only.

python tools/check_factors.py [path/to/quant_hub.db]
"""
from contextlib import closing
from pathlib import Path
import sqlite3
import sys

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from backend.factor_engine import FactorSecurityError, validate_factor_ast


def main():
    path = Path(sys.argv[1]) if len(sys.argv) > 1 else ROOT / "data" / "quant_hub.db"
    with closing(sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro", uri=True)) as c:
        rows = c.execute("SELECT id, name, status, code FROM factors WHERE status != 'rejected' ORDER BY id").fetchall()
    refused = 0
    for factor_id, name, status, code in rows:
        try:
            validate_factor_ast(code)
        except FactorSecurityError as exc:
            refused += 1
            print(f"#{factor_id} {name} [{status}] {exc}")
    print(f"checked={len(rows)} refused={refused}")
    return 1 if refused else 0


if __name__ == "__main__":
    raise SystemExit(main())
