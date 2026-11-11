#!/usr/bin/env bash
# Copy the working tree to /opt/mewcode-evals/src (read-only for mewcode-eval).
# Run as root after changing product or eval code.
set -euo pipefail
rsync -a --delete --exclude .git --exclude .venv --exclude external-references \
  --exclude __pycache__ --exclude .pytest_cache --exclude .ruff_cache --exclude .mypy_cache \
  --exclude node_modules --exclude .mewcode "$(dirname "$0")/../../" /opt/mewcode-evals/src/
chmod -R a+rX,go-w /opt/mewcode-evals/src
install -m 755 "$(dirname "$0")/tools/nc" /opt/mewcode-evals/venv/bin/nc
