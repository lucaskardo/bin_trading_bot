from __future__ import annotations
import sys
import pytest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
ROOT_STR = str(ROOT)
if ROOT_STR not in sys.path:
    sys.path.insert(0, ROOT_STR)

# Enable testing mode so get_experiment_connection blocks production DB access.
import state.db as _state_db
_state_db._TESTING_MODE = True
