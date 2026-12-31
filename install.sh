#!/usr/bin/env sh
# One-line macOS / Linux installer for agy-bili v1.0+ (Google Antigravity plugin & MCP server)
# Usage: curl -fsSL https://raw.githubusercontent.com/HFZL4444/agy-bili/main/install.sh | sh
# Works with or without git installed (falls back to official GitHub tarball via curl/tar).

set -eu

REPO_URL="https://github.com/HFZL4444/agy-bili.git"
TAR_URL="https://github.com/HFZL4444/agy-bili/archive/refs/heads/main.tar.gz"
INSTALL_DIR="${HOME}/.gemini/config/plugins/agy-bili"

PY_BIN=""
for cand in python3.12 python3.11 python3.13 python3.10 python3 python; do
  if command -v "$cand" >/dev/null 2>&1; then
    if "$cand" -c "import sys; sys.exit(0 if sys.version_info >= (3, 10) else 1)" 2>/dev/null; then
      PY_BIN="$(command -v "$cand")"
      break
    fi
  fi
done

if [ -z "$PY_BIN" ]; then
  echo "Error: Python 3.10+ is required on PATH." >&2
  exit 1
fi

TMP_DIR="$(mktemp -d)"
trap 'rm -rf "$TMP_DIR"' EXIT

echo "Using Python: $PY_BIN"
SRC_DIR="$TMP_DIR/agy-bili"

if command -v git >/dev/null 2>&1; then
  git clone --depth 1 "$REPO_URL" "$SRC_DIR"
elif command -v curl >/dev/null 2>&1 && command -v tar >/dev/null 2>&1; then
  echo "git not found; downloading official GitHub tarball..."
  mkdir -p "$SRC_DIR"
  curl -fsSL "$TAR_URL" | tar -xz -C "$SRC_DIR" --strip-components=1
else
  echo "Error: either git or (curl + tar) is required." >&2
  exit 1
fi

"$PY_BIN" "$SRC_DIR/scripts/install.py" install --python "$PY_BIN" --target "$INSTALL_DIR"

echo ""
echo "Done! Sign in once to unlock full subtitles & latest comments:"
echo "  $INSTALL_DIR/.venv/bin/agy-bili login"
if command -v claude >/dev/null 2>&1; then
  echo "Optional Claude Code registration: claude mcp add agy-bili -- $INSTALL_DIR/.venv/bin/agy-bili-mcp"
fi
if command -v codex >/dev/null 2>&1; then
  echo "Optional Codex CLI registration  : codex mcp add agy-bili -- $INSTALL_DIR/.venv/bin/agy-bili-mcp"
fi
