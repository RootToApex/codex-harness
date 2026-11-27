"""Subprocess-only test injection; production never reads test identity switches."""
from pathlib import Path
import runpy
import sys

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
import lifecycle
lifecycle.boot_id = lambda: 'offline-test-boot'
target = sys.argv.pop(1)
if target in ('harness','guard'):
    import harness
    import phase3_fixture
    phase3_fixture.install(harness)
    if target == 'guard':
        import process_guard
        sys.exit(process_guard.main())
    sys.exit(harness.main())
if target in ('Stop', 'SessionStart', 'UserPromptSubmit'):
    sys.exit(lifecycle.hook_main(target))
raise ValueError(target)
