#!/bin/bash
set -eu
root="$(cd "$(dirname "$0")" && pwd)"
export PATH="/opt/homebrew/bin:/usr/local/bin:$PATH"
export PATROL_CONFIG="${PATROL_CONFIG:-$HOME/.config/repo-patrol/project.toml}"
echo "项目配置 $PATROL_CONFIG"
exec "${PATROL_PYTHON:-python3.12}" -B "$root/skip_pr.py" menu
