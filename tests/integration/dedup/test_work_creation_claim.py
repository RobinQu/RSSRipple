"""Concurrent cold creation converges on one collection/work (both backends)."""
import asyncio

from sqlalchemy import func, select

from app.database import retry_on_lock
from app.models.series import TVSeries
from app.models.work_collection import WorkCollection
from app.services import metadata_service
from tests.integration.dedup.conftest import dedup_postgres as dedup_postgres
from tests.integration.dedup.conftest import dedup_turso as dedup_turso

_DATA = {
    "title_cn": "靠死亡游戏混饭吃。",
    "title_en": "死亡遊戯で飯を食う。",
    "original_title": "死亡遊戯で飯を食う。",
    "content_type": "tv",
    "external_source": "bangumi",
    "external_id": "bangumi:510753",
    "number_of_episodes": 11,
}


async def _check(pair, monkeypatch):
    _, factory = pair
    arrived = 0
    ready = asyncio.Event()
    gate = asyncio.Lock()
    original = metadata_service._find_existing_series_collection

    async def force_miss(db, data):
        # Both metadata workers must miss before either creates. Later calls
        # (claim re-check) also stay on the claim path.
        nonlocal arrived
        async with gate:
            arrived += 1
            if arrived >= 2:
                ready.set()
        await ready.wait()

    monkeypatch.setattr(
        metadata_service, "_find_existing_series_collection", force_miss
    )

    async def upsert():
        async def attempt():
            async with factory() as db:
                result = await metadata_service.create_or_update_series_from_external(
                    db, dict(_DATA), season_hint=1
                )
                await db.commit()
                return result

        return await retry_on_lock(attempt)

    try:
        results = await asyncio.wait_for(
            asyncio.gather(upsert(), upsert()), timeout=30
        )
    finally:
        monkeypatch.setattr(
            metadata_service, "_find_existing_series_collection", original
        )

    assert all(result is not None for result in results), results
    assert results[0].id == results[1].id

    async with factory() as db:
        series_count = int((await db.execute(
            select(func.count()).select_from(TVSeries)
        )).scalar_one())
        collection_count = int((await db.execute(
            select(func.count()).select_from(WorkCollection)
        )).scalar_one())
    assert series_count == 1
    assert collection_count == 1


async def test_concurrent_cold_creation_postgres(dedup_postgres, monkeypatch):
    await _check(dedup_postgres, monkeypatch)


async def test_concurrent_cold_creation_turso(dedup_turso, monkeypatch):
    await _check(dedup_turso, monkeypatch)
