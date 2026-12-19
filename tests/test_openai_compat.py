"""The OpenAI-compatible client, the router, the call log and `keys check`, against a mock
HTTP transport. No test here touches the network."""

from __future__ import annotations

import json
from collections.abc import Callable, Iterator
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
import pytest
from click.testing import CliRunner, Result

from conftest import FakeClock
from desman import providers
from desman.cli import cli
from desman.config import ConfigManager, default_config_path
from desman.core import calls, db
from desman.core.calls import Role
from desman.core.retry import FailureKind
from desman.llm import catalog, check, router
from desman.llm.base import (
    Completion,
    GenerationFailed,
    Message,
    ProviderRejected,
    ProviderTimeout,
    ProviderUnavailable,
    QuotaExhausted,
    RateLimited,
    Request,
    Usage,
)
from desman.llm.openai_compat import CallRecord, OpenAICompatible, key_id
from helpers import make_config

KEY_A = "gsk_" + "a" * 48
KEY_B = "gsk_" + "b" * 48
REQUEST = Request(messages=[Message(role="user", content="Execute subtask:\n{}")])
NOW = datetime(2026, 1, 1, tzinfo=UTC)

Handler = Callable[[httpx.Request], httpx.Response]


def reply(text: str = '{"ok": true}', **extra: Any) -> httpx.Response:
    body = {
        "model": "m-served",
        "choices": [{"message": {"role": "assistant", "content": text}, "finish_reason": "stop"}],
        "usage": {"prompt_tokens": 12, "completion_tokens": 5},
        **extra,
    }
    return httpx.Response(200, json=body, headers={"x-ratelimit-remaining-requests": "99"})


def client(
    handler: Handler, keys: list[str] | None = None
) -> tuple[OpenAICompatible, list[CallRecord]]:
    records: list[CallRecord] = []
    llm = OpenAICompatible(
        "groq",
        "https://api.example/v1/",
        keys or [KEY_A],
        "m-default",
        client=httpx.Client(transport=httpx.MockTransport(handler)),
        on_call=records.append,
        clock=lambda: NOW,
    )
    return llm, records


def test_success_and_what_is_sent() -> None:
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return reply()

    llm, records = client(handler)
    done = llm.complete(REQUEST.model_copy(update={"max_tokens": 50}))
    assert (done.text, done.provider, done.model) == ('{"ok": true}', "groq", "m-served")
    assert (done.usage.prompt_tokens, done.usage.completion_tokens) == (12, 5)
    [sent] = seen
    assert str(sent.url) == "https://api.example/v1/chat/completions"
    assert sent.headers["authorization"] == f"Bearer {KEY_A}"
    body = json.loads(sent.content)
    assert body == {
        "model": "m-default",
        "messages": [{"role": "user", "content": "Execute subtask:\n{}"}],
        "temperature": 0.0,
        "max_tokens": 50,
    }
    [record] = records
    assert record.key_id == key_id(KEY_A) and KEY_A not in repr(record)
    assert (record.prompt_tokens, record.completion_tokens, record.error_kind) == (12, 5, None)
    assert record.limits == {"x-ratelimit-remaining-requests": "99"}
    assert record.response_hash is not None and record.http_status == 200


@pytest.mark.parametrize(
    ("response", "error", "kind"),
    [
        (httpx.Response(401, json={"error": {"message": "Invalid API Key"}}), ProviderRejected, FailureKind.PERMANENT),
        (httpx.Response(400, json={"error": "model not found"}), ProviderRejected, FailureKind.PERMANENT),
        (httpx.Response(400, json={"error": {"message": "Tool choice is none, but model called a tool", "type": "invalid_request_error", "code": "tool_use_failed"}}), GenerationFailed, FailureKind.QUALITY),
        (httpx.Response(404, text="no such model"), ProviderRejected, FailureKind.PERMANENT),
        (httpx.Response(429, headers={"retry-after": "7"}), RateLimited, FailureKind.LIMIT),
        (httpx.Response(429, json={"error": {"message": "Please try again in 1.5s"}}), RateLimited, FailureKind.LIMIT),
        (httpx.Response(429, json={"error": {"message": "You exceeded your current quota"}}), QuotaExhausted, FailureKind.LIMIT),
        (httpx.Response(429, json={"error": {"message": "Rate limit exceeded: free-models-per-day"}}), QuotaExhausted, FailureKind.LIMIT),
        (httpx.Response(402, json={"error": {"message": "Insufficient credits"}}), QuotaExhausted, FailureKind.LIMIT),
        (httpx.Response(429, headers={"x-ratelimit-limit-req-minute": "0", "x-ratelimit-remaining-req-minute": "0"}), ProviderRejected, FailureKind.PERMANENT),
        (httpx.Response(503, text="overloaded"), ProviderUnavailable, FailureKind.TRANSIENT),
        (httpx.Response(408), ProviderUnavailable, FailureKind.TRANSIENT),
        (httpx.Response(200, json={"choices": []}), ProviderUnavailable, FailureKind.TRANSIENT),
        (httpx.Response(200, text="<html>"), ProviderUnavailable, FailureKind.TRANSIENT),
        (httpx.Response(200, json={"choices": [{"message": {"content": None}}]}), ProviderUnavailable, FailureKind.TRANSIENT),
        (httpx.Response(200, json={"choices": [{"message": {"content": "", "reasoning": "hm"}, "finish_reason": "stop"}]}), ProviderUnavailable, FailureKind.TRANSIENT),
    ],
)  # fmt: skip
def test_http_outcomes_become_typed_errors(
    response: httpx.Response, error: type[Exception], kind: FailureKind
) -> None:
    llm, records = client(lambda r: response)
    with pytest.raises(error) as raised:
        llm.complete(REQUEST)
    assert raised.value.kind is kind  # type: ignore[attr-defined]
    assert records[-1].error_kind == kind.value and KEY_A not in str(raised.value)


def test_retry_after_reaches_the_pause() -> None:
    llm, _ = client(lambda r: httpx.Response(429, headers={"retry-after": "7"}))
    with pytest.raises(RateLimited) as raised:
        llm.complete(REQUEST)
    assert raised.value.paused_until(NOW) == NOW + timedelta(seconds=7)
    llm, _ = client(
        lambda r: httpx.Response(429, json={"error": {"message": "try again in 250ms"}})
    )
    with pytest.raises(RateLimited) as raised:
        llm.complete(REQUEST)
    assert raised.value.retry_after == 0.25


@pytest.mark.parametrize(
    ("exc", "error"),
    [
        (httpx.ReadTimeout("slow"), ProviderTimeout),
        (httpx.ConnectError("down"), ProviderUnavailable),
    ],
)
def test_network_failures(exc: Exception, error: type[Exception]) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise exc

    llm, records = client(handler)
    with pytest.raises(error):
        llm.complete(REQUEST)
    assert records[-1].http_status is None and records[-1].error_kind == "transient"


def by_key(responses: dict[str, Iterator[httpx.Response]]) -> Handler:
    def handler(request: httpx.Request) -> httpx.Response:
        key = request.headers["authorization"].removeprefix("Bearer ")
        return next(responses[key])

    return handler


def test_a_refused_key_is_skipped_for_good() -> None:
    llm, records = client(
        by_key({KEY_A: iter([httpx.Response(401)]), KEY_B: iter([reply(), reply()])}),
        [KEY_A, KEY_B],
    )
    assert llm.complete(REQUEST).text == '{"ok": true}'
    assert llm.complete(REQUEST).text == '{"ok": true}'  # A is not tried again
    assert [r.key_id for r in records] == [key_id(KEY_A), key_id(KEY_B), key_id(KEY_B)]


def test_a_limited_key_waits_and_the_next_one_works() -> None:
    llm, records = client(
        by_key(
            {
                KEY_A: iter([httpx.Response(429, headers={"retry-after": "30"})]),
                KEY_B: iter([reply(), httpx.Response(429, headers={"retry-after": "5"})]),
            }
        ),
        [KEY_A, KEY_B],
    )
    assert llm.complete(REQUEST).text == '{"ok": true}'
    with pytest.raises(RateLimited):  # B limited too: the last key's error
        llm.complete(REQUEST)
    with pytest.raises(RateLimited) as raised:  # both aside: no HTTP call, the soonest wins
        llm.complete(REQUEST)
    assert raised.value.retry_after == 5
    assert len(records) == 3


def test_a_bad_request_does_not_burn_the_other_keys() -> None:
    llm, records = client(
        lambda r: httpx.Response(400, json={"error": "bad model"}), [KEY_A, KEY_B]
    )
    with pytest.raises(ProviderRejected):
        llm.complete(REQUEST)
    assert len(records) == 1


def test_every_key_refused() -> None:
    llm, _ = client(lambda r: httpx.Response(403), [KEY_A, KEY_B])
    with pytest.raises(ProviderRejected):
        llm.complete(REQUEST)
    with pytest.raises(ProviderRejected, match="rejected with 403"):  # the provider's own answer
        llm.complete(REQUEST)


# ── Router ────────────────────────────────────────────────────────────────────


def test_router_choice() -> None:
    config = make_config(api_keys={"MISTRAL_API_KEY": "m", "GROQ_API_KEY": "g"})
    assert router.choose(config).id == "groq"  # preference order, not file order
    assert router.choose(config, "mistral").id == "mistral"
    with pytest.raises(router.NoProvider, match="desman keys add google"):
        router.choose(config, "google")
    with pytest.raises(router.NoProvider, match="Ollama has no model set"):
        router.choose(config, "ollama")
    with pytest.raises(router.NoProvider, match="no provider is configured"):
        router.choose(make_config())
    cloudflare = make_config(
        api_keys={"CLOUDFLARE_API_TOKEN": "t"}, settings={"CLOUDFLARE_ACCOUNT_ID": "acc1"}
    )
    [choice] = router.lineup(cloudflare, Role.EXECUTOR, model="@cf/x")
    llm = router.connect(cloudflare, choice)
    assert llm.base_url == "https://api.cloudflare.com/client/v4/accounts/acc1/ai/v1"
    assert choice.model == "@cf/x" and llm.model == "@cf/x"


def test_every_free_provider_is_preferred_and_no_paid_one_is() -> None:
    assert set(providers.PREFERENCE) == {p.id for p in providers.FREE}
    assert all(p.paid for p in providers.PAID) and not any(p.paid for p in providers.FREE)
    for p in providers.CLOUD:
        assert p.base_url.startswith("https://") and p.default_model and p.limits_url


# ── Through the CLI ──────────────────────────────────────────────────────────


@pytest.fixture
def mock_http(monkeypatch: pytest.MonkeyPatch) -> Callable[[Handler], None]:
    real = httpx.Client

    def install(handler: Handler) -> None:
        monkeypatch.setattr(
            httpx, "Client", lambda **kw: real(transport=httpx.MockTransport(handler), **kw)
        )

    return install


def desman(*args: str) -> Result:
    return CliRunner().invoke(cli, list(args))


def test_run_on_a_real_provider_logs_its_calls(mock_http: Callable[[Handler], None]) -> None:
    ConfigManager(default_config_path()).save(make_config(api_keys={"GROQ_API_KEY": KEY_A}))

    def handler(request: httpx.Request) -> httpx.Response:
        prompt = json.loads(request.content)["messages"][-1]["content"]
        return reply('{"verdict": "accept"}' if prompt.startswith("Review") else '{"text": "42"}')

    mock_http(handler)
    result = desman("run", "answer the question", "--plan", "template")
    assert result.exit_code == 0, result.output
    assert "Using GROQ · openai/gpt-oss-20b (1 key)" in result.output

    conn = db.open_db(db.default_db_path())
    [row] = calls.usage(conn)
    conn.close()
    assert (row.provider, row.key_id, row.calls, row.failed) == ("groq", key_id(KEY_A), 2, 0)
    assert (row.prompt_tokens, row.completion_tokens) == (24, 10)

    shown = desman("usage")
    assert shown.exit_code == 0 and "#1 gsk_…aaaa" in shown.output and "24" in shown.output
    listed = desman("keys")
    assert listed.exit_code == 0
    line = next(x for x in listed.output.splitlines() if x.startswith("GROQ"))
    assert line.split()[-2:] == ["2", "34"]  # calls and tokens in the last 24 hours
    assert json.loads(desman("usage", "--json").output)[0]["key"] == "#1 gsk_…aaaa"
    assert desman("usage", "--since", "1x").exit_code == 2


def test_run_refuses_fake_and_real_together(tmp_path: Any) -> None:
    script = tmp_path / "s.json"
    script.write_text('{"steps": []}', encoding="utf-8")
    result = desman("run", "g", "--fake-llm", str(script), "--provider", "groq")
    assert result.exit_code == 2 and "drop --provider" in result.output


def test_keys_check(mock_http: Callable[[Handler], None]) -> None:
    manager = ConfigManager(default_config_path())
    manager.save(make_config(api_keys={"GROQ_API_KEY": KEY_A, "OPENROUTER_API_KEY": KEY_B}))
    with manager.edit() as config:
        config.add_key("GROQ_API_KEY", "gsk_" + "c" * 48)

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.method == "GET"  # never a completion: no tokens spent
        key = request.headers["authorization"].removeprefix("Bearer ")
        if request.url.host == "openrouter.ai":
            assert request.url.path == "/api/v1/key"
            data = {"is_free_tier": True, "free_model_daily_requests": {"used": 3, "limit": 50}}
            return httpx.Response(200, json={"data": data})
        if key == KEY_A:
            return httpx.Response(
                200,
                json={"data": [{"id": "openai/gpt-oss-20b"}, {"id": "other"}]},
                headers={"x-ratelimit-limit-requests": "1000"},
            )
        return httpx.Response(401, json={"error": {"message": "Invalid API Key"}})

    mock_http(handler)
    result = desman("keys", "check")
    assert result.exit_code == 1, result.output  # one key is refused
    assert "Remembered model access refusals cleared for the accepted keys." in result.output
    assert "free requests today: 3 of 50" in result.output
    assert "x-ratelimit-limit-requests: 1000" in result.output
    # The catalog's other Groq models are not listed: said once, though Groq has two keys.
    unlisted = "openai/gpt-oss-120b, qwen/qwen3.8-27b"
    assert (
        result.output.count(f"GROQ does not list these models of DESMAN's catalog: {unlisted}") == 1
    )
    out = {
        (r["provider"], r["number"]): r
        for r in json.loads(desman("keys", "check", "--json").output)
    }
    assert out[("groq", 1)]["ok"] and out[("groq", 1)]["default_model_listed"]
    assert out[("groq", 1)]["models"] == 2
    assert out[("groq", 1)]["unlisted"] == ["openai/gpt-oss-120b", "qwen/qwen3.8-27b"]
    assert not out[("groq", 2)]["ok"] and out[("groq", 2)]["http_status"] == 401
    assert out[("openrouter", 1)]["ok"]
    for output in (result.output, desman("keys", "check", "--json").output):
        assert KEY_A not in output and KEY_B not in output
    assert desman("keys", "check", "groq").exit_code == 1
    assert desman("keys", "check", "mistral").exit_code == 1  # not configured


def test_recorder_writes_append_only_rows() -> None:
    conn = db.open_db(":memory:")
    calls.recorder(conn)(
        CallRecord("groq", "m", "abc", "p", None, 0, 0, 5, 429, "limit", "rate limited", {"x": "1"})
    )
    [u] = calls.usage(conn)
    assert (u.calls, u.failed, u.limited, u.last_error, u.limits) == (
        1,
        1,
        1,
        "rate limited",
        {"x": "1"},
    )
    with pytest.raises(Exception, match="append-only"):
        conn.execute("UPDATE model_calls SET model = 'x'")
    assert calls.usage(conn, NOW + timedelta(days=36500)) == []  # the window excludes it
    conn.close()


def test_provider_messages_are_kept() -> None:
    google = httpx.Response(404, json=[{"error": {"code": 404, "message": "model retired"}}])
    llm, _ = client(lambda r: google)
    with pytest.raises(ProviderRejected, match="404: model retired"):
        llm.complete(REQUEST)
    upstream = {
        "error": {
            "message": "Provider returned error",
            "metadata": {"raw": "x is rate-limited upstream"},
        }
    }
    llm, _ = client(lambda r: httpx.Response(503, json=upstream))
    with pytest.raises(
        ProviderUnavailable, match="Provider returned error: x is rate-limited upstream"
    ):
        llm.complete(REQUEST)


# ── Review regressions (PR #18) ──────────────────────────────────────────────


def test_a_limited_key_wins_over_a_refused_one() -> None:
    llm, _ = client(
        by_key(
            {
                KEY_A: iter([httpx.Response(429, headers={"retry-after": "5"})]),
                KEY_B: iter([httpx.Response(401)]),
            }
        ),
        [KEY_A, KEY_B],
    )
    with pytest.raises(RateLimited) as raised:  # a pause, not the operator's inbox
        llm.complete(REQUEST)
    assert raised.value.retry_after == 5


def test_the_soonest_key_decides_the_pause() -> None:
    llm, _ = client(
        by_key(
            {
                KEY_A: iter([httpx.Response(429, headers={"retry-after": "5"})]),
                KEY_B: iter([httpx.Response(429, headers={"retry-after": "3600"})]),
            }
        ),
        [KEY_A, KEY_B],
    )
    with pytest.raises(RateLimited) as raised:
        llm.complete(REQUEST)
    assert raised.value.retry_after == 5


@pytest.mark.parametrize(
    "response",
    [
        httpx.Response(429, json={"error": {"message": "daily quota exceeded"}}),
        httpx.Response(402, json={"error": {"message": "no credits"}}),
    ],
)
def test_a_quota_without_a_hint_pauses_long(response: httpx.Response) -> None:
    llm, _ = client(lambda r: response)
    with pytest.raises(QuotaExhausted) as raised:
        llm.complete(REQUEST)
    assert raised.value.paused_until(NOW) == NOW + timedelta(hours=1)
    with pytest.raises(QuotaExhausted) as again:  # the key stays aside as long: no new request
        llm.complete(REQUEST)
    assert again.value.paused_until(NOW) == NOW + timedelta(hours=1)


def test_tokens_of_an_unusable_reply_are_counted() -> None:
    body = {"choices": [], "usage": {"prompt_tokens": 200, "completion_tokens": 4}}
    llm, records = client(lambda r: httpx.Response(200, json=body))
    with pytest.raises(ProviderUnavailable):
        llm.complete(REQUEST)
    assert (records[-1].prompt_tokens, records[-1].completion_tokens) == (200, 4)


def test_retry_after_as_an_http_date() -> None:
    later = NOW + timedelta(hours=1)  # measured on the client's clock
    header = later.strftime("%a, %d %b %Y %H:%M:%S GMT")
    llm, _ = client(lambda r: httpx.Response(429, headers={"retry-after": header}))
    with pytest.raises(RateLimited) as raised:
        llm.complete(REQUEST)
    assert raised.value.retry_after == 3600
    past = "Tue, 01 Jan 2002 00:00:00 GMT"
    llm, _ = client(lambda r: httpx.Response(429, headers={"retry-after": past}))
    with pytest.raises(RateLimited) as raised:
        llm.complete(REQUEST)
    assert raised.value.retry_after == 0


def test_reset_headers_of_a_used_up_limit() -> None:
    headers = {
        "x-ratelimit-remaining-requests": "0",
        "x-ratelimit-reset-requests": "2m52.8s",
        "x-ratelimit-remaining-tokens": "500",
        "x-ratelimit-reset-tokens": "1h0m0s",  # not used up: not the reason
    }
    llm, _ = client(lambda r: httpx.Response(429, headers=headers))
    with pytest.raises(RateLimited) as raised:
        llm.complete(REQUEST)
    assert raised.value.retry_after == pytest.approx(172.8)


def test_an_echoed_key_is_redacted() -> None:
    echo = httpx.Response(401, json={"error": {"message": f"Invalid API key: {KEY_A}"}})
    llm, records = client(lambda r: echo)
    with pytest.raises(ProviderRejected) as raised:
        llm.complete(REQUEST)
    assert KEY_A not in str(raised.value) and "<key>" in str(raised.value)
    assert all(KEY_A not in (r.error or "") for r in records)


@pytest.mark.parametrize(
    ("host", "response"),
    [
        ("api.groq.com", httpx.Response(200, text="<html>proxy login</html>")),
        ("api.groq.com", httpx.Response(200, json={"object": "list"})),
        ("openrouter.ai", httpx.Response(200, json={"data": "nope"})),
    ],
)
def test_keys_check_needs_a_real_answer(
    mock_http: Callable[[Handler], None], host: str, response: httpx.Response
) -> None:
    env = "OPENROUTER_API_KEY" if host == "openrouter.ai" else "GROQ_API_KEY"
    ConfigManager(default_config_path()).save(make_config(api_keys={env: KEY_A}))
    mock_http(lambda r: response)
    result = desman("keys", "check", "--json")
    assert result.exit_code == 1
    [check] = json.loads(result.output)
    assert not check["ok"] and "could not be verified" in check["detail"]


# ── Paid providers ───────────────────────────────────────────────────────────

ANTHROPIC_KEY = "sk-ant-" + "c" * 40


def test_paid_providers_are_never_chosen_by_themselves() -> None:
    config = make_config(api_keys={"OPENAI_API_KEY": "sk-paid"})
    with pytest.raises(router.NoProvider, match="only paid providers.*--provider openai"):
        router.choose(config)
    assert router.choose(config, "openai").id == "openai"  # by name: yes
    both = make_config(api_keys={"OPENAI_API_KEY": "sk-paid", "COHERE_API_KEY": "co"})
    assert router.choose(both).id == "cohere"  # the free one, though OpenAI comes first in lists


def test_anthropic_requests_follow_its_rules(mock_http: Callable[[Handler], None]) -> None:
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return reply()

    mock_http(handler)
    config = make_config(api_keys={"ANTHROPIC_API_KEY": ANTHROPIC_KEY})
    choice = router.lineup(config, Role.EXECUTOR, "anthropic")[0]
    llm = router.connect(config, choice)
    assert choice.model == "claude-haiku-5-5"
    llm.complete(REQUEST)
    [sent] = seen
    assert str(sent.url) == "https://api.anthropic.com/v1/chat/completions"
    assert sent.headers["authorization"] == f"Bearer {ANTHROPIC_KEY}"
    assert sent.headers["x-api-key"] == ANTHROPIC_KEY
    assert sent.headers["anthropic-version"] == "2023-06-01"
    body = json.loads(sent.content)
    assert "temperature" not in body  # Claude 4.7+ rejects anything but its default
    assert body["max_tokens"] == 4096  # a request without one gets the provider's default
    llm.complete(REQUEST.model_copy(update={"max_tokens": 50}))
    assert json.loads(seen[-1].content)["max_tokens"] == 50


def test_a_paid_account_out_of_money_goes_to_a_person() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(402, json={"error": {"message": "Insufficient Balance"}})

    llm, _ = client(handler)
    llm.paid = True
    with pytest.raises(ProviderRejected, match="balance is used up") as caught:
        llm.complete(REQUEST)
    assert caught.value.kind is FailureKind.PERMANENT


def test_running_on_a_paid_provider_says_so(mock_http: Callable[[Handler], None]) -> None:
    ConfigManager(default_config_path()).save(make_config(api_keys={"DEEPSEEK_API_KEY": "sk-ds"}))

    def handler(request: httpx.Request) -> httpx.Response:
        prompt = json.loads(request.content)["messages"][-1]["content"]
        return reply('{"verdict": "accept"}' if prompt.startswith("Review") else '{"text": "42"}')

    mock_http(handler)
    refused = desman("run", "g")
    assert refused.exit_code == 1 and "--provider deepseek" in refused.output
    result = desman("run", "g", "--provider", "deepseek")
    assert result.exit_code == 0, result.output
    assert "DeepSeek is a paid provider: every call is billed." in result.output
    assert "not tested in the prototype" in result.output
    shown = desman("config", "show").output
    assert "DeepSeek · paid" in shown and "GROQ · paid" not in shown
    assert "not tested in the prototype" in shown


def test_key_check_sends_the_providers_own_headers() -> None:
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, json={"data": [{"id": "claude-haiku-5-5"}]})

    config = make_config(api_keys={"ANTHROPIC_API_KEY": ANTHROPIC_KEY})
    with httpx.Client(transport=httpx.MockTransport(handler)) as http:
        [result] = check.check(config, providers.find("anthropic"), http)
    assert result.ok and result.default_model_listed
    assert [request.method for request in seen] == ["GET"]
    assert str(seen[0].url) == "https://api.anthropic.com/v1/models"
    assert seen[0].headers["x-api-key"] == ANTHROPIC_KEY
    assert seen[0].headers["anthropic-version"] == "2023-06-01"


# ── `desman usage` readability (owner's report) ─────────────────────────────


def test_usage_lists_every_key_names_removed_ones_and_reads_limits() -> None:
    ConfigManager(default_config_path()).save(
        make_config(
            api_keys={
                "GROQ_API_KEY": [{"value": KEY_A}, {"value": KEY_B}],
                "MISTRAL_API_KEY": "mstr_key",
            }
        )
    )
    conn = db.open_db()
    record = calls.recorder(conn)
    groq_limits = {
        "x-ratelimit-limit-requests": "1000",
        "x-ratelimit-remaining-requests": "998",
        "x-ratelimit-reset-requests": "2m52.8s",
        "x-ratelimit-limit-tokens": "8000",
        "x-ratelimit-remaining-tokens": "7319",
        "retry-after": "3",
    }
    record(CallRecord("groq", "m", key_id(KEY_A), "p", "r", 10, 5, 5, 200, None, None, groq_limits))
    record(CallRecord("groq", "m", "0123456789ab", "p", None, 0, 0, 5, 401, "permanent", "x"))
    mistral_limits = {"x-ratelimit-limit-req-minute": "0", "x-ratelimit-remaining-req-minute": "0"}
    record(
        CallRecord(
            "mistral",
            "m",
            key_id("mstr_key"),
            "p",
            None,
            0,
            0,
            5,
            429,
            "permanent",
            "rate limited",
            mistral_limits,
        )
    )
    conn.close()

    shown = desman("usage").output
    lines = shown.splitlines()
    usage_table = lines[: next(i for i, line in enumerate(lines) if line.startswith("Limits"))]
    groq = [line for line in usage_table if line.startswith("groq")]
    assert [line.split()[1] for line in groq] == ["#1", "#2", "removed"]
    assert groq[1].split()[3] == "0"  # the second key: listed, no calls
    assert "removed (0123…)" in groq[2] and "no longer in the config" in shown
    assert any("requests" in line and "998 / 1000" in line and "2m52.8s" in line for line in lines)
    assert any("tokens" in line and "7319 / 8000" in line for line in lines)
    assert any("retry-after" in line and "3" in line for line in lines)  # not a limit: as is
    assert "the limit is 0, so this account has no access" in shown
    assert KEY_A not in shown and KEY_B not in shown


def test_limits_group_headers_by_limit() -> None:
    found, other = calls.limits(
        {"X-RateLimit-Limit-Tokens": "10", "x-ratelimit-remaining-tokens": "4", "via": "edge"}
    )
    assert found == [calls.Limit("tokens", "4", "10", None)]
    assert other == {"via": "edge"}
    assert not found[0].exhausted_for_good
    assert calls.Limit("req-minute", "0", "0", None).exhausted_for_good
    assert not calls.Limit("x", "0", "n/a", None).exhausted_for_good


def test_a_key_with_a_zero_limit_is_set_aside_for_the_next() -> None:
    used: list[str] = []
    zero = {"x-ratelimit-limit-req-minute": "0", "x-ratelimit-remaining-req-minute": "0"}

    def handler(request: httpx.Request) -> httpx.Response:
        used.append(request.headers["authorization"])
        if request.headers["authorization"] == f"Bearer {KEY_A}":
            return httpx.Response(429, headers=zero)
        return reply()

    llm, _ = client(handler, [KEY_A, KEY_B])
    llm.complete(REQUEST)
    llm.complete(REQUEST)
    assert used == [f"Bearer {KEY_A}", f"Bearer {KEY_B}", f"Bearer {KEY_B}"]  # A not again


def test_a_zero_limit_seen_before_a_success_is_history() -> None:
    ConfigManager(default_config_path()).save(make_config(api_keys={"MISTRAL_API_KEY": "mk"}))
    conn = db.open_db()
    record = calls.recorder(conn)
    zero = {"x-ratelimit-limit-req-minute": "0", "x-ratelimit-remaining-req-minute": "0"}
    record(
        CallRecord("mistral", "m", key_id("mk"), "p", None, 0, 0, 5, 429, "permanent", "x", zero)
    )
    record(CallRecord("mistral", "m", key_id("mk"), "p", "r", 3, 2, 5, 200, None, None))
    [u] = calls.usage(conn)
    conn.close()
    assert u.limits == zero and not u.limits_current
    shown = desman("usage").output
    assert "the limit is 0" not in shown
    assert "Grey rows come from an earlier call" in shown


def test_a_paid_key_out_of_money_lets_the_next_key_pay() -> None:
    used: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        used.append(request.headers["authorization"])
        if request.headers["authorization"] == f"Bearer {KEY_A}":
            return httpx.Response(402, json={"error": {"message": "Insufficient Balance"}})
        return reply()

    llm, _ = client(handler, [KEY_A, KEY_B])
    llm.paid = True
    llm.complete(REQUEST)
    llm.complete(REQUEST)
    assert used == [f"Bearer {KEY_A}", f"Bearer {KEY_B}", f"Bearer {KEY_B}"]  # A not again


# ── 2.5: reset times and backoff ─────────────────────────────────────────────


def test_openrouter_daily_quota_resets_at_its_epoch_milliseconds() -> None:
    reset = NOW + timedelta(hours=7)
    headers = {
        "x-ratelimit-limit": "50",
        "x-ratelimit-remaining": "0",
        "x-ratelimit-reset": str(int(reset.timestamp() * 1000)),
    }
    body = {"error": {"message": "Rate limit exceeded: free-models-per-day"}}
    llm, _ = client(lambda r: httpx.Response(429, json=body, headers=headers))
    with pytest.raises(QuotaExhausted) as raised:
        llm.complete(REQUEST)
    assert raised.value.resets_at == reset  # not the default hour


@pytest.mark.parametrize(
    "reset",
    [
        str(int((NOW + timedelta(minutes=5)).timestamp())),  # Unix seconds
        (NOW + timedelta(minutes=5)).isoformat().replace("+00:00", "Z"),  # ISO 8601
        "300",  # seconds
        "5m0s",  # Go-style duration
    ],
)
def test_reset_header_forms(reset: str) -> None:
    headers = {"x-ratelimit-remaining-requests": "0", "x-ratelimit-reset-requests": reset}
    llm, _ = client(lambda r: httpx.Response(429, headers=headers))
    with pytest.raises(RateLimited) as raised:
        llm.complete(REQUEST)
    assert raised.value.retry_after == 300


def test_google_retry_info_in_the_body() -> None:
    body = [
        {
            "error": {
                "code": 429,
                "message": "You exceeded your current quota",
                "details": [
                    {"@type": "type.googleapis.com/google.rpc.QuotaFailure"},
                    {"@type": "type.googleapis.com/google.rpc.RetryInfo", "retryDelay": "52s"},
                ],
            }
        }
    ]
    llm, _ = client(lambda r: httpx.Response(429, json=body))
    with pytest.raises(QuotaExhausted) as raised:
        llm.complete(REQUEST)
    assert raised.value.resets_at == NOW + timedelta(seconds=52)


class Scripted:
    """An LLM that raises or answers from a list, one item per call."""

    name = "scripted"

    def __init__(self, *outcomes: Exception | str) -> None:
        self.outcomes = list(outcomes)
        self.calls = 0

    def complete(self, request: Request) -> Completion:
        self.calls += 1
        outcome = self.outcomes.pop(0)
        if isinstance(outcome, Exception):
            raise outcome
        return Completion(
            text=outcome, provider="x", model="m", usage=Usage(prompt_tokens=1, completion_tokens=1)
        )


def backoff(inner: Scripted) -> tuple[router.Backoff, list[float]]:
    slept: list[float] = []
    return router.Backoff(inner, sleep=slept.append, jitter=lambda: 1.0), slept


def test_backoff_rides_out_blips() -> None:
    inner = Scripted(ProviderUnavailable("x", 503), ProviderTimeout("x", 5), "ok")
    llm, slept = backoff(inner)
    assert llm.complete(REQUEST).text == "ok"
    assert slept == [1.0, 2.0] and inner.calls == 3


def test_backoff_gives_up_after_its_attempts() -> None:
    inner = Scripted(*[ProviderUnavailable("x", 502)] * 3)
    llm, slept = backoff(inner)
    with pytest.raises(ProviderUnavailable):
        llm.complete(REQUEST)
    assert inner.calls == 3 and len(slept) == 2


def test_backoff_jitter_stays_within_half_and_all_of_the_delay() -> None:
    inner = Scripted(ProviderUnavailable("x", 503), "ok")
    slept: list[float] = []
    router.Backoff(inner, sleep=slept.append, jitter=lambda: 0.0).complete(REQUEST)
    assert slept == [0.5]


def test_backoff_waits_out_short_limits_only() -> None:
    inner = Scripted(RateLimited("x", retry_after=3), "ok")
    llm, slept = backoff(inner)
    assert llm.complete(REQUEST).text == "ok" and slept == [3]
    for error in (
        RateLimited("x", retry_after=120),  # the subtask pauses instead
        RateLimited("x"),  # no hint: the coordinator's default pause
        QuotaExhausted("x", NOW),
        ProviderRejected("x", 401),
    ):
        inner = Scripted(error)
        llm, slept = backoff(inner)
        with pytest.raises(type(error)):
            llm.complete(REQUEST)
        assert inner.calls == 1 and slept == []


def test_a_server_blip_costs_the_subtask_nothing(
    mock_http: Callable[[Handler], None], monkeypatch: pytest.MonkeyPatch
) -> None:
    ConfigManager(default_config_path()).save(make_config(api_keys={"GROQ_API_KEY": KEY_A}))
    monkeypatch.setattr(router, "_sleep", lambda seconds: None)
    replies = iter([httpx.Response(503, text="overloaded"), reply('{"text": "42"}')])

    def handler(request: httpx.Request) -> httpx.Response:
        prompt = json.loads(request.content)["messages"][-1]["content"]
        return reply('{"verdict": "accept"}') if prompt.startswith("Review") else next(replies)

    mock_http(handler)
    result = desman("run", "g", "--plan", "template", "--json")
    assert result.exit_code == 0, result.output
    [sub] = json.loads(result.output)["task"]["subtasks"]
    assert sub["attempts"] == {"quality": 0, "transient": 0}
    usage = json.loads(desman("usage", "--json").output)
    assert usage[0]["calls"] == 3 and usage[0]["failed"] == 1  # the blip is still logged


def test_a_slow_failure_is_not_repeated() -> None:
    # A timeout (or a 504) after a long wait: repeating it could outlast the lease.
    clock = FakeClock()

    class Slow(Scripted):
        def complete(self, request: Request) -> Completion:
            clock.sleep(60)
            return super().complete(request)

    inner = Slow(ProviderTimeout("x", 60), "ok")
    slept: list[float] = []
    llm = router.Backoff(inner, sleep=slept.append, monotonic=lambda: clock().timestamp())
    with pytest.raises(ProviderTimeout):
        llm.complete(REQUEST)
    assert inner.calls == 1 and slept == []


def test_a_short_limit_waited_out_frees_the_key() -> None:
    # Integration with the real client on a fake clock: the key set aside for 3 s is usable
    # again once Backoff has slept them.
    clock = FakeClock()
    responses = iter([httpx.Response(429, headers={"retry-after": "3"}), reply()])
    records: list[CallRecord] = []
    inner = OpenAICompatible(
        "groq",
        "https://api.example/v1",
        [KEY_A],
        "m",
        client=httpx.Client(transport=httpx.MockTransport(lambda r: next(responses))),
        on_call=records.append,
        clock=clock,
    )
    llm = router.Backoff(inner, sleep=clock.sleep, monotonic=lambda: clock().timestamp())
    assert llm.complete(REQUEST).text == '{"ok": true}'
    assert [r.http_status for r in records] == [429, 200]
    assert clock() == datetime(2026, 1, 1, tzinfo=UTC) + timedelta(seconds=3)


def test_groq_request_too_large_is_routable_without_key_rotation() -> None:
    from desman.llm.base import RequestTooLarge

    llm, records = client(
        lambda request: httpx.Response(
            413,
            json={"error": {"message": "Request too large for model tokens per minute"}},
            headers={"x-ratelimit-limit-tokens": "8000"},
        )
    )
    with pytest.raises(RequestTooLarge):
        llm.complete(REQUEST)
    assert len(records) == 1
    assert records[0].limits["x-ratelimit-limit-tokens"] == "8000"


@pytest.mark.parametrize("provider_id, timeout", [("nvidia", 120.0), ("groq", 60.0)])
def test_provider_timeout_reaches_client_and_deadline(
    provider_id: str, timeout: float, clock: FakeClock
) -> None:
    provider = next(p for p in providers.FREE if p.id == provider_id)
    config = make_config(api_keys={provider.key_env: KEY_A})
    connected = router.connect(config, router.Choice(provider, provider.default_model))
    try:
        assert connected.timeout == timeout
        assert connected.client.timeout == httpx.Timeout(timeout)
    finally:
        connected.client.close()

    def slow_reply(request: httpx.Request) -> httpx.Response:
        assert request.extensions["timeout"] == {
            "connect": timeout,
            "read": timeout,
            "write": timeout,
            "pool": timeout,
        }
        clock.sleep(92)
        return reply()

    with httpx.Client(transport=httpx.MockTransport(slow_reply)) as http:
        connected = router.connect(
            config, router.Choice(provider, provider.default_model), client=http
        )
        connected.monotonic = lambda: clock().timestamp()
        if provider_id == "nvidia":
            assert connected.complete(REQUEST).text == '{"ok": true}'
        else:
            with pytest.raises(ProviderTimeout):
                connected.complete(REQUEST)


@pytest.mark.parametrize(
    "message",
    [
        # Found live (L.2): llama.cpp's reply sent the subtask straight to the person.
        "request (13159 tokens) exceeds the available context size (8192 tokens), try increasing it",
        "This model's maximum context length is 8192 tokens. However, your messages resulted in 9000",
        "The input token count (9000) exceeds the maximum number of tokens allowed (8192).",
        "The input token count is 9000, exceeding the supported size.",
        "Request exceeds the maximum number of tokens allowed.",
        "Request exceeds the input token limit.",
    ],
)
def test_a_request_bigger_than_the_context_goes_to_another_model(message: str) -> None:
    from desman.llm.base import RequestTooLarge

    llm, _ = client(lambda request: httpx.Response(400, json={"error": {"message": message}}))
    with pytest.raises(RequestTooLarge):
        llm.complete(REQUEST)


@pytest.mark.parametrize(
    ("provider_id", "base", "baseline", "per_thousand", "cap"),
    [
        ("nvidia", 120, 4000, 10, 300),
        ("llama.cpp", 240, 2000, 30, 900),
    ],
)
def test_timeouts_scale_with_prompt_and_cap(
    provider_id: str, base: int, baseline: int, per_thousand: int, cap: int, clock: FakeClock
) -> None:
    def answer(request: httpx.Request) -> httpx.Response:
        assert request.extensions["timeout"]["read"] == expected
        clock.advance(expected + 1 if must_timeout else expected - 1)
        return reply()

    with httpx.Client(transport=httpx.MockTransport(answer)) as client:
        llm = OpenAICompatible(
            provider_id,
            "https://models.invalid/v1",
            [KEY_A],
            "model",
            client=client,
            timeout=base,
            local=provider_id == "llama.cpp",
            monotonic=lambda: clock().timestamp(),
        )
        for tokens, expected, must_timeout in (
            (baseline, base, False),
            (baseline + 1000, base + per_thousand, False),
            (150_000, cap, True),
        ):
            request = Request(messages=[Message(role="user", content="x" * (3 * tokens))])
            assert llm.call_timeout(request) == expected
            if must_timeout:
                with pytest.raises(ProviderTimeout, match=str(cap)):
                    llm.complete(request)
            else:
                assert llm.complete(request).text == '{"ok": true}'


@pytest.mark.parametrize(("network_cap", "expected"), [(None, 600), (270, 270)])
def test_provider_base_timeout_above_default_cap(network_cap: int | None, expected: int) -> None:
    llm = OpenAICompatible(
        "test",
        "https://example.invalid",
        [KEY_A],
        "model",
        timeout=600,
        timeout_cap=network_cap,
    )
    try:
        assert llm.max_timeout == expected
        assert (
            llm.call_timeout(Request(messages=[Message(role="user", content="short")])) == expected
        )
    finally:
        llm.client.close()


@pytest.mark.parametrize(
    ("status", "detail"),
    [
        (401, "refused"),
        (403, "refused"),
        (200, "accepted"),
        (400, "accepted"),
        (422, "accepted"),
        (410, "no available model"),
        (404, "no available model"),
        (429, "rate limited right now"),
        (503, "could not be checked now"),
        (None, "could not be checked now"),
    ],
)
def test_nvidia_keys_are_checked_by_an_authenticated_completion(
    status: int | None, detail: str
) -> None:
    provider = providers.find("nvidia")
    key = "1234" if status in (401, 403) else "nvapi-test"
    config = make_config(api_keys={"NVIDIA_API_KEY": key})
    methods: list[str] = []
    models = iter(catalog.models_of(provider))

    def respond(request: httpx.Request) -> httpx.Response:
        methods.append(request.method)
        assert request.headers["Authorization"] == f"Bearer {key}"
        if request.method == "GET":
            assert request.url.path.endswith("/models")
            assert request.extensions["timeout"]["read"] == 20.0
            return httpx.Response(
                200,
                json={"data": [{"id": provider.default_model}]},
                headers={"x-ratelimit-limit-requests": "40"},
            )
        assert request.url.path.endswith("/chat/completions")
        body = json.loads(request.content)
        assert body["model"] == next(models).id
        assert body["max_tokens"] == 1 and body["temperature"] == 0
        assert len(body["messages"]) == 1 and body["messages"][0]["role"] == "user"
        assert request.extensions["timeout"]["read"] == 60.0
        if status is None:
            raise httpx.ReadTimeout("timed out", request=request)
        return httpx.Response(status, headers={"x-ratelimit-remaining-requests": "0"})

    with httpx.Client(transport=httpx.MockTransport(respond)) as http:
        [result] = check.check(config, provider, http)
    count = len(catalog.models_of(provider)) if status in (404, 410) else 1
    assert methods == ["GET"] + ["POST"] * count
    assert result.ok is (status in (200, 400, 422, 429))
    assert result.limits["x-ratelimit-limit-requests"] == "40"
    if status is not None:
        assert result.limits["x-ratelimit-remaining-requests"] == "0"
    assert result.http_status == status and detail in result.detail
    assert result.models == 1 and result.default_model_listed is True


@pytest.mark.parametrize(
    ("fallback_status", "expected_attempts", "ok"),
    [(200, 2, True), (410, 3, False)],
)
def test_nvidia_falls_back_only_to_catalog_models(
    monkeypatch: pytest.MonkeyPatch, fallback_status: int, expected_attempts: int, ok: bool
) -> None:
    provider = providers.find("nvidia")
    config = make_config(api_keys={"NVIDIA_API_KEY": "nvapi-test"})
    models = (*catalog.models_of(provider), catalog.Model("third"), catalog.Model("fourth"))
    monkeypatch.setitem(catalog.CATALOG, provider.id, models)
    attempted: list[str] = []

    def respond(request: httpx.Request) -> httpx.Response:
        assert request.extensions["timeout"]["read"] == 90.0
        if request.method == "GET":
            return httpx.Response(503)
        attempted.append(json.loads(request.content)["model"])
        return httpx.Response(404 if len(attempted) == 1 else fallback_status)

    with httpx.Client(transport=httpx.MockTransport(respond)) as http:
        [result] = check.check(config, provider, http, timeout=90)
    assert attempted == [model.id for model in models[:expected_attempts]]
    assert result.ok is ok and result.http_status == fallback_status
    assert result.detail == ("accepted" if ok else check.NO_AVAILABLE_MODEL)
