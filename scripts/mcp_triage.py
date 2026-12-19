"""Triage the running stack through the official Grafana MCP server.

python scripts/mcp_triage.py          run the triage workflow
python scripts/mcp_triage.py tools    list the tools the server exposes

Every query goes AI-client style through http://localhost:8000/mcp, so this is
both a smoke test and a rehearsal of the live second-fault round.
"""
import json
import os
import sys
import time
import urllib.request
from collections import Counter

URL = os.getenv("MCP_URL", "http://localhost:8000/mcp")


class Mcp:
    def __init__(self):
        self.session, self.next_id = None, 0
        self.call_raw("initialize", {"protocolVersion": "2025-06-18", "capabilities": {},
                                     "clientInfo": {"name": "localkart-triage", "version": "1"}})
        self.call_raw("notifications/initialized", None)

    def call_raw(self, method, params):
        body = {"jsonrpc": "2.0", "method": method}
        if params is not None:
            self.next_id += 1
            body.update(id=self.next_id, params=params)
        headers = {"Content-Type": "application/json", "Accept": "application/json, text/event-stream"}
        if self.session:
            headers["Mcp-Session-Id"] = self.session
        request = urllib.request.Request(URL, data=json.dumps(body).encode(), headers=headers)
        with urllib.request.urlopen(request, timeout=60) as response:
            self.session = response.headers.get("Mcp-Session-Id") or self.session
            text = response.read().decode()
        for line in text.splitlines() if text.startswith(("event:", "data:", ":")) else [text]:
            line = line.removeprefix("data:").strip()
            if line.startswith("{"):
                message = json.loads(line)
                if "error" in message:
                    raise RuntimeError(message["error"])
                if "result" in message:
                    return message["result"]
        return None

    def tool(self, name, **arguments):
        result = self.call_raw("tools/call", {"name": name, "arguments": arguments})
        text = "\n".join(c.get("text", "") for c in result["content"])
        if result.get("isError"):
            raise RuntimeError(f"{name}: {text[:400]}")
        try:
            return json.loads(text)
        except ValueError:
            return text


def values(mcp, expr):
    rows = mcp.tool("query_prometheus", expr=expr, queryType="instant").get("data") or []
    return [(r["metric"], float(r["value"][1])) for r in rows]


def spans_of(mcp, trace_id):
    trace = mcp.tool("get_tempo_trace", trace_id=trace_id)
    return [{**span, "service": s["serviceName"]} for s in trace["services"] for span in s["spans"]]


def failure_origin(spans):
    """Follow the last failing child down from the root (earlier ones were retried)."""
    ids = {s["spanId"] for s in spans}
    failing = [s for s in spans if s.get("status") == "error"]
    level, origin = [s for s in failing if s.get("parentSpanId") not in ids], None
    while level:
        origin = max(level, key=lambda s: s["startTimeMs"])
        level = [s for s in failing if s.get("parentSpanId") == origin["spanId"]]
    return origin


def ago(minutes):
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() - minutes * 60))


def triage(mcp):
    print("1. What is firing?            [alerting_rules_read]")
    rules = mcp.tool("alerting_rules_read", operation="list", states=["firing"]).get("rules") or []
    for r in rules:
        print(f"   {r['labels'].get('severity', '?'):9} {r['labels'].get('incident', '?'):17} {r['title']}")
    if not rules:
        print("   nothing")

    print("2. Is the customer hurt?      [query_prometheus]")
    for metric, burn in values(mcp, "slo:burn_rate:1m"):
        print(f"   {metric['slo']:22} burning budget at {burn:6.1f}x {'<-- page' if burn > 6 else ''}")

    print("3. Which hop is failing?      [query_prometheus]")
    for metric, ratio in values(mcp, "localkart:dependency_error_ratio:2m > 0"):
        print(f"   {metric['dependency']}/{metric['method']}: {ratio:.0%} errors")

    print("4. Where was the error born?  [search_tempo_traces, get_tempo_trace]")
    found = mcp.tool("search_tempo_traces", query='{span.journey="checkout" && status=error}',
                     limit=50, start=ago(2), end=ago(0))
    traces = (found.get("traces") if isinstance(found, dict) else None) or []
    newest = sorted(traces, key=lambda t: int(t["startTimeUnixNano"]), reverse=True)[:6]
    origins = [(t["traceID"], o) for t in newest if (o := failure_origin(spans_of(mcp, t["traceID"])))]
    if not origins:
        print("   no failed checkouts in the last 2 minutes")
        return
    votes = Counter((o["service"], o["name"]) for _, o in origins)
    (service, operation), count = votes.most_common(1)[0]
    trace_id = next(t for t, o in origins if (o["service"], o["name"]) == (service, operation))
    print(f"   {service} :: {operation} in {count} of the {len(origins)} newest failures")
    print(f"   example trace {trace_id}")

    print("5. What do the logs say?      [query_loki_logs]")
    logs = mcp.tool("query_loki_logs", limit=20, direction="forward",
                    logql='{service_name=~".+service|frontend"} |= "%s" |~ "(?i)warn|error"' % trace_id)
    for entry in (logs.get("data") or [])[:6]:
        line = json.loads(entry["line"])
        print(f"   {entry['labels']['service_name']}: {line.get('message')} {line.get('fault', '')}".rstrip())

    print("6. Who was charged anyway?    [query_prometheus]")
    for name, unit in (("localkart_ledger_charged_no_order_total", "customers"),
                       ("localkart_ledger_charged_no_order_rupees_total", "rupees")):
        for _, count in values(mcp, f"increase({name}[5m])"):
            print(f"   {count:.0f} {unit} charged without an order in 5 minutes")
    print(f"\nVERDICT: {service} is the root cause ({operation}).")


if __name__ == "__main__":
    client = Mcp()
    if sys.argv[1:] == ["tools"]:
        for t in client.call_raw("tools/list", {})["tools"]:
            print(t["name"])
    else:
        triage(client)
