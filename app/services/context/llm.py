"""Model calls through an OpenAI-compatible chat endpoint (the group gateway, Ollama, or Groq in development), through
Azure OpenAI (provider "azure-openai") or through the Claude API (provider "anthropic"). ModelBackend picks the one the policy names.
Every call is checked against the model policy and its token budget first, and writes a central audit event
with step, model, tier, tokens and decision. The prompt and the answer are never written to the audit."""
from __future__ import annotations

import hashlib
import json
import os
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable, Protocol
from urllib.parse import urlsplit

import httpx

from services.context import policy as model_policy
from services.context import prompts
from observability import tracing
from shared import chained_log

AUDIT_PATH = Path(__file__).resolve().parents[2] / ".neuralmesh" / "central_audit.jsonl"


class ChatBackend(Protocol):
    def complete(self, choice: model_policy.ModelChoice, system: str, user: str) -> tuple[str, int, int]: ...


def api_key_for(choice: model_policy.ModelChoice) -> str:
    """The key named by the policy entry, from the environment or from app/.env. Empty when none is named."""
    key = os.getenv(choice.api_key_env, "") if choice.api_key_env else ""
    if choice.api_key_env and not key:
        from shared.config import get_settings
        key = getattr(get_settings(), choice.api_key_env.lower(), "") or ""
    if choice.api_key_env and not key:
        raise RuntimeError(f"{choice.api_key_env} is not set")
    return key


def has_api_key(choice: model_policy.ModelChoice) -> bool:
    """Whether the key this model needs is there. An entry that signs in with Entra ID needs none: whether the sign-in
    works shows at the first call, and a call that fails leaves the answer with its evidence only."""
    if choice.auth == "entra":
        return True
    try:
        return bool(api_key_for(choice)) or not choice.api_key_env
    except RuntimeError:
        return False


THINKING_MIN_OUTPUT_TOKENS = 1000


class AnthropicBackend:
    """The Claude API through the official SDK. Thinking stays on (the model decides how much), effort low because
    the answer step writes from selected evidence only. A refusal is an error, so the mesh falls back to evidence only."""

    def __init__(self, client_factory: Callable[[str], object] | None = None) -> None:
        self._factory = client_factory
        self._clients: dict[str, object] = {}

    def _client(self, key: str):
        if key not in self._clients:
            if self._factory is not None:
                self._clients[key] = self._factory(key)
            else:
                import anthropic
                self._clients[key] = anthropic.Anthropic(api_key=key, max_retries=2, timeout=60.0)
        return self._clients[key]

    def complete(self, choice: model_policy.ModelChoice, system: str, user: str) -> tuple[str, int, int]:
        extra: dict = {}
        if choice.max_output_tokens >= THINKING_MIN_OUTPUT_TOKENS:  # thinking tokens count against max_tokens, so a small cap leaves no room for the text
            extra = {"thinking": {"type": "adaptive"}, "output_config": {"effort": "low"}}
        response = self._client(api_key_for(choice)).messages.create(
            model=choice.model, max_tokens=choice.max_output_tokens, system=system,
            messages=[{"role": "user", "content": user}], **extra,
        )
        if response.stop_reason == "refusal":
            raise RuntimeError("the model declined the request")
        text = "".join(block.text for block in response.content if getattr(block, "type", "") == "text")
        if not text.strip() and response.stop_reason == "max_tokens":
            raise RuntimeError("the model reached its output limit before writing any text")
        return text, int(response.usage.input_tokens), int(response.usage.output_tokens)


AZURE_SCOPE = "https://cognitiveservices.azure.com/.default"
TOKEN_SPARE_SECONDS = 300  # a token is fetched again this long before it ends


class EntraSignIn:
    """The token of Microsoft Entra ID for Azure OpenAI: in development from the az login of the person on this machine,
    elsewhere from the identity of the server (DefaultAzureCredential). No key is stored anywhere. One token is kept until shortly
    before it ends, and calls that run side by side wait for one fetch instead of each starting the Azure CLI."""

    def __init__(self, credential_factory: Callable[[], object] | None = None) -> None:
        self._factory, self._credential, self._token = credential_factory, None, None
        self._guard = threading.Lock()

    def _make(self) -> object:
        if self._factory is not None:
            return self._factory()
        from azure.identity import AzureCliCredential, DefaultAzureCredential
        from shared.config import get_settings
        if get_settings().app_env == "development":  # 0.2 s. The full chain first looks 10 s for the identity of a server
            return AzureCliCredential(process_timeout=60)
        return DefaultAzureCredential(process_timeout=60)

    def token(self) -> str:
        with self._guard:
            if self._token is None or self._token.expires_on - time.time() < TOKEN_SPARE_SECONDS:
                try:
                    self._credential = self._credential or self._make()
                    self._token = self._credential.get_token(AZURE_SCOPE)
                except Exception as exc:  # noqa: BLE001 - every way of signing in failed: say what helps, not the list of tries
                    self._token = None
                    raise RuntimeError(f"no Azure sign-in, run az login on this machine ({type(exc).__name__})") from exc
            return self._token.token


class AzureOpenAIBackend:
    """Azure OpenAI chat completions: AZURE_OPENAI_ENDPOINT, AZURE_OPENAI_DEPLOYMENT (the model id) and
    AZURE_OPENAI_API_VERSION. The policy entry says how it signs in: "auth": "entra" sends a token of the az login and
    never reads a key, "key" sends AZURE_OPENAI_API_KEY. No temperature is sent, because a reasoning deployment such as
    gpt-6.1-sol accepts only its own default. Azure counts reasoning tokens as output, so the cap is the step's output
    budget plus the entry's reasoning_tokens. A content filter stop, or a cap reached before any text, is an error, so
    the mesh falls back to evidence only."""

    def __init__(self, sign_in: EntraSignIn | None = None) -> None:
        self._sign_in = sign_in or EntraSignIn()

    def _identity(self, choice: model_policy.ModelChoice) -> dict[str, str]:
        if choice.auth == "entra":
            return {"Authorization": f"Bearer {self._sign_in.token()}"}
        return {"api-key": api_key_for(choice)}

    def complete(self, choice: model_policy.ModelChoice, system: str, user: str) -> tuple[str, int, int]:
        parts = urlsplit(choice.base_url.strip())
        if not (parts.scheme and parts.netloc):
            raise RuntimeError("the Azure endpoint is not set (AZURE_OPENAI_ENDPOINT)")
        if not choice.api_version:
            raise RuntimeError("the Azure API version is not set (AZURE_OPENAI_API_VERSION)")
        response = httpx.post(
            f"{parts.scheme}://{parts.netloc}/openai/deployments/{choice.model}/chat/completions",  # an endpoint given with a path keeps only its host
            params={"api-version": choice.api_version},
            headers=self._identity(choice),
            json={"max_completion_tokens": choice.max_output_tokens + choice.reasoning_tokens,
                  "messages": [{"role": "system", "content": system}, {"role": "user", "content": user}]},
            timeout=choice.timeout_seconds,
        )
        response.raise_for_status()
        body = response.json()
        first = body["choices"][0]
        text = (first.get("message") or {}).get("content") or ""
        if first.get("finish_reason") == "content_filter":
            raise RuntimeError("the Azure content filter stopped the answer")
        if not text.strip() and first.get("finish_reason") == "length":
            raise RuntimeError("the model reached its output limit before writing any text")
        usage = body.get("usage", {})
        return text, int(usage.get("prompt_tokens", 0)), int(usage.get("completion_tokens", 0))


class ModelBackend:
    """Dispatches each call to the backend of the provider named in the model policy."""

    def __init__(self) -> None:
        self._openai = OpenAICompatibleBackend()
        self._anthropic = AnthropicBackend()
        self._azure = AzureOpenAIBackend()

    def complete(self, choice: model_policy.ModelChoice, system: str, user: str) -> tuple[str, int, int]:
        backend = {"anthropic": self._anthropic, "azure-openai": self._azure}.get(choice.provider, self._openai)
        return backend.complete(choice, system, user)


class OpenAICompatibleBackend:
    def complete(self, choice: model_policy.ModelChoice, system: str, user: str) -> tuple[str, int, int]:
        key = api_key_for(choice)
        response = httpx.post(
            f"{choice.base_url.rstrip('/')}/chat/completions",
            headers={"Authorization": f"Bearer {key}"} if key else {},
            json={"model": choice.model, "temperature": 0, "max_tokens": choice.max_output_tokens,
                  "messages": [{"role": "system", "content": system}, {"role": "user", "content": user}]},
            timeout=choice.timeout_seconds,
        )
        response.raise_for_status()
        body = response.json()
        usage = body.get("usage", {})
        return body["choices"][0]["message"]["content"], int(usage.get("prompt_tokens", 0)), int(usage.get("completion_tokens", 0))


def audit(event: dict) -> None:
    """Write one event to the central log. The API and the gateway are two processes that write the same file."""
    now = datetime.now(timezone.utc).isoformat()
    chained_log.append(Path(os.getenv("NEURALMESH_CENTRAL_AUDIT", str(AUDIT_PATH))), {"timestamp": now, **event}, _tie,
                       {"timestamp": now, "event": "unfinished_entry_set_aside"})


def _tie(event: dict, previous: dict | None) -> dict:
    entry = {**event, "previous_hash": (previous or {}).get("hash", "")}
    return {**entry, "hash": hashlib.sha256(json.dumps(entry, sort_keys=True).encode()).hexdigest()}


def make_caller(backend: ChatBackend, *, app_env: str, trace_id: str, sensitivities: set[str], all_synthetic: bool,
                calls: list[dict]) -> Callable[[str, str, str], str | None]:
    """Return call_model(step, system, user, prompt_version=None) -> text or None. None means the call was not made or failed."""

    def call_model(step: str, system: str, user: str, prompt_version: str | None = None) -> str | None:
        choice = model_policy.choice_for(step)
        event = {"event": "model_call", "trace_id": trace_id, "step": step, "model": choice.model, "tier": choice.tier,
                 "prompt_version": prompt_version or prompts.versions().get(step, "inline")}
        ok, reason = model_policy.allowed(choice, app_env, sensitivities, all_synthetic)
        tokens_in = model_policy.estimate_tokens(system + user)
        if not ok:
            event.update(decision="blocked_by_policy", reason=reason)
        elif tokens_in > choice.max_input_tokens:
            event.update(decision="skipped_by_budget", reason=f"{tokens_in} tokens over {choice.max_input_tokens}")
        else:
            started = time.perf_counter()
            try:
                with tracing.span(f"chat {choice.model}", {"gen_ai.request.model": choice.model, "gen_ai.operation.name": "chat",
                                                          "mesh.step": step, "mesh.trace_id": trace_id, "mesh.prompt_version": event["prompt_version"]}):
                    text, used_in, used_out = backend.complete(choice, system, user)
                event.update(decision="made", tokens_in=used_in or tokens_in, tokens_out=used_out,
                             ms=round((time.perf_counter() - started) * 1000))
                audit(event)
                calls.append(event)
                return text
            except Exception as exc:  # noqa: BLE001 - a failed call degrades to evidence only
                event.update(decision="failed", reason=type(exc).__name__ + ": " + str(exc)[:160])
        audit(event)
        calls.append(event)
        return None

    return call_model
