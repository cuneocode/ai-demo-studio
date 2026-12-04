"""Resolve validation-package versions from the canonical toolbox manifest."""

from pathlib import Path

from scripts.lib.project_config import read_yaml


def package_pins(spec_file: Path) -> dict[str, str]:
    """Read exact Python distribution versions from toolbox.yaml."""
    document = read_yaml(spec_file)
    if not isinstance(document, dict):
        raise ValueError("toolbox specification must be an object")  # noqa: TRY004 - preserve parser ValueError API
    packages = document.get("spec", {}).get("pins", {}).get("packages")
    if not isinstance(packages, dict) or not packages:
        raise ValueError("validation package pins are incomplete")
    return {
        name: pin["version"]
        for name, pin in packages.items()
        if name != "python" and "version" in pin
    }
