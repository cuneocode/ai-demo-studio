"""Provide the Studio CI commands with ordered, caller-facing help.

Author Mustafa Bayramov
mbayramo@cisco.com
spyroot@gmail.com
"""

from argparse import ArgumentParser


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
