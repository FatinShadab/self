#!/usr/bin/env bash
set -euo pipefail

repo="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$repo"
image="${SELF_TEST_IMAGE:-self-ci}"
python="$(command -v python3 || command -v python)"

"$python" scripts/check_architecture_docs.py
"$python" scripts/check_docs_claims.py

docker build --tag "$image" .

# The Dockerfile supplies PYTHONPATH=/opt:/opt/agent for every suite.
run_suite() {
  local tests="$1"
  shift
  docker run --rm --network none --entrypoint python -e SELF_BASE_MODEL=gpt-oss:120b \
    --mount "type=bind,source=$repo/docker-compose.yml,target=/opt/eval-compose.yml,readonly" \
    "$@" "$image" -m unittest discover -s "$tests" -v
}

run_suite /opt/agent/tests \
  --mount "type=bind,source=$repo/config,target=/opt/config,readonly" \
  --mount "type=bind,source=$repo/scripts/egress_proxy.py,target=/opt/scripts/egress_proxy.py,readonly"
run_suite /opt/agent/opencode/tests
run_suite /opt/scripts/opencode
run_suite /opt/agent/plugins/_template/tests

# Hidden eval definitions stay on the host and never enter the self image.
run_suite /opt/eval/tests --mount "type=bind,source=$repo/eval,target=/opt/eval,readonly"
