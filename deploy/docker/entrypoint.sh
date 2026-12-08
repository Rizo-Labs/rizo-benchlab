#!/bin/sh
# Container entry point. "serve" (default): seed the agent bundles shipped in this image into the data volume, apply
# schema migrations (a pre-migration backup is taken automatically), then run the server. Any other arguments are passed
# to the admin CLI, e.g.  docker compose run --rm benchlab create-admin
set -eu
cd /opt/benchlab
: "${BENCHLAB_DATA:=/data}"
if [ ! -w "$BENCHLAB_DATA" ]; then
  echo "benchlab: data directory $BENCHLAB_DATA is not writable by uid $(id -u); check the volume ownership" >&2
  exit 70
fi
if [ "${1:-serve}" = serve ]; then
  if [ "${BENCHLAB_SEED_BUNDLES:-1}" = 1 ]; then
    python -I docker/seed_bundles.py
  fi
  python -m benchlab.cli migrate
  exec python -m benchlab.cli serve
fi
exec python -m benchlab.cli "$@"
