#!/bin/sh
# Все тесты в пять потоков, у каждого своя база: sh scripts/test.sh
cd "$(dirname "$0")/.." || exit 1
out=$(mktemp -d); i=0; pids=""
ls -S tests/test_*.py | awk -v d="$out" '{print > (d "/g" (NR % 5))}'
for g in "$out"/g*; do
  i=$((i + 1))
  # shellcheck disable=SC2046
  BW_TEST_DB="_$i" uv run pytest -q -p no:cacheprovider $(cat "$g") > "$out/log$i" 2>&1 &
  pids="$pids $!"
done
rc=0; for p in $pids; do wait "$p" || rc=1; done
for l in "$out"/log*; do [ $rc -eq 0 ] && tail -1 "$l" || { grep -E "^(FAILED|ERROR|E  )|Error|passed|failed" "$l" | head -60; }; done
exit $rc
