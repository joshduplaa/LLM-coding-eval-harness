# LLM-coding-eval-harness

[![CI](https://github.com/joshduplaa/LLM-coding-eval-harness/actions/workflows/ci.yml/badge.svg)](https://github.com/joshduplaa/LLM-coding-eval-harness/actions/workflows/ci.yml)
![Python 3.12](https://img.shields.io/badge/python-3.12-blue)
![version](https://img.shields.io/badge/version-0.8.0-informational)

**An evaluation harness for code written by language models, built to give numbers you can
trust.** It sends a coding task to a model, runs the returned code against hidden tests **inside
a locked-down, disposable sandbox**, and records a reproducible, categorized result for every
sample. Pass rates always come with their sample size and a 95% interval.

It runs [HumanEval+](https://github.com/evalplus/evalplus) (164 problems with ~80× more test
inputs than the original HumanEval) against Claude through the API, behind a hard spending cap, and
against open models on a local GPU.

## Results

Real runs on all 164 HumanEval+ problems, one greedy sample each (temperature 0), with open
models served by Ollama on a local RTX 3060 (Q4_K_M GGUF builds; digests in the records).
Claude results will be added here once the [paid runs](#paid-claude-runs) are made.

- **Scale matters, and the intervals separate it:** the 7B model solves 83.5% [77.1, 88.4],
  the 1.5B model 66.5% [58.9, 73.2].
- **EvalPlus's extra inputs matter:** on the original HumanEval inputs alone, the same answers
  score 87.2% and 70.1%. Six 7B solutions passed every original test and were still wrong.
- **Reproducible:** a second greedy run of the 7B model gave the same pass/fail verdict on all
  164 problems (GPU inference changed the code itself on 16).
- **Every failure is the model's:** no harness errors in either run. All 27 problems the 7B model
  fails were checked by hand: off-by-ones, wrong formulas, missed edge cases.

![pass@1 per model with 95% intervals](docs/results/pass_at_1.svg)

<!-- RESULTS:START -->
| model | data | benchmark | pass@1 | 95% CI (tasks) | HumanEval (base) pass@1 | passed/scored | wrong answer | runtime error | syntax error | timeout | other | cost | run |
|---|---|---|---:|---|---:|---:|---:|---:|---:|---:|---:|---:|---|
| `local/qwen2.5-coder:1.5b` | real | HumanEval+ (164 tasks) | **66.5%** | 58.9% – 73.2% | 70.1% | 109/164 | 50 | 4 | 0 | 0 | 1 | — | `20261205T235424Z-0bb5d803` |
| `local/qwen2.5-coder:7b` | real | HumanEval+ (164 tasks) | **83.5%** | 77.1% – 88.4% | 87.2% | 137/164 | 23 | 3 | 0 | 1 | 0 | — | `20261205T234227Z-0a882dc6` |
<!-- RESULTS:END -->

## Why this harness

Running model-written code and counting passes is easy to get subtly wrong. This project is
built around the ways it goes wrong:

| Failure mode in a naive harness | What this one does |
|---|---|
| Model code runs on your machine | One fresh, locked-down container per sample: no network, read-only root, non-root user, memory/CPU/PID/file limits, seccomp; optional gVisor. 29 adversarial tests (escapes, fork bombs, output floods, result forgery). |
| Infra failures counted as model failures | Nine ordered result categories. A `harness_error` (daemon down, tampered result) is excluded from the pass rate and reported separately. |
| Broken tests silently inflate or deflate scores | Every task is validated on every run: the reference must pass and a known-wrong solution must fail, or the run refuses to score it. |
| A single number with no uncertainty | pass@k with the unbiased estimator and a task-level 95% interval; per-sample Wilson intervals; `n` always shown. |
| "We changed the prompt" breaks comparability | Every sample stores the prompt, template version, task content hash, model parameters, served model id, and harness version. |
| A runaway bill | Paid models refuse to run without `--max-cost-usd`; the worst case is reserved before every request, so a run can't pass its cap. `evalharness estimate` prices a run without calling any API. |
| A crash halfway through a paid run | Every scored sample is checkpointed as it finishes; `run --resume` continues the same run without regenerating (or paying for) anything already scored. |

## Architecture

```mermaid
flowchart LR
    T["Tasks<br/>5 originals + HumanEval+ (164)<br/>pinned, sha256-checked"] --> V{"validate<br/>reference passes,<br/>wrong one fails"}
    V --> R[runner]
    M["Model adapters<br/>Claude API (capped) · local OpenAI-compatible · mock"] <--> R
    R -->|"code + nonce over stdin"| S["Sandbox: one container per sample<br/>Docker/gVisor, or one pod on Kubernetes"]
    S -->|"one nonce-tagged JSON result"| C["scoring.py<br/>9 ordered categories"]
    C --> D[("run record JSON<br/>+ SQLite")]
    D --> Q["metrics: pass@k, Wilson CIs"]
    Q --> O["CLI report · HTML/Markdown results<br/>FastAPI · Prometheus/Grafana"]
```

The full picture, including the trust boundary inside the sandbox, is under
[How it works](#how-it-works). Every design choice is recorded with its reasoning in
[docs/DECISIONS.md](docs/DECISIONS.md) (D1–D31).

> **Status:** v0.8.0. V1 (sandbox, scoring, statistics, API, CI, Kubernetes, Terraform draft)
> and V2 Milestones 1–2 (real models, HumanEval+, pass@k) are done. The paid Claude runs are
> wired up and priced but not yet run: see [Paid Claude runs](#paid-claude-runs). Mock results
> are synthetic and labeled `MOCK` everywhere.

**Contents:** [Quick start](#quick-start) · [HumanEval+](#humaneval) ·
[Paid Claude runs](#paid-claude-runs) · [How it works](#how-it-works) ·
[Security model and limits](#security-model-and-limits) · [Known gaps](#known-gaps) ·
[Kubernetes and dashboard](#local-kubernetes-and-dashboard) · [Azure draft](#azure-draft-never-applied) ·
[CI](#ci) · [Configuration](#configuration) · [Docs](#docs)

## Quick start

**Requirements:** Linux (or macOS with Docker Desktop), Docker, [uv](https://docs.astral.sh/uv/),
and `make`. Kubernetes and Terraform are optional (see below).

```bash
git clone https://github.com/joshduplaa/LLM-coding-eval-harness.git
cd LLM-coding-eval-harness
make install          # creates .venv with the package, pytest, and ruff
make sandbox-image    # builds evalharness-sandbox:0.2.0, the image untrusted code runs in
```

Then try it:

```bash
uv run evalharness list-tasks                     # the five sample tasks
uv run evalharness validate                       # every task: reference passes, incorrect fails
uv run evalharness run --model mock-mixed --samples 3 --seed 1
uv run evalharness runs                           # stored runs
uv run evalharness report <run_id>                # the report again (--json for machines)
uv run evalharness serve                          # read-only API at http://127.0.0.1:8000/docs
```

The `run` command prints one line per sample, then pass rates per task and overall with
95% intervals. The full record goes to `runs/<run_id>.json` and `results/evalharness.sqlite`.

**Mock models** (no network, no cost): `mock-reference` returns each task's correct solution,
`mock-incorrect` the intentionally wrong one, and `mock-mixed` picks between correct, wrong, and
broken code with a seeded random choice, so every result category shows up.

**Real models:**

```bash
# Open models on a local OpenAI-compatible server (free). With Ollama:
ollama serve &                    # listens on 127.0.0.1:11434
ollama pull qwen2.5-coder:7b
uv run evalharness run --model local/qwen2.5-coder:7b --samples 5

# Claude through the API (paid). Credentials come from ANTHROPIC_API_KEY or `ant auth login`;
# the harness never reads or stores them. A spending cap is required:
uv run evalharness estimate --model claude-haiku-5-5 --samples 5    # price it first, no API call
uv run evalharness run --model claude-haiku-5-5 --samples 5 --max-cost-usd 1.00 --effort medium

uv run evalharness results-page   # results/index.html: latest run per model, with intervals
```

Before each paid call the harness reserves the worst-case cost (input plus `max_tokens`). If
that would pass the cap, the run stops and is marked **incomplete**; it never overspends (D26).
Each sample records token usage, cost, the provider's request id, and the model that actually
answered.

**Tests:**

```bash
make test-unit        # fast, no Docker
make test             # everything, including the adversarial sandbox tests
make ci               # what GitHub Actions runs: lint, workflow lint, Terraform checks, images, tests, smoke
```

If `docker info` fails because your active Docker context isn't running (for example, Docker
Desktop is stopped), run `docker context use default` or set `DOCKER_CONTEXT` for one command.
On a machine with little memory, cap a full run:
`systemd-run --user --scope -p MemoryMax=8G make ci`.

## HumanEval+

```bash
make humanevalplus            # download EvalPlus v0.1.10, verify its SHA-256, write 164 tasks
make validate-humanevalplus   # all 164 in the sandbox: canonical passes, a stub fails
uv run evalharness --tasks-dir benchmarks/humanevalplus run --model local/qwen2.5-coder:7b
scripts/publish_results.sh runs/<run_id>.json   # copy into docs/results/, rebuild page + table
```

Each problem becomes an ordinary task, so it goes through the same sandbox, validation and
scoring as the original five. The model sees the original HumanEval prompt (signature and
docstring); its code is compared with the canonical solution on every base and EvalPlus input,
inside the sandbox, with EvalPlus's float tolerances. The generated tasks are git-ignored and
rebuilt byte for byte. Details and the one deliberate difference from EvalPlus (a stricter
`find_zero` check) are in [D27](docs/DECISIONS.md#d27-how-humaneval-is-imported-and-scored).

## Paid Claude runs

Wired up and priced, **not yet run** (they need an Anthropic account and cost money):

```bash
uv run evalharness --tasks-dir benchmarks/humanevalplus estimate \
    --model claude-haiku-5-5 --model claude-sonnet-5-5 --model claude-opus-5-5   # no API call
ant auth login                          # or: export ANTHROPIC_API_KEY=...  (never commit it)
scripts/run_claude_humanevalplus.sh     # shows the estimate, asks, then runs all three
```

| model | samples per task | worst case (every response hits `max_tokens`) | cap | at ~2,000 output tokens |
|---|---:|---:|---:|---:|
| `claude-haiku-5-5` | 5 | $3.31 | $4 | $0.85 |
| `claude-sonnet-5-5` | 1 | $13.24 | $14 | $3.40 |
| `claude-opus-5-5` | 1 | $26.48 | $27 | $6.80 |
| **total** | | **$43.03** | **$45** | **$11.05** |

If a run is interrupted (crash, closed terminal, laptop asleep), continue it with
`uv run evalharness --tasks-dir benchmarks/humanevalplus run --model <model> --samples <n> --effort medium --max-cost-usd <cap> --resume runs/<run_id>.partial.jsonl`:
samples already scored are kept and their cost counts toward the cap ([D31](docs/DECISIONS.md#d31-runs-checkpoint-every-sample-and-can-resume)).

Each cap sits above its run's worst case, so no run can stop early for budget, and the total
stays under the $60 approved in the [decision brief](docs/DECISION_BRIEF.md) ([D30](docs/DECISIONS.md#d30-the-paid-claude-plan-ready-to-run)).

## How it works

```
tasks/<id>/  task.toml + tests/ + reference/
     │
     ▼
 tasks.py ── load, check, hash ──► runner.py ──► models.py (mock) ──► prompts.py: extract code
                                       │
                                       ▼  one fresh sandbox per sample
                           sandbox.py (Docker)  or  k8s_sandbox.py (one pod per sample)
                                       │   files + a random nonce go in over stdin
                                       ▼
                           sandbox/entrypoint.py  (trusted wrapper, PID 1, non-root)
                             ├─ syntax check in a child process
                             └─ pytest + harness plugin ──► one nonce-tagged JSON result
                                       │
                                       ▼
                           scoring.py  (pure function: raw outcome ──► one category)
                                       │
                ┌──────────────────────┼─────────────────────────┐
                ▼                      ▼                         ▼
        runs/<run_id>.json     store.py (SQLite)       metrics.py (Wilson 95% CI)
                                       │
                                       ▼
                     api.py: read-only FastAPI + /metrics/ ──► Prometheus ──► Grafana
```

- **Tasks** are directories. `task.toml` holds the id, version, signature, description, and time
  limit. `tests/` holds pytest tests the model never sees. `reference/` holds a known-correct
  `solution.py` and at least one intentionally wrong `incorrect_*.py`. `evalharness validate` proves that every
  test suite accepts the reference and rejects the incorrect one (D8).
- **Each run record** stores what's needed to reproduce it: task id, version, and content hash,
  model id and parameters, the exact prompt and prompt-template version, the generated code,
  the test output, exit status, duration, the sandbox backend and runtime, and the harness
  version (D9).
- **Categories are distinct and ordered** (D3). A `harness_error` (our fault: image missing,
  daemon down, tampered result) is never counted as a model failure. It is excluded from the pass
  rate and reported separately.
- **Statistics** (D15): pass rate = passed ÷ scored samples, with a Wilson 95% interval and `n`.
  Reports note that several samples of one task are correlated, so the real uncertainty is wider.
  Nothing ranks or compares models.

## Security model and limits

The rule: **all model-generated code is untrusted and never runs on the host.** It runs only
inside a fresh sandbox that is destroyed afterwards.

**Docker backend (default):** every sample gets its own container with

| Control | Setting |
|---|---|
| Network | `--network none` |
| Filesystem | `--read-only` root. `/tmp` is a 32 MB tmpfs mounted `noexec,nosuid,nodev`. No host mounts, no secrets, no environment passed in. |
| User | non-root UID, `--cap-drop ALL`, `no-new-privileges`, `--ipc none` |
| CPU / memory | 1 CPU, 256 MB with swap disabled |
| Processes / files | `--pids-limit 64`, 256 open files |
| Time | per-task limit (default 10 s); the host kills the container after it |
| Output | the host stops reading at 1 MB and kills the container |
| Kernel isolation (optional) | `--runtime runsc` runs the code under [gVisor](https://gvisor.dev)'s user-space kernel (~0.5 s more per sample, D13) |

Files reach the sandbox over stdin, not a bind mount, and the result comes back on stdout tagged
with a per-sample random nonce. Code that prints a fake result can't produce the right tag (D2).

**Kubernetes backend** (`EVALHARNESS_SANDBOX_BACKEND=kubernetes`): one pod per sample, in a
namespace with the `restricted` Pod Security Standard, a deny-all NetworkPolicy, and a resource
quota. Pods get no service-account token, no service links, and DNS pointed at nowhere. Before
running anything, the wrapper checks that egress is really blocked and fails closed if it isn't
(D20). On AKS, sandbox pods would run on a separate, tainted node pool, each in its own Kata VM.

**What the tests prove.** `tests/test_sandbox_security.py` runs hostile code and checks that each
attempt is contained *and* recorded as the right category: looking for the Docker socket,
secrets in the environment, or host mounts; network connections (also at import time) and DNS
lookups; writing to the root filesystem; setuid; infinite loops; memory bombs; fork bombs;
filling `/tmp`; flooding output; exiting before the tests run; deleting the tests; and forging
the result. The same suite runs under gVisor (`make test-gvisor`) and in kind pods
(`make test-k8s`).

**Secrets:** none are needed or used. `.env.example` documents the settings. `.env`, Terraform
state, and `*.tfvars` are git-ignored. CI and the deploy workflow store no secrets (deploying
would use OIDC).

## Known gaps

These are known and written down. None of them is hidden by a test.

- **Shared kernel.** Plain Docker containers share the host kernel, so a kernel exploit could
  escape. gVisor (local) or Kata (AKS) closes most of that (D1, D13).
- **Tests run in the same process as the untrusted code** (D2). Deliberately adversarial code
  can monkeypatch the pytest plugin. It's mitigated (expected test count, exactly one tagged
  result, import order) but not closed. Closing it means running tests in a separate process,
  which changes the task format.
- **Kubernetes sandbox is weaker than Docker in places** (D20): `/tmp` can't be `noexec`, there's
  no per-pod open-files limit, and the process limit is per node, not per pod. A hung blocked
  connection is recorded as `timeout`, not `sandbox_violation`.
- **The evaluator is trusted** (D20). RBAC confines it to sandbox pods, but a compromised evaluator
  could forge results or send data out.
- **Correlated samples** (D15, D28): the per-sample Wilson interval treats samples as
  independent, so it's too narrow with many samples per task. Use the pass@k interval, which
  treats tasks as the units; the results table leads with it.
- **HumanEval+ timing** (D27): the time limit is per task (30 s for all inputs), not per input as
  in EvalPlus, so a correct but very slow solution can score `timeout` here and pass there.
- **One public benchmark.** HumanEval+ (function-level Python); repo-level tasks come later
  (V2 Milestone 3).
- **Serial execution.** Samples run one at a time, about 1 s each on Docker and about 3 s on kind.
- **Azure is untested against a real subscription** (D22): the RuntimeClass name, SQLite on a
  shared disk, and cost estimates all need checking before any `apply`.

## Local Kubernetes and dashboard

Needs [`kind`](https://kind.sigs.k8s.io) and `kubectl`. Everything runs on your laptop; nothing
reaches the cloud.

```bash
make deploy      # kind cluster; loads images; API + Prometheus + Grafana + sandbox namespace
make k8s-eval    # one MOCK evaluation as a Kubernetes Job; each sample in its own locked-down pod
make dashboard   # Grafana at http://127.0.0.1:3000 (anonymous, read-only); Ctrl-C to stop
make test-k8s    # the adversarial sandbox suite, run inside kind pods
make cluster-down   # delete the cluster (frees ~1.5 GB of memory)
```

![Grafana dashboard showing MOCK data](docs/img/dashboard-mock.png)

*Screenshot of mock data: synthetic output from `mock-mixed`, not a model result.* Every panel
shows `is_mock`, pass rates appear only with their interval and `n`, and only `passed` is green.
Grafana has no accounts and no login; viewers can't edit (D21).

## Azure draft (never applied)

`infra/azure` is Terraform for AKS: system, apps, and sandbox node pools (sandbox pool tainted,
Kata VM per pod, scales to zero), Entra ID-only access with local accounts off, an IP allowlist on
the API server, Cilium network policy, and a container registry with admin login disabled (nodes pull with a managed identity).

```bash
make tf-check    # terraform fmt + validate + offline tests (mock provider: no account, no cost)
```

`.github/workflows/deploy.yml` can deploy it, but it is **off three ways**: it runs only by hand,
only if the repository variable `EVALHARNESS_DEPLOY_ENABLED` is `true`, and only in the `azure`
environment. Its default action is `plan`. Left running, the cluster would cost about $220 a
month; see the decision brief, question 4, and D22–D23.

## CI

`.github/workflows/ci.yml` runs on every push and pull request with four required checks on
`main`: **lint** (ruff, actionlint), **test** (the full suite, including the adversarial sandbox
tests; GitHub runners have Docker), **images** (sandbox, service, and evaluator images plus a smoke
test of the API image), and **terraform** (fmt, validate, offline tests). It uses no secrets and
deploys nothing. Actions are pinned by commit SHA.

## Configuration

All optional. See `.env.example`.

| Variable | Default | Meaning |
|---|---|---|
| `EVALHARNESS_SANDBOX_BACKEND` | `docker` | `docker` or `kubernetes` |
| `EVALHARNESS_SANDBOX_IMAGE` | `evalharness-sandbox:0.2.0` | image untrusted code runs in |
| `EVALHARNESS_SANDBOX_RUNTIME` | `runc` | `runsc` for gVisor (Docker backend) |
| `EVALHARNESS_DB` | `results/evalharness.sqlite` | results database |
| `EVALHARNESS_TASKS_DIR` | `./tasks` | task directory |
| `EVALHARNESS_LOCAL_BASE_URL` | `http://127.0.0.1:11434/v1` | local OpenAI-compatible server for `local/...` models |
| `ANTHROPIC_API_KEY` | unset | read by the Anthropic SDK only; never logged or stored |
| `EVALHARNESS_SANDBOX_NAMESPACE`, `_PULL_POLICY`, `_RUNTIME_CLASS`, `_NODE_POOL` | kind defaults | Kubernetes backend; the AKS overlay sets them |

Versions: the package, service, and evaluator images share one version (0.8.0). The sandbox
image is versioned separately (0.2.0), because changing it can change results (D19).

## Docs

- [docs/DECISION_BRIEF.md](docs/DECISION_BRIEF.md): the open decisions, with recommendations, costs, and tradeoffs
- [docs/PLAN.md](docs/PLAN.md): milestones
- [docs/DECISIONS.md](docs/DECISIONS.md): every design decision (D1–D26), alternatives, and known gaps
- [docs/LEARNING.md](docs/LEARNING.md): the concepts, explained
- [docs/INTERVIEW_NOTES.md](docs/INTERVIEW_NOTES.md): problems hit and how they were solved
