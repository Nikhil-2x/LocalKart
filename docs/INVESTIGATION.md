# Investigation: what was broken, how we know, what we changed

All five planted faults were found, plus one that was not on the list. Trace and log exports are in `docs/evidence/traces/`, because Tempo only keeps 8 hours.

| # | Fault | Service | Proof in one line | Status |
|---|---|---|---|---|
| 1 | Slow cart lookup | cartservice | `GetCart` takes 250 ms, `EmptyCart` on the same Redis takes 0.6 ms | Fixed |
| 2 | Memory leak | productcatalogservice | 76% of live heap held by `main.retainCatalogRequest` | Fixed |
| 3 | Payment failures | paymentservice | About 12% of attempts return `UNAVAILABLE` | Mitigated |
| 4 | Retry storm | checkoutservice | 3.27 payment calls per order in a brownout, no backoff | Fixed |
| 5 | Wrong amount charged | checkoutservice | Page said ₹1069.66, card was charged ₹1070.66, HTTP 200 | Fixed |
| 6 | Broken trace links (not planted) | paymentservice, currencyservice | Server spans arrive without a parent span ID | Fixed |

## Before and after

`scripts/verify.py` applies the same k6 load to both builds: 10 orders per second, fixed arrival rate. Raw numbers are in `docs/evidence/before.json` and `after.json`.

**Normal evening (12% payment failures, 450 orders)**

| Measure | Before | After |
|---|---|---|
| Checkout p50 | 262.4 ms | 9.4 ms |
| Checkout p95 | 269.1 ms | 28.8 ms |
| Checkout p99 | 276.8 ms | 38.2 ms |
| Audited orders charged the wrong amount | 7 of 7 | 0 of 5 |
| Catalog memory growth during the run | +24.9 MiB | +2.6 MiB |
| Order success | 100% | 100% |

**Payment brownout (90% payment failures, 300 orders)**

| Measure | Before | After |
|---|---|---|
| Payment calls per order | 3.27 | 1.11 |
| Order success | 42.5% | 8.7% |

**The brownout row is a deliberate trade-off.** Blind retries won more orders here because the simulated processor fails at random and never slows down under load. A real overloaded processor gets worse when hit with three times the traffic. The new policy retries normal blips and stops when most calls fail. To favour order success instead, raise the budget in `src/checkoutservice/retry.go`.

Limits of this test: one run per build, on one laptop, about 45 seconds each. The audit samples are small (7 and 5 orders).

## 1. Slow cart lookup

- **Metric:** checkout p95 sat just above 250 ms at every load level. A constant delay points to a fixed wait, not saturation.
- **Trace** `829cc147bdd1b727f8d786b269a79197`: checkout 259 ms, of which `CartService/GetCart` is 249.9 ms. `EmptyCart` in the same trace is 0.6 ms.
- **Cross-check:** Redis `SLOWLOG` was empty, so the time was spent inside cartservice.
- **Cause:** a 250 ms delay in `RedisCartStore.GetCartAsync`.
- **Fix:** delay removed. Each Redis call now has its own span, so this question answers itself next time.

## 2. Memory leak

- **Metric:** catalog memory climbed with request count and never came back.
- **Profile:** Pyroscope `inuse_space` shows `main.retainCatalogRequest` holding 76% of live heap. See `docs/evidence/screenshots/leak-profile-before.png`.
- **Cause:** every request appended an 8 KiB buffer to a global slice.
- **Fix:** the retained buffer is gone. Nothing read it.

## 3 and 4. Payment failures and the retry storm

- **Metric:** 12.6% of payment attempts failed while checkout success stayed at 100%. Retries were hiding the problem.
- **Trace** `18fadd9345acd62789e5fffc6d1d6061`: four `Charge` calls within a few milliseconds, all failed.
- **Logs:** `payment_retry` with `attempt` 1 to 4 for the same trace.
- **Cause:** up to four immediate attempts on any error, including declined cards.
- **Fix** (`src/checkoutservice/retry.go`): retry only `UNAVAILABLE`, back off with jitter, time out each attempt, and draw on a shared retry budget.
- **Not retried on purpose:** timeouts, since the card may already have been charged.
- **Still present:** the processor itself is treated as a third party and still fails 12% of attempts. That is why "Payment processor degraded" stays open as an info alert.

## 5. Customers charged the wrong amount

- **Metric:** none. Every RED metric was green, and every response was HTTP 200.
- **How it was found:** the Sentinel places a real order, reads the total on the page, then finds the charge for the same trace ID in the payment logs.
- **Trace** `78fedbfede9c93728d4b0415df0565a0`: page ₹1069.66, card ₹1070.66.
- **Cause:** checkoutservice added ₹1 to INR totals after adding up the order.
- **Fix:** adjustment removed. The order total is now a span attribute.

## 6. Broken trace links

- **Symptom:** the service map showed `user → paymentservice` and `checkoutservice → unknown`.
- **Cause:** both Node services used `exporter-otlp-grpc` 0.26 with a 2.x SDK, and the exported spans had no parent ID.
- **Fix:** moved to the maintained `exporter-trace-otlp-grpc`. Payment spans now sit under the checkout call that made them.

## Known gap: money taken when shipping fails

Checkout charges the card before it books shipping, and the payment API has no refund call. If shipping fails, the customer has paid for nothing. We detect and count this ("Charged, no order") but have not changed the order flow. The proper fix is to authorise first and capture after shipping is booked, or to queue the shipment and retry it.
