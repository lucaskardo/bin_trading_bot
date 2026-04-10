#!/usr/bin/env python3
"""Audit parameter coverage: which params are tested/swept/documented."""
import dataclasses
import subprocess
import sys
import os

sys.path.insert(0, os.path.dirname(os.path.dirname(__file__)))

from shared.params import Params

SWEEP_FILE = "scripts/autoresearch.py"
TEST_DIR = "tests/"
DOCS_DIR = "docs/"


def check_in_file(param_name, filepath):
    try:
        content = open(filepath).read()
        return param_name in content
    except FileNotFoundError:
        return False


def check_in_dir(param_name, dirpath):
    for root, _, files in os.walk(dirpath):
        for f in files:
            if f.endswith(('.py', '.md')):
                if check_in_file(param_name, os.path.join(root, f)):
                    return True
    return False


def main():
    fields = dataclasses.fields(Params)
    in_sweep = check_in_file  # reuse for single file

    results = {"COVERED": [], "PARTIAL": [], "UNTESTED": []}

    for field in fields:
        name = field.name
        has_sweep = check_in_file(name, SWEEP_FILE)
        has_test = check_in_dir(name, TEST_DIR)
        has_doc = check_in_dir(name, DOCS_DIR)

        if has_sweep and (has_test or has_doc):
            results["COVERED"].append(name)
        elif has_sweep or has_test or has_doc:
            results["PARTIAL"].append(name)
        else:
            results["UNTESTED"].append(name)

    for status, params in results.items():
        print(f"\n{status} ({len(params)}):")
        for p in params:
            print(f"  {p}")

    print(f"\nTotal: {len(fields)} params")
    print(f"  COVERED: {len(results['COVERED'])}")
    print(f"  PARTIAL: {len(results['PARTIAL'])}")
    print(f"  UNTESTED: {len(results['UNTESTED'])}")


if __name__ == "__main__":
    main()
