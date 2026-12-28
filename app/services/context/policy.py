"""Model policy: which model and tier each step may use, strict mode and token budgets (plan v2, 3.8.6)."""
from __future__ import annotations

import json
import os
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path

import shared.config  # noqa: F401 - puts the values of app/.env into the environment before NEURALMESH_MODEL_POLICY is read

POLICY_PATH = Path(__file__).resolve().parents[2] / "config" / "model_policy.json"
TIERS = ("gateway", "local", "cloud")


class PolicyViolation(RuntimeError):
    pass


@dataclass(frozen=True)
class ModelChoice:
    step: str
    model: str
    tier: str
    base_url: str
    api_key_env: str
    max_input_tokens: int
    max_output_tokens: int
    provider: str = "openai-compatible"  # or "anthropic" or "azure-openai"
    api_version: str = ""  # azure-openai only: the API version of the Azure resource
    reasoning_tokens: int = 0  # azure-openai only: added to the output cap, because Azure counts the model's reasoning as output
    timeout_seconds: float = 30.0
    auth: str = "key"  # azure-openai only: "entra" signs in with az login (or a server's managed identity) and reads no key


@lru_cache(maxsize=4)
def _load(path: str) -> dict:
    return json.loads(Path(path).read_text(encoding="utf-8"))


def policy_path() -> Path:
    """The policy file: NEURALMESH_MODEL_POLICY from the environment or app/.env (a path relative to app, or absolute),
    else config/model_policy.json. A relative path does not depend on the folder the process was started from."""
    named = os.getenv("NEURALMESH_MODEL_POLICY", "").strip()
    if not named:
        return POLICY_PATH
    path = Path(named)
    return path if path.is_absolute() else POLICY_PATH.parents[1] / path


def policy() -> dict:
    return _load(str(policy_path()))


def strict_mode(app_env: str) -> bool:
    return app_env != "development"


def _field(model: dict, name: str) -> str:
    """A field of a model entry. "<name>_env" names an environment variable that, when set, gives the value instead,
    so an address, a deployment or a version named at deployment is never written into the repository."""
    named = model.get(f"{name}_env", "")
    return (os.getenv(named, "").strip() if named else "") or str(model.get(name, "") or "")


def choice_of(step: str, model: dict, conf: dict) -> ModelChoice:
    """The model choice of one step from its model entry and its step entry of the policy file."""
    return ModelChoice(step, _field(model, "id"), model["tier"], _field(model, "base_url"), model.get("api_key_env", ""),
                       conf["max_input_tokens"], conf["max_output_tokens"], model.get("provider", "openai-compatible"),
                       _field(model, "api_version"), int(model.get("reasoning_tokens", 0)), float(model.get("timeout_seconds", 30)),
                       _field(model, "auth") or "key")


def choice_for(step: str) -> ModelChoice:
    data = policy()
    conf = data["steps"][step]
    return choice_of(step, data["models"][conf["model"]], conf)


def check_startup(app_env: str) -> list[str]:
    """In strict mode the service refuses to start with a cloud model or a model outside the policy file."""
    problems = []
    data = policy()
    for step, conf in data["steps"].items():
        model = data["models"].get(conf["model"])
        if model is None:
            problems.append(f"step {step} names model {conf['model']}, which is not in the policy file")
        elif model["tier"] not in TIERS:
            problems.append(f"model {conf['model']} has unknown tier {model['tier']}")
        elif strict_mode(app_env) and model["tier"] == "cloud":
            problems.append(f"step {step} uses the cloud model {model['id']} outside development")
    if problems and strict_mode(app_env):
        raise PolicyViolation("; ".join(problems))
    return problems


REAL_DATA = "cloud tier needs every pack in the bundle to be synthetic"
CONFIDENTIAL = "bundle holds Confidential or Restricted records"


def allowed(choice: ModelChoice, app_env: str, sensitivities: set[str], all_synthetic: bool) -> tuple[bool, str]:
    """Whether the model of a step may read this content. A gateway or local model may read anything. A cloud model is
    for development only, and there it reads invented data. It reads real data only when the policy file says
    "development_cloud_for_real": true, which is a switch for testing on a developer's own machine: outside development
    a cloud model is refused whatever the file says."""
    if choice.tier == "cloud":
        if app_env != "development":
            return False, "cloud tier is allowed in development only"
        real_allowed = bool(policy().get("development_cloud_for_real", False))
        if not all_synthetic and not real_allowed:
            return False, REAL_DATA
        confidential_allowed = real_allowed if not all_synthetic else bool(policy().get("development_cloud_for_synthetic_confidential", False))
        if sensitivities & {"Confidential", "Restricted"} and not confidential_allowed:
            return False, CONFIDENTIAL
    return True, "allowed"


def estimate_tokens(text: str) -> int:
    return max(1, len(text) // 4)
