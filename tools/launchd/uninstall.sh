#!/bin/sh
set -eu
plist="$HOME/Library/LaunchAgents/com.codex-harness.reconcile.plist"
/bin/launchctl bootout "gui/$(id -u)/com.codex-harness.reconcile"
rm -f -- "$plist"
