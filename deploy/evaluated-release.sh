#!/usr/bin/env bash
# Run from an authorized candidate checkout with its evaluation data and model configuration.
set -euo pipefail

if [[ $# -lt 5 || $4 != -- ]]; then
  echo "Usage: $0 BASELINE_JSON REPORT_DIRECTORY PUBLIC_URL -- DEPLOY_COMMAND [ARGS...]" >&2
  exit 2
fi

baseline=$1
reports=$2
public_url=$3
shift 4

revision=$(git rev-parse HEAD)
mkdir -p "$reports"
python -m server.gamedata eval --report "$reports/fixed.json"
python -m server.gamedata eval --profile release --baseline "$baseline" --report "$reports/release.json"
test "$(git rev-parse HEAD)" = "$revision"
test -z "$(git status --porcelain --untracked-files=no)"
# The authorized deployment command receives the exact candidate revision.
LAPLACE_RELEASE_REVISION="$revision" "$@"
python -m server.gamedata eval --profile smoke --url "$public_url" --revision "$revision" --report "$reports/smoke.json"
