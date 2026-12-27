#!/usr/bin/env bash
set -euo pipefail

ROOT="$(cd "$(dirname "$0")" && pwd)"
TARGET_DIR="${1:-${HOME}/.agents/skills}"
BIN_DIR="${HOME}/.local/bin"
mkdir -p "$TARGET_DIR" "$BIN_DIR"

for sk in orchestrator review-loop agy gpt; do
  ln -sfn "$ROOT/skills/$sk" "$TARGET_DIR/$sk"
  echo "Linked $sk -> $TARGET_DIR/$sk"
done

chmod +x "$ROOT/tools/review-loop/review_loop.py"
ln -sfn "$ROOT/tools/review-loop/review_loop.py" "$BIN_DIR/review-loop"
echo "Linked review-loop CLI -> $BIN_DIR/review-loop"
echo "Done! Invoke /orchestrator or run 'review-loop --help'."
