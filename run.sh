#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")"
exec python3 -m arch_pkg_manager.main "$@"
