"""Central configuration, read from app/.env through pydantic-settings. Only settings the mesh uses."""
from __future__ import annotations

import os
import secrets
from functools import lru_cache
from pathlib import Path

from dotenv import dotenv_values
from pydantic import model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

APP_DIR = Path(__file__).resolve().parents[1]
DEFAULT_ADMIN_EMAILS = "presenter@neuralmesh.local"
PLACEHOLDER_KEY_PREFIX = "change-me"  # the start of the key written in the repository, refused outside development
KEY_MIN_CHARS = 32


def env_file() -> Path | None:
    """The settings file: app/.env, whatever the working folder. NEURALMESH_ENV_FILE names another file (relative to
    app), and an empty value names none, which the tests use so that they never read a developer's secrets."""
    named = os.environ.get("NEURALMESH_ENV_FILE")
    if named is None:
        return APP_DIR / ".env"
    if not named.strip():
        return None
    path = Path(named)
    return path if path.is_absolute() else APP_DIR / path


# Settings that name a file or a folder. A relative value in app/.env is read from the app folder, so the place does not
# depend on the folder a process was started from. A value given in the shell keeps its own meaning.
PATH_SETTINGS = frozenset({
    "NEURALMESH_DATABASE_PATH", "NEURALMESH_GRAPH_DB", "NEURALMESH_CENTRAL_AUDIT", "NEURALMESH_CONTEXT_GRAPHS",
    "NEURALMESH_GRAPH_NOTES", "NEURALMESH_DATA_PACK", "NEURALMESH_TALENT_IMPORT", "NEURALMESH_EXPORT_FORMATS",
    "NEURALMESH_JSON_TEMPLATES", "NEURALMESH_GRAPH_RULES_DIR", "NEURALMESH_NODE_REGISTRY", "NEURALMESH_EMBEDDING_MODEL_DIR",
    "NEURALMESH_RERANKER_MODEL_DIR",
    "NEURALMESH_MODEL_POLICY", "NEURALMESH_HELP_DOCS",
})


def load_env_file() -> None:
    """Put the values of the settings file into the process environment, without replacing a value the environment
    already has. Code that reads the environment directly (the client secrets of applications, the model policy file,
    node addresses, the data folders) then sees what app/.env says, as the fields of Settings do. An empty value counts
    as not set, so it never replaces a default, and a relative path of PATH_SETTINGS is anchored to the app folder.
    Importing any module of the shared package runs this (shared/__init__.py)."""
    path = env_file()
    if path is None or not path.is_file():
        return
    for name, value in dotenv_values(path).items():
        if value is None or not value.strip() or name in os.environ:
            continue
        if name in PATH_SETTINGS:
            place = Path(value.strip()).expanduser()
            value = str(place if place.is_absolute() else APP_DIR / place)
        os.environ[name] = value


load_env_file()


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=env_file(), extra="ignore")

    # ── App ────────────────────────────────────────────────────────────────────
    app_env: str = "development"
    # Written in the repository, so it never signs a token: in development signing_key() uses a key made on this
    # machine instead, and outside development the settings refuse to load until APP_SECRET_KEY is set.
    app_secret_key: str = "change-me-development-only-32-bytes-minimum"
    log_level: str = "INFO"
    cors_allowed_origins: str = ""  # comma separated, needed outside development

    # ── Subsidiary nodes ───────────────────────────────────────────────────────
    neuralmesh_ceat_url: str = "http://127.0.0.1:8101/mcp"
    neuralmesh_kec_url: str = "http://127.0.0.1:8102/mcp"
    neuralmesh_zensar_url: str = "http://127.0.0.1:8103/mcp"
    neuralmesh_harrisons_url: str = "http://127.0.0.1:8104/mcp"
    neuralmesh_ceat_scope: str = ""
    neuralmesh_kec_scope: str = ""
    neuralmesh_zensar_scope: str = ""
    neuralmesh_harrisons_scope: str = ""

    # ── Models (which one each step uses is in config/model_policy.json) ──────
    neuralmesh_groq_api_key: str = ""
    neuralmesh_groq_model: str = "llama-3.3-70b-versatile"
    neuralmesh_anthropic_api_key: str = ""
    azure_openai_endpoint: str = ""
    azure_openai_api_key: str = ""
    azure_openai_deployment: str = "gpt-6.1-sol"
    azure_openai_api_version: str = "2025-03-01-preview"

    # ── Accounts, roles, tracing ───────────────────────────────────────────────
    neuralmesh_database_path: str = ".neuralmesh/accounts.db"
    # Comma separated. Read once, in development only, when the role table of an existing account database is made:
    # the accounts listed here keep the mesh_admin role they had by email. After that, and outside development always,
    # a role is granted only by scripts/grant_role.py or, in development, by scripts/seed_demo_accounts.py.
    neuralmesh_admin_emails: str = DEFAULT_ADMIN_EMAILS
    neuralmesh_otel_endpoint: str = ""  # OTLP/HTTP traces endpoint, for example http://127.0.0.1:4318/v1/traces. Empty: no export
    neuralmesh_otel_headers: str = ""  # optional, "Authorization=Bearer x" pairs separated by commas

    @model_validator(mode="after")
    def _enforce_secret_key(self) -> "Settings":
        """Outside development, refuse to start with the key written in the repository or a short key, so a staging
        server cannot sign tokens with a key that anyone can read."""
        if self.app_env != "development" and (self.app_secret_key.startswith(PLACEHOLDER_KEY_PREFIX)
                                               or len(self.app_secret_key) < KEY_MIN_CHARS):
            raise ValueError(f"app_secret_key must be a random value of at least {KEY_MIN_CHARS} characters when "
                             f"APP_ENV is {self.app_env!r}, not the placeholder of the repository. Set APP_SECRET_KEY.")
        if self.app_env == "production" and DEFAULT_ADMIN_EMAILS in {e.strip().lower() for e in self.neuralmesh_admin_emails.split(",")}:
            raise ValueError("neuralmesh_admin_emails must not be the development default in production. Set NEURALMESH_ADMIN_EMAILS.")
        return self


@lru_cache
def get_settings() -> Settings:
    return Settings()


def state_dir() -> Path:
    """The folder of the account database (app/.neuralmesh unless NEURALMESH_DATABASE_PATH names another place)."""
    configured = Path(get_settings().neuralmesh_database_path)
    return (configured if configured.is_absolute() else APP_DIR / configured).parent


def signing_key() -> str:
    """The key that signs and checks every token of the mesh: a person's session, an application's service token and
    the token of a call to a node. APP_SECRET_KEY when it is set to 32 characters or more. In development without it,
    a random key kept in signing_key next to the account database, made on first use and readable by its owner only,
    so every process started on this machine shares it and the placeholder of the repository signs nothing."""
    key = get_settings().app_secret_key
    if not key.startswith(PLACEHOLDER_KEY_PREFIX) and len(key) >= KEY_MIN_CHARS:
        return key
    # the placeholder, or an empty or short key: outside development the settings refused to load, so this is development
    return _local_key(str(state_dir() / "signing_key"))


@lru_cache(maxsize=4)
def _local_key(path: str) -> str:
    target = Path(path)
    if not target.is_file():
        target.parent.mkdir(parents=True, exist_ok=True)
        draft = target.with_name(f".{target.name}.{os.getpid()}.{secrets.token_hex(4)}")
        fd = os.open(draft, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(secrets.token_urlsafe(48))
        try:
            os.link(draft, target)  # fails when another process made the key first, and then that key is used
        except FileExistsError:
            pass
        finally:
            draft.unlink(missing_ok=True)
    key = target.read_text(encoding="utf-8").strip()
    if len(key) < KEY_MIN_CHARS:
        raise RuntimeError(f"{target} holds no usable key. Delete it to make a new one, or set APP_SECRET_KEY.")
    return key
