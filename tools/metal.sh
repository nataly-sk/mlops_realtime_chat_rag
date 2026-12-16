#!/bin/bash
set -eu
cd "$(dirname "$0")/.."
export OLLAMA_MODELS="$PWD/.models"
export OLLAMA_HOST=127.0.0.1:11439
export OLLAMA_NUM_PARALLEL=4
export OLLAMA_CONTEXT_LENGTH=8192
export OLLAMA_MAX_LOADED_MODELS=2
ollama_bin="${OLLAMA_BIN:-ollama}"
case "${1:-serve}" in
  serve) exec "$ollama_bin" serve ;;
  pull)
    "$ollama_bin" pull qwen2.5:3b
    "$ollama_bin" pull bge-m3:567m
    ;;
  *) echo "Usage: bash tools/metal.sh [serve|pull]" >&2; exit 2 ;;
esac
