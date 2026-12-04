"""Run one call per item with a fixed number of calls in flight.

verify_registry_digests (scripts/lib/registry_account.py) reads one manifest
per digest with it.
"""

from collections.abc import Callable, Iterable
from concurrent.futures import FIRST_COMPLETED, Future, ThreadPoolExecutor, wait
from typing import TypeVar

Item = TypeVar("Item")
Outcome = TypeVar("Outcome")


def bounded_results(
    function: Callable[[Item], Outcome], items: Iterable[Item], limit: int
) -> list[tuple[Item, Outcome]]:
    """Run function over items with at most limit calls submitted at once.

    A new call is submitted only when an earlier one finishes, so no more than
    limit calls are ever queued. The first failure is raised after the calls
    already running finish; no further calls are submitted.

    :param function: Call to run for each item.
    :param items: Items, read once.
    :param limit: Maximum calls submitted at the same time; at least 1.
    :returns: (item, result) pairs in completion order.
    :raises ValueError: limit is below 1.
    """
    if limit < 1:
        raise ValueError("bounded_results needs a limit of at least 1")
    results: list[tuple[Item, Outcome]] = []
    source = iter(items)
    with ThreadPoolExecutor(max_workers=limit) as pool:
        pending: dict[Future[Outcome], Item] = {}

        def submit_next() -> None:
            """Submit the next item, if one is left."""
            for item in source:
                pending[pool.submit(function, item)] = item
                return

        for _ in range(limit):
            submit_next()
        while pending:
            done, _ = wait(pending, return_when=FIRST_COMPLETED)
            for future in done:
                item = pending.pop(future)
                results.append((item, future.result()))
                submit_next()
    return results
