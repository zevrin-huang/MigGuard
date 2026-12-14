"""Resolve the flat imports retained in the frozen execution scripts."""
from pathlib import Path
import sys

_ROOT = Path(__file__).resolve().parents[1]
_MODULE_DIRS = ("src/support", "src/oracle", "src/repair", "src/observers", "src/rewriters",
                "eval_harness/oltp", "eval_harness/checkers", "eval_harness/boundary",
                "eval_harness/audits", "migobs")
for _relative in reversed(_MODULE_DIRS):
    _path = str(_ROOT / _relative)
    if _path not in sys.path:
        sys.path.insert(0, _path)
