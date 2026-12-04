"""Load this package's isolated source or container runtime."""
import sys
from pathlib import Path
import truststore
from dotenv import load_dotenv

truststore.inject_into_ssl()
ROOT = next(p for p in Path(__file__).resolve().parents if (p / "config/studio-models.default.json").is_file())
load_dotenv(ROOT / ".env")
for folder in ["services/common", "services/llm", "services/assistants"]:
    sys.path.insert(0, str(ROOT / folder))
from demo_profile import profile
profile["package"] = str(Path(__file__).resolve().parent.parent)
