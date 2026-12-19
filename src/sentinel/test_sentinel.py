import time
import unittest

import sentinel as s


class Money(unittest.TestCase):
    def test_nanos_are_not_zero_padded_in_payment_logs(self):
        self.assertEqual(s.charged_paise("Transaction processed: visa Amount: INR5.40000000"), 504)
        self.assertEqual(s.charged_paise("Amount: INR2090.661813357"), 209066)
        self.assertIsNone(s.charged_paise("no amount"))

    def test_total_is_read_from_the_order_page(self):
        page = '<div class="x">\n Total Paid\n </div>\n <div class="y">\n ₹2089.66\n </div>'
        self.assertEqual(s.displayed_paise(page), 208966)


class Classify(unittest.TestCase):
    def test_outcomes(self):
        self.assertEqual(s.classify(200, 100, [100]), "correct")
        self.assertEqual(s.classify(200, 100, [200]), "overcharged")
        self.assertEqual(s.classify(200, 100, [100, 100]), "overcharged")
        self.assertEqual(s.classify(200, 100, [50]), "undercharged")
        self.assertEqual(s.classify(500, None, [100]), "charged_no_order")
        self.assertEqual(s.classify(500, None, []), "order_failed")
        self.assertEqual(s.classify(200, 100, []), "unverified")


class LedgerTest(unittest.TestCase):
    def test_orphan_is_counted_once_and_only_after_settling(self):
        ledger, now = s.Ledger(), time.time()
        ledger.started = now - 100
        charges = [(now - 30, "paid", 100), (now - 30, "lost", 250), (now - 1, "fresh", 100)]
        self.assertEqual(ledger.reconcile(charges, {"paid"}, now), ["lost"])
        self.assertEqual(ledger.reconcile(charges, {"paid"}, now), [])


def span(i, parent, service, ms, error=False, start=0):
    return {"start": start, "id": i, "parent": parent, "service": service, "name": i, "ms": ms, "error": error, "message": ""}


class Culprit(unittest.TestCase):
    def test_error_blames_the_deepest_failure(self):
        spans = [span("a", None, "frontend", 9, True), span("b", "a", "checkoutservice", 8, True),
                 span("c", "b", "shippingservice", 1, True), span("d", "b", "cartservice", 5)]
        self.assertEqual(s.culprit(spans, "errors")["service"], "shippingservice")

    def test_recovered_retry_is_not_blamed(self):
        spans = [span("a", None, "checkoutservice", 9, True),
                 span("pay1", "a", "checkoutservice", 1, True, start=1), span("pay1s", "pay1", "paymentservice", 1, True, start=1),
                 span("pay2", "a", "checkoutservice", 1, start=2),
                 span("ship", "a", "checkoutservice", 1, True, start=3), span("ships", "ship", "shippingservice", 1, True, start=3)]
        self.assertEqual(s.culprit(spans, "errors")["service"], "shippingservice")

    def test_latency_blames_unexplained_time(self):
        spans = [span("a", None, "frontend", 260), span("b", "a", "checkoutservice", 258),
                 span("c", "b", "cartservice", 250)]
        self.assertEqual(s.culprit(spans, "latency")["service"], "cartservice")

    def test_healthy_trace_has_no_error_culprit(self):
        self.assertIsNone(s.culprit([span("a", None, "frontend", 1)], "errors"))


if __name__ == "__main__":
    unittest.main()
