"""Test runner: `python -m tests.run` from the repo root. Plain stdlib
unittest discovery -- no pytest dependency, per CLAUDE.md conventions."""

import sys
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent


def main() -> int:
    suite = unittest.defaultTestLoader.discover(
        start_dir=str(REPO_ROOT / "tests"), pattern="test_*.py",
        top_level_dir=str(REPO_ROOT))
    result = unittest.TextTestRunner(verbosity=2).run(suite)
    return 0 if result.wasSuccessful() else 1


if __name__ == "__main__":
    sys.exit(main())
