"""Root conftest: ensures `app` package is importable for standard pytest runs.

Without this, `pytest tests/` from the repo root fails with
`ModuleNotFoundError: No module named 'app'` because the project root isn't on
sys.path when pytest discovers tests via import hooks rather than `python -m
pytest`. Adding the root here makes plain `pytest tests/` work in CI.
"""

import sys
from pathlib import Path

_ROOT = Path(__file__).resolve().parent
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))
