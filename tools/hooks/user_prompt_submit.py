#!/usr/bin/env python3
"""Claude Code hook. Registered by tools/install_v2.py."""
from pathlib import Path
import sys
sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from lifecycle import hook_main

if __name__ == '__main__':
    sys.exit(hook_main('UserPromptSubmit'))
