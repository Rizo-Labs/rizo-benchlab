#!/bin/sh
set -u
ROOT=/Library/RizoBenchLab
export RIZOBENCH_ETC="$ROOT/etc"
export RIZOBENCH_STATE=/var/db/rizobench-agent
export RIZOBENCH_PRIV=/var/db/rizobench-agent-priv
export RIZOBENCH_BIN="$ROOT/current/bin"
exec "$ROOT/current/python/bin/python3.12" -I -c 'import sys; sys.path.insert(0, "/Library/RizoBenchLab/current"); from rizobench_agent.__main__ import main; sys.exit(main())' run
