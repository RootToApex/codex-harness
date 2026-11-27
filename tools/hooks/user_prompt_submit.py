#!/usr/bin/env python3
"""Repository-only Claude hook. Installation is a separate phase."""
from pathlib import Path
import sys
sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from lifecycle import hook_main

if __name__ == '__main__':
    sys.exit(hook_main('UserPromptSubmit'))
