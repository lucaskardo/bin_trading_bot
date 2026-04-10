from pathlib import Path


def test_main_uses_explicit_repo_local_dotenv_contract():
    src = Path("main.py").read_text(encoding="utf-8")
    assert "load_dotenv(dotenv_path=" in src
    assert "load_dotenv()" not in src
    assert 'REPO_ROOT = Path(__file__).resolve().parent' in src


def test_dashboard_db_path_is_repo_local_contract():
    src = Path("dashboard/api.py").read_text(encoding="utf-8")
    assert "BOT_DB_PATH" not in src
    assert "REPO_ROOT = Path(__file__).resolve().parent.parent" in src
    assert 'DB_PATH = str(REPO_ROOT / "data" / "paper_bot.db")' in src


def test_state_and_experiment_db_paths_are_repo_rooted_contract():
    state_src = Path("state/db.py").read_text(encoding="utf-8")
    exp_src = Path("experiments/storage.py").read_text(encoding="utf-8")
    assert "Path(__file__).resolve().parent.parent / \"data\" / \"bot.db\"" in state_src
    assert "Path(__file__).resolve().parent.parent / \"data\" / \"experiment_platform.db\"" in exp_src
