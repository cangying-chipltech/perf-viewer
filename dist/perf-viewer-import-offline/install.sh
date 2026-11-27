#!/usr/bin/env bash
set -euo pipefail
DIR="$(cd "$(dirname "$0")" && pwd)"
PREFIX="${PREFIX:-$HOME/.local}"
BIN="$PREFIX/bin"
chmod +x "$DIR/bin/perf-viewer-import"
mkdir -p "$BIN"
ln -sfn "$DIR/bin/perf-viewer-import" "$BIN/perf-viewer-import"
echo "installed: $BIN/perf-viewer-import"
case ":$PATH:" in
  *":$BIN:"*) echo "PATH ok: $BIN 已在 PATH 中" ;;
  *) echo "请把 $BIN 加入 PATH：export PATH=\"$BIN:\$PATH\"" ;;
esac