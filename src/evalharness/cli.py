"""Command-line interface.

evalharness list-tasks
evalharness validate [--task ID ...]
evalharness run --model mock-reference [--task ID ...] [--samples N] [--seed S]
evalharness runs                      # runs stored in the results database
evalharness report RUN_ID             # pass rates with sample sizes and 95% intervals
evalharness import runs/*.json        # add saved run files to the database
evalharness serve                     # read-only HTTP API
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path

from .errors import HarnessError
from .metrics import summarize_samples
from .models import CLAUDE_EFFORTS, GenerationParams, make_model
from .pricing import Budget
from .runner import evaluate, new_run_id, validate_task
from .sandbox import DEFAULT_BACKEND, DEFAULT_IMAGE, DEFAULT_RUNTIME, SandboxLimits
from .store import DEFAULT_DB, ResultsStore
from .tasks import DEFAULT_TASKS_DIR, load_tasks

MOCK_BANNER = "*** MOCK MODEL — synthetic output, NOT a real model result ***"


def _sandbox_label(runtime: str) -> str:
    backend = os.environ.get("EVALHARNESS_SANDBOX_BACKEND", DEFAULT_BACKEND)
    return f"docker/{runtime}" if backend == "docker" else backend


def _tasks_dir(arg: str | None) -> Path:
    return Path(arg or os.environ.get("EVALHARNESS_TASKS_DIR") or DEFAULT_TASKS_DIR)


def cmd_list(args) -> int:
    for t in load_tasks(_tasks_dir(args.tasks_dir)):
        print(f"{t.id:24} v{t.version:8} {t.title}  [{t.content_hash[:12]}]")
    return 0


def cmd_validate(args) -> int:
    tasks = load_tasks(_tasks_dir(args.tasks_dir), args.task)
    bad = 0
    for t in tasks:
        v = validate_task(t, SandboxLimits(), args.image, args.runtime)
        print(f"{'OK  ' if v.ok else 'FAIL'} {t.id} ({v.expected_tests} tests)")
        for c in v.checks:
            mark = "ok" if c["ok"] else "UNEXPECTED"
            print(f"     {c['solution']:24} expect {c['expect']:7} got {c['category']:18} {mark}")
        bad += not v.ok
    return 1 if bad else 0


# Output token limits per model kind. Claude's includes adaptive thinking, which is billed as
# output; the spending cap reserves the full limit before every call.
DEFAULT_MAX_TOKENS = {"ClaudeModel": 8000, "LocalModel": 4096, "MockModel": 1024}


CHECKPOINT_SUFFIX = ".partial.jsonl"


def read_checkpoint(path: Path) -> list[dict]:
    """Sample records from a checkpoint. A torn last line (the process died mid-write) is
    dropped: that sample is simply redone."""
    records = []
    lines = path.read_text(encoding="utf-8").splitlines()
    for n, line in enumerate(lines):
        if not line.strip():
            continue
        try:
            records.append(json.loads(line))
        except json.JSONDecodeError:
            if n == len(lines) - 1:
                break
            raise HarnessError(f"{path}: line {n + 1} is not valid JSON") from None
    return records


def cmd_run(args) -> int:
    tasks = load_tasks(_tasks_dir(args.tasks_dir), args.task)
    model = make_model(args.model, tasks)
    if model.paid and args.max_cost_usd is None:
        raise HarnessError(
            f"{model.model_id} costs money: pass --max-cost-usd to cap this run's spending"
        )
    max_tokens = args.max_tokens or DEFAULT_MAX_TOKENS.get(type(model).__name__, 1024)
    params = GenerationParams(
        temperature=args.temperature, seed=args.seed, max_tokens=max_tokens, effort=args.effort
    )
    if model.is_mock:
        print(MOCK_BANNER)
    else:
        print(f"*** REAL MODEL: {model.model_id} ***")
    cap = "" if args.max_cost_usd is None else f" cap=${args.max_cost_usd:.2f}"
    print(
        f"model={model.model_id} tasks={len(tasks)} samples/task={args.samples} "
        f"sandbox={_sandbox_label(args.runtime)}{cap}"
    )

    out_dir = Path(args.out)
    out_dir.mkdir(parents=True, exist_ok=True)
    resume = None
    if args.resume:
        ckpt = Path(args.resume)
        if not ckpt.name.endswith(CHECKPOINT_SUFFIX):
            raise HarnessError(f"--resume takes a <run_id>{CHECKPOINT_SUFFIX} checkpoint file")
        run_id = ckpt.name.removesuffix(CHECKPOINT_SUFFIX)
        resume = read_checkpoint(ckpt)
        print(f"resuming {run_id}: {len(resume)} sample(s) already scored will not be redone")
    else:
        run_id = new_run_id()
        ckpt = out_dir / f"{run_id}{CHECKPOINT_SUFFIX}"
    resumed_keys = {(r["task"]["id"], r["sample_index"]) for r in resume or []}

    def show(rec: dict) -> None:
        if (rec["task"]["id"], rec["sample_index"]) not in resumed_keys:
            # Checkpoint first: if the process dies, everything paid for so far is kept (D31).
            with ckpt.open("a", encoding="utf-8") as f:
                f.write(json.dumps(rec) + "\n")
        r = rec["result"]
        dur = rec["sandbox"]["duration_s"] if rec["sandbox"] else 0.0
        cost = rec["generation"]["cost_usd"]
        print(
            f"  {rec['task']['id']:24} #{rec['sample_index']:<3} {r['category']:18} "
            f"{r['tests_passed']}/{r['tests_total']} tests  {dur:.2f}s"
            + (f"  ${cost:.4f}" if cost else "")
        )

    run = evaluate(
        tasks,
        model,
        params,
        args.samples,
        SandboxLimits(),
        args.image,
        on_sample=show,
        runtime=args.runtime,
        budget=Budget(args.max_cost_usd),
        run_id=run_id,
        resume=resume,
    )

    path = out_dir / f"{run['run_id']}.json"
    path.write_text(json.dumps(run, indent=2), encoding="utf-8")
    ResultsStore(args.db).save_run(run, replace=resume is not None)
    if run.get("incomplete") is None:
        ckpt.unlink(missing_ok=True)  # the full record now holds every sample
    else:
        print(f"checkpoint kept; continue with: evalharness run ... --resume {ckpt}")

    print()
    print_report(
        run["run_id"],
        run["model"]["id"],
        run["is_mock"],
        summarize_samples(run["samples"]),
        incomplete=run.get("incomplete"),
    )
    t = run["totals"]
    print(
        f"  tokens: {t['input_tokens']} in / {t['output_tokens']} out   "
        f"cost: ${t['cost_usd']:.4f}   generation time: {t['generation_s']:.1f}s"
    )
    if t.get("truncated"):
        print(
            f"  WARNING: {t['truncated']} response(s) hit max_tokens ({max_tokens}) and were cut "
            "off; they are scored as written, so raise --max-tokens if this is more than a few"
        )
    print(f"run record: {path}")
    print(f"stored in:  {args.db} (run_id {run['run_id']})")
    return 0


def _pct(x: float | None) -> str:
    return "   n/a" if x is None else f"{100 * x:5.1f}%"


def _row(label: str, s: dict) -> str:
    ci = "" if s["ci_low"] is None else f"[{_pct(s['ci_low'])}, {_pct(s['ci_high'])}]"
    others = ", ".join(
        f"{k}={v}" for k, v in s["counts"].items() if v and k not in ("passed", "harness_error")
    )
    return (
        f"  {label:24} {s['passed']:>4}/{s['n_scored']:<4} {_pct(s['pass_rate'])}  {ci:18} "
        f"excluded={s['n_excluded']:<3} {others}"
    )


def print_report(
    run_id: str, model_id: str, is_mock: bool, m: dict, incomplete: dict | None = None
) -> None:
    if is_mock:
        print(MOCK_BANNER)
    if incomplete:
        print(
            f"*** INCOMPLETE RUN ({incomplete['reason']}): {incomplete['detail']} — "
            "these rates are partial and must not be reported as final ***"
        )
    print(f"run {run_id}  model={model_id}")
    print(f"  {'task':24} {'pass/n':>9} {'rate':>6}  {'95% CI (Wilson)':18} other outcomes")
    for task_id, s in m["by_task"].items():
        print(_row(task_id, s))
    print(_row("OVERALL", m["overall"]))
    for k, pk in m.get("pass_at_k", {}).items():
        if pk["estimate"] is None:
            continue
        ci = f"[{pk['ci_low']:6.1%}, {pk['ci_high']:6.1%}]" if pk["ci_low"] is not None else "n/a"
        print(
            f"  pass@{k} = {pk['estimate']:.1%}  95% CI {ci} over {pk['n_tasks']} tasks "
            "(unbiased estimator, mean over tasks; interval treats tasks as the units)"
        )
    hb = m.get("humaneval_base")
    if hb and hb["estimate"] is not None:
        print(
            f"  HumanEval (original inputs only) pass@1 = {hb['estimate']:.1%}  "
            f"95% CI [{hb['ci_low']:6.1%}, {hb['ci_high']:6.1%}]: the gap to pass@1 above is "
            "what EvalPlus's added inputs catch"
        )
    for label, s in [("overall", m["overall"]), *m["by_task"].items()]:
        if s["warning"]:
            print(f"  WARNING ({label}): {s['warning']}")
    print(f"  note: n excludes harness errors. {m['note']}")
    if is_mock:
        print(MOCK_BANNER)


def cmd_runs(args) -> int:
    rows = ResultsStore(args.db).list_runs()
    if not rows:
        print(f"no runs in {args.db}")
    for r in rows:
        mock = "MOCK " if r["is_mock"] else "     "
        print(
            f"{r['run_id']}  {mock}{r['model_id']:24} {r['n_samples']:>4} samples  "
            f"sandbox={r['sandbox_runtime'] or 'kubernetes'}  {r['started_at']}"
        )
    return 0


def cmd_report(args) -> int:
    store = ResultsStore(args.db)
    doc = store.get_run(args.run_id)
    if doc is None:
        raise HarnessError(f"no run {args.run_id!r} in {args.db}")
    m = summarize_samples(store.sample_results(args.run_id))
    if args.json:
        print(json.dumps({"run_id": args.run_id, "is_mock": doc["is_mock"], **m}, indent=2))
    else:
        print_report(
            args.run_id, doc["model"]["id"], doc["is_mock"], m, incomplete=doc.get("incomplete")
        )
    return 0


def cmd_import(args) -> int:
    store = ResultsStore(args.db)
    for f in args.files:
        run = json.loads(Path(f).read_text(encoding="utf-8"))
        store.save_run(run)
        print(f"imported {run['run_id']} ({len(run['samples'])} samples)")
    return 0


def cmd_results_page(args) -> int:
    from .results_page import build_results_page

    out = Path(args.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(build_results_page(ResultsStore(args.db)), encoding="utf-8")
    if args.svg:
        from .results_page import build_pass_at_1_svg

        svg = Path(args.svg)
        svg.parent.mkdir(parents=True, exist_ok=True)
        svg.write_text(build_pass_at_1_svg(ResultsStore(args.db)), encoding="utf-8")
        print(f"wrote {svg}")
    if args.markdown:
        from .results_page import build_results_markdown

        md = Path(args.markdown)
        md.parent.mkdir(parents=True, exist_ok=True)
        md.write_text(build_results_markdown(ResultsStore(args.db)), encoding="utf-8")
        print(f"wrote {md}")
    print(f"wrote {out}")
    return 0


def cmd_serve(args) -> int:
    import uvicorn

    from .api import create_app

    uvicorn.run(create_app(args.db, _tasks_dir(args.tasks_dir)), host=args.host, port=args.port)
    return 0


def cmd_estimate(args) -> int:
    """Price a paid run before running it. Uses only the price table and the prompts: no model
    client is created, no credentials are read, and nothing is sent anywhere."""
    from . import pricing
    from .prompts import build_prompt

    for model in args.model:
        pricing.price_for(model)  # unknown model: fail before printing anything
    tasks = load_tasks(_tasks_dir(args.tasks_dir), args.task)
    max_tokens = args.max_tokens or DEFAULT_MAX_TOKENS["ClaudeModel"]
    per_request_in = [pricing.estimate_input_tokens(build_prompt(t)) for t in tasks]
    n = len(tasks) * args.samples
    print(
        f"{len(tasks)} tasks x {args.samples} samples = {n} requests; "
        f"~{sum(per_request_in) * args.samples:,} input tokens (over-estimated); "
        f"max_tokens={max_tokens}; prices as of {pricing.PRICES_AS_OF}"
    )
    typical_label = f"if ~{args.assume_output_tokens} out/req"
    print(f"  {'model':20} {'worst case':>11} {typical_label:>20}")
    total_worst = 0.0

    def run_cost(model: str, out_tokens: int) -> float:
        # Priced per request: some prices depend on one request's size (Haiku over 100K).
        one_pass = sum(
            pricing.cost_usd(model, {"input_tokens": i, "output_tokens": out_tokens})
            for i in per_request_in
        )
        return one_pass * args.samples

    for model in args.model:
        worst = run_cost(model, max_tokens)
        typical = run_cost(model, args.assume_output_tokens)
        total_worst += worst
        print(f"  {model:20} ${worst:10.2f} ${typical:19.2f}")
    print(f"  {'TOTAL':20} ${total_worst:10.2f}")
    print(
        "worst case = every response uses all of max_tokens (thinking counts as output); "
        "--max-cost-usd stops a run before it can pass its cap either way."
    )
    return 0


def cmd_fetch_humanevalplus(args: argparse.Namespace) -> int:
    from . import humanevalplus as hep

    out = Path(args.out)
    dirs = hep.import_humanevalplus(out)
    print(f"wrote {len(dirs)} HumanEval+ tasks ({hep.RELEASE_VERSION}, sha256 verified) to {out}")
    print(f"next: evalharness --tasks-dir {out} validate")
    return 0


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="evalharness", description=__doc__.split("\n")[0])
    p.add_argument("--tasks-dir", help="directory of tasks (default: ./tasks)")
    p.add_argument("--image", default=DEFAULT_IMAGE, help="sandbox image tag")
    p.add_argument(
        "--db",
        default=str(DEFAULT_DB),
        help=f"results database (default: {DEFAULT_DB}, or $EVALHARNESS_DB)",
    )
    p.add_argument(
        "--runtime",
        default=DEFAULT_RUNTIME,
        help="OCI runtime for sandboxes: runc (default) or runsc (gVisor, if installed)",
    )
    sub = p.add_subparsers(dest="cmd", required=True)

    sub.add_parser("list-tasks", help="list available tasks").set_defaults(fn=cmd_list)

    v = sub.add_parser("validate", help="check tests pass the reference and fail incorrect ones")
    v.add_argument("--task", action="append", help="task id (repeatable; default: all)")
    v.set_defaults(fn=cmd_validate)

    r = sub.add_parser("run", help="run an evaluation end to end")
    r.add_argument(
        "--model",
        required=True,
        help="mock-{reference,incorrect,mixed} (free), claude-haiku-5-5 / claude-sonnet-5-5 / "
        "claude-opus-5-5 (paid; needs --max-cost-usd), or local/<name> (local server)",
    )
    r.add_argument(
        "--max-cost-usd",
        type=float,
        help="hard spending cap for this run; required for paid models",
    )
    r.add_argument("--effort", choices=CLAUDE_EFFORTS, help="Claude effort (default: medium)")
    r.add_argument("--max-tokens", type=int, help="output token limit per sample")
    r.add_argument("--task", action="append", help="task id (repeatable; default: all)")
    r.add_argument("--samples", type=int, default=1, help="samples per task")
    r.add_argument("--seed", type=int, default=0)
    r.add_argument("--temperature", type=float, default=0.0)
    r.add_argument("--out", default="runs", help="directory for run records")
    r.add_argument(
        "--resume",
        metavar="CHECKPOINT",
        help="continue a stopped run from its runs/<run_id>.partial.jsonl checkpoint",
    )
    r.set_defaults(fn=cmd_run)

    es = sub.add_parser(
        "estimate", help="price a paid run from the price table, without calling any API"
    )
    es.add_argument(
        "--model",
        action="append",
        required=True,
        help="claude-haiku-5-5 / claude-sonnet-5-5 / claude-opus-5-5 (repeatable)",
    )
    es.add_argument("--task", action="append", help="task id (repeatable; default: all)")
    es.add_argument("--samples", type=int, default=1, help="samples per task")
    es.add_argument("--max-tokens", type=int, help="output token limit per sample")
    es.add_argument(
        "--assume-output-tokens",
        type=int,
        default=2000,
        help="output tokens per response for the typical-case column (default: 2000)",
    )
    es.set_defaults(fn=cmd_estimate)

    fh = sub.add_parser(
        "fetch-humanevalplus",
        help="download HumanEval+ (pinned, sha256-checked) and write it as 164 tasks",
    )
    fh.add_argument("--out", default="benchmarks/humanevalplus", help="output tasks directory")
    fh.set_defaults(fn=cmd_fetch_humanevalplus)

    sub.add_parser("runs", help="list stored runs").set_defaults(fn=cmd_runs)

    rp = sub.add_parser("report", help="pass rates with sample sizes and 95%% intervals")
    rp.add_argument("run_id")
    rp.add_argument("--json", action="store_true", help="machine-readable output")
    rp.set_defaults(fn=cmd_report)

    im = sub.add_parser("import", help="add saved run JSON files to the database")
    im.add_argument("files", nargs="+")
    im.set_defaults(fn=cmd_import)

    pg = sub.add_parser("results-page", help="write an HTML page of the latest run per model")
    pg.add_argument("--out", default="results/index.html")
    pg.add_argument("--markdown", help="also write the table as Markdown to this file")
    pg.add_argument("--svg", help="also write a pass@1 chart (real runs only) to this SVG file")
    pg.set_defaults(fn=cmd_results_page)

    sv = sub.add_parser("serve", help="read-only HTTP API over the results database")
    sv.add_argument("--host", default="127.0.0.1", help="bind address (default: localhost only)")
    sv.add_argument("--port", type=int, default=8000)
    sv.set_defaults(fn=cmd_serve)
    return p


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        return args.fn(args)
    except (HarnessError, ValueError) as e:
        print(f"error: {e}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
