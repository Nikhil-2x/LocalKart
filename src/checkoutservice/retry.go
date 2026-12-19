package main

import (
	"context"
	"math/rand/v2"
	"sync"
	"time"

	"github.com/sirupsen/logrus"
	"go.opentelemetry.io/otel/attribute"
	"go.opentelemetry.io/otel/trace"
	"google.golang.org/grpc/codes"
	"google.golang.org/grpc/status"
)

// retryPolicy retries transient failures without amplifying an outage:
// attempts are capped, spaced with jittered exponential backoff, and paid for
// from a budget shared by all requests. When a dependency is mostly down the
// budget empties and callers fail fast instead of multiplying the load.
type retryPolicy struct {
	maxAttempts    int
	baseDelay      time.Duration
	maxDelay       time.Duration
	attemptTimeout time.Duration
	budget         *retryBudget
}

var paymentRetries = &retryPolicy{
	maxAttempts:    4,
	baseDelay:      20 * time.Millisecond,
	maxDelay:       160 * time.Millisecond,
	attemptTimeout: 2 * time.Second,
	budget:         newRetryBudget(20, 0.5),
}

// retryBudget is a token bucket: a retry costs one token and a success earns
// back a fraction of one.
type retryBudget struct {
	mu              sync.Mutex
	tokens, max     float64
	earnedOnSuccess float64
}

func newRetryBudget(max, earnedOnSuccess float64) *retryBudget {
	return &retryBudget{tokens: max, max: max, earnedOnSuccess: earnedOnSuccess}
}

func (b *retryBudget) success() {
	b.mu.Lock()
	defer b.mu.Unlock()
	b.tokens = min(b.max, b.tokens+b.earnedOnSuccess)
}

func (b *retryBudget) spend() bool {
	b.mu.Lock()
	defer b.mu.Unlock()
	if b.tokens < 1 {
		return false
	}
	b.tokens--
	return true
}

// retryable reports whether the call is safe to repeat. Only UNAVAILABLE
// qualifies: after a timeout the card may already have been charged, and
// declines will never succeed.
func retryable(err error) bool {
	return status.Code(err) == codes.Unavailable
}

func (p *retryPolicy) do(ctx context.Context, call func(context.Context) error) error {
	span := trace.SpanFromContext(ctx)
	for attempt := 1; ; attempt++ {
		attemptCtx, cancel := context.WithTimeout(ctx, p.attemptTimeout)
		err := call(attemptCtx)
		cancel()
		span.SetAttributes(attribute.Int("payment.attempts", attempt))
		if err == nil {
			p.budget.success()
			return nil
		}

		stop := ""
		switch {
		case !retryable(err):
			stop = "not_retryable"
		case attempt >= p.maxAttempts:
			stop = "attempts_exhausted"
		case !p.budget.spend():
			stop = "retry_budget_empty"
		}
		entry := logWithTrace(ctx).WithFields(logrus.Fields{"attempt": attempt, "event": "payment_retry"})
		if stop != "" {
			span.SetAttributes(attribute.String("payment.retry_stop_reason", stop))
			entry.WithField("stop_reason", stop).Warnf("charge failed: %v", err)
			return err
		}
		entry.Warnf("charge failed, retrying: %v", err)

		ceiling := min(p.maxDelay, p.baseDelay<<(attempt-1))
		select {
		case <-time.After(ceiling/2 + rand.N(ceiling/2)):
		case <-ctx.Done():
			return ctx.Err()
		}
	}
}
