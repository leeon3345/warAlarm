"""Module execution entry point for `python -m war_alarm.orchestrator`."""

import sys
from war_alarm.orchestrator.cli import main

if __name__ == "__main__":
    sys.exit(main())
