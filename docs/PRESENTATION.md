# Presentation guide (about 8 minutes)

## 20 minutes before

Run in PowerShell, in the project folder. This starts the **broken** version.

```powershell
docker compose -f docker-compose.yml -f docker-compose.baseline.yml --profile profiling up -d
```

Open three tabs: Grafana http://localhost:3000 (`admin` / `admin`, press Skip if asked to change the password), Sentinel http://localhost:8090, and the shop http://localhost:8080.

In Grafana, set the time range (top right) to **Last 30 minutes**.

## Script

**1. Opening (30 s). Show the shop, then the war room.**
> "LocalKart delivers food in Mumbai. On a monsoon evening orders surge and things break. Grafana started empty. We built these dashboards, found five hidden faults plus one extra, and fixed or contained them. The top row answers one question: are customers OK?"

**2. Slow checkout (1 min). Click the red "Checkout p95" tile, then any trace ID.**
> "Checkout takes over 250 milliseconds. This trace shows one order, step by step. One bar takes nearly all the time: GetCart. EmptyCart uses the same database and takes under a millisecond. So the database is fine; the cart code was waiting. We removed the wait."

**3. Wrong amount (1.5 min). Point at the green "Checkout success", then click the red "Orders charged correctly" tile.**
> "This is our favourite. Checkout success is green, but customers are being overcharged. Our mystery shopper places a real order every 15 seconds and compares the price on the page with the amount charged. See the log: shown and charged differ by one rupee. Normal monitoring cannot see this."

**4. Memory leak (1 min). Open "Service drill-down", choose `productcatalogservice`, scroll to the bottom.**
> "Memory keeps climbing. The profile names the function: retainCatalogRequest. It kept a piece of every request forever. We removed it."

**5. Payment failures and retry storm (1.5 min). Run this, wait 45 seconds, and look at "Payment calls per order".**

```powershell
$env:PAYMENT_FAILURE_RATE="0.9"; docker compose -f docker-compose.yml -f docker-compose.baseline.yml up -d --no-deps paymentservice; Remove-Item Env:PAYMENT_FAILURE_RATE
```

> "The payment provider is struggling. The old code retried instantly, up to four times, so we hit a sick service three times harder. Now we wait between retries and stop when most are failing."

**6. Alerts (30 s). Menu, Alerting, Alert rules. Then the Sentinel tab.**
> "Twelve alert rules, grouped so one incident sends one notification. The Sentinel reads the traces and tells us which service is at fault."

**7. Switch to the fixed version (1 min). Run this, then open "Before and after".**

```powershell
docker compose --profile profiling up -d
```

> "Under the same load, checkout p95 went from 269 to 29 milliseconds. Wrong charges went from 7 of 7 to 0 of 5. Memory stays almost flat."

**8. Live second fault (1 min).** Judges trigger it, or run:

```powershell
Invoke-RestMethod -Method Post http://localhost:8081/admin/fault -ContentType application/json -Body '{"enabled": true}'
python scripts/mcp_triage.py
```

Wait about 60 seconds between the two commands. Turn the fault off afterwards with `"enabled": false`.
> "The script asks Grafana through its MCP server. It names the shipping service and counts customers who paid but got no order."

## Likely questions

- **Why are payments still failing 12% of the time?** We treat the provider as an outside company. We cannot fix it, so we handle it safely.
- **Why did order success fall in the payment outage, from 43% to 9%?** We chose to stop hammering a failing provider. The limit is adjustable.
- **What is not fixed?** If shipping fails, the customer has already been charged. We detect and count it. The proper fix is to take the money only after shipping is booked.
- **What is an error budget?** The number of failures we allow in 6 hours. Zero means we used them all.
- **What was the extra fault?** Payment and currency steps were not linked to their checkout in traces. We replaced an outdated library.
