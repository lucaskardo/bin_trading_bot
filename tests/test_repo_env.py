from __future__ import annotations

import os
from pathlib import Path

import pytest


def test_load_repo_env_ignores_inherited_identity_when_env_file_missing(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    monkeypatch.setenv("KALSHI_KEY_ID", "shared-shell-key")
    monkeypatch.delenv("KALSHI_PRIVATE_KEY_PATH", raising=False)

    from runtime import repo_env

    status = repo_env.load_repo_env(env_file=tmp_path / ".env.dev")

    assert status.env_file_exists is False
    assert "KALSHI_KEY_ID" in status.ignored_inherited_identity_vars
    assert os.environ.get("KALSHI_KEY_ID") is None


def test_load_repo_env_prefers_repo_local_identity_file(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    monkeypatch.setenv("KALSHI_KEY_ID", "shared-shell-key")
    env_file = tmp_path / ".env.dev"
    env_file.write_text("KALSHI_KEY_ID=dev-repo-key\n", encoding="utf-8")

    from runtime import repo_env

    status = repo_env.load_repo_env(env_file=env_file)

    assert status.env_file_exists is True
    assert "KALSHI_KEY_ID" in status.loaded_keys
    assert os.environ["KALSHI_KEY_ID"] == "dev-repo-key"


def test_require_identity_vars_rejects_inherited_only_credentials(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    monkeypatch.setenv("KALSHI_KEY_ID", "shared-shell-key")
    monkeypatch.setenv("KALSHI_PRIVATE_KEY_PATH", "/tmp/shared.pem")

    from runtime import repo_env

    status = repo_env.load_repo_env(env_file=tmp_path / ".env.dev")

    with pytest.raises(RuntimeError, match="unsafe source|ignored"):
        repo_env.require_identity_vars(
            ("KALSHI_KEY_ID", "KALSHI_PRIVATE_KEY_PATH"),
            context="kalshi smoke test",
            status=status,
        )


def test_load_repo_env_ignores_inherited_repo_managed_config(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    monkeypatch.setenv("NOAA_CDO_TOKEN", "shared-noaa-token")
    monkeypatch.setenv("POLL_INTERVAL_S", "999")

    from runtime import repo_env

    status = repo_env.load_repo_env(env_file=tmp_path / ".env.dev")

    assert "NOAA_CDO_TOKEN" in status.ignored_inherited_vars
    assert "POLL_INTERVAL_S" in status.ignored_inherited_vars
    assert os.environ.get("NOAA_CDO_TOKEN") is None
    assert os.environ.get("POLL_INTERVAL_S") is None
