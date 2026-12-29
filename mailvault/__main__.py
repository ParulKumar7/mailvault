"""Command line: python -m mailvault, or python path\\to\\mailvault (used by scheduled tasks)."""

import sys
from pathlib import Path

if not __package__:  # started by folder path, so the package itself is not importable yet
    sys.path[0] = str(Path(__file__).resolve().parent.parent)

from mailvault.cli import main  # noqa: E402

if __name__ == "__main__":
    main()
