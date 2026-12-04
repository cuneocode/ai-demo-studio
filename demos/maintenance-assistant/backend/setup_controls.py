"""Explicitly register this assistant's three reviewed hosted policies."""
import asyncio
import bootstrap  # noqa: F401
from assistant_setup import main

if __name__ == "__main__":
    asyncio.run(main())
