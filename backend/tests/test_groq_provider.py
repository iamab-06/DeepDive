import asyncio
import json
import threading
import time
from types import SimpleNamespace

import pytest

from app.agent.manager import TaskManager
from app.agent.provider import (
    AGENT_SYSTEM_INSTRUCTION,
    GeminiActionDecider,
    GroqQwenActionDecider,
    ModelStepOutput,
    build_groq_strict_schema,
    create_action_decider,
)
from app.agent.state import TaskState
from app.browser.actions import NavigateAction, PageObservation
from app.config import Settings


def _obs(*, screenshot_b64: str | None = None) -> PageObservation:
    return PageObservation(
        observation_id="obs_groq_1",
        url="https://example.com",
        title="Example",
        active_tab_index=0,
        tabs=[],
        elements=[],
        screenshot_b64=screenshot_b64,
        observation_latency_ms=1.0,
    )


def _valid_payload(action_type: str = "navigate", **overrides) -> str:
    data = {field: None for field in ModelStepOutput.model_fields}
    data.update({
        "thought": "Navigate to target site",
        "action_type": action_type,
        "url": "https://github.com/trending",
        "clear_first": True,
        "press_enter": False,
        "duration_ms": 300,
        "button": "left",
        "click_count": 1,
        "direction": "down",
        "amount": 600,
        "seconds": 1.0,
        "request_screenshot_next": False,
    })
    data.update(overrides)
    return json.dumps(data)


def _fake_groq_response(content: str, total_tokens: int = 123):
    return SimpleNamespace(
        choices=[SimpleNamespace(message=SimpleNamespace(content=content))],
        usage=SimpleNamespace(total_tokens=total_tokens),
    )


def test_groq_strict_schema_has_all_30_required_and_preserves_original():
    original_before = json.dumps(ModelStepOutput.model_json_schema(), sort_keys=True)
    spec = build_groq_strict_schema()
    original_after = json.dumps(ModelStepOutput.model_json_schema(), sort_keys=True)

    assert original_before == original_after
    assert spec["name"] == "ModelStepOutput"
    assert spec["strict"] is True

    schema = spec["schema"]
    assert schema["additionalProperties"] is False
    props = schema["properties"]
    assert len(props) == 30
    assert set(schema["required"]) == set(props.keys())
    assert len(schema["required"]) == 30

    # Nullable field preserved via anyOf containing null
    url_any_of = props["url"]["anyOf"]
    assert any(v.get("type") == "string" for v in url_any_of)
    assert any(v.get("type") == "null" for v in url_any_of)
    assert "default" not in props["url"]


async def test_groq_successful_parse_tokens_latency_and_client_reuse():
    captured_calls = []

    class _FakeCompletions:
        def create(self, **kwargs):
            captured_calls.append(kwargs)
            return _fake_groq_response(_valid_payload(), total_tokens=245)

    fake_client = SimpleNamespace(chat=SimpleNamespace(completions=_FakeCompletions()))
    settings = Settings(
        llm_provider="groq",
        groq_api_key="gsk_test_secret_key",
        groq_model="qwen/qwen3.8-27b",
        groq_timeout_seconds=10.0,
    )
    decider = GroqQwenActionDecider(settings, client=fake_client)
    state = TaskState(task_id="g1", objective="Open GitHub trending")

    decision = await decider.decide(state=state, observation=_obs())
    assert isinstance(decision.action, NavigateAction)
    assert decision.action.url == "https://github.com/trending"
    assert decision.total_tokens == 245
    assert decision.latency_ms >= 0.0
    assert decider._get_client() is fake_client

    req = captured_calls[0]
    assert req["model"] == "qwen/qwen3.8-27b"
    assert req["response_format"]["type"] == "json_schema"
    assert req["response_format"]["json_schema"]["strict"] is True
    assert req["messages"][0] == {"role": "system", "content": AGENT_SYSTEM_INSTRUCTION}
    assert req["temperature"] == 0.1
    assert req["max_completion_tokens"] == 512
    assert req["timeout"] == 10.0


async def test_groq_screenshot_payload_and_multimodal_rejection():
    seen_messages = []

    class _OkVisionCompletions:
        def create(self, **kwargs):
            seen_messages.append(kwargs["messages"])
            return _fake_groq_response(_valid_payload(action_type="done", final_answer="Saw screenshot"))

    settings = Settings(llm_provider="groq", groq_api_key="gsk_test_key", groq_model="qwen/qwen3.8-27b")
    decider = GroqQwenActionDecider(
        settings,
        client=SimpleNamespace(chat=SimpleNamespace(completions=_OkVisionCompletions())),
    )
    decision = await decider.decide(
        state=TaskState(task_id="gv", objective="Check image"),
        observation=_obs(screenshot_b64="ZmFrZV9wbmc="),
    )
    assert decision.action.action == "done"
    user_content = seen_messages[0][1]["content"]
    assert isinstance(user_content, list)
    assert user_content[0]["type"] == "text"
    assert user_content[1] == {
        "type": "image_url",
        "image_url": {"url": "data:image/png;base64,ZmFrZV9wbmc="},
    }

    # Explicit failure when endpoint rejects image input with strict JSON schema
    class _RejectVisionCompletions:
        def create(self, **kwargs):
            raise RuntimeError("400 Invalid request: image_url is not supported for this model")

    decider_reject = GroqQwenActionDecider(
        settings,
        client=SimpleNamespace(chat=SimpleNamespace(completions=_RejectVisionCompletions())),
        max_retries=3,
    )
    with pytest.raises(RuntimeError, match="rejected multimodal screenshot input"):
        await decider_reject.decide(
            state=TaskState(task_id="gvr", objective="Check image"),
            observation=_obs(screenshot_b64="ZmFrZV9wbmc="),
        )


async def test_groq_missing_key_retry_permanent_401_and_secret_redaction():
    no_key_settings = Settings(llm_provider="groq", groq_api_key="")
    decider_no_key = GroqQwenActionDecider(no_key_settings)
    with pytest.raises(RuntimeError, match="GROQ_API_KEY"):
        await decider_no_key.decide(state=TaskState(task_id="mk", objective="Test"), observation=_obs())

    # Rate-limit 429 retries and succeeds on 2nd attempt
    attempts = {"n": 0}

    class _RetryCompletions:
        def create(self, **kwargs):
            attempts["n"] += 1
            if attempts["n"] == 1:
                raise RuntimeError("429 RESOURCE_EXHAUSTED Retry-After: 0.01")
            return _fake_groq_response(_valid_payload(), total_tokens=50)

    settings = Settings(llm_provider="groq", groq_api_key="gsk_super_secret_123", groq_model="qwen/qwen3.8-27b")
    decider_retry = GroqQwenActionDecider(
        settings,
        client=SimpleNamespace(chat=SimpleNamespace(completions=_RetryCompletions())),
        max_retries=2,
        base_backoff_seconds=0.01,
    )
    res = await decider_retry.decide(state=TaskState(task_id="rt", objective="Retry"), observation=_obs())
    assert attempts["n"] == 2
    assert res.total_tokens == 50

    # Permanent 401 does NOT retry and redacts API key
    fail_calls = {"n": 0}

    class _Fail401Completions:
        def create(self, **kwargs):
            fail_calls["n"] += 1
            raise RuntimeError("401 UNAUTHENTICATED invalid key gsk_super_secret_123")

    decider_401 = GroqQwenActionDecider(
        settings,
        client=SimpleNamespace(chat=SimpleNamespace(completions=_Fail401Completions())),
        max_retries=3,
        base_backoff_seconds=0.01,
    )
    with pytest.raises(RuntimeError) as exc_info:
        await decider_401.decide(state=TaskState(task_id="f401", objective="Auth fail"), observation=_obs())
    assert fail_calls["n"] == 1
    assert "gsk_super_secret_123" not in str(exc_info.value)
    assert "***" in str(exc_info.value)


async def test_groq_respects_shared_concurrency_limit():
    inflight = 0
    max_seen = 0
    lock = threading.Lock()

    class _SlowCompletions:
        def create(self, **kwargs):
            nonlocal inflight, max_seen
            with lock:
                inflight += 1
                max_seen = max(max_seen, inflight)
            try:
                time.sleep(0.05)
                return _fake_groq_response(_valid_payload(), total_tokens=10)
            finally:
                with lock:
                    inflight -= 1

    settings = Settings(llm_provider="groq", groq_api_key="gsk_test", max_concurrent_llm_calls=2)
    sem = asyncio.Semaphore(2)
    decider = GroqQwenActionDecider(
        settings,
        client=SimpleNamespace(chat=SimpleNamespace(completions=_SlowCompletions())),
        semaphore=sem,
    )
    st = TaskState(task_id="conc", objective="Concurrent")
    results = await asyncio.gather(*[decider.decide(state=st, observation=_obs()) for _ in range(4)])
    assert len(results) == 4
    assert max_seen <= 2


def test_provider_selection_and_gemini_default_regression(monkeypatch):
    # Default provider is Gemini
    default_settings = Settings(gemini_api_key="gem_key")
    assert default_settings.llm_provider == "gemini"
    assert isinstance(create_action_decider(default_settings), GeminiActionDecider)

    # Explicit groq selects GroqQwenActionDecider
    groq_settings = Settings(llm_provider="groq", groq_api_key="gsk_key")
    assert isinstance(create_action_decider(groq_settings), GroqQwenActionDecider)

    # Missing groq key raises clear ValueError (no silent fallback to Gemini)
    with pytest.raises(ValueError, match="GROQ_API_KEY"):
        create_action_decider(Settings(llm_provider="groq", groq_api_key="", gemini_api_key="gem_key"))

    # Unsupported provider raises clear ValueError
    with pytest.raises(ValueError, match="Unsupported LLM_PROVIDER"):
        create_action_decider(Settings(llm_provider="unknown_llm"))

    # TaskManager default decider factory honors settings.llm_provider
    monkeypatch.setattr(
        "app.agent.manager.get_settings",
        lambda: Settings(llm_provider="groq", groq_api_key="gsk_key"),
    )
    tm = TaskManager()
    assert isinstance(tm._decider_factory(), GroqQwenActionDecider)

    # Restoring default Gemini does not fall back to Groq or alter Gemini behavior
    monkeypatch.setattr(
        "app.agent.manager.get_settings",
        lambda: Settings(gemini_api_key="gem_key", groq_api_key="gsk_key"),
    )
    tm_gem = TaskManager()
    assert isinstance(tm_gem._decider_factory(), GeminiActionDecider)


async def test_groq_error_handling_invalid_empty_missing_timeout_and_rate_limit():
    from pydantic import ValidationError

    settings = Settings(
        llm_provider="groq",
        groq_api_key="gsk_err_test_key",
        groq_model="qwen/qwen3.8-27b",
        groq_timeout_seconds=0.1,
    )
    st = TaskState(task_id="err", objective="Error tests")

    # 1. Invalid JSON response
    bad_json_client = SimpleNamespace(
        chat=SimpleNamespace(
            completions=SimpleNamespace(create=lambda **kw: _fake_groq_response("{not valid json"))
        )
    )
    with pytest.raises(ValidationError):
        await GroqQwenActionDecider(settings, client=bad_json_client).decide(state=st, observation=_obs())

    # 2. Empty response content
    empty_client = SimpleNamespace(
        chat=SimpleNamespace(
            completions=SimpleNamespace(create=lambda **kw: _fake_groq_response(""))
        )
    )
    with pytest.raises(RuntimeError, match="empty"):
        await GroqQwenActionDecider(settings, client=empty_client).decide(state=st, observation=_obs())

    # 3. Missing response choices
    no_choices_client = SimpleNamespace(
        chat=SimpleNamespace(
            completions=SimpleNamespace(create=lambda **kw: SimpleNamespace(choices=[], usage=None))
        )
    )
    with pytest.raises(RuntimeError, match="no choices"):
        await GroqQwenActionDecider(settings, client=no_choices_client).decide(state=st, observation=_obs())

    # 4. API timeout
    def _slow(**kw):
        time.sleep(0.3)
        return _fake_groq_response(_valid_payload())

    timeout_client = SimpleNamespace(
        chat=SimpleNamespace(completions=SimpleNamespace(create=_slow))
    )
    with pytest.raises(TimeoutError, match="timed out"):
        await GroqQwenActionDecider(settings, client=timeout_client).decide(state=st, observation=_obs())

    # 5. Rate-limit exhaustion after bounded retries (no cross-provider fallback)
    attempts = {"n": 0}

    def _always_429(**kw):
        attempts["n"] += 1
        raise RuntimeError("429 RESOURCE_EXHAUSTED rate limit")

    rl_settings = Settings(
        llm_provider="groq",
        groq_api_key="gsk_err_test_key",
        groq_model="qwen/qwen3.8-27b",
        groq_timeout_seconds=5.0,
    )
    rl_client = SimpleNamespace(
        chat=SimpleNamespace(completions=SimpleNamespace(create=_always_429))
    )
    with pytest.raises(RuntimeError, match="after 2 attempts"):
        await GroqQwenActionDecider(
            rl_settings,
            client=rl_client,
            max_retries=2,
            base_backoff_seconds=0.01,
        ).decide(state=st, observation=_obs())
    assert attempts["n"] == 2


async def test_groq_token_budget_validation_and_request_too_large_no_retry():
    from pydantic import ValidationError

    # Invalid budgets rejected by Pydantic
    for bad in (0, 64, 99999):
        with pytest.raises(ValidationError):
            Settings(groq_max_completion_tokens=bad)

    # Custom valid budget forwarded
    seen_kwargs = []
    ok_client = SimpleNamespace(
        chat=SimpleNamespace(
            completions=SimpleNamespace(
                create=lambda **kw: (seen_kwargs.append(kw) or _fake_groq_response(_valid_payload()))
            )
        )
    )
    custom_settings = Settings(
        llm_provider="groq",
        groq_api_key="gsk_budget_key",
        groq_max_completion_tokens=384,
    )
    await GroqQwenActionDecider(custom_settings, client=ok_client).decide(
        state=TaskState(task_id="b1", objective="Budget check"),
        observation=_obs(),
    )
    assert seen_kwargs[0]["max_completion_tokens"] == 384

    # Single-request TPM "Request too large" MUST NOT be retried blindly
    calls = {"n": 0}

    def _too_large(**kw):
        calls["n"] += 1
        raise RuntimeError(
            "Error code: 429 - Request too large for model 'qwen/qwen3.8-27b' "
            "on tokens per minute (TPM): Limit 1000, Requested 1640."
        )

    tl_client = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=_too_large)))
    with pytest.raises(RuntimeError, match="not retrying identical oversized request"):
        await GroqQwenActionDecider(
            custom_settings,
            client=tl_client,
            max_retries=3,
            base_backoff_seconds=0.01,
        ).decide(state=TaskState(task_id="tl1", objective="Big page"), observation=_obs())
    assert calls["n"] == 1


