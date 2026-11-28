"""Idempotent seed step, run by the ``migrate`` container after migrations.

Creates one Admin, one User and one Viewer test account (D-07). Existing
accounts are left untouched, so restarting never resets a changed password.

Outside production it also creates three demo events owned by the test User,
so the site is not empty on first visit: one on sale now (with seats), one
opening in a few hours (with seats), and one draft without seats, ready for
importing ``samples/seats_small.csv`` (zones A, B, C). Only on the first
start, in the same run that creates the test User, and only if there are no
events yet: restarts never add them again, and deleted demos stay deleted.
Sale windows are relative to the first start, so they never go stale.
Performers are fictional; venues are real places.
"""

import asyncio
import logging
from datetime import timedelta

from sqlalchemy import text

from app.auth.security import hash_password
from app.core.config import get_settings
from app.core.db import dispose_engine, get_sessionmaker
from app.core.logging import setup_logging
from app.events.richtext import sanitize_description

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


# (zone_code, name, price, first row letter, rows, seats per row)
DEMO_EVENTS = [
    {
        "title": "霧島樂團《潮汐之間》2027 巡迴演唱會－台北站",
        "category": "concert",
        "venue": "臺北流行音樂中心 表演廳",
        "status": "published",
        "sale": (timedelta(days=-2), timedelta(days=30)),
        "zones": [
            ("VIP", "VIP 搖滾區", 4880, "A", 4, 25),
            ("A", "看台 A 區", 3680, "E", 8, 25),
            ("B", "看台 B 區", 2280, "M", 8, 25),
        ],
        "description": (
            "<p>睽違三年，霧島樂團帶著第四張錄音室專輯《潮汐之間》回到台北。舞台以"
            "「漲潮與退潮」為題，新歌與早期作品交錯演出，全長約 150 分鐘。</p>"
            "<h2>演出資訊</h2><ul>"
            "<li>演出前 60 分鐘開放入場</li>"
            "<li>全場皆為座位區，憑票對號入座</li>"
            "<li>演出全程禁止攝影、錄影與錄音</li></ul>"
            "<h2>購票須知</h2><ul>"
            "<li>每人每場限購 4 張</li>"
            "<li>選位後保留 10 分鐘，逾時未付款將自動釋出</li>"
            "<li>票價另加 5% 服務費</li></ul>"
        ),
    },
    {
        "title": "冬夜．布拉姆斯－北辰室內樂團 2027 新春音樂會",
        "category": "classical",
        "venue": "臺中國家歌劇院 中劇院",
        "status": "published",
        "sale": (timedelta(hours=3), timedelta(days=21)),
        "zones": [
            ("A", "一樓前區", 1800, "A", 5, 20),
            ("B", "一樓後區", 1200, "F", 8, 20),
            ("C", "二樓", 800, "N", 4, 20),
        ],
        "description": (
            "<p>北辰室內樂團以兩首浪漫派室內樂經典迎接新年，由團長暨鋼琴家領銜，"
            "與弦樂聲部共同演出。</p>"
            "<h2>曲目</h2><ul>"
            "<li>布拉姆斯：g 小調第一號鋼琴四重奏，作品 25</li>"
            "<li>德弗札克：F 大調第十二號弦樂四重奏「美國」，作品 96</li></ul>"
            "<h2>入場須知</h2><ul>"
            "<li>建議 7 歲以上觀眾入場</li>"
            "<li>演出開始後，遲到觀眾須待樂章間由前台人員引導入場</li></ul>"
        ),
    },
    {
        "title": "舞台劇《末班車之後》2027 加演場",
        "category": "theatre",
        "venue": "華山1914文化創意產業園區 烏梅劇院",
        "status": "draft",
        "sale": (timedelta(days=7), timedelta(days=35)),
        "zones": [
            ("A", "中央區", 1500, None, 0, 0),
            ("B", "左右側區", 1200, None, 0, 0),
            ("C", "後排區", 900, None, 0, 0),
        ],
        "description": (
            "<p>深夜十二點，最後一班捷運停在無人的月台。五個陌生人被迫一起等到天亮，"
            "各自藏著不能說的理由。去年首演場場完售，今年加演六場。</p>"
            "<h2>演出資訊</h2><ul>"
            "<li>演出長度約 110 分鐘，無中場休息</li>"
            "<li>劇中有閃光與巨大聲響，建議 12 歲以上觀眾觀賞</li></ul>"
        ),
    },
]


async def seed_demo_events(session, user_was_created: bool) -> int:
    """Create the demo events on the first start only. Returns how many."""
    s = get_settings()
    if s.app_env.lower() == "production" or not s.seed_demo_events or not user_was_created:
        return 0
    if (await session.execute(text("SELECT EXISTS (SELECT 1 FROM events)"))).scalar_one():
        return 0
    owner = (
        await session.execute(
            text("SELECT id FROM users WHERE lower(email) = lower(:e)"), {"e": s.seed_user_email}
        )
    ).scalar_one_or_none()
    if owner is None:
        return 0
    for ev in DEMO_EVENTS:
        start, end = ev["sale"]
        published = ev["status"] == "published"
        event_id = (
            await session.execute(
                text("""INSERT INTO events (owner_id, title, category, venue, sale_start_at,
                                            sale_end_at, status, published_at)
                        VALUES (:o, :t, :c, :v,
                                date_trunc('hour', now()) + CAST(:start AS interval),
                                date_trunc('hour', now()) + CAST(:end AS interval),
                                :st, CASE WHEN CAST(:pub AS boolean) THEN now() END)
                        RETURNING id"""),
                {"o": owner, "t": ev["title"], "c": ev["category"], "v": ev["venue"],
                 "start": start, "end": end, "st": ev["status"], "pub": published},
            )
        ).scalar_one()  # fmt: skip
        await session.execute(
            text("UPDATE events SET description = :d WHERE id = :id"),
            {"d": sanitize_description(ev["description"], event_id), "id": event_id},
        )
        for code, name, price, first_row, rows, per_row in ev["zones"]:
            zone_id = (
                await session.execute(
                    text("""INSERT INTO zones (event_id, zone_code, name, price)
                            VALUES (:e, :code, :name, :price) RETURNING id"""),
                    {"e": event_id, "code": code, "name": name, "price": price},
                )
            ).scalar_one()
            if rows:
                await session.execute(
                    text("""INSERT INTO seats (event_id, zone_id, zone_code, row_label, seat_number)
                            SELECT CAST(:e AS bigint), CAST(:z AS bigint), CAST(:code AS text),
                                   chr(ascii(CAST(:first AS text)) + r), n
                            FROM generate_series(0, CAST(:rows AS int) - 1) r,
                                 generate_series(1, CAST(:per_row AS int)) n"""),
                    {"e": event_id, "z": zone_id, "code": code, "first": first_row,
                     "rows": rows, "per_row": per_row},
                )  # fmt: skip
    return len(DEMO_EVENTS)


async def seed() -> None:
    async with get_sessionmaker()() as session:
        user_was_created = False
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
            user_was_created |= bool(created) and email == get_settings().seed_user_email
        made = await seed_demo_events(session, user_was_created)
        log.info("seed demo events: %s", f"{made} created" if made else "skipped")
        await session.commit()


async def main() -> None:
    setup_logging("seed")
    await seed()
    await dispose_engine()


if __name__ == "__main__":
    asyncio.run(main())
