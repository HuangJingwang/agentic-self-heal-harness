"""Minimal stdlib HTTP facade for the demo billing service."""

from __future__ import annotations

import json
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Dict

from billing_service.calculator import BillingPlan, InvoiceQuote, calculate_invoice
from billing_service.rate_limiter import TokenBucketRateLimiter

DEFAULT_PLANS: Dict[str, BillingPlan] = {
    "starter": BillingPlan(plan_id="starter", base_fee=20.0, included_units=100, overage_unit_price=0.25),
    "pro": BillingPlan(plan_id="pro", base_fee=99.0, included_units=1000, overage_unit_price=0.10),
}


def format_quote_payload(quote: InvoiceQuote) -> Dict[str, Any]:
    """Serialize an InvoiceQuote to the public JSON API contract."""
    return {
        "schema_version": "billing-quote/v1",
        "plan_id": quote.plan_id,
        "units": quote.units,
        "overage_units": quote.overage_units,
        "subtotal": quote.subtotal,
        "discounted_subtotal": quote.discounted_subtotal,
        "tax": quote.tax,
        "total": quote.total,
        "currency": quote.currency,
    }


def make_handler(limiter: TokenBucketRateLimiter) -> type:
    class BillingHandler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            return

        def _send_json(self, status: int, body: Dict[str, Any]) -> None:
            raw = json.dumps(body).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def do_GET(self) -> None:  # noqa: N802
            if self.path == "/health":
                self._send_json(200, {"status": "ok", "service": "billing-demo", "remaining_tokens": limiter.remaining()})
                return
            self._send_json(404, {"error": "not_found"})

        def do_POST(self) -> None:  # noqa: N802
            if self.path != "/quote":
                self._send_json(404, {"error": "not_found"})
                return
            if not limiter.allow(1.0):
                self._send_json(429, {"error": "rate_limited"})
                return
            length = int(self.headers.get("Content-Length", "0"))
            raw = self.rfile.read(length) if length > 0 else b"{}"
            req = json.loads(raw.decode("utf-8"))
            plan_id = str(req.get("plan_id", "starter"))
            plan = DEFAULT_PLANS.get(plan_id)
            if plan is None:
                self._send_json(400, {"error": "unknown_plan"})
                return
            quote = calculate_invoice(
                int(req.get("units", 0)),
                plan,
                discount_rate=float(req.get("discount_rate", 0.0)),
                tax_rate=float(req.get("tax_rate", 0.08)),
            )
            self._send_json(200, format_quote_payload(quote))

    return BillingHandler


def create_server(host: str = "127.0.0.1", port: int = 8099) -> ThreadingHTTPServer:
    limiter = TokenBucketRateLimiter(capacity=50, refill_per_sec=10)
    return ThreadingHTTPServer((host, port), make_handler(limiter))


if __name__ == "__main__":
    quote = calculate_invoice(140, DEFAULT_PLANS["starter"], discount_rate=0.10, tax_rate=0.08)
    print(json.dumps(format_quote_payload(quote), indent=2))
