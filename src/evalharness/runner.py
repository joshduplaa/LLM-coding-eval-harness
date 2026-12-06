"""Orchestration: validate a task, generate samples, run them in the sandbox, build records.

Every record carries what you need to reproduce it: the harness version and git commit, the task
id, version and content hash, the model id and parameters, the exact prompt and prompt-template
version, the raw completion, the extracted code, the sandbox image ID and limits, the test output,
the exit status, and the duration.
"""

from __future__ import annotations

import datetime as dt
import os
import platform
import subprocess
import uuid
from dataclasses import dataclass, field
from pathlib import Path

from . import __version__
from .errors import HarnessError, TaskValidationError
from .models import Completion, GenerationParams, Model, ModelSetupError
from .pricing import Budget, BudgetExceeded
from .prompts import PROMPT_TEMPLATE_VERSION, build_prompt, extract_code, prompt_template_id
from .sandbox import (
    DEFAULT_IMAGE,
    DEFAULT_RUNTIME,
    SandboxLimits,
    SandboxOutcome,
    run_in_sandbox,
)
from .scoring import Category, Verdict, classify
from .tasks import Task

_REPO = Path(__file__).resolve().parents[2]


def harness_info() -> dict:
    commit, dirty = None, None
    try:
        commit = subprocess.run(
            ["git", "-C", str(_REPO), "rev-parse", "HEAD"],
            capture_output=True,
            text=True,
            timeout=5,
            check=True,
        ).stdout.strip()
        dirty = bool(
            subprocess.run(
                ["git", "-C", str(_REPO), "status", "--porcelain"],
                capture_output=True,
                text=True,
                timeout=5,
                check=True,
            ).stdout.strip()
        )
    except (OSError, subprocess.SubprocessError):
        pass
    return {
        "version": __version__,
        "git_commit": commit,
        "git_dirty": dirty,
        "python": platform.python_version(),
        "prompt_template_version": PROMPT_TEMPLATE_VERSION,
    }


def _now() -> str:
    return dt.datetime.now(dt.UTC).isoformat(timespec="seconds")


# Claude reports "max_tokens"; OpenAI-compatible servers (Ollama) report "length".
TRUNCATED_STOP_REASONS = frozenset({"max_tokens", "length"})


def new_run_id() -> str:
    return f"{dt.datetime.now(dt.UTC):%Y%m%dT%H%M%SZ}-{uuid.uuid4().hex[:8]}"


def _index_resumed(records: list[dict], tasks: list[Task], model_id: str) -> dict:
    hashes = {t.id: t.content_hash for t in tasks}
    done: dict[tuple[str, int], dict] = {}
    for rec in records:
        tid = rec["task"]["id"]
        if rec.get("model_id") != model_id:
            raise HarnessError(
                f"cannot resume: checkpoint is for {rec.get('model_id')!r}, not {model_id!r}"
            )
        if tid in hashes and rec["task"]["content_hash"] != hashes[tid]:
            raise HarnessError(f"cannot resume: task {tid!r} changed since it was scored")
        done[(tid, rec["sample_index"])] = rec
    return done


def _count(totals: dict, generation: dict) -> None:
    usage = generation.get("usage") or {}
    for k in ("input_tokens", "output_tokens"):
        totals[k] += usage.get(k) or 0
    totals["cost_usd"] += generation.get("cost_usd") or 0.0
    if generation.get("stop_reason") in TRUNCATED_STOP_REASONS:
        totals["truncated"] += 1


def per_test_outcomes(sandbox_summary: dict | None) -> dict[str, str]:
    """Each test function's outcome ("passed", "failed", ...), keyed by function name. A failure
    in setup or teardown wins over a passed call."""
    out: dict[str, str] = {}
    for r in ((sandbox_summary or {}).get("report") or {}).get("results") or []:
        name = str(r.get("nodeid", "")).rsplit("::", 1)[-1]
        outcome = r.get("outcome")
        if name and outcome and (out.get(name) in (None, "passed")):
            out[name] = outcome
    return out


def task_files(task: Task, solution_code: str) -> dict[str, str]:
    """The files one sandbox run gets. A task's prelude (a benchmark prompt's imports and helper
    functions) goes before the solution, so the solution's own definitions win."""
    if task.prelude:
        solution_code = f"{task.prelude.rstrip()}\n\n\n# --- model solution ---\n{solution_code}"
    return {"solution.py": solution_code, **task.test_files}


def task_limits(task: Task, base: SandboxLimits) -> SandboxLimits:
    return SandboxLimits(**{**base.to_dict(), "timeout_s": task.timeout_s})


def _outcome_summary(o: SandboxOutcome) -> dict:
    env = o.envelope or {}
    return {
        "image": o.image,
        "image_id": o.image_id,
        "backend": o.backend,
        "runtime": o.runtime,
        "runtime_used": o.runtime_used,
        "pids_limit_applied": o.pids_limit_applied,
        "limits": o.limits,
        "docker_returncode": o.docker_returncode,
        "test_returncode": env.get("returncode"),
        "host_timed_out": o.host_timed_out,
        "oom_killed": o.oom_killed,
        "output_exceeded": o.output_exceeded,
        "envelope_problem": o.envelope_problem,
        "duration_s": o.duration_s,
        "test_output": env.get("log_tail", ""),
        "report": env.get("report"),
        "stderr_tail": o.stderr_tail,
    }


@dataclass
class ValidationResult:
    task_id: str
    ok: bool
    expected_tests: int
    checks: list[dict] = field(default_factory=list)

    def to_dict(self) -> dict:
        return {
            "task_id": self.task_id,
            "ok": self.ok,
            "expected_tests": self.expected_tests,
            "checks": self.checks,
        }


def validate_task(
    task: Task, limits: SandboxLimits, image: str = DEFAULT_IMAGE, runtime: str = DEFAULT_RUNTIME
) -> ValidationResult:
    """The reference solution must pass, and every incorrect solution must fail on the merits.

    "On the merits" means wrong_answer or runtime_error. A harness error or timeout on an
    incorrect solution doesn't prove the tests can catch it.
    """
    lim = task_limits(task, limits)
    checks = []
    ref_v = classify(run_in_sandbox(task_files(task, task.reference_solution), lim, image, runtime))
    ref_ok = ref_v.category == Category.PASSED
    checks.append({"solution": "reference", "expect": "passed", **ref_v.to_dict(), "ok": ref_ok})
    expected = ref_v.tests_total
    all_ok = ref_ok
    for name, code in task.incorrect_solutions.items():
        v = classify(run_in_sandbox(task_files(task, code), lim, image, runtime), expected)
        ok = v.category in (Category.WRONG_ANSWER, Category.RUNTIME_ERROR)
        checks.append({"solution": name, "expect": "fail", **v.to_dict(), "ok": ok})
        all_ok = all_ok and ok
    return ValidationResult(task.id, all_ok, expected, checks)


class _StopRun(Exception):
    pass


def _model_verdict(c: Completion) -> Verdict | None:
    """Outcomes decided by the model call alone, before any code runs."""
    if c.error:
        return Verdict(Category.HARNESS_ERROR, f"model call failed after retries: {c.error}")
    if c.refused:
        return Verdict(Category.REFUSED, f"model refused: {c.refusal_detail or 'no detail'}")
    return None


def evaluate(
    tasks: list[Task],
    model: Model,
    params: GenerationParams,
    samples: int = 1,
    limits: SandboxLimits | None = None,
    image: str = DEFAULT_IMAGE,
    on_sample=None,
    runtime: str = DEFAULT_RUNTIME,
    budget: Budget | None = None,
    run_id: str | None = None,
    resume: list[dict] | None = None,
) -> dict:
    """Run a full evaluation and return the run document (a JSON-serializable dict).

    Paid models need a `budget`. Each call first reserves its worst-case cost; if the cap would
    be exceeded, the run stops there and is marked `incomplete` (as it is when the model setup
    fails part-way). An incomplete run is stored, but its rates must not be reported as final.

    `resume` takes sample records already scored under this `run_id` (from its checkpoint file,
    D31). They are kept as they are, not regenerated; their cost is charged to the budget
    first, so the cap still covers the whole run. A record whose task content changed since is
    refused: it would mix two versions of a task in one result.
    """
    limits = limits or SandboxLimits()
    budget = budget or Budget(None)
    if model.paid and budget.cap_usd is None:
        raise BudgetExceeded("paid model calls need a spending cap (--max-cost-usd)")
    backend = os.environ.get("EVALHARNESS_SANDBOX_BACKEND", "docker")
    run = {
        "run_id": run_id or new_run_id(),
        "started_at": _now(),
        "is_mock": model.is_mock,
        "notice": "MOCK MODEL — synthetic output, NOT a real model result"
        if model.is_mock
        else None,
        "harness": harness_info(),
        "model": {
            "id": model.model_id,
            "is_mock": model.is_mock,
            "paid": model.paid,
            "params": params.to_dict(),
            "info": model.info(),
        },
        "sandbox_backend": backend,
        # The OCI runtime is a Docker-backend choice; in Kubernetes the node decides.
        "sandbox_runtime": runtime if backend == "docker" else None,
        "samples_per_task": samples,
        "incomplete": None,
        "validations": [],
        "samples": [],
    }
    totals = {
        "input_tokens": 0,
        "output_tokens": 0,
        "cost_usd": 0.0,
        "generation_s": 0.0,
        "truncated": 0,  # responses cut off by max_tokens (D29)
    }
    done = _index_resumed(resume or [], tasks, model.model_id)
    if done:
        run["resumed_samples"] = len(done)
    try:
        for task in tasks:
            val = validate_task(task, limits, image, runtime)
            run["validations"].append(val.to_dict())
            if not val.ok:
                raise TaskValidationError(
                    f"task {task.id!r} failed validation; refusing to score it: {val.checks}"
                )
            prompt = build_prompt(task)
            lim = task_limits(task, limits)
            for i in range(samples):
                prior = done.get((task.id, i))
                if prior is not None:
                    _count(totals, prior["generation"])
                    totals["generation_s"] += prior.get("generation_latency_s") or 0.0
                    budget.settle(0.0, prior["generation"].get("cost_usd") or 0.0)
                    run["samples"].append(prior)
                    if on_sample:
                        on_sample(prior)
                    continue
                reserved = 0.0
                if model.paid:
                    reserved = model.worst_case_usd(prompt, params)
                    try:
                        budget.reserve(reserved)
                    except BudgetExceeded as e:
                        run["incomplete"] = {"reason": "budget", "detail": str(e)}
                        raise _StopRun from None
                try:
                    completion = model.generate(prompt, params)
                except ModelSetupError as e:
                    budget.settle(reserved, 0.0)
                    run["incomplete"] = {"reason": "model_setup", "detail": str(e)}
                    raise _StopRun from None
                budget.settle(reserved, completion.cost_usd)
                for k in ("input_tokens", "output_tokens"):
                    totals[k] += completion.usage.get(k) or 0
                totals["cost_usd"] += completion.cost_usd
                totals["generation_s"] += completion.latency_s
                if completion.stop_reason in TRUNCATED_STOP_REASONS:
                    totals["truncated"] += 1

                verdict = _model_verdict(completion)
                code = ""
                sandbox_summary = None
                if verdict is None:
                    code = extract_code(completion.text)
                    outcome = run_in_sandbox(task_files(task, code), lim, image, runtime)
                    verdict = classify(outcome, val.expected_tests)
                    sandbox_summary = _outcome_summary(outcome)
                record = {
                    "task": {
                        "id": task.id,
                        "version": task.version,
                        "content_hash": task.content_hash,
                    },
                    "sample_index": i,
                    "model_id": completion.model_id,
                    "is_mock": completion.is_mock,
                    "prompt": prompt,
                    "prompt_template": prompt_template_id(task),
                    "completion": completion.text,
                    "generated_code": code,
                    "generation_latency_s": round(completion.latency_s, 4),
                    "generation": completion.accounting(),
                    "result": {**verdict.to_dict(), "tests": per_test_outcomes(sandbox_summary)},
                    "sandbox": sandbox_summary,
                    "finished_at": _now(),
                }
                run["samples"].append(record)
                if on_sample:
                    on_sample(record)
    except _StopRun:
        pass
    totals["cost_usd"] = round(totals["cost_usd"], 6)
    totals["generation_s"] = round(totals["generation_s"], 3)
    run["totals"] = totals
    run["budget"] = budget.to_dict()
    run["finished_at"] = _now()
    return run
