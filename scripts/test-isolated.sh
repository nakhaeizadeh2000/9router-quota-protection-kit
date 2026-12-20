#!/usr/bin/env bash
set -euo pipefail
root=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd)
: "${DOCKER_HOST:=unix:///var/run/docker.sock}"
old=${1:-decolua/9router@sha256:77f6ad5b58e9e943dedf0c0cf89565c092a34b4893bfc2a2d92489e9bffc5246}
new=${2:-decolua/9router@sha256:7a64df2a3ab1bade7a2177c368b4c2d3e3f3f41f2896d207a7f89bde446210ea}
DOCKER_HOST="$DOCKER_HOST" docker pull --platform linux/amd64 "$old" >/dev/null
DOCKER_HOST="$DOCKER_HOST" docker pull --platform linux/amd64 "$new" >/dev/null
DOCKER_HOST="$DOCKER_HOST" python3 "$root/src/verify.py" --version 0.6.3 --from-image "$old" --to-image "$new"
