import os
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
DATA = tempfile.TemporaryDirectory(prefix="studio-assistant-tests-")
os.environ["INTAKE_DATA_DIR"] = DATA.name
sys.path.insert(0, str(ROOT / "demos/patient-access/backend"))
import bootstrap  # noqa: F401,E402
