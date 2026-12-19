"""Measure one build under identical load: python scripts/verify.py <before|after>

Runs two k6 scenarios (normal evening, then a payment brownout) against the
stack that is currently running and writes docs/evidence/<label>.json.
Needs about 3 minutes. Standard library only.
"""
import base64
import json
import os
import pathlib
import subprocess
import sys
import time
import urllib.parse
import urllib.request

ROOT = pathlib.Path(__file__).resolve().parent.parent
LABEL = sys.argv[1] if len(sys.argv) == 2 else ""
if LABEL not in ("before", "after"):
    sys.exit(__doc__)
COMPOSE = ["docker", "compose", "-f", "docker-compose.yml"]
if LABEL == "before":
    COMPOSE += ["-f", "docker-compose.baseline.yml"]
COMPOSE += ["--profile", "profiling", "--profile", "loadtest"]
AUTH = base64.b64encode(f"admin:{os.getenv('GRAFANA_ADMIN_PASSWORD', 'admin')}".encode()).decode()
CALLS = "traces_span_metrics_calls_total"


def grafana(path, body=None):
    request = urllib.request.Request("http://localhost:3000" + path, data=body and json.dumps(body).encode(),
                                     headers={"Authorization": "Basic " + AUTH, "Content-Type": "application/json"})
    return json.load(urllib.request.urlopen(request, timeout=20))


def prom(query):
    result = grafana("/api/datasources/proxy/uid/prometheus/api/v1/query?" + urllib.parse.urlencode({"query": query}))
    result = result["data"]["result"]
    return float(result[0]["value"][1]) if result else 0.0


COUNTERS = {
    "orders": f'sum({CALLS}{{service_name="checkoutservice",span_kind="SPAN_KIND_SERVER"}})',
    "payment_calls": f'sum({CALLS}{{service_name="checkoutservice",span_kind="SPAN_KIND_CLIENT",span_name="hipstershop.PaymentService/Charge"}})',
    "catalog_calls": f'sum({CALLS}{{service_name="productcatalogservice",span_kind="SPAN_KIND_SERVER"}})',
    "audited_wrong": 'sum(localkart_audit_orders_total{result=~"overcharged|undercharged"})',
    "audited_correct": 'sum(localkart_audit_orders_total{result="correct"})',
    "catalog_memory": 'max(container_memory_usage_total_bytes{compose_service="productcatalogservice"})',
}


def compose(*args, **env):
    subprocess.run([*COMPOSE, *args], cwd=ROOT, check=True, env={**os.environ, **env},
                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def scenario(name, failure_rate, duration):
    compose("up", "-d", "--no-deps", "paymentservice", PAYMENT_FAILURE_RATE=failure_rate)
    time.sleep(22)  # let earlier spans flush before taking the first snapshot
    testid = LABEL if name == "normal" else f"{LABEL}-{name}"
    grafana("/api/annotations", {"text": f"k6 {testid}", "tags": ["change"], "time": int(time.time() * 1000)})
    start = {k: prom(q) for k, q in COUNTERS.items()}
    # k6 exits 99 when a threshold fails, which is expected for the faulty build
    code = subprocess.run([*COMPOSE, "run", "--no-deps", "--rm", "-T", "k6"], cwd=ROOT, stdout=subprocess.DEVNULL,
                          stderr=subprocess.DEVNULL, env={**os.environ, "TESTID": testid, "DURATION": duration}).returncode
    if code not in (0, 99):
        sys.exit(f"k6 failed with exit code {code}")
    time.sleep(37)  # batch 5s + span metrics flush 15s + scrape 15s
    delta = {k: prom(q) - start[k] for k, q in COUNTERS.items()}
    k6 = json.loads((ROOT / "k6/results" / f"{testid}.json").read_text())
    return {
        "payment_failure_rate": float(failure_rate), "k6_orders": k6["orders"],
        "checkout_p50_ms": round(k6["checkout_ms"]["med"], 1), "checkout_p95_ms": round(k6["checkout_ms"]["p(95)"], 1),
        "checkout_p99_ms": round(k6["checkout_ms"]["p(99)"], 1),
        "order_success": round(k6["order_success_rate"], 4), "slo_thresholds_passed": code == 0,
        "payment_calls_per_order": round(delta["payment_calls"] / max(delta["orders"], 1), 2),
        "audits_wrong_amount": round(delta["audited_wrong"]), "audits_correct": round(delta["audited_correct"]),
        "catalog_memory_growth_mib": round(delta["catalog_memory"] / 2**20, 1),
        "catalog_calls": round(delta["catalog_calls"]),
    }


report = {"build": LABEL, "measured_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())}
try:
    report["normal"] = scenario("normal", "0.12", "45s")
    report["brownout"] = scenario("brownout", "0.9", "30s")
finally:
    compose("up", "-d", "--no-deps", "paymentservice", PAYMENT_FAILURE_RATE="0.12")
out = ROOT / "docs/evidence" / f"{LABEL}.json"
out.parent.mkdir(parents=True, exist_ok=True)
out.write_text(json.dumps(report, indent=2) + "\n")
print(json.dumps(report, indent=2))
