"""Pass rates with sample sizes and confidence intervals.

Rules (see D14-D15):
- `harness_error` samples are excluded from the pass-rate denominator (they are our failures,
  not the model's) and are always reported as `n_excluded` next to the rate.
- Every rate comes with the sample size it was computed from and a Wilson score interval.
- Nothing here compares models. A summary describes one set of samples.
- pass@k (D28) is the unbiased estimator of Chen et al. (2021), averaged over tasks. Its
  interval treats tasks, not samples, as the independent units, so repeated samples of one
  task don't make it look more certain than it is.
"""

from __future__ import annotations

import math
from collections import Counter
from collections.abc import Iterable
from dataclasses import asdict, dataclass

from .scoring import Category

CONFIDENCE = 0.95
Z_95 = 1.959963984540054  # two-sided 95% quantile of the standard normal
# Above this share of excluded samples, a summary is flagged as unreliable.
EXCLUDED_WARN_FRACTION = 0.05


def wilson_interval(passed: int, n: int, z: float = Z_95) -> tuple[float, float] | None:
    """Wilson score interval for a binomial proportion. None when n == 0.

    Chosen over the textbook "p +/- z*sqrt(p(1-p)/n)" (Wald) interval, which collapses to
    [1, 1] for 5/5 and [0, 0] for 0/5, claiming certainty from five samples. Wilson stays
    inside [0, 1] and behaves sensibly for small n and rates near 0 or 1.
    """
    if n < 0 or passed < 0 or passed > n:
        raise ValueError(f"invalid counts: passed={passed}, n={n}")
    if n == 0:
        return None
    p = passed / n
    denom = 1 + z * z / n
    center = (p + z * z / (2 * n)) / denom
    half = z * math.sqrt(p * (1 - p) / n + z * z / (4 * n * n)) / denom
    return max(0.0, center - half), min(1.0, center + half)


@dataclass(frozen=True)
class Summary:
    n_samples: int  # every sample, including excluded ones
    n_scored: int  # the pass-rate denominator
    n_excluded: int  # harness_error samples, left out of the rate
    passed: int
    pass_rate: float | None
    ci_low: float | None
    ci_high: float | None
    counts: dict[str, int]  # every category, zeros included, so absences are explicit
    confidence: float = CONFIDENCE
    ci_method: str = "wilson"
    warning: str | None = None

    def to_dict(self) -> dict:
        return asdict(self)


def summarize(categories: Iterable[str]) -> Summary:
    c = Counter(str(x) for x in categories)
    unknown = set(c) - {cat.value for cat in Category}
    if unknown:
        raise ValueError(f"unknown categories: {sorted(unknown)}")
    counts = {cat.value: c.get(cat.value, 0) for cat in Category}
    n_samples = sum(counts.values())
    n_excluded = counts[Category.HARNESS_ERROR.value]
    n_scored = n_samples - n_excluded
    passed = counts[Category.PASSED.value]
    ci = wilson_interval(passed, n_scored)
    warning = None
    if n_samples and n_excluded / n_samples > EXCLUDED_WARN_FRACTION:
        warning = (
            f"{n_excluded} of {n_samples} samples were harness errors and are excluded; "
            "fix the infrastructure before trusting this rate"
        )
    elif n_scored == 0:
        warning = "no scored samples"
    return Summary(
        n_samples=n_samples,
        n_scored=n_scored,
        n_excluded=n_excluded,
        passed=passed,
        pass_rate=passed / n_scored if n_scored else None,
        ci_low=ci[0] if ci else None,
        ci_high=ci[1] if ci else None,
        counts=counts,
        warning=warning,
    )


def pass_at_k(n: int, c: int, k: int) -> float:
    """Probability that at least one of k samples, drawn without replacement from n samples of
    which c passed, passes. Unbiased (Chen et al. 2021, "Evaluating Large Language Models
    Trained on Code"); computed as a product, which is numerically stable for large n."""
    if not 0 <= c <= n or k < 1 or k > n:
        raise ValueError(f"need 0 <= c <= n and 1 <= k <= n, got n={n} c={c} k={k}")
    if n - c < k:
        return 1.0
    prob_all_fail = 1.0
    for i in range(n - c + 1, n + 1):
        prob_all_fail *= 1.0 - k / i
    return 1.0 - prob_all_fail


def pass_at_k_summary(by_task: dict[str, list[str]], k: int, z: float = Z_95) -> dict:
    """Mean pass@k over tasks, with a 95% interval that treats tasks as the independent units.

    The interval is the Wilson interval for (mean * T) successes in T trials, T = number of
    tasks. Each task's pass@k lies in [0, 1], so its variance is at most mean * (1 - mean): the
    Bernoulli case, which this interval covers. It is therefore conservative when tasks have
    several samples, exact in form for one sample per task, and unlike mean +- z*SD/sqrt(T) it
    doesn't collapse to [1, 1] when every task passes (D28).

    Harness errors are left out of each task's n, as everywhere else. Tasks with fewer than k
    scored samples can't give an estimate and are counted in `tasks_skipped`.
    """
    values = []
    skipped = 0
    for cats in by_task.values():
        scored = [c for c in cats if c != Category.HARNESS_ERROR]
        if len(scored) < k:
            skipped += 1
            continue
        values.append(pass_at_k(len(scored), scored.count(Category.PASSED), k))
    t = len(values)
    out = {
        "k": k,
        "n_tasks": t,
        "tasks_skipped": skipped,
        "estimate": None,
        "ci_low": None,
        "ci_high": None,
        "confidence": CONFIDENCE,
        "ci_method": "wilson over tasks",
    }
    if t == 0:
        return out
    mean = sum(values) / t
    out["estimate"] = mean
    out["ci_low"], out["ci_high"] = _wilson_fraction(mean, t, z)
    return out


def _wilson_fraction(p: float, n: int, z: float = Z_95) -> tuple[float, float]:
    """Wilson interval for an observed fraction p of n trials (p need not be k/n exactly)."""
    denom = 1 + z * z / n
    center = (p + z * z / (2 * n)) / denom
    half = z * math.sqrt(p * (1 - p) / n + z * z / (4 * n * n)) / denom
    return max(0.0, center - half), min(1.0, center + half)


BASE_TEST = "test_base_inputs"


def humaneval_base_by_task(samples: list[dict]) -> dict[str, list[str]]:
    """Categories as if only the original HumanEval inputs counted (HumanEval+ tasks only).

    A sample passes on base inputs when its `test_base_inputs` passed, even if EvalPlus's added
    inputs then failed it. Every other sample keeps its own category: a sample killed for time
    or memory leaves no per-test outcomes, so it counts as a base failure (understating, never
    inflating, the base score). Harness errors stay harness errors (excluded). Returns {} when
    no sample has split tests, so other benchmarks are untouched.
    """
    if not any(BASE_TEST in (s["result"].get("tests") or {}) for s in samples):
        return {}
    by_task: dict[str, list[str]] = {}
    for s in samples:
        tests = s["result"].get("tests") or {}
        cat = s["result"]["category"]
        if cat != Category.HARNESS_ERROR and tests.get(BASE_TEST) == "passed":
            cat = Category.PASSED
        by_task.setdefault(s["task"]["id"], []).append(str(cat))
    return by_task


def summarize_samples(samples: Iterable[dict], ks: Iterable[int] | None = None) -> dict:
    """Overall and per-task summaries from sample records ({"task": {"id"}, "result": {...}})."""
    samples_list = list(samples)
    rows = [(s["task"]["id"], s["result"]["category"]) for s in samples_list]
    by_task: dict[str, list[str]] = {}
    for task_id, cat in rows:
        by_task.setdefault(task_id, []).append(cat)
    if ks is None:  # pass@1 always; pass@5 and pass@10 once every task has that many samples
        fewest = min((len(c) for c in by_task.values()), default=0)
        ks = [1, *(k for k in (5, 10) if fewest >= k)]
    base = humaneval_base_by_task(samples_list)
    return {
        "humaneval_base": pass_at_k_summary(base, 1) if base else None,
        "overall": summarize(cat for _, cat in rows).to_dict(),
        "by_task": {t: summarize(cats).to_dict() for t, cats in sorted(by_task.items())},
        "pass_at_k": {str(k): pass_at_k_summary(by_task, k) for k in ks},
        "note": (
            "The overall interval treats every sample as independent. Samples of the same task "
            "are correlated, so with several samples per task the true uncertainty is wider."
        ),
    }
