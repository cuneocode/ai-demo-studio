"""Resolve a demo-owned profile inside its independent runtime process."""
import os
from demo_profile import profile


def setting(name, default=None):
    return os.getenv(profile["env_prefix"] + "_" + name, default)
