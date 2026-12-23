#!/usr/bin/env bash
# Install Knowledge OS for the current user.
#
#   ./install.sh                 venv + `kos` command + embedding model + nightly and capture timers
#   ./install.sh --no-systemd    skip the systemd user units (macOS, containers)
#
# Safe to re-run: every step is idempotent.
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
BIN_DIR="$HOME/.local/bin"
UNIT_DIR="${XDG_CONFIG_HOME:-$HOME/.config}/systemd/user"
WITH_SYSTEMD=1
for argument in "$@"; do
  case "$argument" in
    --no-systemd) WITH_SYSTEMD=0 ;;
    *) echo "unknown option: $argument" >&2; exit 2 ;;
  esac
done

if ! command -v uv >/dev/null 2>&1; then
  echo "uv is required: https://docs.astral.sh/uv/getting-started/installation/" >&2
  exit 1
fi

echo "==> Python environment"
if [ ! -x "$ROOT/.venv/bin/python" ]; then
  uv venv --python 3.12 "$ROOT/.venv"
fi
uv pip install --python "$ROOT/.venv/bin/python" -e "$ROOT" --quiet

echo "==> kos command"
mkdir -p "$BIN_DIR"
ln -sf "$ROOT/.venv/bin/kos" "$BIN_DIR/kos"
KOS="$BIN_DIR/kos"

echo "==> configuration"
"$KOS" init

MODEL="$("$ROOT/.venv/bin/python" -c 'from knowledge_os.config import load_config; print(load_config()["embedding"]["model"])')"
if command -v ollama >/dev/null 2>&1; then
  if ! ollama list 2>/dev/null | awk '{print $1}' | grep -qx "$MODEL"; then
    echo "==> pulling embedding model $MODEL"
    ollama pull "$MODEL"
  fi
else
  echo "warning: Ollama not found; install it from https://ollama.com and run: ollama pull $MODEL" >&2
fi

if [ "$WITH_SYSTEMD" = 1 ] && command -v systemctl >/dev/null 2>&1; then
  echo "==> systemd user units"
  mkdir -p "$UNIT_DIR"
  for unit in kos-sync.service kos-sync.timer kos-capture.service kos-capture.timer kos-backup.service kos-backup.timer kos-mcp.service kos-dashboard.service; do
    sed -e "s|@KOS@|$KOS|g" -e "s|@PATH@|$HOME/.local/bin:$PATH|g" "$ROOT/deploy/systemd/$unit" > "$UNIT_DIR/$unit"
  done
  systemctl --user daemon-reload
  systemctl --user enable --now kos-sync.timer kos-capture.timer kos-backup.timer
fi

cat <<NEXT

Knowledge OS is installed.
  1. Add your sources to $("$ROOT/.venv/bin/python" -c 'from knowledge_os.config import config_path; print(config_path())')
  2. kos doctor
  3. kos ingest
  4. kos install claude-code      # MCP server + hooks (and/or: kos install codex)
NEXT
