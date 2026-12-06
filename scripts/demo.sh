#!/usr/bin/env bash
# Demo walkthrough for the Archive Volume Page Locator.
#
# Usage:
#   docker compose up --build          # in another terminal, wait for /health
#   ./scripts/demo.sh                  # defaults to http://localhost:8000
#   BASE=http://127.0.0.1:8000 ./scripts/demo.sh
#
# The same requests can be clicked through in Swagger UI at $BASE/docs.
# The script is intended for a fresh stack (volume names A/B/C are fixed,
# matching the /docs example).
set -euo pipefail

BASE="${BASE:-http://localhost:8000}"
CURL=(curl -sS -H "Content-Type: application/json")

echo "== waiting for $BASE/health =="
for i in $(seq 1 60); do
  if "${CURL[@]}" "$BASE/health" | grep -q '"status":"ok"'; then
    echo "health OK"; break
  fi
  sleep 1
done

echo; echo "== 1. register two current volumes A (10 pages) and B (10 pages) =="
"${CURL[@]}" -X POST "$BASE/volumes" \
  -d '{"volume_no":"A","page_count":10}' | python3 -m json.tool
"${CURL[@]}" -X POST "$BASE/volumes" \
  -d '{"volume_no":"B","page_count":10}' | python3 -m json.tool

echo; echo "== 2. split A around B and interleave into new volume C (20 pages) =="
"${CURL[@]}" -X POST "$BASE/rebuilds" -d '{
  "new_volume_no": "C",
  "pieces": [
    {"volume_no": "A", "start": 6, "end": 10},
    {"volume_no": "B", "start": 1, "end": 10},
    {"volume_no": "A", "start": 1, "end": 5}
  ]
}' | python3 -m json.tool

echo; echo "== 3. look up old volume A pages 1..10 (original order) =="
echo "expect: A 1-5 -> C 16-20 ; A 6-10 -> C 1-5"
"${CURL[@]}" "$BASE/volumes/A/pages?start=1&end=10" | python3 -m json.tool

echo; echo "== 4. look up old volume B pages 1..10 =="
echo "expect: B 1-10 -> C 6-15"
"${CURL[@]}" "$BASE/volumes/B/pages?start=1&end=10" | python3 -m json.tool

echo; echo "== 5. audit: rebuild #1 piece mapping and A history =="
"${CURL[@]}" "$BASE/rebuilds/1" | python3 -m json.tool
"${CURL[@]}" "$BASE/volumes/A/history" | python3 -m json.tool

echo; echo "== 6. conflict demo: A is no longer current -> 409, batch rolled back =="
"${CURL[@]}" -w '\nHTTP %{http_code}\n' -X POST "$BASE/rebuilds" -d '{
  "new_volume_no": "SHOULD_FAIL",
  "pieces": [{"volume_no": "A", "start": 1, "end": 10}]
}'

echo; echo "Demo finished. Open $BASE/docs for interactive Try-it-out."
