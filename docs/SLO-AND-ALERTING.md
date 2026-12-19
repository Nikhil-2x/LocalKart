# SLOs and alerting

## SLIs and SLOs

The window is a rolling **6 hours**, one monsoon evening shift. Prometheus keeps 8 hours in this stack, so a 30-day window would be fiction.

| SLI | Good event | Measured from | SLO |
|---|---|---|---|
| Checkout availability | Checkout that does not end in a 5xx | `frontend` server spans, `journey="checkout"` | 99% |
| Checkout latency | Checkout finished within 250 ms | Span histogram, with an exact 250 ms bucket | 95% |
| Payment success | Order whose charge went through, retries included | `checkoutservice` client spans | 99% |
| Order correctness | Amount charged equals the amount on the order page | Sentinel mystery shopper, one order every 15 s | 99.5% |

Payment success is measured after retries because that is what the customer feels. Processor health per attempt is a separate, non-paging signal.

Rules live in `observability/compose/prometheus-rules.yaml`:

- `slo:error_ratio:{1m,5m,30m,6h}`: share of bad events
- `slo:burn_rate:{1m,5m,30m}`: error ratio divided by the allowed error ratio
- `slo:error_budget_remaining:ratio`: budget left over 6 hours

After an incident the budget stays low until the bad minutes leave the 6-hour window. That is correct behaviour, not a stuck panel.

## Alert rules

Twelve Grafana-managed rules in `observability/grafana/alerting/rules.yaml`.

| Rule | Condition | Severity | Incident group |
|---|---|---|---|
| Checkout availability: fast burn | Burn over 6x on both 1m and 5m | critical | checkout |
| Checkout availability: slow burn | Burn over 2x on both 5m and 30m | warning | checkout |
| Checkout latency: SLO burn | Burn over 3x on both 5m and 30m | warning | checkout |
| Payment success: SLO burn | Burn over 6x on both 1m and 5m | critical | checkout |
| Checkout dependency failing | Any non-payment call from checkout over 10% errors | warning | checkout |
| Retry storm on payments | More than 1.6 payment calls per order | warning | checkout |
| Silent failure: charged but no order | More than one such charge in 2 minutes | critical | checkout |
| Silent failure: wrong amount charged | More than one mismatched audit in 5 minutes | critical | order-integrity |
| Memory leak | Growth reaches the memory limit within 2 hours | warning | memory |
| Memory saturation | Over 85% of the limit | critical | memory |
| Payment processor degraded | Over 5% of attempts rejected | info | payment-processor |
| Telemetry pipeline is blind | Span metrics missing | critical | observability |

Each alert carries a Tempo link, a Loki link, a triage link and its dashboard panel.

## How a cascade stays one notification

1. **Symptoms page, causes explain.** Only SLO burns, silent money failures, imminent OOM and lost telemetry are critical.
2. **Grouping by incident, not by alert name.** Everything on the checkout path shares `incident=checkout`, so a failing dependency, the burn alert and the orphaned charges arrive together.
3. **Two windows must agree.** The short window stops alerts lingering after recovery; the long one ignores blips.
4. **Traffic guard.** Burn alerts need more than three checkouts in the last minute.
5. **Warm-up guard.** Leak detection ignores containers younger than 15 minutes.
6. **Info alerts** go through a slower route that repeats once a day.

Notifications go to the Sentinel webhook. To add Slack or email, add a contact point in `notifications.yaml`.
