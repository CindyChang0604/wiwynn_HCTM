"""Idempotent seed step, run once by the ``migrate`` container after migrations.

Phase 2 adds the Admin / User / Viewer test accounts here (D-07).
"""

import asyncio
import logging

from app.core.logging import setup_logging

log = logging.getLogger("seed")


async def main() -> None:
    setup_logging("seed")
    log.info("seed: nothing to seed yet")


if __name__ == "__main__":
    asyncio.run(main())
