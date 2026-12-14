#!/bin/sh
# Build vgm2wav2 and set up the Python environment for the TUI player.
#
# Usage:
#   ./build.sh            # build vgm2wav2 + create/update .venv
#   ./build.sh --clean    # remove build/ first, then build
#   ./build.sh --dist     # also package a standalone player into dist/vgm-player
set -eu

cd "$(dirname "$0")"
ROOT=$(pwd)

CLEAN=0
DIST=0
for arg in "$@"; do
    case "$arg" in
        --clean) CLEAN=1 ;;
        --dist)  DIST=1 ;;
        -h|--help)
            sed -n '2,7p' "$0" | sed 's/^# \{0,1\}//'
            exit 0 ;;
        *) echo "unknown option: $arg" >&2; exit 1 ;;
    esac
done

step() { printf '\n\033[1;36m==> %s\033[0m\n' "$1"; }

# ── libvgm submodule ────────────────────────────────────────────────────
if [ ! -f libvgm/CMakeLists.txt ]; then
    step "Fetching libvgm submodule"
    git submodule update --init --recursive
fi

# ── C++ build ───────────────────────────────────────────────────────────
if [ "$CLEAN" -eq 1 ]; then
    step "Removing build/"
    rm -rf build
fi

if command -v nproc >/dev/null 2>&1; then
    JOBS=$(nproc)
else
    JOBS=$(sysctl -n hw.logicalcpu 2>/dev/null || echo 4)
fi

step "Configuring (CMake, Release)"
cmake -B build -S . -DCMAKE_BUILD_TYPE=Release

step "Building vgm2wav2"
cmake --build build --target vgm2wav2 -j "$JOBS"

# ── Python venv ─────────────────────────────────────────────────────────
PY=${PYTHON:-python3}
if [ ! -x .venv/bin/python ]; then
    step "Creating .venv"
    "$PY" -m venv .venv
fi

step "Installing Python dependencies"
.venv/bin/python -m pip install -q --upgrade pip
.venv/bin/python -m pip install -q -r requirements.txt

# ── Optional standalone package ─────────────────────────────────────────
if [ "$DIST" -eq 1 ]; then
    step "Packaging with PyInstaller"
    .venv/bin/python -m pip install -q pyinstaller
    .venv/bin/python -m PyInstaller --noconfirm player.spec
    echo "Packaged: $ROOT/dist/vgm-player/vgm-player"
fi

# ── Runtime checks ──────────────────────────────────────────────────────
if ! command -v ffmpeg >/dev/null 2>&1; then
    echo
    echo "warning: ffmpeg not found — MP3/FLAC playback and non-WAV conversion need it" >&2
fi

step "Done"
echo "Binary: $ROOT/build/vgm2wav2"
echo "Run:    ./run.sh [file.vgm|playlist.m3u ...]"
