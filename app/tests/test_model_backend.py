"""The model backend picks the provider the policy names, and the Azure and Claude backends send and read the right fields."""
from __future__ import annotations

import json
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest

from services.context import llm
from services.context import policy as model_policy


APP = Path(__file__).resolve().parents[1]


@pytest.mark.parametrize("name", ["model_policy.json", "model_policy.dev-llm.json"])
def test_policy_names_the_azure_model_for_every_step_from_the_azure_settings(monkeypatch, name):
    monkeypatch.setenv("NEURALMESH_MODEL_POLICY", str(APP / "config" / name))
    for env, value in (("AZURE_OPENAI_DEPLOYMENT", "deployment-a"), ("AZURE_OPENAI_SMALL_DEPLOYMENT", "deployment-small"), ("AZURE_OPENAI_ENDPOINT", "https://example-resource.cognitiveservices.azure.com/"),
                       ("AZURE_OPENAI_API_VERSION", "2025-03-01-preview")):
        monkeypatch.setenv(env, value)
    model_policy._load.cache_clear()
    data = model_policy.policy()
    for step in data["steps"]:
        choice = model_policy.choice_for(step)
        named = "deployment-a" if step == "answer_again" else "deployment-small"  # the stronger model only writes again after a failed check
        assert (choice.provider, choice.tier, choice.model, choice.api_key_env) == ("azure-openai", "cloud", named, "AZURE_OPENAI_API_KEY")
        assert choice.base_url == "https://example-resource.cognitiveservices.azure.com/" and choice.api_version == "2025-03-01-preview"
        assert choice.reasoning_tokens == 2000 and choice.timeout_seconds == 300
    for env in ("AZURE_OPENAI_DEPLOYMENT", "AZURE_OPENAI_SMALL_DEPLOYMENT", "AZURE_OPENAI_API_VERSION"):
        monkeypatch.delenv(env)
    assert (model_policy.choice_for("answer").model, model_policy.choice_for("answer").api_version) == ("gpt-5.4-mini", "2025-03-01-preview")  # the file's values when the environment names none
    assert model_policy.choice_for("answer_again").model == "gpt-6.1-sol"
    assert data["models"]["claude-dev"]["provider"] == "anthropic"  # kept, so a step can name Claude again
    assert data["models"]["groq-dev"].get("provider", "openai-compatible") == "openai-compatible"
    model_policy._load.cache_clear()


def _azure_choice(base_url="https://example-resource.cognitiveservices.azure.com/", cap=1200):
    return model_policy.ModelChoice("answer", "deployment-a", "cloud", base_url, "AZURE_OPENAI_API_KEY", 8000, cap, "azure-openai",
                                    "2025-03-01-preview", 2000, 300.0)


def _azure_reply(monkeypatch, sent, content="Two practices cut spoilage.", finish="stop"):
    def post(url, **kwargs):
        sent.append({"url": url, **kwargs})
        body = {"choices": [{"message": {"role": "assistant", "content": content}, "finish_reason": finish}],
                "usage": {"prompt_tokens": 321, "completion_tokens": 45}}
        return httpx.Response(200, json=body, request=httpx.Request("POST", url))
    monkeypatch.setattr(llm.httpx, "post", post)


def test_azure_backend_sends_deployment_version_key_and_cap_and_reads_text_and_tokens(monkeypatch):
    monkeypatch.setenv("AZURE_OPENAI_API_KEY", "test-key")
    sent: list[dict] = []
    _azure_reply(monkeypatch, sent)
    text, tokens_in, tokens_out = llm.AzureOpenAIBackend().complete(_azure_choice(), "You answer from the evidence only.", "EVIDENCE ... QUESTION ...")
    assert text == "Two practices cut spoilage." and (tokens_in, tokens_out) == (321, 45)
    call = sent[0]
    assert call["url"] == "https://example-resource.cognitiveservices.azure.com/openai/deployments/deployment-a/chat/completions"
    assert call["params"] == {"api-version": "2025-03-01-preview"} and call["headers"] == {"api-key": "test-key"} and call["timeout"] == 300.0
    assert call["json"]["max_completion_tokens"] == 1200 + 2000 and "temperature" not in call["json"] and "model" not in call["json"]
    assert call["json"]["messages"] == [{"role": "system", "content": "You answer from the evidence only."}, {"role": "user", "content": "EVIDENCE ... QUESTION ..."}]


class FakeCredential:
    """A sign-in that gives numbered tokens and counts how often it was asked."""

    def __init__(self, lifetime: float, error: Exception | None = None):
        self.lifetime, self.error, self.asked = lifetime, error, []

    def get_token(self, scope):
        self.asked.append(scope)
        if self.error:
            raise self.error
        time.sleep(0.02)  # long enough for calls side by side to meet
        return SimpleNamespace(token=f"token-{len(self.asked)}", expires_on=time.time() + self.lifetime)


@pytest.mark.parametrize("name", ["model_policy.json", "model_policy.dev-llm.json"])
def test_the_azure_model_signs_in_with_az_login_unless_the_settings_ask_for_the_key(monkeypatch, name):
    monkeypatch.setenv("NEURALMESH_MODEL_POLICY", str(APP / "config" / name))
    monkeypatch.delenv("AZURE_OPENAI_AUTH", raising=False)
    monkeypatch.delenv("AZURE_OPENAI_API_KEY", raising=False)
    model_policy._load.cache_clear()
    choices = [model_policy.choice_for(step) for step in model_policy.policy()["steps"]]
    assert {c.auth for c in choices} == {"entra"} and all(llm.has_api_key(c) for c in choices)  # no key is needed
    monkeypatch.setenv("AZURE_OPENAI_AUTH", "key")
    assert model_policy.choice_for("answer").auth == "key"
    model_policy._load.cache_clear()


def test_a_call_with_az_login_sends_the_token_and_never_the_key(monkeypatch):
    monkeypatch.setenv("AZURE_OPENAI_API_KEY", "an-old-key-azure-refuses")
    sent: list[dict] = []
    _azure_reply(monkeypatch, sent)
    credential = FakeCredential(3600)
    backend = llm.AzureOpenAIBackend(llm.EntraSignIn(lambda: credential))
    choice = replace(_azure_choice(), auth="entra")
    assert backend.complete(choice, "s", "u")[0] == "Two practices cut spoilage."
    backend.complete(choice, "s", "u")
    assert [c["headers"] for c in sent] == [{"Authorization": "Bearer token-1"}] * 2  # one token for both calls
    assert credential.asked == ["https://cognitiveservices.azure.com/.default"]


def test_a_token_is_fetched_again_before_it_ends_and_once_for_calls_side_by_side():
    short = FakeCredential(llm.TOKEN_SPARE_SECONDS - 1)
    sign_in = llm.EntraSignIn(lambda: short)
    assert (sign_in.token(), sign_in.token()) == ("token-1", "token-2")
    long = FakeCredential(3600)
    sign_in = llm.EntraSignIn(lambda: long)
    with ThreadPoolExecutor(8) as pool:
        assert set(pool.map(lambda _: sign_in.token(), range(8))) == {"token-1"}


@pytest.mark.parametrize("env,used", [("development", "az login"), ("staging", "server identity")])
def test_a_laptop_signs_in_with_az_login_and_a_server_with_its_own_identity(monkeypatch, env, used):
    import azure.identity
    import shared.config

    monkeypatch.setattr(shared.config, "get_settings", lambda: SimpleNamespace(app_env=env))
    monkeypatch.setattr(azure.identity, "AzureCliCredential", lambda **_: SimpleNamespace(get_token=lambda scope: SimpleNamespace(token="az login", expires_on=time.time() + 3600)))
    monkeypatch.setattr(azure.identity, "DefaultAzureCredential", lambda **_: SimpleNamespace(get_token=lambda scope: SimpleNamespace(token="server identity", expires_on=time.time() + 3600)))
    assert llm.EntraSignIn().token() == used


def test_a_missing_az_login_is_said_in_plain_words_and_tried_again_at_the_next_call(monkeypatch):
    sent: list[dict] = []
    _azure_reply(monkeypatch, sent)
    credential = FakeCredential(3600, error=ValueError("a long list of every way that was tried"))
    backend = llm.AzureOpenAIBackend(llm.EntraSignIn(lambda: credential))
    choice = replace(_azure_choice(), auth="entra")
    with pytest.raises(RuntimeError, match="run az login"):
        backend.complete(choice, "s", "u")
    assert sent == []
    credential.error = None  # the person signed in meanwhile
    assert backend.complete(choice, "s", "u")[0] == "Two practices cut spoilage."


def test_azure_backend_keeps_only_the_host_of_an_endpoint_given_with_a_path(monkeypatch):
    monkeypatch.setenv("AZURE_OPENAI_API_KEY", "test-key")
    sent: list[dict] = []
    _azure_reply(monkeypatch, sent)
    llm.AzureOpenAIBackend().complete(_azure_choice("https://example-resource.openai.azure.com/openai/deployments/x/chat/completions"), "s", "u")
    assert sent[0]["url"] == "https://example-resource.openai.azure.com/openai/deployments/deployment-a/chat/completions"


@pytest.mark.parametrize("content,finish,message", [("", "length", "output limit"), ("partial", "content_filter", "content filter")])
def test_azure_backend_treats_an_empty_cut_off_or_filtered_reply_as_an_error(monkeypatch, content, finish, message):
    monkeypatch.setenv("AZURE_OPENAI_API_KEY", "test-key")
    _azure_reply(monkeypatch, [], content=content, finish=finish)
    with pytest.raises(RuntimeError, match=message):
        llm.AzureOpenAIBackend().complete(_azure_choice(), "s", "u")


def test_azure_backend_without_endpoint_or_version_fails_before_any_call(monkeypatch):
    monkeypatch.setenv("AZURE_OPENAI_API_KEY", "test-key")
    sent: list[dict] = []
    _azure_reply(monkeypatch, sent)
    with pytest.raises(RuntimeError, match="AZURE_OPENAI_ENDPOINT"):
        llm.AzureOpenAIBackend().complete(_azure_choice(base_url=""), "s", "u")
    no_version = model_policy.ModelChoice("answer", "deployment-a", "cloud", "https://example-resource.cognitiveservices.azure.com/", "AZURE_OPENAI_API_KEY", 1, 1, "azure-openai")
    with pytest.raises(RuntimeError, match="AZURE_OPENAI_API_VERSION"):
        llm.AzureOpenAIBackend().complete(no_version, "s", "u")
    assert sent == []


class FakeMessages:
    def __init__(self, log, stop_reason="end_turn"):
        self.log, self.stop_reason = log, stop_reason

    def create(self, **kwargs):
        self.log.append(kwargs)
        return SimpleNamespace(stop_reason=self.stop_reason,
                               content=[SimpleNamespace(type="thinking", thinking=""), SimpleNamespace(type="text", text="Two practices cut spoilage.")],
                               usage=SimpleNamespace(input_tokens=321, output_tokens=12))


def test_claude_backend_sends_system_user_and_budget_and_reads_text_and_tokens(monkeypatch):
    monkeypatch.setenv("NEURALMESH_ANTHROPIC_API_KEY", "test-key")
    log: list[dict] = []
    backend = llm.AnthropicBackend(client_factory=lambda key: SimpleNamespace(messages=FakeMessages(log), key=key))
    choice = model_policy.ModelChoice("answer", "claude-sonnet-5-5", "cloud", "", "NEURALMESH_ANTHROPIC_API_KEY", 8000, 1200, "anthropic")
    text, tokens_in, tokens_out = backend.complete(choice, "You answer from the evidence only.", "EVIDENCE ... QUESTION ...")
    assert text == "Two practices cut spoilage." and (tokens_in, tokens_out) == (321, 12)
    sent = log[0]
    assert sent["model"] == "claude-sonnet-5-5" and sent["max_tokens"] == 1200
    assert sent["system"] == "You answer from the evidence only." and sent["messages"] == [{"role": "user", "content": "EVIDENCE ... QUESTION ..."}]
    assert sent["thinking"] == {"type": "adaptive"} and sent["output_config"] == {"effort": "low"}
    assert backend._client("test-key").key == "test-key"


def test_claude_backend_treats_a_refusal_as_an_error_so_the_answer_stays_evidence_only(monkeypatch):
    monkeypatch.setenv("NEURALMESH_ANTHROPIC_API_KEY", "test-key")
    backend = llm.AnthropicBackend(client_factory=lambda key: SimpleNamespace(messages=FakeMessages([], stop_reason="refusal")))
    choice = model_policy.ModelChoice("answer", "claude-sonnet-5-5", "cloud", "", "NEURALMESH_ANTHROPIC_API_KEY", 8000, 1200, "anthropic")
    with pytest.raises(RuntimeError):
        backend.complete(choice, "s", "u")


def test_model_backend_dispatches_by_provider(monkeypatch):
    monkeypatch.setenv("NEURALMESH_ANTHROPIC_API_KEY", "k")
    backend = llm.ModelBackend()
    calls: list[str] = []
    backend._anthropic = SimpleNamespace(complete=lambda c, s, u: calls.append("anthropic") or ("a", 1, 1))
    backend._openai = SimpleNamespace(complete=lambda c, s, u: calls.append("openai") or ("o", 1, 1))
    backend._azure = SimpleNamespace(complete=lambda c, s, u: calls.append("azure") or ("z", 1, 1))
    claude = model_policy.ModelChoice("answer", "claude-sonnet-5-5", "cloud", "", "NEURALMESH_ANTHROPIC_API_KEY", 1, 1, "anthropic")
    groq = model_policy.ModelChoice("answer", "llama", "cloud", "https://api.groq.com/openai/v1", "NEURALMESH_GROQ_API_KEY", 1, 1)
    assert backend.complete(claude, "s", "u")[0] == "a" and backend.complete(groq, "s", "u")[0] == "o"
    assert backend.complete(_azure_choice(), "s", "u")[0] == "z"
    assert calls == ["anthropic", "openai", "azure"]


def test_no_key_means_no_backend_and_evidence_only_answers(monkeypatch):
    import shared.config

    monkeypatch.delenv("NEURALMESH_ANTHROPIC_API_KEY", raising=False)
    monkeypatch.setattr(shared.config, "get_settings", lambda: SimpleNamespace(neuralmesh_anthropic_api_key=""))
    choice = model_policy.ModelChoice("answer", "claude-sonnet-5-5", "cloud", "", "NEURALMESH_ANTHROPIC_API_KEY", 1, 1, "anthropic")
    assert llm.has_api_key(choice) is False
