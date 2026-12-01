"""Portable cold-creation claims for auto collection rows."""
from unittest.mock import AsyncMock

from sqlalchemy import func, select

from app.models.series import TVSeries
from app.models.work_collection import WorkCollection
from app.models.work_creation_claim import WorkCreationClaim
from app.services import metadata_service
from app.services.work_creation_claim import (
    claim_work_creation,
    collection_claim_key,
    get_work_creation_claim,
)


def _series_data(external_id: str = "bangumi:510753") -> dict:
    return {
        "title_cn": "靠死亡游戏混饭吃。",
        "title_en": "死亡遊戯で飯を食う。",
        "original_title": "死亡遊戯で飯を食う。",
        "content_type": "tv",
        "external_source": "bangumi",
        "external_id": external_id,
        "number_of_episodes": 11,
    }


async def test_claim_insert_is_unique(db_session):
    key = collection_claim_key("靠死亡游戏混饭吃。")
    assert key is not None

    assert await claim_work_creation(
        db_session, claim_key=key, work_type="collection", work_id="first"
    )
    assert not await claim_work_creation(
        db_session, claim_key=key, work_type="collection", work_id="second"
    )

    claim = await get_work_creation_claim(db_session, key)
    assert claim is not None and claim.work_id == "first"


async def test_get_or_create_reuses_committed_claim(db_session, monkeypatch):
    collection = WorkCollection(
        id="claimed-collection",
        title_cn="靠死亡游戏混饭吃。",
        external_source="series_group",
    )
    db_session.add(collection)
    await db_session.flush()
    key = collection_claim_key(collection.title_cn)
    assert key is not None
    assert await claim_work_creation(
        db_session,
        claim_key=key,
        work_type="collection",
        work_id=collection.id,
    )

    monkeypatch.setattr(
        metadata_service, "_find_existing_series_collection", AsyncMock(return_value=None)
    )
    found, created = await metadata_service._get_or_create_series_collection(
        db_session, _series_data()
    )

    assert created is False
    assert found.id == collection.id


async def test_stale_claim_is_released_and_replaced(db_session, monkeypatch):
    key = collection_claim_key("靠死亡游戏混饭吃。")
    assert key is not None
    db_session.add(
        WorkCreationClaim(
            claim_key=key,
            work_type="collection",
            work_id="deleted-collection",
        )
    )
    await db_session.flush()

    monkeypatch.setattr(
        metadata_service, "_find_existing_series_collection", AsyncMock(return_value=None)
    )
    collection, created = await metadata_service._get_or_create_series_collection(
        db_session, _series_data()
    )

    assert created is True
    claim = await get_work_creation_claim(db_session, key)
    assert claim is not None and claim.work_id == collection.id


async def test_sequential_upsert_converges_on_one_collection_and_work(db_session):
    first = await metadata_service.create_or_update_series_from_external(
        db_session, _series_data(), season_hint=1
    )
    second = await metadata_service.create_or_update_series_from_external(
        db_session, _series_data(), season_hint=1
    )

    assert first is not None and second is not None
    assert first.id == second.id
    assert int((await db_session.execute(
        select(func.count()).select_from(TVSeries)
    )).scalar_one()) == 1
    assert int((await db_session.execute(
        select(func.count()).select_from(WorkCollection)
    )).scalar_one()) == 1


async def test_remove_collection_releases_claim(db_session):
    from app.models.work_creation_claim import WorkCreationClaim
    from app.services.collection_lifecycle import remove_collection

    collection = WorkCollection(
        id="claim-removal-collection",
        title_cn="待删除合集",
        external_source="series_group",
    )
    db_session.add(collection)
    await db_session.flush()
    key = collection_claim_key(collection.title_cn)
    assert key is not None
    assert await claim_work_creation(
        db_session,
        claim_key=key,
        work_type="collection",
        work_id=collection.id,
    )

    await remove_collection(db_session, collection)

    assert await get_work_creation_claim(db_session, key) is None
    assert int((await db_session.execute(
        select(func.count()).select_from(WorkCreationClaim)
    )).scalar_one()) == 0


async def test_claimless_title_keeps_legacy_creation_path(db_session):
    collection, created = await metadata_service._get_or_create_series_collection(
        db_session,
        {
            "content_type": "tv",
            "external_source": "llm_search",
            "external_id": "llm_search:no-title",
        },
    )

    assert created is True
    assert collection.title_cn == "未命名系列"
    assert int((await db_session.execute(
        select(func.count()).select_from(WorkCreationClaim)
    )).scalar_one()) == 0


async def test_claim_churn_falls_back_to_claimless_creation(db_session, monkeypatch):
    monkeypatch.setattr(
        metadata_service, "_find_existing_series_collection", AsyncMock(return_value=None)
    )
    monkeypatch.setattr(
        metadata_service, "claim_work_creation", AsyncMock(return_value=False)
    )
    monkeypatch.setattr(
        metadata_service, "get_work_creation_claim", AsyncMock(return_value=None)
    )

    collection, created = await metadata_service._get_or_create_series_collection(
        db_session, _series_data()
    )

    assert created is True
    assert collection.title_cn == "靠死亡游戏混饭吃。"
    assert int((await db_session.execute(
        select(func.count()).select_from(WorkCreationClaim)
    )).scalar_one()) == 0


async def test_claim_reuses_collection_through_alias_match(db_session, monkeypatch):
    collection = WorkCollection(
        id="alias-claimed-collection",
        title_cn="Renamed Collection",
        aliases=["靠死亡游戏混饭吃。"],
        external_source="series_group",
    )
    db_session.add(collection)
    await db_session.flush()
    key = collection_claim_key("靠死亡游戏混饭吃。")
    assert key is not None
    assert await claim_work_creation(
        db_session, claim_key=key, work_type="collection", work_id=collection.id
    )
    monkeypatch.setattr(
        metadata_service, "_find_existing_series_collection", AsyncMock(return_value=None)
    )

    found, created = await metadata_service._get_or_create_series_collection(
        db_session, _series_data()
    )

    assert created is False
    assert found.id == collection.id


async def test_release_work_creation_claims_empty_is_noop(db_session):
    from app.services.work_creation_claim import release_work_creation_claims

    assert await release_work_creation_claims(db_session, []) == 0


async def test_find_existing_collection_uses_series_level_identity_bag(db_session):
    from app.models.work_external_id import WorkExternalId

    collection = WorkCollection(
        id="bag-collection",
        title_cn="Identity Collection",
        external_source="series_group",
    )
    db_session.add(collection)
    await db_session.flush()
    db_session.add(WorkExternalId(
        work_type="collection",
        work_id=collection.id,
        source="wikipedia",
        external_id="wikipedia:zh:12345",
    ))
    await db_session.flush()

    found = await metadata_service._find_existing_series_collection(
        db_session,
        {
            "content_type": "tv",
            "external_source": "wikipedia",
            "external_id": "wikipedia:zh:12345",
            "title_cn": "Different Title",
        },
    )

    assert found is not None and found.id == collection.id


async def test_claim_recheck_reuses_unclaimed_collection(db_session, monkeypatch):
    collection = WorkCollection(
        id="late-unclaimed-collection",
        title_cn="靠死亡游戏混饭吃。",
        external_source="series_group",
    )
    db_session.add(collection)
    await db_session.flush()
    monkeypatch.setattr(
        metadata_service,
        "_find_existing_series_collection",
        AsyncMock(side_effect=[None, collection]),
    )

    found, created = await metadata_service._get_or_create_series_collection(
        db_session, _series_data()
    )

    assert created is False
    assert found.id == collection.id
    assert await get_work_creation_claim(
        db_session, collection_claim_key(collection.title_cn)
    ) is None


def test_collection_claim_key_ignores_empty_titles():
    assert collection_claim_key("") is None
    assert collection_claim_key(None) is None
