from pathlib import Path


def test_brain_has_explicit_sidecar_quarantine_override_and_decision_logging():
    src = Path("strategy_router/brain.py").read_text(encoding="utf-8")
    assert 'SIDECAR_STAGE_OVERRIDE' in src
    assert '_sidecar_stage_override_raw = os.getenv("SIDECAR_STAGE_OVERRIDE", "").strip()' in src
    assert 'if _opp.source in ("revision_momentum", "ladder_rv"):' in src
    assert '_stage = StrategyStage.SHADOW' in src
    assert 'opportunity decisions:' in src
    assert 'sidecar quarantine active: revision_momentum,ladder_rv forced SHADOW' in src


def test_policy_shadow_stage_still_forces_shadow_only():
    src = Path("opportunity/policy.py").read_text(encoding="utf-8")
    assert 'if sidecar_stage == StrategyStage.SHADOW:' in src
    assert 'policy_decision="SHADOW_ONLY"' in src


def test_brain_imports_os_for_sidecar_override():
    src = Path("strategy_router/brain.py").read_text(encoding="utf-8")
    assert "import os" in src
    assert 'os.getenv("SIDECAR_STAGE_OVERRIDE", "").strip()' in src


import ast

def test_brain_has_module_level_os_import_for_override():
    src = Path("strategy_router/brain.py").read_text(encoding="utf-8")
    tree = ast.parse(src)
    assert any(
        isinstance(node, ast.Import) and any(alias.name == "os" for alias in node.names)
        for node in tree.body
    )
    assert 'os.getenv("SIDECAR_STAGE_OVERRIDE", "").strip()' in src


def test_brain_has_strict_opportunity_layer_validation_mode():
    src = Path("strategy_router/brain.py").read_text(encoding="utf-8")
    assert 'OPPORTUNITY_LAYER_STRICT' in src
    assert 'opportunity layer strict mode: re-raising' in src


def test_brain_demotes_zero_size_paper_decisions():
    src = Path("strategy_router/brain.py").read_text(encoding="utf-8")
    assert 'if _opp.policy_decision in ("PAPER_SMALL", "PAPER_NORMAL") and _approved_size <= 0.0:' in src
    assert 'policy_decision="REJECT_ZERO_SIZE"' in src
    assert 'approved_size_usd=0.0' in src
