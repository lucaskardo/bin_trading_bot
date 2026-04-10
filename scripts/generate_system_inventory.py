#!/usr/bin/env python3
"""
Generate a system inventory of all Python modules in the repo.

Usage:
    python3 scripts/generate_system_inventory.py

Output: data/system_inventory.json

Classification (simple string-based, no AST graph):
    archived   — path contains "_legacy/" or "_archive/"
    deployed   — directly imported by any 1-hop import of main.py or dashboard/api.py
    untested   — no test file imports it
    unreachable — not imported by ANY other .py file in the repo
    dormant    — has imports AND has tests, but not deployed and not archived
"""

from __future__ import annotations

import json
import re
import sys
from datetime import datetime, timezone
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
OUTPUT_PATH = REPO_ROOT / "data" / "system_inventory.json"

EXCLUDE_DIRS = {".git", "__pycache__", "data", ".claude", ".pytest_tmp", "node_modules"}
ENTRY_POINTS = ["main.py", "dashboard/api.py"]


def _all_py_files() -> list[Path]:
    results = []
    for p in REPO_ROOT.rglob("*.py"):
        parts = set(p.relative_to(REPO_ROOT).parts)
        if parts & EXCLUDE_DIRS:
            continue
        results.append(p)
    return sorted(results)


def _module_name(path: Path) -> str:
    rel = path.relative_to(REPO_ROOT)
    parts = list(rel.parts)
    if parts[-1] == "__init__.py":
        parts = parts[:-1]
    else:
        parts[-1] = parts[-1][:-3]  # strip .py
    return ".".join(parts)


def _extract_imports(text: str) -> set[str]:
    """Return dotted module names referenced in import statements."""
    found = set()
    for m in re.finditer(r"^\s*(?:from|import)\s+([\w.]+)", text, re.MULTILINE):
        found.add(m.group(1))
    return found


def _imports_module(imports: set[str], module_dotted: str) -> bool:
    """Check if any import in `imports` references `module_dotted` or a parent package."""
    for imp in imports:
        if imp == module_dotted or module_dotted.startswith(imp + ".") or imp.startswith(module_dotted + "."):
            return True
    return False


def main() -> None:
    all_files = _all_py_files()

    # Build per-file import sets
    file_imports: dict[Path, set[str]] = {}
    file_text: dict[Path, str] = {}
    for f in all_files:
        try:
            text = f.read_text(errors="replace")
        except Exception:
            text = ""
        file_text[f] = text
        file_imports[f] = _extract_imports(text)

    # Collect 1-hop imports of entry points
    entry_imports: set[str] = set()
    for ep in ENTRY_POINTS:
        ep_path = REPO_ROOT / ep
        if ep_path.exists():
            entry_imports |= file_imports.get(ep_path, set())

    # For each module, find who imports it
    module_names: dict[Path, str] = {f: _module_name(f) for f in all_files}

    def importers_of(target_path: Path) -> list[str]:
        target_mod = module_names[target_path]
        result = []
        for f, imps in file_imports.items():
            if f == target_path:
                continue
            if _imports_module(imps, target_mod):
                result.append(str(f.relative_to(REPO_ROOT)))
        return result

    def test_files_for(target_path: Path) -> list[str]:
        target_mod = module_names[target_path]
        result = []
        for f, imps in file_imports.items():
            if not any(part == "tests" for part in f.parts):
                continue
            if _imports_module(imps, target_mod):
                result.append(str(f.relative_to(REPO_ROOT)))
        return result

    def is_deployed(target_path: Path) -> bool:
        target_mod = module_names[target_path]
        # Deployed if entry point directly imports it
        if _imports_module(entry_imports, target_mod):
            return True
        # Or if any file that an entry point directly imports, imports it
        for ep in ENTRY_POINTS:
            ep_path = REPO_ROOT / ep
            if not ep_path.exists():
                continue
            for ep_imp in file_imports.get(ep_path, set()):
                # Find files matching that import
                for f, mod in module_names.items():
                    if mod == ep_imp or ep_imp.startswith(mod):
                        if _imports_module(file_imports.get(f, set()), target_mod):
                            return True
        return False

    modules = []
    by_status: dict[str, int] = {
        "archived": 0,
        "deployed": 0,
        "untested": 0,
        "unreachable": 0,
        "dormant": 0,
    }

    for f in all_files:
        rel = str(f.relative_to(REPO_ROOT))
        line_count = len(file_text[f].splitlines())
        imps = importers_of(f)
        tests = test_files_for(f)

        # Classification (priority order)
        if "_legacy/" in rel or "_archive/" in rel:
            status = "archived"
        elif is_deployed(f):
            status = "deployed"
        elif not tests:
            status = "untested"
        elif not imps:
            status = "unreachable"
        else:
            status = "dormant"

        by_status[status] = by_status.get(status, 0) + 1
        modules.append({
            "path": rel,
            "status": status,
            "line_count": line_count,
            "test_files": tests,
            "imported_by": imps,
        })

    modules.sort(key=lambda m: (m["status"], m["path"]))

    result = {
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "summary": {
            "total_modules": len(modules),
            "by_status": by_status,
        },
        "modules": modules,
    }

    OUTPUT_PATH.parent.mkdir(parents=True, exist_ok=True)
    OUTPUT_PATH.write_text(json.dumps(result, indent=2))
    print(f"[inventory] wrote {len(modules)} modules → {OUTPUT_PATH}")
    print(f"[inventory] summary: {by_status}")


if __name__ == "__main__":
    main()
