from __future__ import annotations

from pathlib import Path

from parcel_tracker.db.migrations import get_connection, init_schema
from parcel_tracker.db.models import Parcel, TrackingEvent
from parcel_tracker.db.notification_repository import NotificationRepository
from parcel_tracker.db.repository import ParcelRepository, UserRepository

VICTIM, OTHER = 2002, 3003


async def _counts(db: str, user_id: int) -> dict[str, int]:
    out = {}
    async with get_connection(db) as conn:
        for t in (
            "parcels",
            "tracking_history",
            "user_notification_prefs",
            "notification_cooldown_log",
            "allowed_users",
        ):
            cur = await conn.execute(f"SELECT COUNT(*) FROM {t} WHERE user_id = ?", (user_id,))  # noqa: S608
            out[t] = (await cur.fetchone())[0]
    return out


async def test_remove_user_erases_all_personal_data(tmp_path: Path) -> None:
    db = str(tmp_path / "bot.db")
    await init_schema(db)
    users, repo, prefs = UserRepository(db), ParcelRepository(db), NotificationRepository(db)
    for uid in (VICTIM, OTHER):
        await users.add_user(user_id=uid, added_by=1)
        await repo.create(Parcel(tracking_number="RR123456789DE", user_id=uid, name="Home"))
        await repo.add_events_dedup(
            "RR123456789DE",
            [TrackingEvent(time="t", description="d", location="Via X 1")],
            user_id=uid,
        )
        await prefs.set_pref(user_id=uid, status_value="Delivered", enabled=False)
        await prefs.upsert_cooldown(uid, "RR123456789DE", "Delivered")

    assert await users.remove_user(VICTIM) is True
    assert set((await _counts(db, VICTIM)).values()) == {0}
    assert set((await _counts(db, OTHER)).values()) == {1}


async def test_erasure_and_delete_clean_tracker_health_and_prevent_cooldown_orphan(
    tmp_path: Path,
) -> None:
    from parcel_tracker.db.health_repository import HealthRepository

    db = str(tmp_path / "bot.db")
    await init_schema(db)
    users = UserRepository(db)
    repo = ParcelRepository(db)
    prefs = NotificationRepository(db)
    health = HealthRepository(db)

    await users.add_user(user_id=VICTIM, added_by=1, username="victim_handle")
    await repo.create(Parcel(tracking_number="ONLY_VICTIM", user_id=VICTIM))
    await repo.create(Parcel(tracking_number="SHARED_CODE", user_id=VICTIM))
    await repo.create(Parcel(tracking_number="SHARED_CODE", user_id=OTHER))
    await health.record_failure("dhl", "ONLY_VICTIM")
    await health.record_failure("dhl", "SHARED_CODE")

    await users.erase_user_data(VICTIM)
    # ONLY_VICTIM health row must be deleted; SHARED_CODE (still active for OTHER) stays.
    assert await health.get_state("dhl", "ONLY_VICTIM") is None
    assert await health.get_state("dhl", "SHARED_CODE") is not None

    # allowed_users.username must be cleared on erase_user_data.
    async with get_connection(db) as conn:
        cur = await conn.execute(
            "SELECT username, language FROM allowed_users WHERE user_id = ?", (VICTIM,)
        )
        row = await cur.fetchone()
    assert row is not None and row["username"] is None and row["language"] == "en"

    # Any orphan cooldown row left behind is cleaned up by purge_inactive_older_than.
    await prefs.upsert_cooldown(VICTIM, "ONLY_VICTIM", "InTransit")
    await repo.purge_inactive_older_than(days=1)
    assert await prefs.get_last_sent(VICTIM, "ONLY_VICTIM", "InTransit") is None

    # delete_for_user on OTHER's remaining parcel also cleans SHARED_CODE from tracker_health.
    assert await repo.delete_for_user("SHARED_CODE", user_id=OTHER) is True
    assert await health.get_state("dhl", "SHARED_CODE") is None

    # Orphan tracking_history owned by deleted/purged user must be removed even if shared code exists elsewhere.
    await repo.create(Parcel(tracking_number="ORPHAN_SHARED", user_id=VICTIM))
    await repo.create(Parcel(tracking_number="ORPHAN_SHARED", user_id=OTHER))
    async with get_connection(db) as conn:
        await conn.execute(
            "INSERT INTO tracking_history (tracking_number, user_id, event_time, event_description) "
            "VALUES ('ORPHAN_SHARED', ?, '2026-01-01', 'Victim scan')",
            (VICTIM,),
        )
        await conn.execute(
            "INSERT INTO tracking_history (tracking_number, user_id, event_time, event_description) "
            "VALUES ('ORPHAN_SHARED', ?, '2026-01-02', 'Other scan')",
            (OTHER,),
        )
        await conn.execute(
            "DELETE FROM parcels WHERE user_id = ? AND tracking_number = 'ORPHAN_SHARED'",
            (VICTIM,),
        )
        await conn.commit()
    await repo.purge_inactive_older_than(days=1)
    assert await repo.get_history("ORPHAN_SHARED", user_id=VICTIM) == []
    assert len(await repo.get_history("ORPHAN_SHARED", user_id=OTHER)) == 1
