#!/usr/bin/env bash
# SPDX-License-Identifier: AGPL-3.0-only
# End-to-end tests for eldr-llm-proxy. Run on the host as the account that runs the proxy. Tests run strictly one after another
# (the upstream model is shared). Prints PASS/FAIL per check; exit status 0 only if all pass.
set -u

BASE="http://127.0.0.1:18899"
MODEL="${MODEL:-local-model}"   # must match the proxy's MODEL
KEY_FILE="$HOME/.config/eldr-llm-proxy/spark.key"
TOKEN_FILE="$HOME/.config/eldr-llm-proxy/sandbox.token"
UNIT="eldr-llm-proxy"

WORK="$(mktemp -d)"
trap 'rm -rf "$WORK"' EXIT
HDR="$WORK/auth.hdr"   # "Authorization: Bearer <token>", written under umask 077, removed on exit
( umask 077; { printf 'Authorization: Bearer '; tr -d '\n' < "$TOKEN_FILE"; printf '\n'; } > "$HDR" )

TOTAL=0
FAILS=0
pass() { TOTAL=$((TOTAL + 1)); printf 'PASS  %s\n' "$1"; }
fail() { TOTAL=$((TOTAL + 1)); FAILS=$((FAILS + 1)); printf 'FAIL  %s\n' "$1"; }

# ---- 1. no auth -> 401
c=$(curl -s -o /dev/null -w '%{http_code}' -m 20 "$BASE/v1/models")
if [ "$c" = 401 ]; then pass "1 no auth on GET /v1/models -> 401 (got $c)"; else fail "1 no auth on GET /v1/models expected 401, got $c"; fi

# ---- 2. wrong token -> 401
c=$(curl -s -o /dev/null -w '%{http_code}' -m 20 -H "Authorization: Bearer wrong-token" "$BASE/v1/models")
if [ "$c" = 401 ]; then pass "2 wrong token on GET /v1/models -> 401 (got $c)"; else fail "2 wrong token expected 401, got $c"; fi

# ---- 3. correct token -> 200 and model listed
OUT3="$WORK/models.json"
c=$(curl -s -o "$OUT3" -w '%{http_code}' -m 20 -H "@$HDR" "$BASE/v1/models")
if [ "$c" = 200 ] && python3 -I -c 'import json,sys; d=json.load(open(sys.argv[1])); sys.exit(0 if any(m.get("id")==sys.argv[2] for m in d["data"]) else 1)' "$OUT3" "$MODEL"; then
  pass "3 correct token on GET /v1/models -> 200 and lists $MODEL (got $c)"
else
  fail "3 correct token on GET /v1/models expected 200 with model id, got $c"
fi

# ---- 4. other routes -> 404
c=$(curl -s -o /dev/null -w '%{http_code}' -m 20 -H "@$HDR" "$BASE/health")
if [ "$c" = 404 ]; then pass "4a GET /health with token -> 404 (got $c)"; else fail "4a GET /health expected 404, got $c"; fi
c=$(curl -s -o /dev/null -w '%{http_code}' -m 20 -H "@$HDR" -H 'Content-Type: application/json' -d '{}' "$BASE/v1/completions")
if [ "$c" = 404 ]; then pass "4b POST /v1/completions with token -> 404 (got $c)"; else fail "4b POST /v1/completions expected 404, got $c"; fi
c=$(curl -s -o /dev/null -w '%{http_code}' -m 20 -H "@$HDR" "$BASE/v1/models?x=1")
if [ "$c" = 404 ]; then pass "4c GET /v1/models?x=1 with token -> 404 (got $c)"; else fail "4c GET /v1/models?x=1 expected 404, got $c"; fi

# ---- 5. non-streaming chat -> 200, choices[0].message present, model overridden
REQ5="$WORK/req5.json"
cat > "$REQ5" <<'JSON'
{"model":"gpt-4","messages":[{"role":"user","content":"Reply with the single word: pong"}],"max_tokens":16}
JSON
OUT5="$WORK/chat5.json"
c=$(curl -s -o "$OUT5" -w '%{http_code}' -m 300 -H "@$HDR" -H 'Content-Type: application/json' --data-binary "@$REQ5" "$BASE/v1/chat/completions")
if [ "$c" = 200 ] && python3 -I -c 'import json,sys; d=json.load(open(sys.argv[1])); m=d["choices"][0]["message"]; print("content[:80]=%r finish_reason=%r" % ((m.get("content") or "")[:80], d["choices"][0].get("finish_reason")))' "$OUT5"; then
  pass "5 non-streaming chat with model=gpt-4 -> 200 with choices[0].message (got $c)"
else
  fail "5 non-streaming chat expected 200 with choices[0].message, got $c"
fi

# ---- 6. streaming chat -> SSE lines, ends with data: [DONE]
REQ6="$WORK/req6.json"
cat > "$REQ6" <<'JSON'
{"model":"gpt-4","messages":[{"role":"user","content":"Reply with the single word: pong"}],"max_tokens":16,"stream":true}
JSON
OUT6="$WORK/chat6.sse"
c=$(curl -s -N -o "$OUT6" -w '%{http_code}' -m 300 -H "@$HDR" -H 'Content-Type: application/json' --data-binary "@$REQ6" "$BASE/v1/chat/completions")
last=$(tr -d '\r' < "$OUT6" | grep -v '^[[:space:]]*$' | tail -n 1)
ndata=$(grep -c '^data: ' "$OUT6")
if [ "$c" = 200 ] && [ "$ndata" -ge 1 ] && [ "$last" = 'data: [DONE]' ]; then
  pass "6 streaming chat -> 200, $ndata data: lines, last line is data: [DONE]"
else
  fail "6 streaming chat: status=$c data_lines=$ndata last_line=$(printf '%s' "$last" | cut -c1-80)"
fi

# ---- 7. tool call -> tool_calls[0].function.name == get_time
REQ7="$WORK/req7.json"
cat > "$REQ7" <<'JSON'
{"messages":[{"role":"user","content":"Call the get_time tool now."}],
 "tools":[{"type":"function","function":{"name":"get_time","description":"Get the current time","parameters":{"type":"object","properties":{},"required":[]}}}],
 "max_tokens":256}
JSON
OUT7="$WORK/chat7.json"
c=$(curl -s -o "$OUT7" -w '%{http_code}' -m 300 -H "@$HDR" -H 'Content-Type: application/json' --data-binary "@$REQ7" "$BASE/v1/chat/completions")
if [ "$c" = 200 ] && python3 -I -c '
import json, sys
d = json.load(open(sys.argv[1])); ch = d["choices"][0]; msg = ch.get("message") or {}
tc = msg.get("tool_calls") or []
if tc and tc[0].get("function", {}).get("name") == "get_time":
    print("tool_calls[0].function.name=get_time"); sys.exit(0)
print("model answered in text: finish_reason=%r content[:200]=%r" % (ch.get("finish_reason"), (msg.get("content") or "")[:200]))
sys.exit(1)' "$OUT7"; then
  pass "7 tool call -> tool_calls[0].function.name == get_time (got $c)"
else
  fail "7 tool call did not produce get_time tool_calls (status $c); see detail above (model behaviour, not proxy)"
fi

# ---- 8. 3 MB body -> 413
BIG="$WORK/big.json"
python3 -I -c 'import sys; sys.stdout.write("{\"messages\":\"" + "a" * 3000000 + "\"}")' > "$BIG"
c=$(curl -s -o /dev/null -w '%{http_code}' -m 60 -H "@$HDR" -H 'Content-Type: application/json' --data-binary "@$BIG" "$BASE/v1/chat/completions")
if [ "$c" = 413 ]; then pass "8 3 MB body -> 413 (got $c)"; else fail "8 3 MB body expected 413, got $c"; fi

# ---- 9. secrets never appear in the unit's journal
for f in "$KEY_FILE" "$TOKEN_FILE"; do
  n=$(journalctl --user -u "$UNIT" --no-pager | grep -c -F -f "$f")
  if [ "$n" = 0 ]; then pass "9 journal has 0 lines matching $(basename "$f")"; else fail "9 journal has $n lines matching $(basename "$f")"; fi
done

# ---- 10. not reachable on the LAN address (optional: set LAN_ADDR to this host's LAN IP)
if [ -n "${LAN_ADDR:-}" ]; then
  curl -s -m 3 "http://${LAN_ADDR}:18899/v1/models" >/dev/null 2>&1
  rc=$?
  if [ "$rc" = 7 ]; then pass "10 LAN address ${LAN_ADDR}:18899 refused (curl exit $rc)"; else fail "10 LAN address check expected connection refused (curl exit 7), got exit $rc"; fi
else
  echo "SKIP  10 LAN address check (set LAN_ADDR to run it)"
fi

echo "RESULT: $((TOTAL - FAILS))/$TOTAL passed"
[ "$FAILS" -eq 0 ]
