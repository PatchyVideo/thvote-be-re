"""Keep absent years distinct from a real zero or an unknown legacy ratio."""

from datetime import datetime, timezone

from src.api.graphql.resolvers.result_compat import _ranking_entry_from_dict
from src.apps.result.compute import compute_ranking
from src.apps.result.whitelist import Whitelist, WhitelistEntry

VS = datetime(2026, 1, 1, tzinfo=timezone.utc)


def _wl() -> Whitelist:
    return Whitelist([
        WhitelistEntry(1, 1, "id_a", "角色甲", "", "", "旧作", None, None, 0),
    ])


def test_ranking_entry_historical_fields_are_sentinel_not_zero() -> None:
    votes = [("u1", VS, [{"id": "id_a", "first": True, "reason": None}])]
    ranking, _ = compute_ranking(votes, _wl(), {}, VS, 1)
    entry = _ranking_entry_from_dict(ranking[0])

    assert entry.display_rank_last_1 == entry.display_rank_last_2 == -1
    assert entry.rank_last_1 == -1
    assert entry.rank_last_2 == -1
    assert entry.vote_count_last_1 == -1
    assert entry.vote_count_last_2 == -1
    assert entry.first_vote_count_last_1 == -1
    assert entry.first_vote_count_last_2 == -1
    assert entry.first_vote_percentage_last_1 == -1.0
    assert entry.first_vote_percentage_last_2 == -1.0
    assert entry.vote_percentage_last_1 == -1.0
    assert entry.vote_percentage_last_2 == -1.0

    ranking[0]["last2"] = {
        "rank": 236, "display_rank": 222, "vote_count": 0, "first_vote_count": 0,
        "vote_percentage": None, "first_vote_percentage": 0.0,
    }
    entry = _ranking_entry_from_dict(ranking[0])
    assert (entry.rank_last_1, entry.rank_last_2, entry.display_rank_last_2) == (-1, 236, 222)
    assert entry.vote_count_last_2 == entry.first_vote_count_last_2 == 0
    assert entry.vote_percentage_last_2 == -1.0
    assert entry.first_vote_percentage_last_2 == 0.0
