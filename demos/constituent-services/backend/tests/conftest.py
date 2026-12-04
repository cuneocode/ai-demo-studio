"""Keep module-level API initialization away from the engineer's saved data."""
import os
from tempfile import TemporaryDirectory

_data = TemporaryDirectory(prefix="studio-constituent-tests-")
_previous = os.environ.get("CONSTITUENT_DATA_DIR")
os.environ["CONSTITUENT_DATA_DIR"] = _data.name


def pytest_unconfigure(config):
    if _previous is None:
        os.environ.pop("CONSTITUENT_DATA_DIR", None)
    else:
        os.environ["CONSTITUENT_DATA_DIR"] = _previous
    _data.cleanup()
