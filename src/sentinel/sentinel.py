"""LocalKart Sentinel: order-truth auditor + automatic first-responder.

Three jobs, standard library only:

1. Mystery shopper  Places a real order every AUDIT_INTERVAL seconds with a
   trace ID it chose itself, then compares the total shown to the customer with
   the amount paymentservice logged as charged for that same trace. It knows
   nothing about the planted faults, so it catches any silent pricing bug.
2. Charge ledger    Joins Loki logs by trace_id for ALL traffic and counts
   customers who were charged but never got an order.
3. First responder  Receives Grafana alert webhooks, walks failing / slow Tempo
   traces to the deepest culprit span, pulls the matching logs, measures the
   blast radius and writes the verdict back to Grafana as an annotation.

GET /          incident board          GET /triage   run triage now (JSON)
GET /metrics   Prometheus metrics      POST /alert   Grafana webhook
"""

import base64
import html
import http.cookiejar
import json
import logging
import os
import random
import re
import secrets
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from collections import Counter, OrderedDict, deque
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

FRONTEND = os.getenv("FRONTEND_URL", "http://frontend:8080")
LOKI = os.getenv("LOKI_URL", "http://loki:3100")
TEMPO = os.getenv("TEMPO_URL", "http://tempo:3200")
PROM = os.getenv("PROMETHEUS_URL", "http://prometheus:9090")
GRAFANA = os.getenv("GRAFANA_URL", "http://grafana:3000")
GRAFANA_PUBLIC = os.getenv("GRAFANA_PUBLIC_URL", "http://localhost:3000")
GRAFANA_AUTH = os.getenv("GRAFANA_USER", "admin") + ":" + os.getenv("GRAFANA_PASSWORD", "admin")
AUDIT_INTERVAL = float(os.getenv("AUDIT_INTERVAL", "15"))
LEDGER_INTERVAL = 10
SETTLE_SECONDS = 12  # log shipping delay before an order's ledger is judged

PRODUCTS = ("0PUK6V6EV0", "1YMWWN1N4O", "2ZYFJ3GM2N", "66VCHSJNUP", "6E92ZMYYFZ",
            "9SIQT8TOJO", "L9ECAV7KIM", "LS4PSXUNUM", "OLJCESPC7Z")
RESULTS = ("correct", "overcharged", "undercharged", "charged_no_order", "order_failed", "unverified")

logging.basicConfig(level=logging.INFO, format="%(message)s")


def log(message, severity="info", **fields):
    logging.info(json.dumps({"severity": severity, "message": message, **fields}))


# --------------------------------------------------------------- metrics
class Metrics:
    def __init__(self):
        self._lock = threading.Lock()
        self._values = OrderedDict()

    def add(self, name, value=1.0, **labels):
        key = (name, tuple(sorted(labels.items())))
        with self._lock:
            self._values[key] = self._values.get(key, 0.0) + value

    def set(self, name, value, **labels):
        with self._lock:
            self._values[(name, tuple(sorted(labels.items())))] = value

    def get(self, name, **labels):
        with self._lock:
            return self._values.get((name, tuple(sorted(labels.items()))), 0.0)

    def render(self):
        lines, seen = [], set()
        with self._lock:
            items = sorted(self._values.items())
        for (name, labels), value in items:
            if name not in seen:
                seen.add(name)
                lines.append(f"# TYPE {name} {'counter' if name.endswith('_total') else 'gauge'}")
            text = ",".join(f'{k}="{v}"' for k, v in labels)
            lines.append(f"{name}{{{text}}} {value}" if text else f"{name} {value}")
        return "\n".join(lines) + "\n"


METRICS = Metrics()
LAST_MISCHARGE = {}  # most recent audited order with a wrong amount
# Export zeros up front: increase() cannot see a counter's first-ever sample.
for _result in RESULTS:
    METRICS.add("localkart_audit_orders_total", 0, result=_result)
for _name in ("localkart_audit_mischarged_rupees_total", "localkart_ledger_charges_total",
              "localkart_ledger_charged_no_order_total", "localkart_ledger_charged_no_order_rupees_total",
              "localkart_ledger_duplicate_charges_total", "localkart_alert_notifications_total",
              "localkart_alerts_received_total"):
    METRICS.add(_name, 0)


# --------------------------------------------------------------- backends
def get_json(url, params=None, timeout=10):
    if params:
        url += "?" + urllib.parse.urlencode(params)
    request = urllib.request.Request(url, headers={"Accept": "application/json"})
    with urllib.request.urlopen(request, timeout=timeout) as response:
        return json.load(response)


def loki_lines(query, seconds, limit=2000):
    """Return [(unix_seconds, parsed_json_line)] newest last."""
    now = time.time()
    data = get_json(f"{LOKI}/loki/api/v1/query_range", {
        "query": query, "limit": limit, "direction": "backward",
        "start": int((now - seconds) * 1e9), "end": int(now * 1e9)})
    rows = []
    for stream in data["data"]["result"]:
        for stamp, line in stream["values"]:
            try:
                parsed = json.loads(line)
            except ValueError:
                parsed = {"message": line}
            if isinstance(parsed, dict):
                parsed.setdefault("service", stream["stream"].get("service_name", "?"))
                rows.append((int(stamp) / 1e9, parsed))
    return sorted(rows, key=lambda row: row[0])


def prom_value(query):
    try:
        result = get_json(f"{PROM}/api/v1/query", {"query": query})["data"]["result"]
        value = float(result[0]["value"][1]) if result else None
        return None if value is None or value != value else value
    except (OSError, ValueError, KeyError):
        return None


# --------------------------------------------------------------- money
CHARGE = re.compile(r"Amount: ([A-Z]{3})(\d+)\.(\d+)")
TOTAL = re.compile(r"Total Paid\s*</div>\s*<div[^>]*>\s*[^\d<]*([\d,]+)\.(\d{2})", re.S)


def charged_paise(message):
    """paymentservice logs '<units>.<nanos>' with nanos NOT zero-padded, so
    INR5.40000000 means 5.04, not 5.40. Parse both halves as integers."""
    match = CHARGE.search(message or "")
    return int(match[2]) * 100 + int(match[3]) // 10_000_000 if match else None


def displayed_paise(page):
    match = TOTAL.search(page or "")
    return int(match[1].replace(",", "")) * 100 + int(match[2]) if match else None


def classify(status, shown, charged):
    if status is None:
        return "unverified"
    if status != 200:
        return "charged_no_order" if charged else "order_failed"
    if shown is None or not charged:
        return "unverified"
    total = sum(charged)
    if total > shown:
        return "overcharged"
    return "undercharged" if total < shown else "correct"


# --------------------------------------------------------------- 1. mystery shopper
def place_order():
    opener = urllib.request.build_opener(
        urllib.request.HTTPCookieProcessor(http.cookiejar.CookieJar()))
    trace_id = secrets.token_hex(16)
    headers = {"User-Agent": "localkart-sentinel"}

    def call(path, form=None, extra=None):
        body = urllib.parse.urlencode(form).encode() if form else None
        request = urllib.request.Request(FRONTEND + path, data=body, headers={**headers, **(extra or {})})
        try:
            with opener.open(request, timeout=15) as response:
                return response.status, response.read().decode("utf-8", "replace")
        except urllib.error.HTTPError as error:
            return error.code, error.read().decode("utf-8", "replace")

    call("/cart", {"product_id": random.choice(PRODUCTS), "quantity": random.randint(1, 3)})
    status, page = call("/cart/checkout", {
        "email": "sentinel@example.com", "street_address": "1 Marine Drive",
        "zip_code": "400002", "city": "Mumbai", "state": "Maharashtra", "country": "India",
        "credit_card_number": "4111111111111111", "credit_card_expiration_month": 12,
        "credit_card_expiration_year": time.gmtime().tm_year + 2, "credit_card_cvv": "123",
    }, {"traceparent": f"00-{trace_id}-{secrets.token_hex(8)}-01"})
    return trace_id, status, displayed_paise(page)


def audit_once():
    started = time.time()
    try:
        trace_id, status, shown = place_order()
    except OSError as error:
        log("audit could not reach the storefront", "error", error=str(error))
        METRICS.add("localkart_audit_orders_total", result="order_failed")
        return
    charged = []
    deadline = time.time() + SETTLE_SECONDS
    while time.time() < deadline:
        time.sleep(3)
        rows = loki_lines(f'{{service_name="paymentservice"}} |= "{trace_id}" |= "Transaction processed"',
                          time.time() - started + 5)
        charged = [p for p in (charged_paise(row.get("message")) for _, row in rows) if p is not None]
        if charged:
            break
    result = classify(status, shown, charged)
    METRICS.add("localkart_audit_orders_total", result=result)
    delta = (sum(charged) - (shown or 0)) / 100 if result in ("overcharged", "undercharged") else 0
    if delta:
        METRICS.add("localkart_audit_mischarged_rupees_total", abs(delta))
        LAST_MISCHARGE.update(at=time.time(), result=result, trace_id=trace_id,
                              shown_rupees=shown / 100, charged_rupees=sum(charged) / 100)
    log("order audit", "info" if result == "correct" else "error", audit_result=result,
        trace_id=trace_id, http_status=status, shown_rupees=shown and shown / 100,
        charged_rupees=sum(charged) / 100, delta_rupees=delta)


# --------------------------------------------------------------- 2. charge ledger
class Ledger:
    """Every successful charge must have a matching 'order placed' log."""

    def __init__(self):
        self.started = time.time()
        self.judged = OrderedDict()

    def reconcile(self, charges, placed, now):
        """charges: [(ts, trace_id, paise)], placed: set of trace ids.
        Returns trace ids newly found to be charged without an order."""
        by_trace = OrderedDict()
        for stamp, trace_id, paise in charges:
            by_trace.setdefault(trace_id, []).append((stamp, paise))
        orphans = []
        for trace_id, entries in by_trace.items():
            first = entries[0][0]
            if trace_id in self.judged or first < self.started or now - first < SETTLE_SECONDS:
                continue
            self.judged[trace_id] = True
            METRICS.add("localkart_ledger_charges_total", len(entries))
            if len(entries) > 1:
                METRICS.add("localkart_ledger_duplicate_charges_total", len(entries) - 1)
            if trace_id not in placed:
                METRICS.add("localkart_ledger_charged_no_order_total")
                METRICS.add("localkart_ledger_charged_no_order_rupees_total", sum(p for _, p in entries) / 100)
                orphans.append(trace_id)
        while len(self.judged) > 20_000:
            self.judged.popitem(last=False)
        return orphans

    def poll(self):
        window = 60
        charges = [(stamp, row["trace_id"], charged_paise(row.get("message")) or 0)
                   for stamp, row in loki_lines('{service_name="paymentservice"} |= "Transaction processed"', window, 5000)
                   if row.get("trace_id")]
        placed = {row.get("trace_id") for _, row in
                  loki_lines('{service_name="checkoutservice"} |= "order placed successfully"', window + 5, 5000)}
        for trace_id in self.reconcile(charges, placed, time.time()):
            log("customer charged but no order was created", "error",
                ledger_result="charged_no_order", trace_id=trace_id)


# --------------------------------------------------------------- 3. first responder
def parse_trace(data):
    spans = []
    for batch in data.get("batches") or data.get("resourceSpans") or []:
        service = next((a["value"].get("stringValue") for a in batch["resource"]["attributes"]
                        if a["key"] == "service.name"), "?")
        for scope in batch.get("scopeSpans", []):
            for span in scope.get("spans", []):
                start, end = int(span["startTimeUnixNano"]), int(span["endTimeUnixNano"])
                spans.append({
                    "id": span["spanId"], "parent": span.get("parentSpanId"), "service": service,
                    "name": span["name"], "start": start, "ms": (end - start) / 1e6,
                    "error": (span.get("status") or {}).get("code") in (2, "STATUS_CODE_ERROR"),
                    "message": (span.get("status") or {}).get("message", "")})
    return spans


def failure_origin(spans):
    """Walk down from the failed root, always into the LAST failing child.
    An earlier failing sibling was retried or tolerated; the last one is what
    made the parent give up. Picking the deepest error instead would blame
    payment attempts that a retry had already recovered."""
    ids = {s["id"] for s in spans}
    failing = [s for s in spans if s["error"]]
    level = [s for s in failing if s["parent"] not in ids]
    origin = None
    while level:
        origin = max(level, key=lambda s: s["start"])
        level = [s for s in failing if s["parent"] == origin["id"]]
    return origin


def culprit(spans, mode):
    """errors: where the failure was born.
    latency: span with the most time not explained by its children."""
    if not spans:
        return None
    if mode == "errors":
        return failure_origin(spans)
    children = Counter()
    for span in spans:
        children[span["parent"]] += span["ms"]
    return max(spans, key=lambda s: s["ms"] - children[s["id"]])


def investigate(mode, seconds=120, sample=8):
    query = '{span.journey="checkout" && status=error}' if mode == "errors" else \
            '{span.journey="checkout" && duration>250ms}'
    now = int(time.time())
    found = get_json(f"{TEMPO}/api/search", {"q": query, "limit": 100, "start": now - seconds, "end": now})
    # Newest first: older traces may belong to an incident that is already over.
    newest = sorted(found.get("traces") or [], key=lambda t: int(t["startTimeUnixNano"]), reverse=True)[:sample]
    votes, examples = Counter(), {}
    for hit in newest:
        try:
            spans = parse_trace(get_json(f"{TEMPO}/api/traces/{hit['traceID']}"))
        except OSError:
            continue
        guilty = culprit(spans, mode)
        if guilty:
            key = (guilty["service"], guilty["name"].replace("POST /", "").replace("grpc.", ""))
            votes[key] += 1
            examples.setdefault(key, (hit["traceID"], guilty))
    if not votes:
        return None
    (service, operation), count = votes.most_common(1)[0]
    trace_id, span = examples[(service, operation)]
    evidence = [f"{row['service']}: {row.get('message', '')}" for _, row in
                loki_lines('{service_name=~".+service|frontend"} |= "%s" |~ "(?i)warn|error"' % trace_id, seconds + 60, 20)]
    return {"mode": mode, "service": service, "operation": operation,
            "confidence": round(count / sum(votes.values()), 2), "traces_sampled": sum(votes.values()),
            "example_trace": trace_id, "span_ms": round(span["ms"], 1),
            "error": span["message"], "log_evidence": evidence[:5],
            "trace_url": explore_trace(trace_id)}


def explore_trace(trace_id):
    pane = {"t": {"datasource": "tempo", "queries": [{"refId": "A", "queryType": "traceql", "query": trace_id,
            "datasource": {"type": "tempo", "uid": "tempo"}}], "range": {"from": "now-1h", "to": "now"}}}
    return f"{GRAFANA_PUBLIC}/explore?schemaVersion=1&orgId=1&panes=" + urllib.parse.quote(json.dumps(pane))


def triage():
    findings = []
    for mode in ("errors", "latency"):
        try:
            finding = investigate(mode)
        except (OSError, ValueError, KeyError) as error:
            log("triage query failed", "error", mode=mode, error=str(error))
            continue
        if finding:
            findings.append(finding)
    leak = None
    try:
        rows = get_json(f"{PROM}/api/v1/query", {
            "query": "topk(1, localkart:memory_growth_bytes_per_second:10m{compose_service=~\".+service|frontend\"} > 10000)"})["data"]["result"]
        if rows:
            leak = {"service": rows[0]["metric"]["compose_service"],
                    "growth_mib_per_min": round(float(rows[0]["value"][1]) * 60 / 2**20, 2)}
    except (OSError, ValueError, KeyError):
        pass
    impact = {
        "checkout_error_ratio_1m": prom_value('slo:error_ratio:1m{slo="checkout_availability"}'),
        "checkouts_failed_5m": prom_value('sum(increase(traces_span_metrics_calls_total{journey="checkout",status_code="STATUS_CODE_ERROR"}[5m]))'),
        "charged_without_order_5m": prom_value("increase(localkart_ledger_charged_no_order_total[5m])"),
        "rupees_charged_without_order_5m": prom_value("increase(localkart_ledger_charged_no_order_rupees_total[5m])"),
        "retry_amplification": prom_value("localkart:payment_retry_amplification:2m"),
    }
    mischarge = None
    if LAST_MISCHARGE and time.time() - LAST_MISCHARGE["at"] < 300:
        mischarge = {k: v for k, v in LAST_MISCHARGE.items() if k != "at"}
        mischarge["trace_url"] = explore_trace(mischarge["trace_id"])
    return {"generated_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), "findings": findings,
            "mischarge": mischarge, "memory_growth": leak, "impact": {k: round(v, 3) for k, v in impact.items() if v is not None}}


def summarise(report):
    parts = []
    for f in report["findings"]:
        if f["mode"] == "errors":
            parts.append(f"ROOT CAUSE {f['service']} {f['operation']} failing: {f['error'] or 'error status'} "
                         f"({f['confidence']:.0%} of {f['traces_sampled']} failed checkouts)")
        else:
            parts.append(f"SLOWEST HOP {f['service']} {f['operation']} {f['span_ms']}ms")
    if report.get("mischarge"):
        parts.append("WRONG AMOUNT page said Rs {shown_rupees:.2f}, card was charged Rs {charged_rupees:.2f}, "
                     "trace {trace_id}".format(**report["mischarge"]))
    if report["memory_growth"]:
        parts.append("MEMORY GROWTH {service} +{growth_mib_per_min} MiB/min".format(**report["memory_growth"]))
    lost = report["impact"].get("rupees_charged_without_order_5m")
    if lost:
        parts.append(f"IMPACT Rs {lost:.0f} charged without an order in 5m")
    return " | ".join(parts) or "No failing or slow checkout traces in the last 2 minutes"


class Responder:
    def __init__(self):
        self.incidents = deque(maxlen=50)
        self.last_verdict = {}

    def annotate(self, text, tags):
        request = urllib.request.Request(
            f"{GRAFANA}/api/annotations", method="POST",
            data=json.dumps({"text": text, "tags": tags, "time": int(time.time() * 1000)}).encode(),
            headers={"Content-Type": "application/json",
                     "Authorization": "Basic " + base64.b64encode(GRAFANA_AUTH.encode()).decode()})
        try:
            urllib.request.urlopen(request, timeout=10).close()
        except OSError as error:
            log("could not write Grafana annotation", "error", error=str(error))

    def handle(self, payload):
        alerts = payload.get("alerts") or []
        firing = sorted({a["labels"].get("alertname", "?") for a in alerts if a.get("status") == "firing"})
        METRICS.add("localkart_alert_notifications_total")
        METRICS.add("localkart_alerts_received_total", len(alerts))
        incident = payload.get("groupLabels", {}).get("incident", "ungrouped")
        entry = {"received_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), "incident": incident,
                 "status": payload.get("status", "?"), "alerts": firing, "alert_count": len(alerts)}
        if payload.get("status") == "firing":
            entry["report"] = triage()
            entry["summary"] = summarise(entry["report"])
        else:
            entry["summary"] = "Resolved"
        self.incidents.appendleft(entry)
        # Grafana re-notifies whenever an alert joins or leaves the group. Only
        # mark the graphs when the verdict itself changed.
        verdict = (entry["status"], tuple((f["mode"], f["service"]) for f in entry.get("report", {}).get("findings", [])))
        if self.last_verdict.get(incident) == verdict:
            return
        self.last_verdict[incident] = verdict
        self.annotate(f"<b>{html.escape(incident)}: {entry['status']}</b><br>{html.escape(entry['summary'])}"
                      f"<br>{html.escape(', '.join(firing))}", ["sentinel", entry["status"], incident])
        log("incident " + entry["status"], "warning" if firing else "info",
            incident=incident, alerts=firing, summary=entry["summary"])


RESPONDER = Responder()


def page():
    rows = []
    for item in RESPONDER.incidents:
        links = "".join(f' <a href="{html.escape(f["trace_url"])}">{f["mode"]} trace</a>'
                        for f in item.get("report", {}).get("findings", []))
        rows.append("<tr class='%s'><td>%s<td>%s<td>%s<td>%s<td>%s%s</tr>" % (
            html.escape(item["status"]), item["received_at"], html.escape(item["incident"]),
            html.escape(item["status"]), html.escape(", ".join(item["alerts"])), html.escape(item["summary"]), links))
    body = "".join(rows) or "<tr><td colspan=5>No incidents since start.</tr>"
    return ("<!doctype html><meta charset=utf-8><meta http-equiv=refresh content=10><title>LocalKart Sentinel</title>"
            "<style>body{font:15px system-ui;margin:2rem;background:#111217;color:#d8d9da}td,th{padding:.5rem .8rem;"
            "text-align:left;vertical-align:top;border-bottom:1px solid #2c3235}a{color:#6e9fff}"
            ".firing td:nth-child(3){color:#ff7383}.resolved td:nth-child(3){color:#73bf69}</style>"
            "<h1>LocalKart Sentinel</h1><p>Automatic first response to Grafana alerts. "
            "<a href=/triage>Run triage now</a> · <a href=/metrics>metrics</a></p>"
            f"<table><tr><th>Time (UTC)<th>Incident<th>State<th>Alerts<th>Verdict</tr>{body}</table>")


class Handler(BaseHTTPRequestHandler):
    def reply(self, body, kind="application/json", status=200):
        data = body.encode()
        self.send_response(status)
        self.send_header("Content-Type", kind)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        if self.path == "/metrics":
            self.reply(METRICS.render(), "text/plain; version=0.0.4")
        elif self.path == "/triage":
            report = triage()
            self.reply(json.dumps({"summary": summarise(report), **report}, indent=2))
        elif self.path == "/incidents":
            self.reply(json.dumps(list(RESPONDER.incidents), indent=2))
        elif self.path == "/":
            self.reply(page(), "text/html; charset=utf-8")
        else:
            self.reply("{}", status=404)

    def do_POST(self):
        if self.path != "/alert":
            return self.reply("{}", status=404)
        try:
            payload = json.loads(self.rfile.read(min(int(self.headers.get("Content-Length", 0)), 2**20)))
        except ValueError:
            return self.reply('{"error":"invalid JSON"}', status=400)
        threading.Thread(target=RESPONDER.handle, args=(payload,), daemon=True).start()
        self.reply('{"accepted":true}', status=202)

    def log_message(self, *_):
        pass


def forever(task, interval):
    while True:
        started = time.time()
        try:
            task()
        except Exception as error:  # keep auditing through backend outages
            log("sentinel task failed", "error", task=task.__name__, error=repr(error))
        time.sleep(max(1, interval - (time.time() - started)))


if __name__ == "__main__":
    threading.Thread(target=forever, args=(audit_once, AUDIT_INTERVAL), daemon=True).start()
    threading.Thread(target=forever, args=(Ledger().poll, LEDGER_INTERVAL), daemon=True).start()
    log("sentinel listening on :8090")
    ThreadingHTTPServer(("", 8090), Handler).serve_forever()
