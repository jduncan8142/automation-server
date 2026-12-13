"""``python -m automation_server`` runs the command-line interface."""

import sys

from automation_server.cli import main

if __name__ == "__main__":
    sys.exit(main())
