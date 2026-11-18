"""Model interface, the mock model, and real model adapters.

Three kinds of model implement the same `Model` protocol:

  mock-<behavior>          canned answers from the task's own files; free; labeled MOCK everywhere
  claude-<...>             Claude through the Anthropic API (paid; needs credentials and a cap)
  local/<name>             an open model behind a local OpenAI-compatible server (e.g. Ollama on
                           the eGPU); free apart from electricity

Every completion carries what's needed to account for it: token usage, cost, the provider's
stop reason and request id, the model that actually served it, and the exact request sent
(without credentials). Credentials are never read or stored here; the Anthropic SDK finds them
in the environment.

The mock is deliberately transparent. Its id starts with "mock/", it sets is_mock=True, and
everything it returns is canned text derived from the task's own reference files. A mock
result is never evidence about any real model.
"""

from __future__ import annotations

import os
import random
import time
from dataclasses import asdict, dataclass, field
from typing import Any, Protocol

from . import pricing
from .errors import HarnessError
from .prompts import build_prompt
from .tasks import Task

MOCK_VERSION = "0.1.0"
MOCK_BEHAVIORS = ("reference", "incorrect", "mixed")


@dataclass(frozen=True)
class GenerationParams:
    """What the run asked for. Not every provider honors every field: current Claude models
    don't accept temperature or a seed, so the exact request each adapter sent is recorded on
    every completion (`Completion.request`)."""

    temperature: float = 0.0
    max_tokens: int = 1024
    seed: int = 0
    effort: str | None = None  # Claude only: low | medium | high | xhigh | max

    def to_dict(self) -> dict:
        return asdict(self)


@dataclass(frozen=True)
class Completion:
    text: str
    model_id: str
    is_mock: bool
    latency_s: float
    usage: dict = field(default_factory=dict)  # provider token counts
    cost_usd: float = 0.0
    stop_reason: str | None = None
    request_id: str | None = None
    served_model: str | None = None  # the model the provider says answered
    refused: bool = False  # the model declined (counted as its own category, not an error)
    refusal_detail: str | None = None
    error: str | None = None  # the call failed after retries (counted as a harness error)
    request: dict | None = None  # the request parameters sent, minus the prompt and credentials

    def accounting(self) -> dict:
        return {
            "usage": self.usage,
            "cost_usd": round(self.cost_usd, 6),
            "stop_reason": self.stop_reason,
            "request_id": self.request_id,
            "served_model": self.served_model,
            "refused": self.refused,
            "refusal_detail": self.refusal_detail,
            "error": self.error,
            "request": self.request,
        }


class Model(Protocol):
    model_id: str
    is_mock: bool
    paid: bool

    def generate(self, prompt: str, params: GenerationParams) -> Completion: ...

    def worst_case_usd(self, prompt: str, params: GenerationParams) -> float: ...

    def info(self) -> dict: ...


_SYNTAX_ERROR = "def {name}(*args, **kwargs)\n    return None\n"  # missing colon
_INFINITE_LOOP = "def {name}(*args, **kwargs):\n    while True:\n        pass\n"


class MockModel:
    """Returns canned completions. It looks up the task by the exact prompt text, so it sees
    only what a real model would see: the prompt.

    behaviors:
      reference  -> the task's known-correct solution (should pass)
      incorrect  -> the task's first intentionally wrong solution (should fail)
      mixed      -> a seeded random pick per sample: reference, incorrect, a syntax error,
                    or an infinite loop. Useful for seeing every result category end to end.
    """

    is_mock = True
    paid = False

    def __init__(self, tasks: list[Task], behavior: str = "reference"):
        if behavior not in MOCK_BEHAVIORS:
            raise ValueError(f"unknown mock behavior {behavior!r}; choose from {MOCK_BEHAVIORS}")
        self.behavior = behavior
        self.model_id = f"mock/{behavior}@{MOCK_VERSION}"
        self._by_prompt = {build_prompt(t): t for t in tasks}
        self._calls: dict[str, int] = {}

    def generate(self, prompt: str, params: GenerationParams) -> Completion:
        start = time.perf_counter()
        task = self._by_prompt.get(prompt)
        if task is None:
            raise ValueError("MockModel received a prompt it was not built for")
        n = self._calls.get(task.id, 0)
        self._calls[task.id] = n + 1

        choice = self.behavior
        if choice == "mixed":
            rng = random.Random(f"{params.seed}:{task.id}:{n}")  # noqa: S311 - reproducibility, not crypto
            choice = rng.choice(["reference", "incorrect", "syntax_error", "infinite_loop"])

        if choice == "reference":
            code = task.reference_solution
        elif choice == "incorrect":
            code = next(iter(task.incorrect_solutions.values()))
        elif choice == "syntax_error":
            code = _SYNTAX_ERROR.format(name=task.entry_point)
        else:
            code = _INFINITE_LOOP.format(name=task.entry_point)

        text = f"[MOCK OUTPUT — {choice}]\n```python\n{code.rstrip()}\n```\n"
        return Completion(
            text=text,
            model_id=self.model_id,
            is_mock=True,
            latency_s=time.perf_counter() - start,
            stop_reason="end_turn",
            served_model=self.model_id,
        )

    def worst_case_usd(self, prompt: str, params: GenerationParams) -> float:
        return 0.0

    def info(self) -> dict:
        return {"provider": "mock", "version": MOCK_VERSION}


class ModelSetupError(HarnessError):
    """A problem that would fail every sample (bad credentials, unknown model): stop the run."""


CLAUDE_MODELS = tuple(pricing.PRICES)
CLAUDE_EFFORTS = ("low", "medium", "high", "xhigh", "max")
DEFAULT_CLAUDE_EFFORT = "medium"


def _usage_dict(usage: Any) -> dict:
    if usage is None:
        return {}
    keys = (
        "input_tokens",
        "output_tokens",
        "cache_read_input_tokens",
        "cache_creation_input_tokens",
    )
    return {k: getattr(usage, k, None) for k in keys if getattr(usage, k, None) is not None}


class ClaudeModel:
    """Claude through the Anthropic Messages API.

    Choices that keep results comparable (D24):
      * thinking is adaptive and effort is always sent explicitly, because the default differs
        by model (medium on Opus and Haiku 5.5, high on Sonnet 5.5);
      * no temperature or seed: current models reject them, so repeated samples are the only
        source of variation;
      * no refusal fallback: a fallback would let a *different* model answer under this model's
        name. A refusal is recorded as the `refused` category instead;
      * the served model (`response.model`) is recorded and must match the requested one.
    """

    is_mock = False
    paid = True

    def __init__(self, model: str, client: Any | None = None, max_retries: int = 4):
        if model not in CLAUDE_MODELS:
            raise ValueError(f"unknown Claude model {model!r}; choose from {CLAUDE_MODELS}")
        self.model = model
        self.model_id = f"anthropic/{model}"
        self._client = client
        self._max_retries = max_retries

    @property
    def client(self):
        if self._client is None:
            import anthropic

            # Credentials come from the environment (ANTHROPIC_API_KEY or an `ant auth login`
            # profile). They are never passed through, logged, or stored by the harness.
            self._client = anthropic.Anthropic(max_retries=self._max_retries, timeout=300.0)
        return self._client

    def request_params(self, params: GenerationParams) -> dict:
        effort = params.effort or DEFAULT_CLAUDE_EFFORT
        if effort not in CLAUDE_EFFORTS:
            raise ValueError(f"effort must be one of {CLAUDE_EFFORTS}")
        return {
            "model": self.model,
            "max_tokens": params.max_tokens,
            "thinking": {"type": "adaptive"},
            "output_config": {"effort": effort},
        }

    def worst_case_usd(self, prompt: str, params: GenerationParams) -> float:
        return pricing.worst_case_usd(
            self.model, pricing.estimate_input_tokens(prompt), params.max_tokens
        )

    def info(self) -> dict:
        return {"provider": "anthropic", "model": self.model, "prices_as_of": pricing.PRICES_AS_OF}

    def generate(self, prompt: str, params: GenerationParams) -> Completion:
        import anthropic

        req = self.request_params(params)
        start = time.perf_counter()
        try:
            msg = self.client.messages.create(messages=[{"role": "user", "content": prompt}], **req)
        except (anthropic.AuthenticationError, anthropic.PermissionDeniedError) as e:
            raise ModelSetupError(f"Anthropic API rejected the credentials: {e.message}") from None
        except anthropic.NotFoundError as e:
            raise ModelSetupError(f"model {self.model!r} not available: {e.message}") from None
        except anthropic.BadRequestError as e:
            # Our request is wrong; every sample would fail the same way.
            raise ModelSetupError(f"Anthropic API rejected the request: {e.message}") from None
        except (anthropic.APIStatusError, anthropic.APIConnectionError) as e:
            # Rate limits, overload, outages: retried by the SDK first. Not the model's fault.
            return Completion(
                text="",
                model_id=self.model_id,
                is_mock=False,
                latency_s=time.perf_counter() - start,
                error=f"{type(e).__name__}: {getattr(e, 'message', str(e))}"[:500],
                request=req,
            )
        latency = time.perf_counter() - start
        usage = _usage_dict(msg.usage)
        text = "".join(b.text for b in msg.content if b.type == "text")
        refused = msg.stop_reason == "refusal"
        detail = None
        if refused and msg.stop_details is not None:
            detail = f"{msg.stop_details.category}: {msg.stop_details.explanation}"[:500]
        if msg.model != self.model:
            raise ModelSetupError(
                f"asked for {self.model!r} but {msg.model!r} answered; refusing to mix models"
            )
        return Completion(
            text=text,
            model_id=self.model_id,
            is_mock=False,
            latency_s=latency,
            usage=usage,
            cost_usd=pricing.cost_usd(self.model, usage),
            stop_reason=msg.stop_reason,
            request_id=getattr(msg, "_request_id", None),
            served_model=msg.model,
            refused=refused,
            refusal_detail=detail,
            request=req,
        )


DEFAULT_LOCAL_BASE_URL = "http://127.0.0.1:11434/v1"  # Ollama's OpenAI-compatible endpoint


class LocalModel:
    """An open-weights model behind a local OpenAI-compatible server (Ollama, llama.cpp, vLLM).

    The server runs on this machine (the eGPU); only model *inference* happens there. The code
    the model writes is still executed only inside the sandbox, like every other model's.
    """

    is_mock = False
    paid = False

    def __init__(self, name: str, base_url: str | None = None, client: Any | None = None):
        self.name = name
        self.model_id = f"local/{name}"
        self.base_url = (
            base_url or os.environ.get("EVALHARNESS_LOCAL_BASE_URL") or DEFAULT_LOCAL_BASE_URL
        ).rstrip("/")
        self._client = client

    @property
    def client(self):
        if self._client is None:
            import httpx2

            self._client = httpx2.Client(timeout=600.0)
        return self._client

    def request_params(self, params: GenerationParams) -> dict:
        return {
            "model": self.name,
            "max_tokens": params.max_tokens,
            "temperature": params.temperature,
            "seed": params.seed,
        }

    def worst_case_usd(self, prompt: str, params: GenerationParams) -> float:
        return 0.0

    def info(self) -> dict:
        """Ask the server what it is serving (Ollama reports a content digest)."""
        out: dict = {"provider": "local", "model": self.name, "base_url": self.base_url}
        root = self.base_url.removesuffix("/v1")
        try:
            r = self.client.get(f"{root}/api/tags", timeout=10.0)
            for m in r.json().get("models", []):
                if m.get("name") == self.name or m.get("model") == self.name:
                    out["digest"] = m.get("digest")
                    out["details"] = m.get("details")
        except Exception as e:  # noqa: BLE001 - optional metadata; record why it's missing
            out["info_error"] = f"{type(e).__name__}"
        return out

    def generate(self, prompt: str, params: GenerationParams) -> Completion:
        req = self.request_params(params)
        start = time.perf_counter()
        try:
            r = self.client.post(
                f"{self.base_url}/chat/completions",
                json={**req, "messages": [{"role": "user", "content": prompt}]},
            )
        except Exception as e:  # noqa: BLE001 - any transport failure is an infrastructure error
            return Completion(
                text="",
                model_id=self.model_id,
                is_mock=False,
                latency_s=time.perf_counter() - start,
                error=f"{type(e).__name__}: {e}"[:500],
                request=req,
            )
        latency = time.perf_counter() - start
        if r.status_code == 404:
            raise ModelSetupError(f"local server has no model {self.name!r} ({r.text[:200]})")
        if r.status_code >= 400:
            return Completion(
                text="",
                model_id=self.model_id,
                is_mock=False,
                latency_s=latency,
                error=f"HTTP {r.status_code}: {r.text[:300]}",
                request=req,
            )
        body = r.json()
        choice = (body.get("choices") or [{}])[0]
        u = body.get("usage") or {}
        return Completion(
            text=(choice.get("message") or {}).get("content") or "",
            model_id=self.model_id,
            is_mock=False,
            latency_s=latency,
            usage={
                "input_tokens": u.get("prompt_tokens"),
                "output_tokens": u.get("completion_tokens"),
            },
            stop_reason=choice.get("finish_reason"),
            request_id=body.get("id"),
            served_model=body.get("model"),
            request=req,
        )


def make_model(spec: str, tasks: list[Task]) -> Model:
    """Turn a CLI model spec into a model.

    mock-<behavior> | claude-<...> (e.g. claude-haiku-5-5) | local/<name> (e.g. local/qwen3:8b)
    """
    if spec.startswith("mock-"):
        return MockModel(tasks, behavior=spec.removeprefix("mock-"))
    if spec.startswith("claude-"):
        return ClaudeModel(spec)
    if spec.startswith("local/"):
        return LocalModel(spec.removeprefix("local/"))
    raise ValueError(
        f"unknown model {spec!r}. Use mock-{{{','.join(MOCK_BEHAVIORS)}}}, one of "
        f"{', '.join(CLAUDE_MODELS)}, or local/<name>."
    )
