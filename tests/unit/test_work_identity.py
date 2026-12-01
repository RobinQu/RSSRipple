"""Duplicate work identity equivalence used by dispatch-time dedup."""
from datetime import date

from app.models.movie import Movie
from app.models.series import TVSeries
from app.services.work_identity import (
    movie_work_roots,
    same_movie_work,
    same_series_work,
    series_work_roots,
    title_keys,
)


def _series(**overrides):
    base = dict(
        id="s1",
        title_cn="靠死亡游戏混饭吃。",
        title_en="死亡遊戯で飯を食う。",
        season_number=1,
        start_date=date(2026, 1, 1),
        aliases=None,
    )
    base.update(overrides)
    return TVSeries(**base)


def _movie(**overrides):
    base = dict(
        id="m1",
        title_cn="測試電影",
        title_en="Test Movie",
        release_date=date(2026, 5, 1),
        aliases=None,
    )
    base.update(overrides)
    return Movie(**base)


def test_title_keys_fold_traditional_and_simplified():
    traditional = _series(title_cn="靠死亡遊戲混飯吃。", title_en=None)
    simplified = _series(id="s2", title_cn="靠死亡游戏混饭吃。", title_en=None)

    assert title_keys(traditional) == title_keys(simplified)
    assert same_series_work(traditional, simplified)


def test_series_identity_isolated_by_season_and_year():
    first = _series()
    same_season = _series(id="s2")
    other_season = _series(id="s3", season_number=2)
    remake = _series(id="s4", start_date=date(2020, 1, 1))

    assert same_series_work(first, same_season)
    assert not same_series_work(first, other_season)
    assert not same_series_work(first, remake)


def test_missing_dates_are_not_conflicting_evidence():
    first = _series(start_date=None)
    second = _series(id="s2", start_date=None)

    assert same_series_work(first, second)


def test_series_roots_group_direct_duplicates():
    first = _series()
    second = _series(id="s2", title_cn="靠死亡游戏混饭吃。", title_en=None)
    unrelated = _series(id="s3", title_cn="另一部剧", title_en="Another Show")

    roots = series_work_roots([first, second, unrelated])

    assert roots[first.id] == roots[second.id]
    assert roots[unrelated.id] == unrelated.id


def test_series_roots_skip_year_conflicting_group():
    first = _series(id="a", start_date=date(2020, 1, 1), aliases=["Shared Alias"])
    bridge = _series(id="b", start_date=date(2021, 1, 1), aliases=["Shared Alias"])
    third = _series(
        id="c",
        title_cn="Bridge Only",
        title_en=None,
        start_date=date(2022, 1, 1),
        aliases=["Shared Alias"],
    )

    roots = series_work_roots([first, bridge, third])

    # A-B and B-C are individually within the guard, but the whole cluster
    # spans 2020..2022; the daily dedup skips such a group, and dispatch-time
    # identity must not fold it either.
    assert len({roots[first.id], roots[bridge.id], roots[third.id]}) == 3


def test_movie_identity_uses_title_and_year_guard():
    first = _movie()
    same = _movie(id="m2", title_cn="测试电影", title_en=None)
    remake = _movie(id="m3", title_cn="测试电影", release_date=date(2001, 1, 1))

    assert same_movie_work(first, same)
    assert not same_movie_work(first, remake)
    assert movie_work_roots([first, same, remake])[first.id] == movie_work_roots(
        [first, same, remake]
    )[same.id]


def test_single_work_roots_are_identity():
    work = _series()
    assert series_work_roots([work]) == {work.id: work.id}
    assert series_work_roots([]) == {}


def test_title_keys_handles_none_and_same_id_shortcuts():
    work = _series()
    movie = _movie()

    assert title_keys(None) == set()
    assert same_series_work(work, work)
    assert same_movie_work(movie, movie)
    assert not same_series_work(None, work)
    assert not same_movie_work(None, movie)


def test_different_titles_are_not_the_same_work():
    first = _series(title_cn="剧集A", title_en="Series A")
    second = _series(id="s2", title_cn="剧集B", title_en="Series B")
    third = _movie(title_cn="电影A", title_en="Movie A")
    fourth = _movie(id="m2", title_cn="电影B", title_en="Movie B")

    assert not same_series_work(first, second)
    assert not same_movie_work(third, fourth)


def test_series_roots_are_deterministic_regardless_of_input_order():
    first = _series(id="work-z")
    second = _series(id="work-a", title_cn="靠死亡游戏混饭吃。", title_en=None)

    roots = series_work_roots([first, second])

    assert roots[first.id] == "work-a"
    assert roots[second.id] == "work-a"
