# Decisions

Each entry gives the decision, the alternatives considered, and why. Newest entries are at the
bottom of each milestone.

## Milestone 1 — Core harness

### D1. Run untrusted code in a fresh Docker container per sample
- **Chosen:** one throwaway container per sample, started by the harness with `docker run`.
- **Alternatives:** (a) a Python `subprocess` with `resource.setrlimit` on the host: no filesystem
  or network isolation, which breaks the "never run it on my machine" rule. (b) gVisor or
  Firecracker microVMs: stronger isolation, but extra system installs and more complexity than a
  first version needs. (c) A long-lived container reused across samples: faster, but one sample
  could leave state behind for the next.
- **Why:** containers give namespace isolation (filesystem, network, PIDs) plus cgroup resource
  limits with tools already on the machine. Cost: ~0.3–0.7 s of startup per sample.
- **Known gap:** containers share the host kernel, so a kernel exploit could escape. gVisor
  (`--runtime=runsc`) would be the next step up and needs no code changes beyond one flag.

### D2. Send files over stdin, not through a bind mount
- **Chosen:** the host sends a JSON document with the files on the container's stdin, and the trusted
  wrapper writes them to a tmpfs.
- **Alternatives:** `-v hostdir:/work:ro` (simplest, but it exposes part of the host filesystem and
  leaves temporary files on the host); `docker cp` (doesn't work with a read-only root filesystem).
- **Why:** with zero mounts, the container can't see the host filesystem, and the test that checks
  this is simple.

### D3. Hardening flags (all in `sandbox.docker_run_args`)
`--network none`, `--read-only`, a noexec tmpfs at `/tmp` (32 MB), a separate 1 MB tmpfs for the
report, `--user 10001`, `--cap-drop ALL`, `no-new-privileges`, `--ipc none`, `--memory 256m` with
swap disabled, `--cpus 1`, `--pids-limit 64`, `nofile=256`. Docker's default seccomp and AppArmor
profiles stay on. No `-e`, no `-v`, no `--privileged`. A unit test asserts every flag is present.

### D4. A trusted wrapper as PID 1, with untrusted code in a child process group
- **Why:** the wrapper enforces the inner deadline and kills the whole process group, catching
  forked children too. It always produces a structured result. As PID 1 it ignores signals it
  has no handler for, so the untrusted code can't kill it with `kill -9 1`.
- **Two deadlines:** the inner one (wrapper) gives a clean `timeout`. The outer one (host, inner
  plus 15 s of startup grace) runs `docker kill` in case the wrapper itself hangs.

### D5. A result envelope tagged with a per-run nonce; accept exactly one
- **Problem:** the untrusted code runs as the same user as the wrapper, so it can write to the
  wrapper's stdout (`/proc/1/fd/1`) and print a fake "all tests passed" result.
- **Chosen:** the host generates a random nonce and sends it only on stdin. The wrapper keeps it in
  memory and wraps its JSON result in markers containing the nonce. The host accepts the result
  only if there is exactly one correctly tagged envelope and no other markers. Anything else is a
  `sandbox_violation`.
- **Alternative:** sign the result with a key. The key would have to live in the same container,
  so this is no stronger than a nonce here.

### D6. Use pytest with a custom plugin to report results
- **Chosen:** tasks use plain pytest tests. A plugin baked into the image writes a JSON report that
  includes each failure's exception type, base classes, and errno. It also imports `solution`
  itself at session start, so import-time failures keep their real exception type.
- **Alternatives:** parse pytest's text output (brittle); JUnit XML (parsing untrusted XML on the
  host invites XML-bomb problems and loses the exception type); a custom test runner (reinvents
  pytest, and task authors would need to learn it).
- **Known gap:** the plugin runs in the same process as the untrusted code, so deliberately
  adversarial code can monkeypatch it. Mitigations: the expected-test-count check, the
  exactly-one-envelope check, and the import-before-collection ordering. Fully closing the gap
  requires running tests out of process (call the solution over a pipe/RPC from a separate test
  process). That changes the task format, so it's a later decision.

### D7. Eight result categories with fixed precedence
`passed`, `wrong_answer`, `runtime_error`, `syntax_error`, `timeout`, `resource_limit`,
`sandbox_violation`, `harness_error`. Classification is a pure function (`scoring.classify`), and
the precedence is documented at the top of that file.
- `wrong_answer` means every failure is a failed test expectation: `AssertionError`, or pytest's
  `Failed` (raised by `pytest.raises` when nothing is raised). This was found in validation:
  `parse_duration`'s incorrect solution first came out as `runtime_error`.
- `sandbox_violation` covers PermissionError, EROFS/EACCES/EPERM, an unreachable network, DNS
  failure, a forged or missing envelope, output over the host read limit, and a test-count mismatch.
  The tasks never need any of these, so hitting one means the code tried to cross a boundary.
- `resource_limit` covers being OOM-killed, MemoryError, EAGAIN from fork (the pids limit), and
  ENOSPC (tmpfs full).
- `harness_error` never counts against the model. Milestone 2 will exclude it from the pass-rate
  denominator and report it separately.

### D8. Validate every task before scoring it, on every run
- **Chosen:** `evaluate()` runs each task's reference solution (must pass) and incorrect
  solutions (must fail on the merits: `wrong_answer` or `runtime_error`) before scoring
  samples, and refuses to score a task that fails. The reference run also fixes the
  expected test count.
- **Alternative:** cache validation by content hash. That's faster, but it's more state to explain and
  can go stale if the sandbox image changes. At 5 tasks the cost is about 1.5 s per task.

### D9. A mock model that sees only the prompt
- `MockModel` looks up the task by the exact prompt text instead of being handed the task id. This
  keeps the `Model` interface identical to what a real API adapter will implement (prompt in,
  text out). Ids are `mock/<behavior>@<version>`, `is_mock` is true on every record, and
  the CLI prints a banner above and below the results.
- The `mixed` behavior uses `random.Random(f"{seed}:{task}:{n}")`, so a seed reproduces exactly.

### D10. Five original sample tasks, each with a deliberately subtle wrong solution
`rle_encode`, `merge_intervals`, `balanced_brackets`, `top_k_words`, `parse_duration`. These are
familiar problem *types*, but the wording, edge cases, and tests are new. Each wrong solution
encodes a realistic bug (dropping the final run, assuming sorted input, counting brackets
instead of using a stack, no alphabetical tie-break, accepting units out of order). A familiar
problem type means models have likely seen similar problems, which matters for a real benchmark
but not for testing the harness (see the final decision brief).

### D11. Stdlib-only runtime, with `uv` for environments
No runtime dependencies in Milestone 1 (argparse, tomllib, subprocess). That keeps the harness easy
to audit and the sandbox image tiny. Dev tools (pytest, ruff) are repo-local through `uv`.

### D12. Docker context: switched the machine's active context to `default` (revised)
The active context (`desktop-linux`, Docker Desktop) wasn't running; the native Engine
(`default`, `/var/run/docker.sock`) was. At first I left the global setting alone and prefixed every
command with `DOCKER_CONTEXT=default`, because changes outside the repo needed approval. Once
Joshua allowed work outside the repo, I ran `docker context use default`. Commands, tests, and
the Makefile now work without the prefix. To revert: `docker context use desktop-linux`. The
harness itself still honors `DOCKER_CONTEXT`/`DOCKER_HOST`, since it passes the CLI's environment
through to the `docker` CLI (never into the container).

### D13. gVisor as an opt-in sandbox runtime; runc stays the default
- **Chosen:** the OCI runtime is a setting (`--runtime`, `EVALHARNESS_SANDBOX_RUNTIME`). It is
  `runc` by default, and `runsc` (gVisor) when asked for. It's always passed explicitly to
  `docker run`, so a changed daemon default can't silently swap it. Every result records the
  runtime requested, the runtime Docker reports it used, and the pids limit actually applied.
- **Why opt-in instead of the default:** the harness must still work on machines without gVisor
  (GitHub's CI runners, a reviewer's laptop). Validation is about 55% slower under gVisor
  (0.87 s vs 1.36 s per container on this machine). The full suite passes under both, so either
  is a valid choice. The recommended setting for real untrusted models is `runsc`.
- **What gVisor adds:** with runc, the code's syscalls go straight to the host kernel, filtered
  only by seccomp, so one kernel bug can mean an escape. With gVisor they go to the Sentry, a
  user-space kernel written in Go, which itself uses only a small, seccomp-restricted set of host
  syscalls. An attacker now needs two bugs, one in gVisor and one in the host kernel.
- **Difference found in testing:** under gVisor, `--pids-limit` limits the *Sentry's host
  threads*, not the processes inside. At pids=32, a fork bomb starved the Sentry, which crashed
  (exit 2, no output). The classifier correctly refused to trust that and recorded
  `sandbox_violation`, but for the wrong reason. Measured threshold: crashes at 48, fine at 56.
  **Fix:** under runsc, the pids limit is raised to at least 256 (`RUNSC_MIN_PIDS`), and the
  memory cgroup stops fork bombs instead (they now come out as `resource_limit`, OOM-killed).
- **Probe test difference:** `/proc/self/status` inside gVisor shows `Seccomp: 0`, because
  gVisor applies Docker's seccomp profile internally and doesn't report it there. So under
  runsc, the probe instead checks that the kernel it sees is *not* the host kernel.
- **Install:** apt package `runsc` from gvisor.dev, `runsc install`, then restart Docker. It's
  root-owned in `/usr/bin` on purpose. A runtime binary in a user-writable directory would let
  any process running as Joshua replace code that dockerd runs as root.

## Milestone 2 — Results, metrics, and API

### D14. SQLite store: full JSON records plus a few indexed columns, append-only
- **Chosen:** `results/evalharness.sqlite` (git-ignored), via Python's built-in `sqlite3`. Each
  run's document and each complete sample record are stored as JSON text. Fields we filter on
  (model, task, category, test counts, duration) are copied into real columns with an index.
  A run is inserted once, in one transaction, and never updated; inserting the same run again
  fails. The JSON file in `runs/` is still written, so the database can always be rebuilt with
  `evalharness import runs/*.json`.
- **Alternatives:** (a) JSON files only: simple, but every question means loading every file.
  (b) Fully normalized tables (one per field group): every new record field becomes a
  migration, and it's easy to drop a field that reproducibility needs. (c) Postgres: real
  concurrency and a server to run, which a single-machine harness doesn't need yet.
- **Why:** the JSON column guarantees nothing needed to reproduce a sample is lost, and the
  columns make counting and filtering plain SQL. Append-only means a stored result can't be
  quietly edited later. Schema version lives in `PRAGMA user_version`, and an unknown version
  is refused instead of misread.
- **Safety:** every value goes in through `?` parameters, never string formatting, so model
  output like `'); DROP TABLE runs; --` is stored as text (tested).

### D15. Pass rate = passed / scored, with n, a Wilson 95% interval, and exclusions shown
- **Denominator:** every category except `harness_error`. Excluded samples are always reported
  as `n_excluded`, and a summary is flagged when more than 5% are excluded (see the Milestone 1
  checkpoint: the exclusion bucket is an attack surface if it's hidden).
- **Interval:** Wilson score, not the textbook Wald interval `p ± 1.96·sqrt(p(1-p)/n)`. Wald gives
  [100%, 100%] for 5/5, claiming certainty from five samples, and can go outside [0, 1]. Wilson
  gives [56.6%, 100%] for 5/5. Tested against published values and an independent derivation.
- **Stated limitation:** the overall interval treats samples as independent. Several samples of
  the same task are correlated (a model that can't do a task fails it repeatedly), so the real
  uncertainty is wider. Every report prints this note. A clustered or bootstrap-over-tasks
  interval is the fix if we ever report overall rates with many samples per task.
- **No comparisons:** metrics describe one run. Nothing in the code ranks models.

### D16. A read-only FastAPI service, bound to localhost by default
- **Chosen:** FastAPI + uvicorn. Endpoints: `/healthz`, `/tasks`, `/runs`, `/runs/{id}`,
  `/runs/{id}/metrics`, `/runs/{id}/samples` (filter by task and category, paginated), and
  `/runs/{id}/samples/{task}/{index}` (the full record). Every response about a mock run includes
  `is_mock: true` and the MOCK notice, so the label travels with the data.
- **Read-only:** no endpoint starts a run. Starting runs over HTTP means the service starts
  sandboxes, and how to do that safely in Kubernetes is the Milestone 4 design question.
- **Alternatives:** Python's built-in `http.server` (no dependencies, but no input validation
  or generated docs); Flask (fine, but FastAPI validates query parameters from type hints, for
  example a bad `category` gets a 422, and produces OpenAPI docs at `/docs`).
- **Cost:** the first runtime dependencies (fastapi, uvicorn). The harness core (sandbox,
  scoring, runner) still imports none of them.
- **Supply-chain check:** a deprecation warning said to install `httpx2` instead of `httpx` for
  the test client. A near-identical package name is a classic typosquatting pattern, so before
  installing I confirmed the advice is in Starlette's own source and that `httpx2` on PyPI has
  the same author as `httpx`, maintained under the pydantic organization.

## Milestone 3 — Images and CI

### D17. Two images with separate jobs: the sandbox runs untrusted code, the service never does
- **Service image** (`Dockerfile` at the repo root): the read-only API. Multi-stage build. The
  first stage installs dependencies with `uv sync --locked` (exact versions from `uv.lock`). The
  final stage copies only the virtualenv and the tasks: no uv, no build tools, no source tree,
  no `.git`. It runs as uid 10002 (a different user from the sandbox's 10001), has a Docker
  `HEALTHCHECK` against `/healthz`, and keeps its database on a `/data` volume.
- **No Docker inside the service image.** It can't start sandboxes, which matches the
  read-only API (D16). Giving a container the Docker socket is effectively giving it root on
  the host, so that's a deliberate Milestone 4 decision, not a default.
- **Allowlist `.dockerignore`:** start from "ignore everything" and list what's needed. A
  denylist fails open: forget one pattern and `.env` is in the build context. An allowlist fails
  closed. The smoke test checks that `.env`, `.git`, `results/`, `runs/`, and `uv` are absent.
- **Pinned base images:** `python:3.12-slim@sha256:…` and `uv:0.10.2@sha256:…`. A tag like
  `3.12-slim` is re-pointed whenever Debian or Python ships a patch, so the same Dockerfile
  could build different images. The sandbox image ID is recorded on every result (D1), so
  pinning makes "same image" mean something. Cost: security patches only arrive when someone
  bumps the digest, so it needs a periodic update (Dependabot can do it later).
- **`--host 0.0.0.0` inside the container:** inside a container, `127.0.0.1` is the container's
  own loopback, which Docker's port publishing can't reach. The exposure decision moves to
  `docker run -p 127.0.0.1:8000:8000`, which publishes to this machine only.

### D18. CI: three parallel jobs, read-only token, no secrets, no deploy
- **Jobs:** `lint` (ruff check plus format check), `test` (builds the sandbox image, then the
  *whole* suite including the adversarial Docker tests, then checks no containers were left),
  and `images` (builds both images, runs the smoke test). They run in parallel, so a lint error
  doesn't hide a test failure.
- **Security tests can't be skipped silently:** CI sets `EVALHARNESS_REQUIRE_DOCKER=1`, which
  turns "sandbox unavailable" into an error instead of a skip (conftest).
- **Least privilege:** `permissions: contents: read` and `persist-credentials: false`. The job
  token can't push, comment, or publish, and isn't left on disk for later steps. No `secrets.*`
  appears anywhere in the workflow.
- **Supply chain:** third-party actions are pinned to full commit SHAs, with the version in a
  comment. In 2025 the popular `tj-actions/changed-files` action had its tags re-pointed to
  malicious code, and workflows pinned by SHA were unaffected. Only two actions are used
  (`checkout`, `setup-uv`); images are built with plain `docker build` rather than another action.
- **Checked locally first:** `make ci` runs the same steps, and `make lint-workflows` runs
  actionlint (pinned image) to catch workflow syntax and expression mistakes before pushing.
- **Not in CI (yet):** gVisor (needs installing runsc on the runner; D13 keeps runc the default),
  image publishing (that's a deploy concern), and real model calls (not approved).

### D19. Versioning: one package version per milestone, tagged at the merge
- **Package version** (`pyproject.toml`, `evalharness.__version__`) follows semantic versioning:
  `MAJOR.MINOR.PATCH`. Below 1.0 the interface isn't promised stable yet, so each milestone bumps
  MINOR: v0.1.0 = Milestone 1, v0.2.0 = Milestone 2, v0.3.0 = Milestone 3. A test keeps the two
  copies of the number equal, because every stored result records it.
- **Git tags** `vX.Y.Z` are annotated tags on the merge commit in `main`, so a version names one
  exact, findable state of the code. Results also record the git commit, which is what precise
  reproduction uses. The version is the human-readable label.
- **Service image tag = package version** (`evalharness-service:0.3.0`, now `0.4.0`). The smoke test checks
  that `/healthz` in the image reports the same version as its tag.
- **The sandbox image has its own version** (`evalharness-sandbox:0.1.0`). Its contents (the
  wrapper, the plugin, pytest, the base image) change rarely and independently of the API. Every
  result records the sandbox image's content ID (`sha256:…`), which is exact even if a tag is
  reused. Bump the sandbox tag whenever the wrapper, plugin, or pytest changes.
- **Mock model ids** (`mock/mixed@0.1.0`) are versioned separately too, and change only if mock
  behavior changes.
- **Workflow:** one branch per milestone, merged before the next starts, so branches don't
  stack. (Milestone 3 was briefly stacked on Milestone 2. It worked, but it was confusing for no
  benefit.)

### D20. Sandboxes in Kubernetes: one locked-down pod per sample (option C)
**Question.** In Docker, the harness runs `docker run` for each sample. Inside Kubernetes, how
should the evaluator start a sandbox?

**Options considered.**
- **A. Docker-in-Docker / mount the node's Docker socket.** Simplest port, but the socket is root
  on the node: one bug in the evaluator and the node is gone. Rejected.
- **B. A long-lived sandbox "worker" pod that runs samples itself.** Fewer pod starts, but samples
  share a process space and filesystem over time, which breaks the one-sample-one-sandbox rule.
- **C. One pod per sample, started through the Kubernetes API (chosen).** Same isolation model as
  Docker (fresh, disposable, locked down), enforced by the platform. Cost: a pod starts in ~2 s
  versus ~0.5 s for `docker run`.

**How it maps** (`src/evalharness/k8s_sandbox.py`): `--network none` → a deny-all
NetworkPolicy plus DNS pointed at 127.0.0.1; `--read-only` → `readOnlyRootFilesystem`; tmpfs →
memory-backed `emptyDir` with `sizeLimit`; non-root, no capabilities, no-new-privileges,
seccomp → the pod `securityContext`; memory/CPU → `resources.limits`; no secrets →
`automountServiceAccountToken: false`, `enableServiceLinks: false`, no env, no other volumes.
Files and the nonce still travel over stdin (`kubectl run -i`), never through the pod spec.

**Defense in depth.** The sandbox namespace enforces the *restricted* Pod Security Standard, so
if a code change ever drops one of these settings, the API server refuses the pod (tested). The
evaluator's service account can only manage pods in that namespace (and read the address of the
`kubernetes` Service); it can't read Secrets or change NetworkPolicies. A ResourceQuota caps how
many sandbox pods can exist at once.

**Finding: NetworkPolicy isn't instant.** The adversarial suite caught a brand-new pod's *first*
connection to 1.1.1.1 succeeding: kind's network plugin hadn't yet applied the deny-all policy to
the new pod. Fix: an **egress gate** in the trusted wrapper. Before any model code runs, it
connects repeatedly to an address every pod can normally reach (the `kubernetes` Service) and
continues only after two attempts in a row are dropped. If that never happens within 20 s, the
sample becomes a `harness_error` (fail closed). After the fix, 6/6 probe pods were blocked on
the first try; a regression test connects at import time, the earliest moment code can act.
Caveat: the gate proves the policy is active for *this pod*, by testing one destination. A
network plugin that enforces policy before the pod starts (Calico, Cilium) would remove the
window entirely and is the better choice for a real cluster.

**Known gaps vs the Docker backend.**
- `emptyDir` can't be mounted `noexec`, so code could write and run a binary in `/tmp`. It's
  still inside every other restriction.
- No per-pod open-files limit (Kubernetes has no field for it).
- The process limit is node-wide (`podPidsLimit: 256` in the kubelet), not per sample (D21).
- Dropped packets mean a connection without a timeout hangs until the sample's time limit, so it
  is recorded as `timeout`, not `sandbox_violation`. Connections that fail inside `socket.py` or
  `ssl.py` with a network error *are* classified as violations.
- Agreement check: the same mock run (seed 1, 15 samples) gave identical categories on both
  backends.
- **The evaluator itself is trusted, and a compromise of it is not contained the same way.**
  RBAC limits what a hijacked evaluator can do to the *cluster* (only sandbox pods; no
  Secrets, other namespaces, NetworkPolicies, or RBAC changes), but it writes the results
  database and its egress is open (it must reach the Kubernetes API), so it could forge results
  or send data out. That's why model code never runs in the evaluator. Next steps if this mattered
  more: an egress policy limited to the API server, and results signed inside each sandbox so the
  evaluator can't forge them.

### D21. Local Kubernetes choices
- **kind, one node.** A real Kubernetes API with real admission control, NetworkPolicy, and
  RBAC, entirely on the laptop; no cloud resources, no cost. `make cluster-up` /
  `cluster-down`. kindnet enforces NetworkPolicy (by dropping packets).
- **podPidsLimit 256** (kubelet config in `deploy/kind/cluster.yaml`). A fork bomb is contained
  and recorded as `resource_limit`. It applies to every pod on the node, which is fine for a
  dedicated eval cluster.
- **Images are loaded, never pulled,** for our own images (`imagePullPolicy: Never`, `make
  k8s-images`). Third-party images (Prometheus v3.15.1, Grafana 13.2.5) are pinned by digest
  and pulled once by the node. A test fails if any image is unpinned.
- **The evaluator is a Job** (`deploy/k8s/eval-job.yaml`, `make k8s-eval`), created fresh per
  run with `backoffLimit: 0`: a failed run gets investigated, not silently retried into a
  different result. Results go to a PersistentVolumeClaim that the read-only API also mounts.
- **Prometheus** scrapes `/metrics/` on the API every 15 s. Only the latest run per model is
  exported, so the number of time series stays bounded no matter how many runs are stored.
- **Grafana has no accounts at all:** anonymous Viewer, no login form, no basic auth, and no
  initial admin user. So no credential is created, stored, or leaked, and the dashboard can't
  be edited from the UI (it's provisioned from `scripts/gen_dashboard.py`). Reached only by
  `make dashboard` (port-forward to 127.0.0.1). Update checks, plugin downloads, and avatars
  are off, and a NetworkPolicy lets Grafana talk only to Prometheus and DNS.
- **Grafana memory: 1Gi limit.** The first limit (384Mi) got Grafana OOM-killed during the
  first hands-on session: Grafana 13 builds in-memory search indexes, and measured use after a
  few dashboard loads was ~560Mi. When it restarted, `make dashboard` (a port-forward to one
  pod) dropped too. Lesson: size limits from measurement, not guesses.
- **Dashboard rules:** a rate is never shown without its 95% interval and `n`; harness errors
  appear next to it; `is_mock` is a column on every table, a counter of mock models is shown in
  red, and the title and banner say MOCK DATA. Only "passed" is colored green.
- **NetworkPolicies in the trusted namespace:** ingress denied by default; Prometheus may reach
  the API, Grafana may reach Prometheus. The evaluator's egress is left open because it must
  reach the Kubernetes API, and it runs only trusted harness code.
- **Versions:** package and service/evaluator images 0.4.0; sandbox image 0.2.0 (wrapper gained
  the egress gate; plugin records exception origin).

### D22. Infrastructure draft: Azure (AKS) with Terraform, checked but never applied
**Scope (brief, Milestone 5).** A provisional cloud target written as Terraform in
`infra/azure`, checked only with `terraform fmt`, `terraform validate`, and offline
`terraform test`. Nothing has been created; no Azure account or credentials were used.

**Why Azure:** Joshua's choice; it matches his AKS experience at ResMed.

**What it describes:**
- Resource group, VNet and node subnet, and a container registry with its admin user off.
- An AKS cluster on the Free tier with three node pools:
  - `system` (Kubernetes' own components only)
  - `apps` (API, evaluator, Prometheus, Grafana)
  - `sandbox`: tainted so only sandbox pods land there, scales to zero, at most 2 nodes, process
    cap 256 per pod (same as kind), and **Pod Sandboxing** (`KataVmIsolation`), so each sandbox
    pod runs in its own small VM. That's the AKS counterpart to gVisor (D13).
- Access through Entra ID and Azure RBAC only: local accounts are disabled, so there's no static
  admin kubeconfig. The Kubernetes API is reachable only from listed IP ranges, and a validation
  rejects `0.0.0.0/0` or an empty list.
- Cilium as the NetworkPolicy engine. The in-pod egress gate stays on anyway (D20).
- User-assigned identities: the nodes' identity gets `AcrPull` *before* the cluster exists,
  avoiding a first-pull race. No kubeconfig or other secret is a Terraform output.
- Provider pinned exactly (`azurerm 5.11.0`) with checksums for four platforms in
  `.terraform.lock.hcl`. Terraform 1.17.1 was verified by HashiCorp's GPG signature and SHA-256.
- State is local by default. A real deployment keeps it in Azure Storage, configured at
  `init` time by the deploy workflow (no names or keys in code). State and `*.tfvars` are
  git-ignored.

**How it's checked without a cloud:** `terraform test` with a **mock provider** plans against
fake Azure responses. Assertions cover local accounts, Azure RBAC, the network policy engine,
the API allowlist, the registry admin user, the sandbox pool's Kata runtime, taint, process
cap, and scaling, plus that an open or empty API allowlist is rejected. A mutation check (turn
local accounts back on, swap Kata for plain containers) made the tests fail as intended.

**How the app follows the infra:** two opt-in sandbox settings, `EVALHARNESS_SANDBOX_NODE_POOL`
(node selector plus a toleration for exactly the sandbox taint) and
`EVALHARNESS_SANDBOX_RUNTIME_CLASS`, read from a ConfigMap that the AKS overlay (`deploy/aks`)
fills in. Checked on kind: a pod with a missing RuntimeClass is refused, and the sample becomes a
`harness_error`. If Kata isn't there, model code doesn't run unsandboxed.

**Known gaps (not fixed, since nothing is deployed):**
- The RuntimeClass name (`kata-vm-isolation`) must be confirmed with `kubectl get runtimeclass`
  on a real cluster. A wrong name fails closed.
- Results live in SQLite on a ReadWriteOnce disk shared by the API and the evaluator. That's fine
  on one kind node, but on AKS the two pods could land on different nodes. A managed database is
  the real fix (decision brief, M6).
- No cost estimate has been checked against Azure pricing. Rough shape: three small node pools,
  with the sandbox pool at zero when idle, plus a Standard registry. Check the Azure pricing
  calculator before any `apply`.
- No policy scanner (tfsec, checkov) in CI yet.

### D23. The deploy workflow is disabled by default
`.github/workflows/deploy.yml` deploys `infra/azure` plus `deploy/aks`, but it is off in three
independent ways:
1. It only runs when someone presses **Run workflow** (`workflow_dispatch`), never on push.
2. Every job is skipped unless the repository variable `EVALHARNESS_DEPLOY_ENABLED` is `true`.
3. Jobs run in the `azure` environment, which should get required reviewers before enabling.

Even then, the default action is `plan` (shows changes, makes none). `apply` must be chosen
explicitly.

**No stored secrets:** it signs in to Azure with GitHub's **OIDC** token, a short-lived token
GitHub issues to that run, which Azure trusts through a federated credential on an Entra ID app.
The client, tenant, and subscription IDs are repository *variables*: they identify, they don't
authenticate. The top-level token permission is `{}`, and jobs ask only for `contents: read` and
`id-token: write`. Tests enforce all of this, plus SHA-pinned actions in every workflow.

**Not done (needs Joshua):** creating the Entra ID app and federated credential, the state
storage account, the `azure` environment and its reviewers, and setting the variables. All of
those create or change cloud resources or repository settings.

## V2, Milestone 1: real models

### D24. How real models are called
- **Claude:** the official Anthropic SDK (`ClaudeModel`), one user message per sample, with
  adaptive thinking and `effort` **always sent explicitly**. The default differs by model
  (medium on Opus 5.5 and Haiku 5.5, high on Sonnet 5.5), so leaving it out would quietly give
  each model a different setting.
- **No temperature or seed for Claude.** Current models reject sampling parameters, so variation
  comes only from repeated samples. The exact request each adapter sent (minus the prompt and
  credentials) is stored on every sample, so a reader sees what was actually asked for.
- **No refusal fallback.** The SDK can re-run a refused request on another model. In an eval
  that would let a different model answer under this model's name, so it is off. The served
  model (`response.model`) is recorded, and a mismatch stops the run.
- **Local open models** (`LocalModel`): any OpenAI-compatible server on this machine (Ollama by
  default, `EVALHARNESS_LOCAL_BASE_URL`). Inference runs on the host or eGPU; the code the model
  writes still runs only in the sandbox. Ollama's model digest is recorded when available.
- **Credentials:** read by the SDK from the environment (`ANTHROPIC_API_KEY` or an `ant auth
  login` profile). The harness never reads, logs, or stores them; a test checks the key is not
  in the request body.
- **Alternative rejected:** Anthropic's hosted Managed Agents. It runs the agent loop and tools
  in Anthropic's sandbox, which is exactly the part this project exists to build and measure,
  and it can't drive the local models.

### D25. Two outcomes decided before any code runs
- `refused` (new category): the model declined (`stop_reason: "refusal"`). It is the model's
  behavior, so it **counts as a failure** and is shown separately. Nothing runs in the sandbox.
- A model call that fails after the SDK's retries (rate limit, overload, outage) is a
  `harness_error`: infrastructure, not the model, so it is excluded from the pass rate like any
  other harness error.
- Errors that would hit every sample (bad credentials, unknown model, a rejected request, the
  wrong model answering) stop the run instead and mark it `incomplete`.

### D26. Spending guard
- A paid model **refuses to run without `--max-cost-usd`.**
- Before each call the runner reserves the worst case: an over-estimate of input tokens plus
  `max_tokens`, at the model's price (`pricing.py`, prices dated). If the reservation would
  pass the cap, the call is not sent and the run is marked `incomplete` ("budget"). After the
  call the reservation is replaced by the measured cost. So a run can't spend more than its
  cap even if every response used all of `max_tokens`. Tests check the exact stopping point.
- Every run stores token totals, cost, the cap, and the price-table date. The provider's bill
  is the truth; the provider's console spend limit is the backstop if the harness has a bug.
- An incomplete run is stored, but every report and the results page flag it as partial.

## V2, Milestone 2: HumanEval+ and reporting

Decisions D27–D30 were made on 2026-12-05 during an unattended session, within the scope Joshua
approved (HumanEval+, three Claude tiers plus an optional local model, a $60 cap, no cloud).

### D27. How HumanEval+ is imported and scored
- **Source:** the EvalPlus release file `HumanEvalPlus.jsonl.gz` v0.1.10, downloaded once and
  checked against a pinned SHA-256 (`humanevalplus.py`). A changed upstream file is refused, not
  used. HumanEval+ is Apache-2.0 (EvalPlus); HumanEval is MIT (OpenAI).
- **Same pipeline as the original tasks.** Each problem becomes an ordinary task directory, so it
  goes through the same sandbox, scorer and `validate` check. The known-wrong solution is the
  prompt's stub returning `None`; `validate` proves each generated test can fail.
- **Not committed.** The 164 generated tasks hold ~9 MB of inputs. `make humanevalplus`
  regenerates them byte for byte (a test checks the content hashes are deterministic), and every
  run record stores each task's content hash.
- **Prompt:** the original HumanEval code prompt (signature and docstring with examples) in a
  versioned "complete" template (`complete-1`), recorded on every sample. The prompt's own imports
  and helper functions are placed before the model's solution (`prelude.py`), so a solution may
  call a helper such as `is_palindrome` that the prompt already defined.
- **Expected outputs** come from the canonical solution, run inside the same sandbox, one input at
  a time on a deep copy (HumanEval/130 has outputs of a million numbers; holding them all at once
  exceeded the 256 MB sandbox limit, which `validate` caught).
- **Comparison follows EvalPlus:** exact equality, except float outputs (absolute tolerance
  `atol`, at least 1e-6; relative 1e-7). **One deliberate difference:** for `find_zero`, EvalPlus
  accepts any x with the *signed* `poly(x) <= atol`, so any x where the polynomial is negative
  passes. Here a root needs `|poly(x)| <= atol`, or must match the canonical root within
  tolerance (float error keeps `|poly|` above `atol` at the true root for one input with huge
  coefficients). This can only make HumanEval/32 stricter than the public leaderboard.
- **Known limits.** Time is limited per task (30 s for the reference and the model's code on all
  inputs together), not per input as in EvalPlus, so a very slow but correct solution can score
  `timeout` here and pass there. The model's code runs in the same Python process as the test
  (as with every task): the sandbox protects the host, but a solution written to game the
  checker could patch it (the known gap in D6).
- **Two scores from one run.** The original inputs and EvalPlus's added inputs are separate test
  functions (`test_base_inputs`, `test_plus_inputs`), and every sample records each one's
  outcome. pass@1 is the HumanEval+ score (both must pass); "HumanEval (base) pass@1" counts a
  sample whose base test passed. The gap is what the added inputs catch. A sample killed for
  time or memory leaves no per-test outcomes, so it counts as a base failure even if its base
  test had passed: the base score can only be understated, never inflated.

### D28. pass@k with a task-level interval
- pass@k uses the unbiased estimator of Chen et al. (2021), averaged over tasks. pass@1 is always
  reported; pass@5 and pass@10 once every task has that many samples.
- Samples of one task are correlated, so the interval treats **tasks** as the units: the Wilson
  interval for (mean × T) successes in T trials. Each task's pass@k is in [0, 1], so its variance
  is at most mean(1 − mean), the Bernoulli case; the interval is therefore conservative with
  several samples per task and exact in form with one. A mean ± z·SD/√T interval was tried first
  and rejected: it collapses to [100%, 100%] when every task passes.
- The existing per-sample Wilson rates stay, with their note that they treat samples as
  independent.

### D29. Truncated responses are counted, not excused
- A response that stops at `max_tokens` (Claude `max_tokens`, OpenAI-compatible `length`) is
  scored as written: excluding it would reward a model for running out of room. Each run counts
  them (`totals.truncated`) and the CLI warns after the run.
- Claude keeps its 8,000-token default (adaptive thinking counts against it). At that limit the
  worst case for all of HumanEval+ is $26.48 on Opus 5.5 per sample per task, which fits the plan
  in D30. Raise it if a run reports many truncations.

### D30. The paid Claude plan, ready to run
- `evalharness estimate` prices a run from the price table (verified against Anthropic's list
  for 2026-11-03) without creating a client or reading credentials.
- Plan (`scripts/run_claude_humanevalplus.sh`): Haiku 5.5 with 5 samples per task (pass@1 and
  pass@5), Sonnet 5.5 and Opus 5.5 with 1 each, all at effort `medium`. Worst cases (every
  response using all 8,000 tokens): $3.31, $13.24 and $26.48, $43.03 in total. Each run's
  `--max-cost-usd` is set just above its worst case ($4, $14, $27; $45 in total), so no run can
  stop early for budget and the total stays under the $60 approved. A realistic estimate at
  ~2,000 output tokens per response is about $11.
- The script refuses to start without credentials and never stores them; the provider console's
  spend limit remains the backstop.

### D31. Runs checkpoint every sample and can resume
- A run record used to be written only at the end, so a crash, a lost terminal or a laptop going
  to sleep halfway through a paid run lost everything already paid for. Now every scored sample
  is appended to `runs/<run_id>.partial.jsonl` as it finishes (before it is printed).
- `evalharness run ... --resume runs/<run_id>.partial.jsonl` keeps the same run id, reuses the
  samples already scored exactly as they were (never regenerating them), charges their cost to
  the new `--max-cost-usd` first so the cap still covers the whole run, and generates only the
  missing ones. It refuses a checkpoint from another model or from a task whose content has
  changed. A torn last line (the process died mid-write) is dropped and that sample redone.
- The checkpoint is deleted only when the run completes. A run stopped by its budget keeps it,
  so it can be continued with a higher cap. The resumed run replaces its incomplete copy in the
  database in one transaction.
