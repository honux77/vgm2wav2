#!/bin/sh
# Run the TUI player. Builds first if vgm2wav2 or .venv is missing.
#
# Usage:
#   ./run.sh                      # open the file browser
#   ./run.sh bgm.vgm              # play files / an .m3u playlist
#   ./run.sh --loops 1 --fade 3 *.vgz
#
# Works from any directory and through a symlink, e.g.
#   ln -s "$PWD/run.sh" ~/.local/bin/vgmplay
set -eu

# Resolve the script's real location (follow symlinks) without
# changing the caller's working directory, so relative paths still work.
SCRIPT=$0
while [ -L "$SCRIPT" ]; do
    LINK=$(readlink "$SCRIPT")
    case "$LINK" in
        /*) SCRIPT=$LINK ;;
        *)  SCRIPT=$(dirname "$SCRIPT")/$LINK ;;
    esac
done
ROOT=$(cd "$(dirname "$SCRIPT")" && pwd)

if [ ! -x "$ROOT/build/vgm2wav2" ] || [ ! -x "$ROOT/.venv/bin/python" ]; then
    echo "vgm2wav2 or .venv missing — running build.sh first" >&2
    "$ROOT/build.sh"
fi

exec "$ROOT/.venv/bin/python" "$ROOT/player.py" "$@"
