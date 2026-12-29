#!/bin/bash
set -eu
root="$(cd "$(dirname "$0")" && pwd)"
export PATH="/opt/homebrew/bin:/usr/local/bin:$PATH"
export PATROL_CONFIG="${PATROL_CONFIG:-$HOME/.config/repo-patrol/project.toml}"
python="${PATROL_PYTHON:-python3.12}"
if [[ ! -r "$PATROL_CONFIG" ]]; then
  echo "缺少项目配置 $PATROL_CONFIG。请按 $root/docs/RECOVERY.md 准备 TOML。"
  exit 1
fi
if [[ $# -gt 1 ]]; then echo "用法 Restore.command [备份目录]"; exit 1; fi
if [[ $# -eq 1 ]]; then
  exec "$python" -B "$root/ops.py" deploy --backup "$1"
fi
exec "$python" -B "$root/ops.py" deploy
