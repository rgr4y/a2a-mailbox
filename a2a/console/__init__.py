"""Operator console package."""
import os
from pathlib import Path


def console_dir():
    return Path(os.environ.get('A2A_CONSOLE_DIR', '/console'))
