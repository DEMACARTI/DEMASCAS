#!/usr/bin/env bash
# DEMASCAS — build (Linux): see build_linux.sh (Ubuntu/Debian) or build_linux_arch.sh (Arch)
set -euo pipefail
exec "$(cd "$(dirname "$0")" && pwd)/build_linux.sh" "$@"
