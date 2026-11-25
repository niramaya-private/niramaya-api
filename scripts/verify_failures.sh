#!/usr/bin/env bash
# Phase 1 failure-mode checks against the local compose stack. Run from the niramaya-api folder on the host.
set -u
B=${BASE:-http://localhost:8000}
pass=0; fail=0
chk() { if [ "$2" = "$3" ]; then echo "  ok   $1"; pass=$((pass+1)); else echo "  FAIL $1 (got '$2', want '$3')"; fail=$((fail+1)); fi; }
code() { curl -s -o /dev/null -w '%{http_code}' "$@"; }
field() { python3 -c "import sys,json; d=json.load(sys.stdin); print(eval(sys.argv[1]))" "$1"; }
wait_ready() { for i in $(seq 1 40); do [ "$(code $B/api/health/ready)" = 200 ] && return 0; sleep 2; done; return 1; }

echo "neo4j down"
docker compose stop neo4j >/dev/null
chk "ready is 503 when neo4j is down" "$(code $B/api/health/ready)" 503
chk "ready names the failing dependency" "$(curl -s $B/api/health/ready | field "d['error']['details']")" "['neo4j']"
chk "live stays 200" "$(code $B/api/health/live)" 200
chk "auth still works without neo4j" "$(code -X POST $B/api/auth/otp/request -H 'content-type: application/json' -d '{"identifier":"outage.neo@example.com"}')" 200
docker compose start neo4j >/dev/null
for i in $(seq 1 40); do [ "$(code $B/api/health/ready)" = 200 ] && break; sleep 3; done
chk "ready recovers after neo4j returns" "$(code $B/api/health/ready)" 200

echo "postgres down"
docker compose stop postgres >/dev/null
chk "live stays 200" "$(code $B/api/health/live)" 200
chk "ready is 503" "$(code $B/api/health/ready)" 503
r=$(curl -s -X POST $B/api/auth/otp/request -H 'content-type: application/json' -d '{"identifier":"outage.pg@example.com"}')
chk "db-backed route gives DEPENDENCY_UNAVAILABLE not a stack trace" "$(echo "$r" | field "d['error']['code']")" DEPENDENCY_UNAVAILABLE
chk "that response is 503" "$(code -X POST $B/api/auth/otp/request -H 'content-type: application/json' -d '{"identifier":"outage.pg@example.com"}')" 503
chk "validation still works without db" "$(code -X POST $B/api/auth/otp/request -H 'content-type: application/json' -d '{}')" 422
chk "error still carries request id" "$(echo "$r" | field "bool(d['meta']['request_id'])")" True
docker compose start postgres >/dev/null
wait_ready
chk "everything recovers after postgres returns" "$(code $B/api/health/ready)" 200
chk "auth works again" "$(code -X POST $B/api/auth/otp/request -H 'content-type: application/json' -d '{"identifier":"outage.after@example.com"}')" 200

echo "unhandled exception"
out=$(docker compose exec -T api python - <<'PY'
import asyncio, httpx
from app.main import app
@app.get("/api/_boom")
async def boom():
    raise RuntimeError("secret internal detail")
async def go():
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app, raise_app_exceptions=False), base_url="http://t") as c:
        r = await c.get("/api/_boom")
        print(r.status_code, r.json()["error"]["code"], "secret" in r.text, bool(r.headers.get("x-request-id")))
asyncio.run(go())
PY
)
out=$(echo "$out" | tail -1)
chk "unhandled error is 500 INTERNAL_ERROR, no leak, has request id" "$out" "500 INTERNAL_ERROR False True"


echo "phase 2: neo4j down"
docker compose stop neo4j >/dev/null
out=$(docker compose exec -T api python -m scripts.fail_probe neo4j 2>&1 | grep -E '^(write|graph|reads)')
chk "writes still succeed" "$(echo "$out" | grep write_with | cut -d' ' -f2)" 201
chk "graph route is 503 GRAPH_UNAVAILABLE" "$(echo "$out" | grep graph_when | cut -d' ' -f2-)" "503 GRAPH_UNAVAILABLE"
chk "reads still work" "$(echo "$out" | grep reads_still | cut -d' ' -f2)" 200
docker compose start neo4j >/dev/null
for i in $(seq 1 40); do [ "$(code $B/api/health/ready)" = 200 ] && break; sleep 3; done

echo "phase 2: storage down"
docker compose stop s3 >/dev/null
out=$(docker compose exec -T api python -m scripts.fail_probe s3 2>&1 | grep -E '^(upload|documents|other)')
chk "upload is 503 STORAGE_UNAVAILABLE" "$(echo "$out" | grep upload_with | cut -d' ' -f2-)" "503 STORAGE_UNAVAILABLE"
chk "no half-created document left behind" "$(echo "$out" | grep documents_left | cut -d' ' -f2)" 0
chk "other routes unaffected" "$(echo "$out" | grep other_routes | cut -d' ' -f2)" 200
docker compose start s3 >/dev/null
for i in $(seq 1 40); do [ "$(code $B/api/health/ready)" = 200 ] && break; sleep 3; done
chk "ready recovers after storage returns" "$(code $B/api/health/ready)" 200

echo; echo "$pass passed, $fail failed"; [ $fail -eq 0 ]
