"""Generate the LocalKart dashboards: python observability/grafana/build_dashboards.py"""
import json
import pathlib
import urllib.parse

OUT = pathlib.Path(__file__).parent / "dashboards"
PROM = {"type": "prometheus", "uid": "prometheus"}
LOKI = {"type": "loki", "uid": "loki"}
TEMPO = {"type": "tempo", "uid": "tempo"}
PYRO = {"type": "grafana-pyroscope-datasource", "uid": "pyroscope"}
CALLS = "traces_span_metrics_calls_total"
DUR = "traces_span_metrics_duration_milliseconds"
CHECKOUT = 'service_name="frontend",journey="checkout",span_kind="SPAN_KIND_SERVER"'
APPS = 'compose_service=~".+service|frontend"'
GREEN, AMBER, RED = "green", "orange", "red"


def steps(*pairs):
    return {"mode": "absolute", "steps": [{"color": c, "value": v} for v, c in pairs]}


def prom(expr, legend="", instant=False, exemplar=False, ref="A", fmt="time_series"):
    return {"refId": ref, "datasource": PROM, "expr": expr, "legendFormat": legend or "__auto",
            "instant": instant, "range": not instant, "exemplar": exemplar, "format": fmt}


def panel(pid, kind, title, pos, targets, desc="", unit=None, thresholds=None, options=None,
          custom=None, links=None, ds=PROM, defaults=None, overrides=None, transformations=None):
    for i, target in enumerate(targets):
        target["refId"] = chr(65 + i)
    d = dict(defaults or {})
    if unit:
        d["unit"] = unit
    if thresholds:
        d["thresholds"] = thresholds
    if custom:
        d["custom"] = custom
    if links:
        d["links"] = links
    x, y, w, h = pos
    return {"id": pid, "type": kind, "title": title, "description": desc, "datasource": ds,
            "gridPos": {"x": x, "y": y, "w": w, "h": h}, "targets": targets,
            "fieldConfig": {"defaults": d, "overrides": overrides or []},
            "options": options or {}, "transformations": transformations or []}


def ts(pid, title, pos, targets, desc="", unit=None, limit=None, **kw):
    custom = {"lineWidth": 2, "fillOpacity": 8, "showPoints": "never", "spanNulls": True}
    th = None
    if limit is not None:
        custom["thresholdsStyle"] = {"mode": "dashed"}
        th = steps((None, "transparent"), (limit, RED))
    return panel(pid, "timeseries", title, pos, targets, desc, unit, th, {
        "legend": {"displayMode": "list", "placement": "bottom"},
        "tooltip": {"mode": "multi", "sort": "desc"}}, custom, **kw)


def stat(pid, title, pos, expr, desc, unit, th, links=None, **defaults):
    return panel(pid, "stat", title, pos, [prom(expr)], desc, unit, th, {
        "reduceOptions": {"calcs": ["lastNotNull"], "fields": "", "values": False},
        "colorMode": "background", "graphMode": "area", "textMode": "value"},
        links=links, defaults=defaults)


def row(pid, title, y):
    return {"id": pid, "type": "row", "title": title, "collapsed": False, "panels": [],
            "gridPos": {"x": 0, "y": y, "w": 24, "h": 1}}


def explore(ds, query):
    target = {"refId": "A", "datasource": ds}
    target.update({"queryType": "traceql", "query": query} if ds is TEMPO else {"expr": query})
    pane = {"a": {"datasource": ds["uid"], "queries": [target],
                  "range": {"from": "${__from}", "to": "${__to}"}}}
    # Encode the query (a raw && would cut the URL short) but keep Grafana's ${...} variables.
    text = urllib.parse.quote(json.dumps(pane, separators=(",", ":")))
    for name in ("__from", "__to"):
        text = text.replace(urllib.parse.quote("${%s}" % name), "${%s}" % name)
    return "/explore?schemaVersion=1&orgId=1&panes=" + text


def link(title, url):
    return {"title": title, "url": url, "targetBlank": True}


def traces(pid, title, pos, query, desc=""):
    return panel(pid, "table", title, pos, [{"refId": "A", "datasource": TEMPO, "queryType": "traceql",
                 "query": query, "limit": 20, "tableType": "traces"}], desc, ds=TEMPO)


def logs(pid, title, pos, query, desc=""):
    return panel(pid, "logs", title, pos, [{"refId": "A", "datasource": LOKI, "expr": query, "queryType": "range"}],
                 desc, ds=LOKI, options={"showTime": True, "wrapLogMessage": True, "enableLogDetails": True,
                                         "sortOrder": "Descending", "dedupStrategy": "none"})


SENTINEL = {"name": "Sentinel triage", "enable": True, "iconColor": "red", "datasource": {"type": "grafana", "uid": "-- Grafana --"},
            "target": {"type": "tags", "tags": ["sentinel"], "limit": 100, "matchAny": False}}
MARKS = {"name": "Deployments and tests", "enable": True, "iconColor": "blue", "datasource": {"type": "grafana", "uid": "-- Grafana --"},
         "target": {"type": "tags", "tags": ["change"], "limit": 100, "matchAny": False}}


def dashboard(uid, title, panels, variables=(), span="now-30m"):
    nav = [{"type": "dashboards", "tags": ["localkart"], "title": "LocalKart", "asDropdown": False,
            "keepTime": True, "includeVars": False, "icon": "external link", "targetBlank": False},
           {"type": "link", "title": "Sentinel verdicts", "url": "http://localhost:8090", "icon": "bolt", "targetBlank": True}]
    data = {"uid": uid, "title": title, "tags": ["localkart"], "schemaVersion": 40, "editable": True,
            "refresh": "10s", "time": {"from": span, "to": "now"}, "timezone": "browser", "graphTooltip": 1,
            "links": nav, "annotations": {"list": [SENTINEL, MARKS]}, "templating": {"list": list(variables)},
            "panels": panels}
    name = uid.removeprefix("localkart-") + ".json"
    (OUT / name).write_text(json.dumps(data, indent=1, ensure_ascii=False) + "\n", encoding="utf-8", newline="\n")


def p95(selector, by="", q=0.95, window="1m"):
    return f"histogram_quantile({q}, sum by (le{', ' + by if by else ''}) (rate({DUR}_bucket{{{selector}}}[{window}])))"


FAILED = explore(TEMPO, '{span.journey="checkout" && status=error}')
SLOW = explore(TEMPO, '{span.journey="checkout" && duration>250ms}')
WRONG = explore(LOKI, '{service_name="sentinel"} |= "audit_result" != "correct"')
ORPHAN = explore(LOKI, '{service_name="sentinel"} |= "charged_no_order"')
PAYLOG = explore(LOKI, '{service_name="paymentservice"} |= "processor_unavailable"')
DRILL = "/d/localkart-service?var-service=${__field.labels.service_name}&${__url_time_range}"
DRILL_C = "/d/localkart-service?var-service=${__field.labels.compose_service}&${__url_time_range}"
budget = steps((None, RED), (0.001, AMBER), (0.5, GREEN))


def budget_stat(pid, title, x, slo, link_):
    return stat(pid, title, (x, 6, 6, 4), f'clamp_min(slo:error_budget_remaining:ratio{{slo="{slo}"}}, 0)',
                "Share of the 6-hour error budget left. 0% means the SLO is broken for this window.", "percentunit",
                budget, [link_], min=0, max=1, decimals=0)


# ---------------------------------------------------------------- war room
dashboard("localkart-war-room", "LocalKart · Monsoon war room", [
    row(100, "Are customers OK?", 0),
    stat(1, "Orders per minute", (0, 1, 4, 5), f"sum(rate({CALLS}{{{CHECKOUT}}}[1m])) * 60",
         "Checkout attempts reaching the storefront.", "short", steps((None, "blue")), decimals=0),
    stat(2, "Checkout success", (4, 1, 4, 5), '1 - slo:error_ratio:5m{slo="checkout_availability"}',
         "Non-5xx checkouts, last 5 minutes. SLO 99%.", "percentunit", steps((None, RED), (0.95, AMBER), (0.99, GREEN)),
         [link("Failed checkouts in Tempo", FAILED)], decimals=2),
    stat(3, "Checkout p95", (8, 1, 4, 5), p95(CHECKOUT), "SLO: 95% of checkouts within 250 ms.", "ms",
         steps((None, GREEN), (200, AMBER), (250, RED)), [link("Slow checkouts in Tempo", SLOW)], decimals=0),
    stat(4, "Payments going through", (12, 1, 4, 5), '1 - slo:error_ratio:5m{slo="payment_success"}',
         "Orders whose payment eventually went through. SLO 99%.", "percentunit",
         steps((None, RED), (0.95, AMBER), (0.99, GREEN)), [link("Processor errors in Loki", PAYLOG)], decimals=2),
    stat(5, "Orders charged correctly", (16, 1, 4, 5), '1 - slo:error_ratio:5m{slo="order_correctness"}',
         "Mystery-shopper orders where the amount charged equals the total on the page. Catches HTTP 200 lies.",
         "percentunit", steps((None, RED), (0.995, GREEN)), [link("Mismatches in Loki", WRONG)], decimals=0),
    stat(6, "Charged, no order", (20, 1, 4, 5), "increase(localkart_ledger_charged_no_order_rupees_total[15m])",
         "Last 15 minutes: rupees taken from customers whose order was never created. Every one needs a refund.", "currencyINR",
         steps((None, GREEN), (1, RED)), [link("Affected traces in Loki", ORPHAN)], decimals=0),

    budget_stat(10, "Budget left: availability", 0, "checkout_availability", link("Failed checkouts", FAILED)),
    budget_stat(11, "Budget left: latency", 6, "checkout_latency", link("Slow checkouts", SLOW)),
    budget_stat(12, "Budget left: payments", 12, "payment_success", link("Processor errors", PAYLOG)),
    budget_stat(13, "Budget left: correctness", 18, "order_correctness", link("Mismatches", WRONG)),

    row(101, "Where does it hurt?", 10),
    ts(14, "Checkout latency", (0, 11, 8, 8), [
        prom(p95(CHECKOUT, q=0.5), "p50"), prom(p95(CHECKOUT), "p95", exemplar=True), prom(p95(CHECKOUT, q=0.99), "p99")],
       "Dots are exemplars: click one to open its trace.", "ms", 250),
    ts(15, "p95 latency by service", (8, 11, 8, 8), [prom(p95('span_kind="SPAN_KIND_SERVER"', "service_name"), "{{service_name}}")],
       "Click a line to drill into that service.", "ms", links=[link("Drill into ${__field.labels.service_name}", DRILL)]),
    ts(16, "Error ratio by service", (16, 11, 8, 8), [prom(
        f'sum by (service_name) (rate({CALLS}{{span_kind="SPAN_KIND_SERVER",status_code="STATUS_CODE_ERROR"}}[1m])) / '
        f'sum by (service_name) (rate({CALLS}{{span_kind="SPAN_KIND_SERVER"}}[1m]))', "{{service_name}}")],
       "The deepest service with errors is usually the cause; those above it are victims.", "percentunit",
       links=[link("Drill into ${__field.labels.service_name}", DRILL)], defaults={"min": 0}),

    row(102, "Which fault is it?", 19),
    ts(20, "Payment attempts failing", (0, 20, 8, 7), [prom("localkart:payment_attempt_error_ratio:5m", "failed attempts")],
       "Processor health before retries hide it.", "percentunit", 0.05, links=[link("Processor errors", PAYLOG)], defaults={"min": 0}),
    ts(21, "Payment calls per order", (8, 20, 8, 7), [prom("localkart:payment_retry_amplification:2m", "calls per order")],
       "Retry storm detector. About 1.1 is healthy; the faulty build can reach 4.", "short", 1.6, defaults={"min": 0}),
    ts(22, "Memory used, share of limit", (16, 20, 8, 7), [
        prom(f"localkart:container_memory_used_ratio{{{APPS}}}", "{{compose_service}}")],
       "A straight climb that never falls is a leak.", "percentunit", 0.85,
       links=[link("Drill into ${__field.labels.compose_service}", DRILL_C)], defaults={"min": 0, "max": 1}),
    ts(23, "Cart operations p95", (0, 27, 8, 7), [prom(p95('service_name="cartservice",span_kind="SPAN_KIND_SERVER"', "span_name"), "{{span_name}}")],
       "All three use the same Redis. If only GetCart is slow, the read path is at fault, not Redis.", "ms"),
    ts(31, "Failing dependencies of checkout", (8, 27, 8, 7), [
        prom("localkart:dependency_error_ratio:2m", "{{dependency}}/{{method}}")],
       "Names the broken hop as seen by the caller.", "percentunit", 0.1, defaults={"min": 0}),
    ts(32, "Silent failures found", (16, 27, 8, 7), [
        prom('sum(increase(localkart_audit_orders_total{result=~"overcharged|undercharged"}[1m]))', "wrong amount (sampled)"),
        prom("increase(localkart_ledger_charged_no_order_total[1m])", "charged, no order (all traffic)"),
        prom("increase(localkart_ledger_duplicate_charges_total[1m])", "charged twice (all traffic)")],
       "Failures that HTTP status codes do not show.", "short", defaults={"min": 0}),

    row(103, "Evidence", 34),
    panel(40, "alertlist", "Active alerts", (0, 35, 8, 9), [], options={
        "viewMode": "list", "groupMode": "default", "maxItems": 20, "sortOrder": 1, "alertName": "lk",
        "stateFilter": {"firing": True, "pending": True, "noData": False, "normal": False, "error": True}} | {"alertName": ""}),
    traces(41, "Failed checkouts", (8, 35, 8, 9), '{span.journey="checkout" && status=error}',
           "Last 3 minutes only, so an earlier incident cannot mislead you. Click a trace ID for the waterfall.") | {"timeFrom": "3m"},
    panel(42, "nodeGraph", "Service map", (16, 35, 8, 9),
          [{"refId": "A", "datasource": TEMPO, "queryType": "serviceMap"}], ds=TEMPO),
    logs(43, "Warnings and errors across the order path", (0, 44, 24, 9),
         '{service_name=~"frontend|checkoutservice|paymentservice|shippingservice|cartservice|productcatalogservice|sentinel"} |~ `"severity":"(warn|warning|error)"` | json | line_format `{{.service_name}}  {{.message}}  {{.error}}`',
         "Expand a line and press TraceID to jump to Tempo."),
])

# ---------------------------------------------------------------- SLOs
SLOS = [("checkout_availability", "Checkout availability"), ("checkout_latency", "Checkout within 250 ms"),
        ("payment_success", "Payment success after retries"), ("order_correctness", "Charged the right amount")]
names = [{"type": "value", "options": {k: {"text": v, "index": i} for i, (k, v) in enumerate(SLOS)}}]
dashboard("localkart-slo", "LocalKart · SLOs and error budgets", [
    panel(1, "table", "Objectives and current state", (0, 0, 24, 7), [
        prom("slo:objective:ratio", instant=True, fmt="table"),
        prom("1 - slo:error_ratio:6h", instant=True, fmt="table"),
        prom("clamp_min(slo:error_budget_remaining:ratio, 0)", instant=True, fmt="table"),
        prom("slo:burn_rate:5m", instant=True, fmt="table")],
        "Window: rolling 6 hours, one monsoon evening shift.", unit="percentunit",
        transformations=[{"id": "joinByField", "options": {"byField": "slo", "mode": "outer"}},
                         {"id": "organize", "options": {
                             "excludeByName": {**{f"Time {i}": True for i in range(1, 5)}, "Time": True, "__name__": True,
                                               **{f"__name__ {i}": True for i in range(1, 5)}},
                             "renameByName": {"slo": "SLO", "Value #A": "Objective", "Value #B": "Achieved (6h)",
                                              "Value #C": "Budget left", "Value #D": "Burn rate (5m)"}}}],
        overrides=[
            {"matcher": {"id": "byName", "options": "SLO"}, "properties": [{"id": "mappings", "value": names}]},
            {"matcher": {"id": "byName", "options": "Budget left"}, "properties": [
                {"id": "thresholds", "value": budget}, {"id": "custom.cellOptions", "value": {"type": "color-background"}}]},
            {"matcher": {"id": "byName", "options": "Burn rate (5m)"}, "properties": [
                {"id": "unit", "value": "suffix:x"}, {"id": "decimals", "value": 1},
                {"id": "thresholds", "value": steps((None, GREEN), (1, AMBER), (6, RED))},
                {"id": "custom.cellOptions", "value": {"type": "color-text"}}]}]),
    ts(2, "Error budget left (6h window)", (0, 7, 12, 9), [prom("clamp_min(slo:error_budget_remaining:ratio, 0)", "{{slo}}")],
       "Budget refills only as bad minutes leave the 6-hour window.", "percentunit", defaults={"max": 1}),
    ts(3, "Burn rate, 5m window", (12, 7, 12, 9), [prom("slo:burn_rate:5m", "{{slo}}")],
       "1x spends the budget exactly over 6h. The page fires at 6x when the 1m and 5m windows agree.", "suffix:x", 6, defaults={"min": 0}),
    ts(4, "Achieved vs objective (5m)", (0, 16, 12, 9), [prom("1 - slo:error_ratio:5m", "{{slo}}")], unit="percentunit", defaults={"max": 1}),
    panel(5, "text", "How these SLIs are defined", (12, 16, 12, 9), [], options={"mode": "markdown", "content": (
        "| SLI | Good event | Source | SLO |\n|---|---|---|---|\n"
        "| Availability | checkout without a 5xx | frontend server spans | 99% |\n"
        "| Latency | checkout within 250 ms | span histogram | 95% |\n"
        "| Payment | order whose charge succeeded after retries | checkoutservice client spans | 99% |\n"
        "| Correctness | amount charged equals amount shown | Sentinel mystery shopper | 99.5% |\n\n"
        "**Paging:** burn over 6x on both 1m and 5m. **Ticket:** burn over 2x on 5m and 30m.")}),
], span="now-1h")

# ---------------------------------------------------------------- service drill-down
svc = {"name": "service", "label": "Service", "type": "query", "datasource": PROM, "refresh": 2, "sort": 1,
       "query": {"query": f"label_values({CALLS}, service_name)", "refId": "A"},
       "current": {"text": "checkoutservice", "value": "checkoutservice"}, "includeAll": False, "multi": False}
S = 'service_name="$service",span_kind="SPAN_KIND_SERVER"'
D = 'service_name="$service",span_kind="SPAN_KIND_CLIENT"'
dashboard("localkart-service", "LocalKart · Service drill-down", [
    ts(1, "Request rate", (0, 0, 8, 8), [prom(f"sum by (span_name) (rate({CALLS}{{{S}}}[1m]))", "{{span_name}}")], unit="reqps"),
    ts(2, "Error ratio", (8, 0, 8, 8), [prom(
        f'sum by (span_name) (rate({CALLS}{{{S},status_code="STATUS_CODE_ERROR"}}[1m])) / sum by (span_name) (rate({CALLS}{{{S}}}[1m]))',
        "{{span_name}}")], unit="percentunit", defaults={"min": 0}),
    ts(3, "p95 latency", (16, 0, 8, 8), [prom(p95(S, "span_name"), "{{span_name}}", exemplar=True)], "Click an exemplar dot to open its trace.", "ms"),
    ts(4, "Downstream calls p95", (0, 8, 8, 8), [prom(p95(D, "span_name"), "{{span_name}}")], "Time spent waiting on dependencies.", "ms"),
    ts(5, "Memory", (8, 8, 8, 8), [
        prom('max(container_memory_usage_total_bytes{compose_service="$service"})', "used"),
        prom('max(container_memory_usage_limit_bytes{compose_service="$service"})', "limit")], unit="bytes", defaults={"min": 0}),
    ts(6, "CPU", (16, 8, 8, 8), [prom('max(container_cpu_utilization_ratio{compose_service="$service"}) / 100', "cores")], unit="short", defaults={"min": 0}),
    traces(7, "Failed requests", (0, 16, 12, 9), '{resource.service.name="$service" && status=error}'),
    traces(8, "Slowest requests (over 200 ms)", (12, 16, 12, 9), '{resource.service.name="$service" && kind=server && duration>200ms}'),
    logs(9, "Logs", (0, 25, 24, 9), '{service_name="$service"}'),
    panel(10, "flamegraph", "Heap in use (Pyroscope)", (0, 34, 24, 12), [{
        "refId": "A", "datasource": PYRO, "queryType": "profile", "labelSelector": '{service_name="$service"}',
        "profileTypeId": "memory:inuse_space:bytes:space:bytes", "groupBy": []}],
        "Summed over the time range, so read shares, not totals. Only productcatalogservice exposes pprof. Needs --profile profiling.", ds=PYRO),
], [svc])

# ---------------------------------------------------------------- before / after
dashboard("localkart-before-after", "LocalKart · Before and after", [
    ts(1, "Checkout p95 under k6", (0, 0, 12, 9), [prom("max by (testid) (k6_checkout_duration_p95)", "{{testid}}")],
       "Same offered load for every run.", "s", 0.25),
    ts(2, "Order success under k6", (12, 0, 12, 9), [prom("avg by (testid) (k6_order_success_rate)", "{{testid}}")], unit="percentunit", defaults={"max": 1}),
    ts(3, "Mystery-shopper results", (0, 9, 12, 9), [prom('sum by (result) (increase(localkart_audit_orders_total[2m])) > 0', "{{result}}")],
       "Overcharged before the fix, correct after.", "short"),
    ts(4, "Catalog memory", (12, 9, 12, 9), [prom('max(container_memory_usage_total_bytes{compose_service="productcatalogservice"})', "productcatalogservice")],
       "Climbs before the fix, flat after.", "bytes", defaults={"min": 0}),
    ts(5, "Payment calls per order", (0, 18, 12, 9), [prom("localkart:payment_retry_amplification:2m", "calls per order")], unit="short", defaults={"min": 0}),
    ts(6, "Cart read p95", (12, 18, 12, 9), [prom(p95('service_name="cartservice",span_name=~".*GetCart"'), "GetCart")], unit="ms"),
], span="now-3h")
