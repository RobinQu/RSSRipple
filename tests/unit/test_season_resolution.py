"""Deterministic per-season resolution tests."""

from __future__ import annotations

from types import SimpleNamespace

from app.models.file_resource import FileResource
from app.models.series import TVSeries
from app.models.work_collection import WorkCollection
from app.services.metadata_episode_reconcile import work_verified_season
from app.services.season_resolution import (
    collection_season_decision,
    resolve_collection_resource,
    resolve_linked_series_season,
    try_assign_collection_season,
)


def _member(season: int, *, episodes: int | None = 12, title: str = "Show") -> TVSeries:
    return TVSeries(
        id=f"work-s{season}",
        title_cn=title,
        title_en=title,
        original_title=title,
        season_number=season,
        number_of_episodes=episodes,
        collection_id="collection-1",
    )


def _resource(**overrides):
    values = dict(
        id="resource-1",
        collection_id="collection-1",
        series_id=None,
        episode=1,
        season=None,
        absolute_episode=None,
        title_raw="Show - 01",
        search_title="Show",
        title_cn=None,
        title_en=None,
        is_batch=False,
        episode_confidence="ambiguous",
    )
    values.update(overrides)
    return SimpleNamespace(**values)


class TestPureSeasonDecision:
    def test_explicit_title_marker_wins(self):
        decision = collection_season_decision(
            _resource(title_raw="Show S02E05"),
            [_member(1), _member(2)],
        )
        assert decision.season == 2
        assert decision.confidence == "explicit"
        assert decision.member is not None

    def test_single_collection_member_defaults(self):
        decision = collection_season_decision(
            _resource(episode=4),
            [_member(1)],
        )
        assert decision.season == 1
        assert decision.confidence == "collection_single"

    def test_single_high_season_member_is_suspect_without_evidence(self):
        decision = collection_season_decision(
            _resource(episode=4),
            [_member(9, episodes=11, title="Toaru Anbu no Item")],
        )
        assert decision.season is None
        assert decision.confidence == "suspect"

    def test_unique_episode_range(self):
        decision = collection_season_decision(
            _resource(episode=10),
            [_member(1, episodes=6), _member(2, episodes=20)],
        )
        assert decision.season == 2
        assert decision.confidence == "episode_range"

    def test_episode_fits_multiple_seasons_is_ambiguous(self):
        decision = collection_season_decision(
            _resource(episode=8),
            [_member(1, episodes=12), _member(2, episodes=12)],
        )
        assert decision.season is None
        assert decision.confidence == "ambiguous"

    def test_conflicting_explicit_markers_are_ambiguous(self):
        decision = collection_season_decision(
            _resource(title_raw="Show S02E05", search_title="Show Season 3"),
            [_member(2), _member(3)],
        )
        assert decision.season is None
        assert decision.confidence == "ambiguous"

    def test_post_split_work_identity_trusts_season_one(self):
        work = SimpleNamespace(
            season_number=1,
            collection_id="collection-1",
            number_of_episodes=12,
            seasons=None,
            number_of_seasons=None,
            external_source="tmdb",
            external_id="tmdb:1",
            manually_edited_fields=None,
        )
        assert work_verified_season(work) == 1


class TestDbSeasonDecision:
    async def _collection(self, db_session, *, seasons=(1,)):
        collection = WorkCollection(id="collection-1", title_cn="Show")
        db_session.add(collection)
        members = []
        for season in seasons:
            member = TVSeries(
                id=f"work-s{season}",
                title_cn="Show",
                title_en="Show",
                original_title="Show",
                season_number=season,
                number_of_episodes=12,
                collection_id=collection.id,
            )
            db_session.add(member)
            members.append(member)
        await db_session.commit()
        return collection, members

    async def test_collection_resource_links_to_single_member(
        self, db_session, sample_channel
    ):
        collection, members = await self._collection(db_session)
        resource = FileResource(
            id="resource-1",
            channel_id=sample_channel.id,
            guid="g1",
            title_raw="Show - 04",
            search_title="Show",
            episode=4,
            collection_id=collection.id,
            torrent_url="magnet:?xt=urn:btih:synthetic",
        )
        db_session.add(resource)
        await db_session.commit()

        decision = await resolve_collection_resource(db_session, resource, collection)
        assert decision.season == 1
        assert decision.member.id == members[0].id

        assert await try_assign_collection_season(db_session, resource, collection)
        assert resource.series_id == members[0].id
        assert resource.season == 1
        assert resource.episode_confidence == "raw"

    async def test_sibling_vote_resolves_ambiguous_episode(
        self, db_session, sample_channel
    ):
        collection, members = await self._collection(db_session, seasons=(1, 2))
        sibling = FileResource(
            id="sibling",
            channel_id=sample_channel.id,
            guid="g-sibling",
            title_raw="Show - 08",
            search_title="Show",
            episode=8,
            season=1,
            series_id=members[0].id,
            collection_id=collection.id,
            episode_confidence="manual",
            torrent_url="magnet:?xt=urn:btih:sibling",
        )
        resource = FileResource(
            id="resource-2",
            channel_id=sample_channel.id,
            guid="g2",
            title_raw="Show - 08",
            search_title="Show",
            episode=8,
            collection_id=collection.id,
            torrent_url="magnet:?xt=urn:btih:synthetic2",
        )
        db_session.add_all([sibling, resource])
        await db_session.commit()

        decision = await resolve_collection_resource(db_session, resource, collection)
        assert decision.season == 1
        assert decision.confidence == "sibling"

    async def test_suspect_single_high_season_is_not_assigned(
        self, db_session, sample_channel
    ):
        collection, _members = await self._collection(db_session, seasons=(9,))
        resource = FileResource(
            id="resource-3",
            channel_id=sample_channel.id,
            guid="g3",
            title_raw="Toaru Anbu no Item - 04",
            search_title="Toaru Anbu no Item",
            episode=4,
            collection_id=collection.id,
            torrent_url="magnet:?xt=urn:btih:synthetic3",
        )
        db_session.add(resource)
        await db_session.commit()

        decision = await resolve_collection_resource(db_session, resource, collection)
        assert decision.season is None
        assert decision.confidence == "suspect"
        assert not await try_assign_collection_season(db_session, resource, collection)
        assert resource.series_id is None

    async def test_linked_work_uses_collection_member(self, db_session, sample_channel):
        collection, members = await self._collection(db_session)
        resource = FileResource(
            id="resource-4",
            channel_id=sample_channel.id,
            guid="g4",
            title_raw="Show - 05",
            search_title="Show",
            episode=5,
            series_id=members[0].id,
            collection_id=collection.id,
            torrent_url="magnet:?xt=urn:btih:synthetic4",
        )
        db_session.add(resource)
        await db_session.commit()

        decision = await resolve_linked_series_season(
            db_session, resource, members[0]
        )
        assert decision.season == 1
        assert decision.confidence == "collection_single"


class TestAdditionalSeasonEvidence:
    def test_file_path_season_marker(self):
        decision = collection_season_decision(
            _resource(title_raw="Show - 01"),
            [_member(1), _member(2)],
            file_paths=["Show/Season 2/Show - 01.mkv"],
        )
        assert decision.season == 2
        assert decision.confidence == "explicit"

    def test_external_season_list(self):
        decision = collection_season_decision(
            _resource(title_raw="Show - 01", episode=5),
            [_member(1), _member(2)],
            entity={"seasons": [{"season_number": 2, "episode_count": 12}]},
        )
        assert decision.season == 2
        assert decision.confidence == "external"

    def test_absolute_episode_is_located(self):
        decision = collection_season_decision(
            _resource(episode=None, absolute_episode=15),
            [_member(1), _member(2)],
        )
        assert decision.season == 2
        assert decision.episode == 3
        assert decision.confidence == "absolute_episode"

    def test_multi_member_high_season_is_not_suspect(self):
        decision = collection_season_decision(
            _resource(episode=5),
            [_member(1), _member(9, episodes=11)],
        )
        # The episode fits both members, so the result stays ambiguous; the
        # high season itself is not marked suspect just because it is high.
        assert decision.season is None
        assert decision.confidence == "ambiguous"

    async def test_work_identity_without_collection(self):
        work = TVSeries(
            id="work-1",
            title_cn="Show",
            season_number=3,
            number_of_episodes=12,
            external_id="tmdb:1#s3",
        )
        resource = _resource(series_id=work.id, collection_id=None, season=None)
        decision = await resolve_linked_series_season(None, resource, work)
        assert decision.season == 3
        assert decision.confidence == "work_identity"

    async def test_existing_season_fast_path(self):
        work = TVSeries(
            id="work-1",
            title_cn="Show",
            season_number=1,
            number_of_episodes=12,
        )
        resource = _resource(season=2, collection_id=None)
        decision = await resolve_linked_series_season(None, resource, work)
        assert decision.season == 2
        assert decision.confidence == "existing"
