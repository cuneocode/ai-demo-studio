"""Provide shared Studio CI input handling and caller-facing help.

Author Mustafa Bayramov
mbayramo@cisco.com
spyroot@gmail.com
"""

from argparse import ArgumentParser
from collections.abc import Mapping
from pathlib import Path


def required_env(environment: Mapping[str, str], key: str) -> str:
    """Require a nonempty input from the CI environment.

    :param environment: Environment provided by the CI job.
    :param key: Required CI variable name.
    :returns: The original nonempty value.
    :raises ValueError: The input is absent or empty.
    """
    value = environment.get(key)
    if value is None or not value.strip():
        raise ValueError(f"Required CI input is missing: {key}")
    return value


def required_file(environment: Mapping[str, str], key: str) -> Path:
    """Require a nonempty CI file without exposing its environment value.

    :param environment: Environment provided by the CI job.
    :param key: Name of the CI file variable.
    :returns: Path to a nonempty regular file.
    :raises ValueError: The variable is missing or does not name a usable file.
    """
    path = Path(required_env(environment, key))
    try:
        nonempty = path.is_file() and path.stat().st_size > 0
    except (OSError, ValueError):
        nonempty = False
    if not nonempty:
        raise ValueError(f"{key} must name a nonempty file")
    return path


class StudioParser(ArgumentParser):
    """Present explicit argument and output contracts for a CI entrypoint."""

    def __init__(
        self,
        *,
        summary: str,
        purpose: str,
        example: str,
        options: str,
        output: str,
        usage: str,
    ) -> None:
        """Build help from independently named command contract fields.

        :param summary: Short purpose of the command.
        :param purpose: Reason to use the example.
        :param example: Example command invocation.
        :param options: Accepted positional arguments and options.
        :param output: Result format and error channel.
        :param usage: Complete command syntax.
        """
        super().__init__(description=summary, usage=usage)
        self._studio_help = (
            f"{summary}\n\n"
            f"Examples:\n  # {purpose}\n  {example}\n\n"
            f"Options:\n{options}\n  -h, --help  Show this message.\n\n"
            f"Output modes:\n  {output}\n\nUsage:\n  {usage}\n"
        )

    def format_help(self) -> str:
        """Render the explicit help provided by the entrypoint.

        :returns: Ordered help sections for the caller.
        """
        return self._studio_help
