#!/usr/bin/env bash
# Runs the unit, contract and integration tests inside the service's own image, so with the
# packages that go live. No network, no bind mounts: the same on a developer's machine and
# in a CI job that borrows the host's Docker.
#
#   scripts/unit-tests.sh                              everything
#   scripts/unit-tests.sh tests/unit/test_tagger.py    some of it
#
# API_IMAGE   test this image instead of building one from the working tree
# JOBS        how many at once (3)
set -euo pipefail
cd "$(dirname "$0")/.."

run="audioreap-unit-$$"
trap 'docker rm -f "$run" >/dev/null 2>&1 || true; docker rmi "$run-tests" "$run-api" >/dev/null 2>&1 || true' EXIT

if [ -z "${API_IMAGE:-}" ]; then
  API_IMAGE="$run-api"
  docker build --quiet --target api -t "$API_IMAGE" . >/dev/null
fi
docker build --quiet -f tests/e2e/Dockerfile --target server --build-arg "API_IMAGE=$API_IMAGE" -t "$run-tests" tests >/dev/null

# xargs answers 123 when any file failed, and still runs the others.
docker run --rm --name "$run" --network none -e "JOBS=${JOBS:-3}" "$run-tests" bash tests/run_in_image.sh "$@"
echo "All tests passed."
