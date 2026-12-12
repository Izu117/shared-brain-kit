"""Isolated, zero-install launcher for Shared Brain Kit."""
import sys
from pathlib import Path

KIT_ROOT = Path(__file__).resolve(strict=True).parent
if sys.version_info < (3, 11):
    raise SystemExit("Python 3.11 or newer is required.")
for name in ("__init__.py", "cli.py"):
    module = KIT_ROOT / "shared_brain" / name
    if not module.is_file() or module.resolve(strict=True) != module:
        raise SystemExit("Invalid Shared Brain Kit package root.")
sys.path.insert(0, str(KIT_ROOT))

from shared_brain.cli import main

if __name__ == "__main__":
    raise SystemExit(main())
