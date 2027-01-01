#!/bin/sh
# Pass explicit --root, --wheel, --wheelhouse and --sha256; --apply opts in.
set -eu
script_dir=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)
exec python3.12 -I "$script_dir/install.py" "$@"
