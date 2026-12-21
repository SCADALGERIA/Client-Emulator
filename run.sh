#!/usr/bin/env sh
# SCADALGERIA Client Emulator launcher for Linux and macOS.
# Installs uv (user-local, no sudo) when it is missing, then runs the emulator with
# a uv-managed Python that includes Tkinter. Safe to run every time.
set -eu
cd "$(dirname "$0")"

UV="$(command -v uv 2>/dev/null || true)"
if [ -z "$UV" ] && [ -x "$HOME/.local/bin/uv" ]; then UV="$HOME/.local/bin/uv"; fi
if [ -z "$UV" ] && [ -x "$HOME/.cargo/bin/uv" ]; then UV="$HOME/.cargo/bin/uv"; fi
if [ -z "$UV" ]; then
    echo "uv not found: installing it for this user (https://docs.astral.sh/uv/) ..."
    if command -v curl >/dev/null 2>&1; then
        curl -LsSf https://astral.sh/uv/install.sh | env UV_NO_MODIFY_PATH=1 sh
    elif command -v wget >/dev/null 2>&1; then
        wget -qO- https://astral.sh/uv/install.sh | env UV_NO_MODIFY_PATH=1 sh
    else
        echo "Please install curl or wget, or install uv manually: https://docs.astral.sh/uv/" >&2
        exit 1
    fi
    UV="$HOME/.local/bin/uv"
fi

exec "$UV" run --frozen scadalgeria_client_emulator.py "$@"
