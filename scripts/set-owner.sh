#!/usr/bin/env bash
# Replace the OWNER placeholder in links, clone URLs and the default image with the GitHub account or organisation that
# publishes the project. Run once before the first public commit.
#   scripts/set-owner.sh NAME          NAME is lower case (container image names must be)
set -euo pipefail
NAME=${1:?usage: set-owner.sh NAME}
[[ $NAME =~ ^[a-z0-9]([a-z0-9-]*[a-z0-9])?$ ]] || { echo "set-owner.sh: '$NAME' is not a lower-case GitHub name" >&2; exit 2; }
cd "$(dirname "$0")/.."
git grep -lE '(github\.com|ghcr\.io)/OWNER/|--repo OWNER/' -- ':!scripts/set-owner.sh' | while read -r f; do
  sed -i -E "s#(github\.com|ghcr\.io)/OWNER/#\1/$NAME/#g; s#--repo OWNER/#--repo $NAME/#g" "$f"; echo "updated $f"
done
! git grep -nE '(github\.com|ghcr\.io)/OWNER/|--repo OWNER/' -- ':!scripts/set-owner.sh' || { echo "set-owner.sh: placeholders remain" >&2; exit 1; }
