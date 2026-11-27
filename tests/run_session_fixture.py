"""Subprocess-only test injection; production never reads test identity switches."""
import os
from pathlib import Path
import runpy
import sys
import time
from types import SimpleNamespace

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
        scenario = os.environ.get('FAKE_CODEX_SCENARIO')
        freeze_deadline = scenario in ('idle_ready', 'killed_usage')
        if scenario == 'check_timeout_after_ready':
            command = harness.read_json(Path(sys.argv[-1]))['command']
            freeze_deadline = phase3_fixture.CHECK_READY in command[-1]
        if freeze_deadline:
            # The supervisor injects the timeout once the child is ready.
            process_guard.time = SimpleNamespace(monotonic=lambda: 0, sleep=time.sleep)
        sys.exit(process_guard.main())
    sys.exit(harness.main())
if target in ('Stop', 'SessionStart', 'UserPromptSubmit'):
    sys.exit(lifecycle.hook_main(target))
raise ValueError(target)
