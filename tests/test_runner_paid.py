"""The runner's handling of paid models: the spending cap, refusals, and API failures.

A fake paid model returns each task's reference solution at a fixed cost, so the arithmetic is
exact. Needs Docker, because the runner validates tasks and runs code in the sandbox.
"""

import pytest

from evalharness.models import Completion, GenerationParams, MockModel, ModelSetupError
from evalharness.pricing import Budget, BudgetExceeded
from evalharness.runner import evaluate
from evalharness.tasks import load_tasks

pytestmark = pytest.mark.docker


class FakePaid:
    """Answers like mock-reference but claims to cost money. Labeled mock: never a real result."""

    is_mock = True
    paid = True
    model_id = "mock/fake-paid"

    def __init__(self, tasks, cost=0.01, worst=0.02, script=None):
        self._inner = MockModel(tasks, "reference")
        self.cost, self.worst = cost, worst
        # per call: "ok" | "refuse" | "error" | "setup" | "truncate"
        self.script = list(script or [])
        self.calls = 0

    def info(self):
        return {"provider": "fake"}

    def worst_case_usd(self, prompt, params):
        return self.worst

    def generate(self, prompt, params):
        self.calls += 1
        action = self.script.pop(0) if self.script else "ok"
        if action == "setup":
            raise ModelSetupError("credentials rejected")
        base = self._inner.generate(prompt, params)
        if action == "refuse":
            return Completion(
                "",
                self.model_id,
                True,
                0.0,
                cost_usd=self.cost,
                refused=True,
                refusal_detail="cyber: declined",
                stop_reason="refusal",
            )
        if action == "error":
            return Completion("", self.model_id, True, 0.0, error="OverloadedError: busy")
        if action == "truncate":
            return Completion(
                "```python\ndef rle_encode(s):\n    return (",
                self.model_id,
                True,
                0.0,
                cost_usd=self.cost,
                stop_reason="max_tokens",
            )
        return Completion(
            base.text,
            self.model_id,
            True,
            0.0,
            cost_usd=self.cost,
            usage={"input_tokens": 10, "output_tokens": 20},
        )


@pytest.fixture
def one_task():
    return load_tasks(ids=["rle_encode"])


def test_paid_model_needs_a_cap(one_task):
    with pytest.raises(BudgetExceeded):
        evaluate(one_task, FakePaid(one_task), GenerationParams(), samples=1)


def test_budget_stops_the_run_and_marks_it_incomplete(one_task):
    # Cap $0.05, worst case $0.02, actual $0.01. Reservations: 0.02, 0.01+0.02, 0.02+0.02,
    # 0.03+0.02, then 0.04+0.02 > 0.05 -> stop after 4 samples, never above the cap.
    model = FakePaid(one_task, cost=0.01, worst=0.02)
    run = evaluate(one_task, model, GenerationParams(), samples=10, budget=Budget(0.05))
    assert len(run["samples"]) == 4 and model.calls == 4
    assert run["incomplete"]["reason"] == "budget"
    assert run["budget"]["spent_usd"] == pytest.approx(0.04)
    assert run["totals"]["cost_usd"] == pytest.approx(0.04)
    assert run["totals"]["output_tokens"] == 80


def test_refusal_and_api_error_are_distinct_outcomes(one_task):
    model = FakePaid(one_task, script=["ok", "refuse", "error"])
    run = evaluate(one_task, model, GenerationParams(), samples=3, budget=Budget(1.0))
    cats = [s["result"]["category"] for s in run["samples"]]
    assert cats == ["passed", "refused", "harness_error"]
    # Nothing ran in the sandbox for the refusal or the failed call.
    assert run["samples"][1]["sandbox"] is None and run["samples"][2]["sandbox"] is None
    assert run["samples"][1]["generation"]["refused"] is True
    assert run["incomplete"] is None


def test_setup_error_stops_the_run_but_keeps_finished_samples(one_task):
    model = FakePaid(one_task, script=["ok", "setup"])
    run = evaluate(one_task, model, GenerationParams(), samples=5, budget=Budget(1.0))
    assert len(run["samples"]) == 1
    assert run["incomplete"] == {"reason": "model_setup", "detail": "credentials rejected"}
    assert run["budget"]["spent_usd"] == pytest.approx(0.01)  # the reservation was released


def test_a_budget_stopped_run_resumes_without_paying_twice(one_task):
    # First attempt: cap $0.05 stops after 4 of 6 samples (see the budget test above).
    first = evaluate(
        one_task, FakePaid(one_task), GenerationParams(), samples=6, budget=Budget(0.05)
    )
    assert len(first["samples"]) == 4 and first["incomplete"]["reason"] == "budget"
    # Resume with a $0.10 cap for the whole run: $0.04 is already spent, so 2 more fit.
    model = FakePaid(one_task)
    run = evaluate(
        one_task,
        model,
        GenerationParams(),
        samples=6,
        budget=Budget(0.10),
        run_id=first["run_id"],
        resume=first["samples"],
    )
    assert model.calls == 2  # only the missing samples were generated
    assert run["run_id"] == first["run_id"] and run["resumed_samples"] == 4
    assert [s["sample_index"] for s in run["samples"]] == list(range(6))
    assert run["samples"][:4] == first["samples"]  # kept exactly as scored
    assert run["incomplete"] is None
    assert run["totals"]["cost_usd"] == pytest.approx(0.06)
    assert run["budget"]["spent_usd"] == pytest.approx(0.06)


def test_resume_refuses_another_model_or_a_changed_task(one_task):
    from evalharness.errors import HarnessError

    first = evaluate(one_task, FakePaid(one_task), GenerationParams(), budget=Budget(1.0))
    other = [{**s, "model_id": "mock/someone-else"} for s in first["samples"]]
    with pytest.raises(HarnessError, match="checkpoint is for"):
        evaluate(one_task, FakePaid(one_task), GenerationParams(), budget=Budget(1.0), resume=other)
    stale = [{**s, "task": {**s["task"], "content_hash": "0" * 64}} for s in first["samples"]]
    with pytest.raises(HarnessError, match="changed since it was scored"):
        evaluate(one_task, FakePaid(one_task), GenerationParams(), budget=Budget(1.0), resume=stale)


def test_truncated_responses_are_counted_and_scored_as_written(one_task):
    model = FakePaid(one_task, script=["truncate", "ok", "truncate"])
    run = evaluate(one_task, model, GenerationParams(), samples=3, budget=Budget(1.0))
    assert run["totals"]["truncated"] == 2
    cats = [s["result"]["category"] for s in run["samples"]]
    assert cats == ["syntax_error", "passed", "syntax_error"]
