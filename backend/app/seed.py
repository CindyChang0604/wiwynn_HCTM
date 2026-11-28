"""Idempotent seed step, run by the ``migrate`` container after migrations.

Creates one Admin, one User and one Viewer test account (D-07). Existing
accounts are left untouched, so restarting never resets a changed password.
"""

import asyncio
import logging

from sqlalchemy import text

from app.auth.security import hash_password
from app.core.config import get_settings
from app.core.db import dispose_engine, get_sessionmaker
from app.core.logging import setup_logging

log = logging.getLogger("seed")


def seed_accounts() -> list[tuple[str, str, str, str]]:
    s = get_settings()
    if s.app_env.lower() == "production":
        return [(s.seed_admin_email, s.seed_admin_password, "admin", "Administrator")]
    return [
        (s.seed_admin_email, s.seed_admin_password, "admin", "Test Admin"),
        (s.seed_user_email, s.seed_user_password, "user", "Test User"),
        (s.seed_viewer_email, s.seed_viewer_password, "viewer", "Test Viewer"),
    ]


async def seed() -> None:
    async with get_sessionmaker()() as session:
        for email, password, role, name in seed_accounts():
            created = (
                await session.execute(
                    text("""INSERT INTO users (email, password_hash, display_name, role)
                            VALUES (:email, :ph, :name, :role)
                            ON CONFLICT ((lower(email))) DO NOTHING
                            RETURNING id"""),
                    {"email": email, "ph": hash_password(password), "name": name, "role": role},
                )
            ).first()
            log.info(
                "seed account %s (%s): %s", email, role, "created" if created else "already exists"
            )
        await session.commit()


async def main() -> None:
    setup_logging("seed")
    await seed()
    await dispose_engine()


if __name__ == "__main__":
    asyncio.run(main())
