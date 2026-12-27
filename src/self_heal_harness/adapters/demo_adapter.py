"""Deterministic offline rule-based adapter for reproducible E2E demos and CI verification."""

from __future__ import annotations

import time
from dataclasses import dataclass
from typing import Any, List, Mapping, Optional, Sequence, Tuple, Union

from self_heal_harness.adapters import AdapterContext
from self_heal_harness.models import DispatchResult


@dataclass(frozen=True)
class FixRule:
    """A deterministic find-and-replace remediation rule applied inside an isolated worktree."""

    name: str
    file_glob: str
    find_text: str
    replace_text: str
    description: str = ""


    @classmethod
    def from_dict(cls, raw: Mapping[str, Any]) -> FixRule:
        return cls(
            name=str(raw.get("name") or "custom-rule"),
            file_glob=str(raw["file_glob"]),
            find_text=str(raw["find_text"]),
            replace_text=str(raw["replace_text"]),
            description=str(raw.get("description") or ""),
        )


def _coerce_fix_rule(item: Union[FixRule, Mapping[str, Any]]) -> FixRule:
    if isinstance(item, FixRule):
        return item
    if isinstance(item, Mapping):
        return FixRule.from_dict(item)
    raise TypeError(f"Expected FixRule or mapping for rule, got {type(item).__name__}")


BUILTIN_DEMO_RULES: Tuple[FixRule, ...] = (
    FixRule(
        name="fix-tier-discount-sign",
        file_glob="**/calculator.py",
        find_text="discounted = subtotal * (1.0 + discount_rate)  # BUG: wrong sign",
        replace_text="discounted = subtotal * (1.0 - discount_rate)",
        description="Fixed inverted discount formula (subtracting discount_rate instead of adding).",
    ),
    FixRule(
        name="fix-overage-boundary",
        file_glob="**/calculator.py",
        find_text="overage_units = max(0, units - included_units + 1)  # BUG: off-by-one",
        replace_text="overage_units = max(0, units - included_units)",
        description="Removed off-by-one bias when computing overage billing units.",
    ),
    FixRule(
        name="fix-rate-limiter-refill",
        file_glob="**/rate_limiter.py",
        find_text="self.tokens = min(self.capacity, self.tokens - elapsed * self.refill_per_sec)  # BUG: drains instead of refilling",
        replace_text="self.tokens = min(self.capacity, self.tokens + elapsed * self.refill_per_sec)",
        description="Fixed token bucket refill sign so elapsed time replenishes capacity.",
    ),
    FixRule(
        name="fix-contract-currency-field",
        file_glob="**/app.py",
        find_text='"currency_code": quote.currency,  # BUG: contract drift',
        replace_text='"currency": quote.currency,',
        description="Restored response field name from 'currency_code' back to contracted 'currency'.",
    ),
)


class RuleBasedDemoAdapter:
    """Deterministic, zero-network self-healing adapter for repeatable E2E demos and CI suites.

    Applies explicit FixRules strictly inside `context.worktree_path`. When no rule matches
    (such as an intentional unfixable design/policy conflict in circuit-breaker demos),
    it leaves the worktree untouched and reports failure so re-verification accurately fails
    and the circuit breaker can trip.
    """

    name = "demo"

    def __init__(
        self,
        *,
        rules: Optional[Sequence[Union[FixRule, Mapping[str, Any]]]] = None,
        allow_builtin_demo_rules: bool = True,
    ) -> None:
        collected: List[FixRule] = [_coerce_fix_rule(r) for r in (rules or ())]
        if allow_builtin_demo_rules:
            collected.extend(BUILTIN_DEMO_RULES)
        self.rules = tuple(collected)

    def is_available(self) -> bool:
        return True

    def dispatch(self, context: AdapterContext) -> DispatchResult:
        t0 = time.perf_counter()
        wt = context.worktree_path
        modified: List[str] = []
        applied_descriptions: List[str] = []

        for rule in self.rules:
            for candidate in sorted(wt.glob(rule.file_glob)):
                if not candidate.is_file():
                    continue
                try:
                    original = candidate.read_text(encoding="utf-8")
                except OSError:
                    continue
                if rule.find_text not in original:
                    continue
                updated = original.replace(rule.find_text, rule.replace_text, 1)
                candidate.write_text(updated, encoding="utf-8")
                rel = str(candidate.relative_to(wt))
                if rel not in modified:
                    modified.append(rel)
                applied_descriptions.append(rule.description or f"Applied rule {rule.name}")

        duration_ms = (time.perf_counter() - t0) * 1000.0
        if modified:
            return DispatchResult(
                adapter_name=self.name,
                ok=True,
                summary=" ".join(applied_descriptions),
                session_id=f"demo-{context.ticket.ticket_id}-a{context.attempt_number}",
                exit_code=0,
                duration_ms=duration_ms,
                modified_files=tuple(modified),
                metadata={"applied_rules": len(applied_descriptions)},
            )

        return DispatchResult(
            adapter_name=self.name,
            ok=False,
            summary=(
                "No deterministic rule matched this failure; leaving worktree unchanged "
                "so re-verification records the failure for circuit-breaker / human escalation."
            ),
            session_id=f"demo-{context.ticket.ticket_id}-a{context.attempt_number}",
            exit_code=1,
            duration_ms=duration_ms,
            stderr="No matching deterministic patch rule found.",
        )
