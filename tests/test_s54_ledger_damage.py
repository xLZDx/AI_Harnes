"""The second part of test_s54_ledger_speed.py: cut or changed git output, and changes between read-ahead and lock.

The cases and their helpers stay in that file; both files select by its DAMAGE_AND_GAPS, so each case runs in exactly one.
"""
import importlib.util
import sys
from pathlib import Path

_s = importlib.util.spec_from_file_location("s54_cases", Path(__file__).resolve().parent / "test_s54_ledger_speed.py")
cases = importlib.util.module_from_spec(_s)
_s.loader.exec_module(cases)

if __name__ == "__main__":
    sys.exit(cases.main(damage=True))
