"""Home Cloud hub (internal name Server Hub). Usage: python hub.py [--home DIR] [--config FILE] <command> ...

The launcher runs it as an extra app: pythonw hub.py serve --port 8790. See docs/INTERFACES.md.
"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from hub.cli import main  # noqa: E402

if __name__ == "__main__":
    sys.exit(main())
