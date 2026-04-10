from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

from dotenv import dotenv_values, load_dotenv

REPO_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_ENV_FILE = REPO_ROOT / ".env.dev"
LEGACY_ENV_FILE = REPO_ROOT / ".env"
IDENTITY_ENV_VARS = (
    "KALSHI_KEY_ID",
    "KALSHI_PRIVATE_KEY_PATH",
    "POLYMARKET_PRIVATE_KEY",
    "POLYMARKET_API_KEY",
)
CONFIG_ENV_VARS = (
    "AUTO_PROMOTION_ENABLED",
    "BANKROLL",
    "DAILY_LOSS_LIMIT",
    "ENABLE_EXPERIMENT_WORKER",
    "EXPERIMENT_INFRASTRUCTURE_ENABLED",
    "NOAA_CDO_TOKEN",
    "POLL_INTERVAL_S",
)
MANAGED_ENV_VARS = IDENTITY_ENV_VARS + CONFIG_ENV_VARS


@dataclass(frozen=True)
class RepoEnvStatus:
    env_file: Path
    env_file_exists: bool
    legacy_env_present: bool
    allow_inherited_identity: bool
    loaded_keys: tuple[str, ...]
    ignored_inherited_vars: tuple[str, ...]
    ignored_inherited_identity_vars: tuple[str, ...]


def _is_truthy(value: str | None) -> bool:
    return (value or "").strip().lower() in {"1", "true", "yes", "on"}


def resolve_env_file(env_file: str | Path | None = None) -> Path:
    if env_file is not None:
        return Path(env_file).expanduser().resolve()
    configured = os.environ.get("WEATHER_BOT_ENV_FILE")
    if configured:
        return Path(configured).expanduser().resolve()
    return DEFAULT_ENV_FILE


def load_repo_env(env_file: str | Path | None = None) -> RepoEnvStatus:
    resolved = resolve_env_file(env_file)
    file_values: dict[str, str] = {}
    if resolved.exists():
        raw_values = dotenv_values(resolved)
        file_values = {
            key: value
            for key, value in raw_values.items()
            if value is not None
        }
        load_dotenv(dotenv_path=resolved, override=True)

    allow_inherited_identity = _is_truthy(file_values.get("ALLOW_INHERITED_IDENTITY"))
    ignored: list[str] = []
    ignored_identity: list[str] = []
    for key in MANAGED_ENV_VARS:
        if key in file_values or not os.environ.get(key):
            continue
        if key in IDENTITY_ENV_VARS and allow_inherited_identity:
            continue
        ignored.append(key)
        if key in IDENTITY_ENV_VARS:
            ignored_identity.append(key)
        os.environ.pop(key, None)

    return RepoEnvStatus(
        env_file=resolved,
        env_file_exists=resolved.exists(),
        legacy_env_present=LEGACY_ENV_FILE.exists(),
        allow_inherited_identity=allow_inherited_identity,
        loaded_keys=tuple(sorted(file_values)),
        ignored_inherited_vars=tuple(sorted(ignored)),
        ignored_inherited_identity_vars=tuple(sorted(ignored_identity)),
    )


def identity_source(key: str, status: RepoEnvStatus) -> str:
    if key in status.loaded_keys and os.environ.get(key):
        return f"repo-local:{status.env_file.name}"
    if key in status.ignored_inherited_identity_vars:
        return "ignored-inherited"
    if status.allow_inherited_identity and os.environ.get(key):
        return "inherited-shell"
    return "missing"


def require_identity_vars(
    required_vars: tuple[str, ...] | list[str],
    *,
    context: str,
    status: RepoEnvStatus | None = None,
) -> RepoEnvStatus:
    active = status or load_repo_env()
    missing: list[str] = []
    unsafe: list[str] = []
    for key in required_vars:
        source = identity_source(key, active)
        if source.startswith("repo-local:") or source == "inherited-shell":
            continue
        if source == "ignored-inherited":
            unsafe.append(key)
        else:
            missing.append(key)

    if missing or unsafe:
        parts = [f"{context} requires repo-local identity configuration"]
        if missing:
            parts.append(f"missing={','.join(missing)}")
        if unsafe:
            parts.append(
                f"ignored inherited vars={','.join(unsafe)} from unsafe source"
            )
        parts.append(f"env_file={active.env_file}")
        parts.append("copy .env.dev.example to .env.dev")
        raise RuntimeError("; ".join(parts))

    return active


def describe_warnings(status: RepoEnvStatus) -> list[str]:
    warnings: list[str] = []
    if not status.env_file_exists:
        warnings.append(
            f"repo-local env file not found at {status.env_file}; using defaults"
        )
    if status.legacy_env_present and not status.env_file_exists:
        warnings.append(
            f"legacy {LEGACY_ENV_FILE.name} is ignored; use {status.env_file.name}"
        )
    if status.ignored_inherited_vars:
        joined = ", ".join(status.ignored_inherited_vars)
        warnings.append(
            f"ignored inherited repo-managed vars from shell: {joined}"
        )
    if status.ignored_inherited_identity_vars:
        joined = ", ".join(status.ignored_inherited_identity_vars)
        warnings.append(
            f"ignored inherited identity vars from shell: {joined}"
        )
    return warnings
