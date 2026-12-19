# Judging-table runbook

## Before the judges arrive

```sh
docker compose --profile profiling up -d
```

Our own tests have used up the error budgets. For a clean board, wipe the telemetry first. This deletes all stored metrics, logs, traces and any dashboards edited in the Grafana UI:

```sh
docker compose --profile profiling down -v
docker compose --profile profiling up -d
```

Start it at least 15 minutes early: leak detection ignores freshly started containers. Then open:

1. War room: http://localhost:3000/d/localkart-war-room
2. Sentinel verdicts: http://localhost:8090
3. An AI client in this folder. Claude Code reads `.mcp.json`; run `/mcp` and check that `grafana` is connected.

## Live second fault

Follow the same path for any fault.

| Step | Where | What to look for |
|---|---|---|
| 1. Detect | War room, top row | Which tile turned red |
| 2. Isolate | "Failing dependencies of checkout" | The named hop |
| 3. Prove | Failed checkouts, open a trace | The deepest red span |
| 4. Explain | Loki panel, same trace ID | The log line at that hop |
| 5. Size it | "Charged, no order" and "Orders per minute" | Customers and rupees affected |

The same thing through MCP, as a script:

```sh
python scripts/mcp_triage.py
```

### Prompt for the AI assistant

> Use the grafana MCP tools. Checkout on LocalKart just degraded. List firing alerts, query `slo:burn_rate:1m` and `localkart:dependency_error_ratio:2m`, search Tempo for `{span.journey="checkout" && status=error}` in the last 3 minutes, open one trace and find the deepest failing span, then pull the Loki logs for that trace ID. Name the broken service, the evidence, and how many customers were charged without an order.

## Rehearse it

The starter ships a switch for a shipping fault:

```sh
curl -X POST http://localhost:8081/admin/fault -H "Content-Type: application/json" -d '{"enabled": true}'
curl -X POST http://localhost:8081/admin/fault -H "Content-Type: application/json" -d '{"enabled": false}'
```

In PowerShell:

```powershell
Invoke-RestMethod -Method Post http://localhost:8081/admin/fault -ContentType application/json -Body '{"enabled": true}'
```

In our last rehearsal the first alert fired 45 seconds after the switch. Six alerts arrived as one notification, and both the Sentinel and `mcp_triage.py` named `shippingservice`. See `docs/evidence/screenshots/live-second-fault.png`.

Leave about 5 minutes between rehearsals. The "in 5 minutes" counts would otherwise include the previous one.

A payment outage can be rehearsed too:

```sh
PAYMENT_FAILURE_RATE=0.9 docker compose up -d --no-deps paymentservice
docker compose up -d --no-deps paymentservice   # back to 12%
```

## Show the original faults

```sh
docker compose -f docker-compose.yml -f docker-compose.baseline.yml --profile profiling up -d   # faulty
docker compose --profile profiling up -d                                                         # fixed
```
