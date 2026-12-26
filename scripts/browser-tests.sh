#!/usr/bin/env bash
# Runs the browser tests in containers: no bind mounts and no ports, so that it works the
# same on a developer's machine and in a CI job that borrows the host's Docker.
#
#   scripts/browser-tests.sh                    everything
#   scripts/browser-tests.sh editor library:health   some of it; a part goes after the colon
#
# API_IMAGE   test this image instead of building one from the working tree
# SHOTS       a folder to save screenshots in
# JOBS        how many at once (3)
#
# Every suite changes things, so each gets a server of its own. One that fails is tried
# once more: these run beside other work, and a busy machine is not a broken page. What
# fails twice fails the run.
set -euo pipefail
cd "$(dirname "$0")/.."

suites=("$@")
if [ ${#suites[@]} -eq 0 ]; then
  suites=(accessibility editor:editor editor:rest player jobs_review find settings library:lists library:pages library:health library:phone)
fi

# Every image is this run's own. CI builds on the same Docker as the developer, and a name
# they share means that one of them tests with the other's tests.
export RUN="audioreap-e2e-$$-$RANDOM"
export SHOTS="${SHOTS:-}"
server_image="$RUN-server"
browser_image="$RUN-browser"
export server_image browser_image

cleanup() {
  docker ps -aq --filter "label=audioreap-e2e=$RUN" | xargs -r docker rm -f >/dev/null 2>&1 || true
  docker rmi "$server_image" "$browser_image" "$RUN-api" >/dev/null 2>&1 || true
}
trap cleanup EXIT

if [ -z "${API_IMAGE:-}" ]; then
  API_IMAGE="$RUN-api"
  docker build --quiet --target api -t "$API_IMAGE" . >/dev/null
fi
docker build --quiet -f tests/e2e/Dockerfile --target server --build-arg "API_IMAGE=$API_IMAGE" -t "$server_image" tests >/dev/null
docker build --quiet -f tests/e2e/Dockerfile --target browser -t "$browser_image" tests >/dev/null
docker tag "$browser_image" audioreap-e2e-browser   # for driving a page by hand; nothing here uses it

attempt() {   # suite, part, container name
  docker run -d --rm --label "audioreap-e2e=$RUN" --name "$3" "$server_image" >/dev/null
  for _ in $(seq 120); do
    docker exec "$3" python -c 'import urllib.request as u; u.urlopen("http://127.0.0.1:8018/__audit__")' 2>/dev/null && break
    sleep 0.5
  done
  local status=0
  docker run --label "audioreap-e2e=$RUN" --name "$3-browser" --network "container:$3" \
    -e "PART=$2" -e "SHOTS=${SHOTS:+/shots}" "$browser_image" \
    sh -c "mkdir -p /shots && exec timeout 240 node $1.js" 2>&1 || status=$?
  [ -z "$SHOTS" ] || { mkdir -p "$SHOTS"; docker cp "$3-browser:/shots/." "$SHOTS" >/dev/null; }
  docker rm -f "$3-browser" "$3" >/dev/null 2>&1 || true
  return $status
}

run_suite() {
  local suite="${1%%:*}" part="" name="$RUN-${1/:/-}" out
  [[ "$1" == *:* ]] && part="${1#*:}"
  if out=$(attempt "$suite" "$part" "$name"); then
    echo "passed  $1 ($(grep -c '^ok' <<<"$out") checks)"
    return
  fi
  echo "$1 failed, trying once more:"$'\n'"$(grep -v '^ok' <<<"$out")"
  if out=$(attempt "$suite" "$part" "$name-again"); then
    echo "passed  $1 on the second try"
    return
  fi
  echo "FAILED  $1:"$'\n'"$(grep -v '^ok' <<<"$out")"
  return 1
}
export -f attempt run_suite

# xargs answers 123 when any of them failed, and still runs the others.
printf '%s\n' "${suites[@]}" | xargs -P "${JOBS:-3}" -I{} bash -c 'run_suite "$1"' _ {}
echo "All browser tests passed."
