#!/usr/bin/env bash
set -euo pipefail

API="${API_URL:-http://localhost:8000}"
SINK="${SINK_URL:-http://localhost:9000}"
PROM="${PROM_URL:-http://localhost:9090}"
TOXI="${TOXI_URL:-http://localhost:8474}"

fail() {
  echo "FAIL: $*" >&2
  exit 1
}

echo "1/6 API health"
curl -fsS "$API/healthz" | grep -q '"ok":true' || fail "api healthz"
echo "   ok"

echo "2/6 products"
curl -fsS "$API/products" | python3 -c 'import json,sys; d=json.load(sys.stdin); assert len(d)>0; print(f"   {len(d)} products")'

echo "3/6 checkout"
curl -fsS -X POST "$API/checkout" \
  -H 'content-type: application/json' \
  -d '{"product_id": 1, "qty": 1}' \
  | python3 -c 'import json,sys; d=json.load(sys.stdin); assert d.get("status")=="queued"; print("   order", d["order_id"], "queued")'

echo "4/6 sink"
curl -fsS "$SINK/healthz" | grep -q '"ok":true' || fail "sink healthz"
echo "   ok"

echo "5/6 Prometheus targets"
curl -fsS "$PROM/api/v1/targets" | python3 -c '
import json, sys
d = json.load(sys.stdin)
targets = d["data"]["activeTargets"]
bad = [a for a in targets if a["health"] != "up"]
if bad:
    for a in bad:
        print("   DOWN:", a["labels"].get("job"), a.get("lastError", ""))
    sys.exit(1)
print("  ", len(targets), "targets up")
'

echo "6/6 Toxiproxy proxy"
curl -fsS "$TOXI/proxies/redis" | python3 -c 'import json,sys; d=json.load(sys.stdin); assert d["enabled"]; print("   redis proxy enabled")'

echo "OK: стенд отвечает, метрики собираются, алерты могут доставляться."
