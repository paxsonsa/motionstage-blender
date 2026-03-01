from __future__ import annotations

import importlib
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

module = importlib.import_module("motionstage_blender")
module.register()
module.unregister()
print("motionstage_blender register/unregister smoke test passed")
