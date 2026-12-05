import pytest

from evalharness.pricing import (
    Budget,
    BudgetExceeded,
    PriceUnknown,
    cost_usd,
    estimate_input_tokens,
    worst_case_usd,
)


def test_cost_matches_published_prices():
    # Opus 5.5: $4 in / $20 out per million tokens.
    assert cost_usd("claude-opus-5-5", {"input_tokens": 1_000_000}) == pytest.approx(4.0)
    assert cost_usd("claude-opus-5-5", {"output_tokens": 1_000_000}) == pytest.approx(20.0)
    # Haiku 5.5: $0.10 / $0.50.
    u = {"input_tokens": 400, "output_tokens": 1500}
    assert cost_usd("claude-haiku-5-5", u) == pytest.approx((400 * 0.10 + 1500 * 0.50) / 1e6)
    # Cache reads are cheaper than fresh input; cache writes cost more.
    assert cost_usd("claude-sonnet-5-5", {"cache_read_input_tokens": 1_000_000}) == pytest.approx(
        0.10
    )
    assert cost_usd("claude-sonnet-5-5", {"cache_creation_input_tokens": 1_000_000}) == (
        pytest.approx(2.5)
    )


def test_unknown_model_and_out_of_range_prices_refuse_to_guess():
    with pytest.raises(PriceUnknown):
        cost_usd("claude-made-up", {"input_tokens": 1})
    with pytest.raises(PriceUnknown):
        cost_usd("claude-haiku-5-5", {"input_tokens": 100_001})


def test_input_estimate_over_reserves():
    # ~4 characters per token is typical, so the estimate must be at least len/4.
    text = "def f(x):\n    return x\n" * 100
    assert estimate_input_tokens(text) >= len(text) / 4


def test_budget_stops_before_overspending():
    b = Budget(0.10)
    wc = worst_case_usd("claude-opus-5-5", 500, 2000)  # 0.002 + 0.04 = 0.042
    b.reserve(wc)
    b.settle(wc, 0.03)
    b.reserve(wc)
    b.settle(wc, 0.03)  # spent 0.06; another worst case (0.042) would pass 0.10
    with pytest.raises(BudgetExceeded):
        b.reserve(wc)
    assert b.spent_usd == pytest.approx(0.06)


def test_budget_requires_a_cap_for_paid_calls():
    with pytest.raises(BudgetExceeded, match="--max-cost-usd"):
        Budget(None).reserve(0.01)
    with pytest.raises(ValueError):
        Budget(-1)
