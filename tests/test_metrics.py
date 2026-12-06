import math

import pytest

from evalharness.metrics import (
    pass_at_k,
    pass_at_k_summary,
    summarize,
    summarize_samples,
    wilson_interval,
)
from evalharness.scoring import Category

from .fakes import make_run


def wilson_by_quadratic(k, n, z=1.959963984540054):
    """Independent derivation: solve |p_hat - p| = z * sqrt(p(1-p)/n) for p."""
    ph = k / n
    a = 1 + z * z / n
    b = -(2 * ph + z * z / n)
    c = ph * ph
    disc = math.sqrt(b * b - 4 * a * c)
    return (-b - disc) / (2 * a), (-b + disc) / (2 * a)


@pytest.mark.parametrize(
    "k,n,low,high",
    [
        (0, 10, 0.0, 0.2775),  # commonly published reference values
        (10, 10, 0.7225, 1.0),
        (4, 10, 0.1682, 0.6873),
        (5, 5, 0.5655, 1.0),
    ],
)
def test_wilson_matches_reference_values(k, n, low, high):
    lo, hi = wilson_interval(k, n)
    assert lo == pytest.approx(low, abs=1e-4) and hi == pytest.approx(high, abs=1e-4)


@pytest.mark.parametrize("k,n", [(1, 3), (7, 20), (50, 100), (999, 1000)])
def test_wilson_matches_independent_derivation(k, n):
    assert wilson_interval(k, n) == pytest.approx(wilson_by_quadratic(k, n), abs=1e-12)


def test_wilson_narrows_as_n_grows_and_never_claims_certainty():
    small, large = wilson_interval(5, 10), wilson_interval(500, 1000)
    assert (small[1] - small[0]) > (large[1] - large[0])
    assert wilson_interval(5, 5)[0] < 1.0  # 5/5 is not proof of a 100% pass rate


def test_wilson_edge_cases():
    assert wilson_interval(0, 0) is None
    with pytest.raises(ValueError):
        wilson_interval(3, 2)


def test_harness_errors_are_excluded_from_the_denominator_and_reported():
    s = summarize(["passed"] * 4 + ["wrong_answer"] * 5 + ["harness_error"])
    assert (s.n_samples, s.n_scored, s.n_excluded, s.passed) == (10, 9, 1, 4)
    assert s.pass_rate == pytest.approx(4 / 9)
    assert (s.ci_low, s.ci_high) == pytest.approx(wilson_interval(4, 9))
    assert s.warning and "excluded" in s.warning  # 10% excluded is above the 5% threshold


def test_counts_list_every_category_including_zeros():
    s = summarize(["passed"])
    assert set(s.counts) == {c.value for c in Category}
    assert s.counts["timeout"] == 0 and s.warning is None


def test_all_excluded_gives_no_rate():
    s = summarize(["harness_error"] * 3)
    assert s.n_scored == 0 and s.pass_rate is None and s.ci_low is None and s.warning


def test_unknown_category_is_rejected():
    with pytest.raises(ValueError):
        summarize(["passed", "kinda_passed"])


def test_summarize_samples_overall_and_by_task():
    run = make_run("r1", {"a": ["passed", "passed"], "b": ["timeout", "passed"]})
    m = summarize_samples(run["samples"])
    assert m["overall"]["passed"] == 3 and m["overall"]["n_scored"] == 4
    assert m["by_task"]["a"]["pass_rate"] == 1.0
    assert m["by_task"]["b"]["counts"]["timeout"] == 1
    assert "independent" in m["note"]


# --- pass@k (D28) ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("n", "c", "k"), [(1, 0, 1), (1, 1, 1), (10, 3, 1), (10, 3, 5), (20, 0, 10), (200, 17, 10)]
)
def test_pass_at_k_matches_the_combinatorial_definition(n, c, k):
    assert pass_at_k(n, c, k) == pytest.approx(1 - math.comb(n - c, k) / math.comb(n, k))


def test_pass_at_1_is_the_pass_fraction_and_all_pass_is_one():
    assert pass_at_k(10, 3, 1) == pytest.approx(0.3)
    assert pass_at_k(5, 5, 3) == 1.0
    assert pass_at_k(5, 3, 3) == 1.0  # only 2 failures, so any 3 contain a pass


@pytest.mark.parametrize(("n", "c", "k"), [(3, 4, 1), (3, 1, 0), (3, 1, 4), (3, -1, 1)])
def test_pass_at_k_rejects_impossible_inputs(n, c, k):
    with pytest.raises(ValueError):
        pass_at_k(n, c, k)


def test_pass_at_k_summary_averages_tasks_not_samples():
    # Task a: 1 of 1 passes. Task b: 1 of 3. Pooled samples would say 2/4 = 50%; per task the
    # mean is (1 + 1/3) / 2.
    s = pass_at_k_summary({"a": ["passed"], "b": ["passed", "wrong_answer", "timeout"]}, 1)
    assert s["estimate"] == pytest.approx(2 / 3)
    assert s["n_tasks"] == 2 and s["tasks_skipped"] == 0
    assert 0.0 <= s["ci_low"] < s["estimate"] < s["ci_high"] <= 1.0


def test_pass_at_k_summary_excludes_harness_errors_and_skips_short_tasks():
    s = pass_at_k_summary({"a": ["passed", "harness_error"], "b": ["wrong_answer"] * 3}, 2)
    assert s["n_tasks"] == 1 and s["tasks_skipped"] == 1
    assert s["estimate"] == 0.0
    assert s["ci_low"] == 0.0 and s["ci_high"] > 0.5  # one task says little


def test_pass_at_k_interval_does_not_collapse_when_every_task_passes():
    s = pass_at_k_summary({str(i): ["passed"] for i in range(5)}, 1)
    assert s["estimate"] == 1.0 and s["ci_high"] == 1.0
    assert s["ci_low"] < 0.6  # five tasks can't prove a 100% pass rate


def test_pass_at_1_with_one_sample_per_task_matches_wilson_over_tasks():
    by_task = {str(i): ["passed" if i < 7 else "wrong_answer"] for i in range(10)}
    s = pass_at_k_summary(by_task, 1)
    assert (s["ci_low"], s["ci_high"]) == pytest.approx(wilson_interval(7, 10))


def test_summarize_samples_picks_k_from_the_samples_per_task():
    def sample(task, cat):
        return {"task": {"id": task}, "result": {"category": cat}}

    one_each = [sample("a", "passed"), sample("b", "wrong_answer")]
    assert list(summarize_samples(one_each)["pass_at_k"]) == ["1"]
    five_each = [sample(t, "passed") for t in "ab" for _ in range(5)]
    assert list(summarize_samples(five_each)["pass_at_k"]) == ["1", "5"]


# --- HumanEval (original inputs only) score --------------------------------------------------


def _he(task, cat, base=None):
    tests = {} if base is None else {"test_base_inputs": base, "test_plus_inputs": "failed"}
    return {"task": {"id": task}, "result": {"category": cat, "tests": tests}}


def test_humaneval_base_counts_a_base_pass_that_failed_plus_inputs():
    samples = [
        _he("HumanEval_000", "passed", "passed"),
        _he("HumanEval_001", "wrong_answer", "passed"),  # caught only by EvalPlus inputs
        _he("HumanEval_002", "wrong_answer", "failed"),
        _he("HumanEval_003", "harness_error"),  # excluded, as everywhere
    ]
    m = summarize_samples(samples)
    assert m["pass_at_k"]["1"]["estimate"] == pytest.approx(1 / 3)
    assert m["humaneval_base"]["estimate"] == pytest.approx(2 / 3)
    assert m["humaneval_base"]["n_tasks"] == 3


def test_a_killed_sample_counts_as_a_base_failure_not_a_missing_one():
    # Found in review: a timeout leaves no per-test outcomes. Dropping it from the base
    # denominator inflated the base score (here it would have read 100%).
    samples = [_he("HumanEval_000", "passed", "passed"), _he("HumanEval_000", "timeout")]
    m = summarize_samples(samples)
    assert m["pass_at_k"]["1"]["estimate"] == pytest.approx(0.5)
    assert m["humaneval_base"]["estimate"] == pytest.approx(0.5)
    all_timeouts = [_he("HumanEval_000", "passed", "passed"), _he("HumanEval_001", "timeout")]
    assert summarize_samples(all_timeouts)["humaneval_base"]["n_tasks"] == 2


def test_humaneval_base_is_absent_for_other_benchmarks():
    samples = [{"task": {"id": "rle_encode"}, "result": {"category": "passed", "tests": {}}}]
    assert summarize_samples(samples)["humaneval_base"] is None
    old_records = [{"task": {"id": "rle_encode"}, "result": {"category": "passed"}}]
    assert summarize_samples(old_records)["humaneval_base"] is None
