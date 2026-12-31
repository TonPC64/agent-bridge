#!/bin/zsh
# Usage: scripts/install-launchagent.sh launchd/com.claude-planner.plist
# Fill __HOME__ and __REPO__ before installing and restarting the job.
set -euo pipefail
src="${1:?usage: $0 <plist>}"
label=$(/usr/libexec/PlistBuddy -c 'Print :Label' "$src")
dest="$HOME/Library/LaunchAgents/$label.plist"
python3 -c '
import sys
from pathlib import Path
from xml.sax.saxutils import escape
src, dest, home, repo = sys.argv[1:]
template = Path(src).read_text()
Path(dest).write_text(template.replace("__HOME__", escape(home)).replace("__REPO__", escape(repo)))
' "$src" "$dest" "$HOME" "${0:A:h:h}"
plutil -lint "$dest"
launchctl bootout "gui/$(id -u)/$label" 2>/dev/null || true
sleep 2
launchctl bootstrap "gui/$(id -u)" "$dest"
echo "installed $label"
