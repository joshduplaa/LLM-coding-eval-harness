"""Model prices and the spending guard.

Prices are USD per million tokens, copied from Anthropic's published list (PRICES_AS_OF). They
are only used to *estimate and cap* spending; the provider's bill is the truth. Every run record
stores the price table version so a cost figure can be re-derived later.

The guard works on worst cases: before a request it reserves (input tokens + max_tokens) at the
model's price. If that reservation would push the run past its cap, the request is not sent.
After the response it replaces the reservation with the measured cost. A run can therefore never
spend more than its cap, even if every response used all of max_tokens.
"""

from __future__ import annotations

from dataclasses import dataclass

from .errors import HarnessError

PRICES_AS_OF = "2026-11-03"


@dataclass(frozen=True)
class Price:
    input: float  # $ per million input tokens
    output: float  # $ per million output tokens (thinking tokens are billed as output)
    cache_read: float
    cache_write: float  # 5-minute cache writes cost 1.25x input


def _p(inp: float, out: float, cache_read: float | None = None) -> Price:
    return Price(inp, out, inp * 0.1 if cache_read is None else cache_read, inp * 1.25)


# Claude Haiku 5.5's price applies to prompts up to 100K tokens; our prompts are far smaller,
# and estimate() refuses to price anything above that rather than guess.
PRICES: dict[str, Price] = {
    "claude-haiku-5-5": _p(0.10, 0.50),
    "claude-sonnet-5-5": _p(2.00, 10.00, cache_read=0.10),
    "claude-opus-5-5": _p(4.00, 20.00, cache_read=0.20),
}
HAIKU_PRICE_LIMIT_TOKENS = 100_000


class PriceUnknown(ValueError):
    pass


def price_for(model: str) -> Price:
    try:
        return PRICES[model]
    except KeyError:
        raise PriceUnknown(
            f"no price on file for {model!r}; add it to pricing.PRICES before spending money"
        ) from None


def cost_usd(model: str, usage: dict) -> float:
    """Cost of one response from its usage block (Anthropic field names)."""
    p = price_for(model)
    total_in = (
        (usage.get("input_tokens") or 0)
        + (usage.get("cache_read_input_tokens") or 0)
        + (usage.get("cache_creation_input_tokens") or 0)
    )
    if model == "claude-haiku-5-5" and total_in > HAIKU_PRICE_LIMIT_TOKENS:
        raise PriceUnknown("Claude Haiku 5.5 prompts over 100K tokens use a different price")
    return (
        (usage.get("input_tokens") or 0) * p.input
        + (usage.get("output_tokens") or 0) * p.output
        + (usage.get("cache_read_input_tokens") or 0) * p.cache_read
        + (usage.get("cache_creation_input_tokens") or 0) * p.cache_write
    ) / 1_000_000


def worst_case_usd(model: str, input_tokens: int, max_tokens: int) -> float:
    return cost_usd(model, {"input_tokens": input_tokens, "output_tokens": max_tokens})


def estimate_input_tokens(text: str) -> int:
    """A deliberately high estimate (about 2.5 characters per token, plus framing).

    Real tokenizers average 3-4 characters per token on English and code, so this over-reserves,
    which is the safe direction for a spending cap.
    """
    return len(text) * 2 // 5 + 64


class BudgetExceeded(HarnessError):
    pass


class Budget:
    """A hard cap on one run's spending. Not thread-safe; one runner owns it."""

    def __init__(self, cap_usd: float | None):
        if cap_usd is not None and cap_usd < 0:
            raise ValueError("budget cap must be >= 0")
        self.cap_usd = cap_usd
        self.spent_usd = 0.0
        self._reserved = 0.0

    def reserve(self, worst_case: float) -> None:
        if self.cap_usd is None:
            raise BudgetExceeded("paid model calls need a spending cap (--max-cost-usd)")
        if self.spent_usd + self._reserved + worst_case > self.cap_usd + 1e-12:
            raise BudgetExceeded(
                f"next request could cost up to ${worst_case:.4f}; spent ${self.spent_usd:.4f} "
                f"of the ${self.cap_usd:.2f} cap"
            )
        self._reserved += worst_case

    def settle(self, reserved: float, actual: float) -> None:
        self._reserved = max(0.0, self._reserved - reserved)
        self.spent_usd += actual

    def to_dict(self) -> dict:
        return {
            "cap_usd": self.cap_usd,
            "spent_usd": round(self.spent_usd, 6),
            "prices_as_of": PRICES_AS_OF,
        }
