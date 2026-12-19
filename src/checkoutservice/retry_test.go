package main

import (
	"context"
	"testing"
	"time"

	"google.golang.org/grpc/codes"
	"google.golang.org/grpc/status"
)

var (
	errUnavailable = status.Error(codes.Unavailable, "processor unavailable")
	errDeclined    = status.Error(codes.InvalidArgument, "card declined")
)

func testPolicy(budget float64) *retryPolicy {
	return &retryPolicy{maxAttempts: 4, baseDelay: 2, maxDelay: 8,
		attemptTimeout: time.Second, budget: newRetryBudget(budget, 0.5)}
}

func countCalls(p *retryPolicy, results ...error) (int, error) {
	calls := 0
	err := p.do(context.Background(), func(context.Context) error {
		result := results[min(calls, len(results)-1)]
		calls++
		return result
	})
	return calls, err
}

func TestTransientFailureIsRetried(t *testing.T) {
	if calls, err := countCalls(testPolicy(10), errUnavailable, nil); calls != 2 || err != nil {
		t.Fatalf("calls=%d err=%v", calls, err)
	}
}

func TestAttemptsAreCapped(t *testing.T) {
	if calls, err := countCalls(testPolicy(10), errUnavailable); calls != 4 || err == nil {
		t.Fatalf("calls=%d err=%v", calls, err)
	}
}

func TestUnsafeFailuresAreNotRetried(t *testing.T) {
	for _, e := range []error{errDeclined, status.Error(codes.DeadlineExceeded, "timeout")} {
		if calls, _ := countCalls(testPolicy(10), e); calls != 1 {
			t.Fatalf("%v: calls=%d", e, calls)
		}
	}
}

func TestOutageDoesNotAmplifyLoad(t *testing.T) {
	policy, total := testPolicy(20), 0
	for range 1000 {
		calls, _ := countCalls(policy, errUnavailable)
		total += calls
	}
	if total > 1020 {
		t.Fatalf("1000 orders produced %d payment calls during an outage", total)
	}
}

func TestCancelledRequestStopsRetrying(t *testing.T) {
	policy := testPolicy(10)
	policy.baseDelay, policy.maxDelay = time.Minute, time.Minute
	ctx, cancel := context.WithCancel(context.Background())
	calls := 0
	err := policy.do(ctx, func(context.Context) error { calls++; cancel(); return errUnavailable })
	if calls != 1 || err != context.Canceled {
		t.Fatalf("calls=%d err=%v", calls, err)
	}
}
