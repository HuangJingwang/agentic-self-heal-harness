"""Tiered usage billing calculator with discount and tax rounding."""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class BillingPlan:
    """Subscription plan pricing parameters."""

    plan_id: str
    base_fee: float
    included_units: int
    overage_unit_price: float
    currency: str = "USD"


@dataclass(frozen=True)
class InvoiceQuote:
    """Calculated invoice breakdown."""

    plan_id: str
    units: int
    overage_units: int
    subtotal: float
    discounted_subtotal: float
    tax: float
    total: float
    currency: str = "USD"


def calculate_invoice(
    units: int,
    plan: BillingPlan,
    *,
    discount_rate: float = 0.0,
    tax_rate: float = 0.08,
) -> InvoiceQuote:
    """Compute tiered usage invoice with validation, discount, and sales tax."""
    if units < 0:
        raise ValueError("units must be non-negative")
    if not (0.0 <= discount_rate < 1.0):
        raise ValueError("discount_rate must be within [0.0, 1.0)")
    if not (0.0 <= tax_rate <= 0.5):
        raise ValueError("tax_rate must be within [0.0, 0.5]")

    overage_units = max(0, units - plan.included_units)
    subtotal = round(plan.base_fee + overage_units * plan.overage_unit_price, 2)
    discounted = subtotal * (1.0 - discount_rate)
    discounted_subtotal = round(discounted, 2)
    tax = round(discounted_subtotal * tax_rate, 2)
    total = round(discounted_subtotal + tax, 2)

    return InvoiceQuote(
        plan_id=plan.plan_id,
        units=units,
        overage_units=overage_units,
        subtotal=subtotal,
        discounted_subtotal=discounted_subtotal,
        tax=tax,
        total=total,
        currency=plan.currency,
    )
