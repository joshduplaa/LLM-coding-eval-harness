"""The real model adapters, tested against mock HTTP transports: no network, no key, no cost.

The Claude tests run the real Anthropic SDK and inspect the exact JSON it would send, so a
change in what we ask the API for shows up here.
"""

import json

import anthropic
import httpx2
import pytest

from evalharness.models import (
    ClaudeModel,
    GenerationParams,
    LocalModel,
    ModelSetupError,
    make_model,
)


def _message(model="claude-haiku-5-5", text="```python\nprint(1)\n```", stop="end_turn", **kw):
    return {
        "id": "msg_test",
        "type": "message",
        "role": "assistant",
        "model": model,
        "content": [{"type": "text", "text": text}] if text else [],
        "stop_reason": stop,
        "stop_sequence": None,
        "usage": {"input_tokens": 400, "output_tokens": 1500},
        **kw,
    }


def _claude(handler, model="claude-haiku-5-5"):
    sent = []

    def record(req):
        sent.append(json.loads(req.content))
        # The key must travel only in its header, never in the body we might log.
        assert "test-key" not in req.content.decode()
        return handler(req)

    client = anthropic.Anthropic(
        api_key="test-key",
        max_retries=0,
        http_client=anthropic.DefaultHttpxClient(transport=httpx2.MockTransport(record)),
    )
    return ClaudeModel(model, client=client), sent


def test_claude_request_shape_and_accounting():
    m, sent = _claude(
        lambda r: httpx2.Response(200, json=_message(), headers={"request-id": "req_123"})
    )
    c = m.generate("write f", GenerationParams(max_tokens=8000, temperature=0.7, seed=3))
    body = sent[0]
    assert body["model"] == "claude-haiku-5-5"
    assert body["max_tokens"] == 8000
    assert body["thinking"] == {"type": "adaptive"}
    assert body["output_config"] == {"effort": "medium"}  # always explicit
    # Current Claude models reject sampling parameters; they must not be sent.
    assert not {"temperature", "top_p", "top_k", "seed"} & set(body)
    # No refusal fallback: another model must never answer under this model's name.
    assert "fallbacks" not in body
    assert c.text.startswith("```python")
    assert c.usage == {"input_tokens": 400, "output_tokens": 1500}
    assert c.cost_usd == pytest.approx((400 * 0.10 + 1500 * 0.50) / 1e6)
    assert c.request_id == "req_123"
    assert c.served_model == "claude-haiku-5-5"
    assert c.request == {k: v for k, v in body.items() if k != "messages"}
    assert not c.refused and c.error is None


def test_claude_effort_is_passed_through():
    m, sent = _claude(lambda r: httpx2.Response(200, json=_message()))
    m.generate("x", GenerationParams(effort="high"))
    assert sent[0]["output_config"] == {"effort": "high"}
    with pytest.raises(ValueError):
        m.request_params(GenerationParams(effort="extreme"))


def test_claude_refusal_is_recorded_not_raised():
    stop_details = {"type": "refusal", "category": "cyber", "explanation": "declined"}
    m, _ = _claude(
        lambda r: httpx2.Response(
            200, json=_message(text="", stop="refusal", stop_details=stop_details)
        )
    )
    c = m.generate("x", GenerationParams())
    assert c.refused
    assert c.refusal_detail == "cyber: declined"
    assert c.cost_usd > 0  # refusals are still billed for what was generated


def test_claude_served_model_must_match():
    m, _ = _claude(lambda r: httpx2.Response(200, json=_message(model="claude-opus-4-8")))
    with pytest.raises(ModelSetupError, match="refusing to mix models"):
        m.generate("x", GenerationParams())


@pytest.mark.parametrize("status", [400, 401, 403, 404])
def test_claude_setup_errors_stop_the_run(status):
    err = {"type": "error", "error": {"type": "x", "message": "nope"}}
    m, _ = _claude(lambda r: httpx2.Response(status, json=err))
    with pytest.raises(ModelSetupError):
        m.generate("x", GenerationParams())


@pytest.mark.parametrize("status", [429, 500, 529])
def test_claude_transient_errors_become_error_completions(status):
    err = {"type": "error", "error": {"type": "overloaded_error", "message": "busy"}}
    m, _ = _claude(lambda r: httpx2.Response(status, json=err))
    c = m.generate("x", GenerationParams())
    assert c.error and c.text == "" and c.cost_usd == 0


def test_claude_worst_case_uses_max_tokens():
    m = ClaudeModel("claude-opus-5-5", client=object())
    # 8000 output tokens at $20/M dominate: at least $0.16.
    assert m.worst_case_usd("x" * 1000, GenerationParams(max_tokens=8000)) >= 0.16


def _local(handler):
    sent = []

    def record(req):
        sent.append((req.url.path, json.loads(req.content) if req.content else None))
        return handler(req)

    client = httpx2.Client(transport=httpx2.MockTransport(record))
    return LocalModel("qwen3:8b", base_url="http://127.0.0.1:11434/v1", client=client), sent


def test_local_model_request_and_parse():
    reply = {
        "id": "chatcmpl-1",
        "model": "qwen3:8b",
        "choices": [{"message": {"content": "```python\nx=1\n```"}, "finish_reason": "stop"}],
        "usage": {"prompt_tokens": 50, "completion_tokens": 20},
    }
    m, sent = _local(lambda r: httpx2.Response(200, json=reply))
    c = m.generate("hi", GenerationParams(temperature=0.2, seed=7, max_tokens=100))
    path, body = sent[0]
    assert path == "/v1/chat/completions"
    assert body["temperature"] == 0.2 and body["seed"] == 7 and body["max_tokens"] == 100
    assert c.usage == {"input_tokens": 50, "output_tokens": 20}
    assert c.cost_usd == 0 and c.served_model == "qwen3:8b" and c.stop_reason == "stop"
    assert m.model_id == "local/qwen3:8b" and not m.paid and not m.is_mock


def test_local_model_errors():
    m, _ = _local(lambda r: httpx2.Response(404, text="model not found"))
    with pytest.raises(ModelSetupError):
        m.generate("hi", GenerationParams())
    m, _ = _local(lambda r: httpx2.Response(500, text="boom"))
    assert m.generate("hi", GenerationParams()).error.startswith("HTTP 500")

    def down(req):
        raise httpx2.ConnectError("refused")

    m, _ = _local(down)
    assert "ConnectError" in m.generate("hi", GenerationParams()).error


def test_local_model_info_records_digest():
    tags = {"models": [{"name": "qwen3:8b", "digest": "abc123", "details": {"q": "Q4"}}]}
    m, _ = _local(lambda r: httpx2.Response(200, json=tags))
    assert m.info()["digest"] == "abc123"


def test_make_model_specs():
    assert isinstance(make_model("claude-sonnet-5-5", []), ClaudeModel)
    assert make_model("local/llama3.1:8b", []).model_id == "local/llama3.1:8b"
