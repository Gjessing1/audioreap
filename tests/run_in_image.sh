#!/usr/bin/env bash
# The half of scripts/unit-tests.sh that runs in the container: one process per
# integration test, because those share neither a database nor a cache, and one for the rest.
one() {
  local dir out status=0 name
  dir=$(mktemp -d)
  for name in cache staging tmp_acquire music data; do
    mkdir "$dir/$name"
    export "AUDIOREAP_${name^^}_DIR=$dir/$name"
  done
  out=$(timeout 300 python -m pytest $1 -q --no-header -p no:cacheprovider -p tests.offline_plugin 2>&1) || status=$?
  if [ "$status" -eq 0 ]; then
    echo "passed  $1: $(tail -n 1 <<<"$out")"
  else
    printf 'FAILED  %s (%s):\n%s\n' "$1" "$status" "$out"
    return 1
  fi
}
export -f one
[ $# -gt 0 ] || set -- "tests/unit tests/contract" tests/integration/test_*.py
printf '%s\n' "$@" | xargs -P "${JOBS:-3}" -I{} bash -c 'one "$1"' _ {}
