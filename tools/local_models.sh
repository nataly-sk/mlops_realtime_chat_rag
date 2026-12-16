#!/bin/bash
set -eu
case "${1:-}" in
  up)
    make env
    docker compose --profile local up -d ollama
    make weights
    ;;
  down) docker compose --profile local stop ollama ;;
  *) echo 'Usage: local_models.sh up|down' >&2; exit 2 ;;
esac
