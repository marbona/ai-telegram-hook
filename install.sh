#!/bin/sh
set -eu
script_dir=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)
/usr/bin/python3 -c 'import sys; sys.exit("Python 3.11 or later is required." if sys.version_info < (3, 11) else 0)'
exec /usr/bin/python3 "$script_dir/admin.py" install "$@"
