from pathlib import Path


def test_main_uses_repo_local_env_helper_contract():
    src = Path("main.py").read_text(encoding="utf-8")
    assert 'from runtime.repo_env import' in src
    assert "DEFAULT_ENV_FILE" in src
    assert 'load_repo_env(' in src


def test_repo_env_template_exists_contract():
    template = Path(".env.dev.example")
    assert template.exists()
    text = template.read_text(encoding="utf-8")
    assert "ALLOW_INHERITED_IDENTITY=0" in text
    assert "KALSHI_KEY_ID=" in text
    assert "POLYMARKET_PRIVATE_KEY=" in text
