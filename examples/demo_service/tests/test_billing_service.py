"""Unit test suite for the demo billing & rate-limiter service."""

from __future__ import annotations

import unittest

from billing_service.app import DEFAULT_PLANS, format_quote_payload
from billing_service.calculator import BillingPlan, calculate_invoice
from billing_service.rate_limiter import TokenBucketRateLimiter


class FakeClock:
    def __init__(self, start: float = 100.0) -> None:
        self.now = start

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


class BillingServiceTests(unittest.TestCase):
    def test_base_usage_within_included_units(self) -> None:
        plan = DEFAULT_PLANS["starter"]
        quote = calculate_invoice(80, plan, discount_rate=0.0, tax_rate=0.08)
        self.assertEqual(quote.overage_units, 0)
        self.assertEqual(quote.subtotal, 20.0)
        self.assertEqual(quote.tax, 1.6)
        self.assertEqual(quote.total, 21.6)

    def test_overage_and_discount_application(self) -> None:
        plan = BillingPlan(plan_id="starter", base_fee=20.0, included_units=100, overage_unit_price=0.25)
        # 140 units => 40 overage => subtotal = 20 + 10 = 30.0
        # 10% discount => discounted_subtotal = 27.0
        # 8% tax => 2.16 => total = 29.16
        quote = calculate_invoice(140, plan, discount_rate=0.10, tax_rate=0.08)
        self.assertEqual(quote.overage_units, 40)
        self.assertEqual(quote.subtotal, 30.0)
        self.assertEqual(quote.discounted_subtotal, 27.0)
        self.assertEqual(quote.tax, 2.16)
        self.assertEqual(quote.total, 29.16)

    def test_contract_payload_schema(self) -> None:
        quote = calculate_invoice(100, DEFAULT_PLANS["starter"], discount_rate=0.0, tax_rate=0.08)
        payload = format_quote_payload(quote)
        self.assertEqual(payload["schema_version"], "billing-quote/v1")
        self.assertEqual(payload["currency"], "USD")
        self.assertEqual(payload["total"], 21.6)

    def test_rate_limiter_refill_and_exhaustion(self) -> None:
        clock = FakeClock(0.0)
        limiter = TokenBucketRateLimiter(capacity=3.0, refill_per_sec=1.0, clock=clock)
        self.assertTrue(limiter.allow(1.0))
        self.assertTrue(limiter.allow(2.0))
        self.assertFalse(limiter.allow(1.0))
        clock.advance(2.0)
        self.assertTrue(limiter.allow(2.0))
        self.assertEqual(limiter.remaining(), 0.0)


if __name__ == "__main__":
    unittest.main()
