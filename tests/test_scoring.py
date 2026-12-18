"""Offline tests for the fantasy scoring engine (no network: HTTP is mocked)."""
from __future__ import annotations

import re
from urllib.parse import urlparse

import httpx
import pytest
from pydantic import ValidationError

from gmbench.season import scoring as sc
from gmbench.season.scoring import (
    GameLine,
    PlayerTotal,
    fantasy_points,
    fetch_game_lines,
    reconcile,
)

LEAGUE = {"skater": {"goal": 1, "assist": 1}, "goalie": {"win": 2, "otl": 1, "shutout": 2}}
PLAYOFF_POOL_2026 = {"skater": {"goal": 1, "assist": 1}, "goalie": {"win": 1, "shutout": 2}}


def skater(**stats) -> GameLine:
    return GameLine(game_date="2026-10-08", game_id=2026020001, player_id=8478402, team="EDM", group="skater", **stats)


def goalie(**stats) -> GameLine:
    return GameLine(game_date="2026-10-08", game_id=2026020001, player_id=8476883, team="TBL", group="goalie", **stats)


def test_league_yaml_scoring_is_what_these_tests_assume():
    assert sc.league_scoring() == LEAGUE


# --- fantasy_points ------------------------------------------------------------


@pytest.mark.parametrize(("goals", "assists", "expected"), [(1, 0, 1), (0, 1, 1), (2, 1, 3), (3, 2, 5)])
def test_skater_goals_and_assists(goals, assists, expected):
    assert fantasy_points(skater(goals=goals, assists=assists), LEAGUE) == expected


@pytest.mark.parametrize(
    ("decision", "expected"),
    [
        ({"win": 1}, 2),
        ({"win": 1, "shutout": 1}, 4),  # e.g. Vasilevskiy's 1-0 OT win on 2026-05-01
        ({"otl": 1}, 1),
        ({"loss": 1}, 0),
    ],
)
def test_goalie_wins_otl_and_shutouts(decision, expected):
    assert fantasy_points(goalie(**decision), LEAGUE) == expected


def test_goalie_goals_and_assists_do_not_count():
    assert fantasy_points(goalie(assists=1), LEAGUE) == 0
    assert fantasy_points(goalie(goals=1, assists=2, win=1), LEAGUE) == 2


def test_zero_lines_score_zero():
    assert fantasy_points(skater(), LEAGUE) == 0
    assert fantasy_points(goalie(), LEAGUE) == 0  # relief appearance, no decision


def test_other_rule_sets_apply_as_given():
    # 2026 AI Playoff Pool: win 1 + shutout bonus 2, no OTL points.
    assert fantasy_points(goalie(win=1, shutout=1), PLAYOFF_POOL_2026) == 3
    assert fantasy_points(goalie(otl=1), PLAYOFF_POOL_2026) == 0
    assert fantasy_points(skater(goals=1, assists=1), PLAYOFF_POOL_2026) == 2


def test_unknown_stats_and_bad_weights_raise():
    with pytest.raises(ValueError, match="unknown skater scoring stat 'ppp'"):
        fantasy_points(skater(goals=1), {"skater": {"ppp": 1}, "goalie": {}})
    with pytest.raises(ValueError, match="unknown goalie scoring stat 'assist'"):
        fantasy_points(goalie(assists=1), {"skater": {}, "goalie": {"assist": 1}})
    with pytest.raises(TypeError):
        fantasy_points(skater(goals=1), {"skater": {"goal": 0.5}, "goalie": {}})


def test_fantasy_points_ignores_the_stored_value():
    line = skater(goals=2, fantasy_points=99)
    assert fantasy_points(line, LEAGUE) == 2
    assert line.fantasy_points == 99  # pure: the line is not modified


# --- GameLine invariants -------------------------------------------------------


@pytest.mark.parametrize(
    "bad",
    [
        {"group": "skater", "win": 1},
        {"group": "skater", "shutout": 1},
        {"group": "goalie", "win": 1, "loss": 1},
        {"group": "goalie", "win": 2},
        {"group": "skater", "goals": -1},
        {"group": "skater", "game_date": "2026-10-8"},
        {"group": "defense"},
        {"group": "skater", "points": 3},  # unknown field
    ],
)
def test_gameline_rejects_impossible_lines(bad):
    base = {"game_date": "2026-10-08", "game_id": 1, "player_id": 2, "team": "EDM"}
    with pytest.raises(ValidationError):
        GameLine(**{**base, **bad})


# --- fetch_game_lines against a fake NHL gamecenter API ----------------------


def _sk(player_id, goals=0, assists=0):
    return {"playerId": player_id, "position": "C", "goals": goals, "assists": assists, "toi": "15:00"}


def _gl(player_id, decision=None, ga=0, toi="60:00", **extra):
    row = {"playerId": player_id, "position": "G", "goalsAgainst": ga, "toi": toi, **extra}
    return {**row, "decision": decision} if decision else row


def _game(game_id, date="2026-10-08", game_type=2, state="OFF", away=("EDM", [], []), home=("TBL", [], [])):
    def side(abbrev, skaters, goalies):
        return {"abbrev": abbrev}, {"forwards": skaters, "defense": [], "goalies": goalies}
    (at, ap), (ht, hp) = side(*away), side(*home)
    return {"id": game_id, "gameDate": date, "gameType": game_type, "gameState": state,
            "awayTeam": at, "homeTeam": ht, "playerByGameStats": {"awayTeam": ap, "homeTeam": hp}}


class FakeWebAPI:
    """Serves /score/<date> scoreboards and /gamecenter/<id>/boxscore like api-web.nhle.com."""

    def __init__(self, games, fail_first=0):
        self.games = games
        self.fail_first = fail_first
        self.paths: list[str] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        if self.fail_first:
            self.fail_first -= 1
            return httpx.Response(503)
        path = urlparse(str(request.url)).path
        self.paths.append(path)
        if m := re.fullmatch(r"/v1/score/(\d{4}-\d{2}-\d{2})", path):
            day = [g for g in self.games if g["gameDate"] == m.group(1)]
            return httpx.Response(200, json={"games": [
                {"id": g["id"], "gameType": g["gameType"], "gameState": g["gameState"]} for g in day]})
        if m := re.fullmatch(r"/v1/gamecenter/(\d+)/boxscore", path):
            return httpx.Response(200, json=next(g for g in self.games if g["id"] == int(m.group(1))))
        return httpx.Response(404)

    def client(self) -> httpx.Client:
        return httpx.Client(transport=httpx.MockTransport(self))


def test_fetch_game_lines_parses_scores_and_sorts():
    api = FakeWebAPI([
        _game(2026030002, date="2026-10-09", game_type=3, away=("EDM", [_sk(8478402, goals=1, assists=2)], [])),
        _game(2026030001, game_type=3,
              away=("EDM", [_sk(8479318, assists=1), _sk(8478402, goals=2)], [_gl(8480045, "O", ga=1)]),
              home=("TBL", [], [_gl(8476883, "W", ga=0, assists=1), _gl(8471000, toi="00:00")])),
    ])
    lines = fetch_game_lines("2026-10-08", "2026-10-09", sc.PLAYOFFS, scoring=LEAGUE, client=api.client())

    assert [(ln.game_id, ln.group, ln.player_id, ln.fantasy_points) for ln in lines] == [
        (2026030001, "goalie", 8476883, 4),  # W + SO; his assist does not count; the backup never played
        (2026030001, "goalie", 8480045, 0),  # playoff OT loss is a loss
        (2026030001, "skater", 8478402, 2),
        (2026030001, "skater", 8479318, 1),
        (2026030002, "skater", 8478402, 3),
    ]
    assert lines[0].assists == 1  # the raw stat is kept, only the scoring ignores it
    assert lines[1].loss == 1 and lines[1].otl == 0
    assert api.paths[0] == "/v1/score/2026-10-08" and "/v1/score/2026-10-09" in api.paths


def test_regular_season_ot_loss_shared_shutout_and_unfinished_games():
    api = FakeWebAPI([
        _game(2026020001, away=("EDM", [], [_gl(1, "O", ga=1)]), home=("TBL", [], [_gl(2, "W", ga=0, toi="30:00"),
                                                                                 _gl(3, ga=0, toi="30:00")])),
        _game(2026020002, state="LIVE", away=("EDM", [_sk(4, goals=1)], [])),
        _game(2026010003, game_type=1, away=("EDM", [_sk(5, goals=1)], [])),
    ])
    lines = fetch_game_lines("2026-10-08", "2026-10-08", scoring=LEAGUE, client=api.client())
    by_id = {ln.player_id: ln for ln in lines}
    assert set(by_id) == {1, 2, 3}  # live and preseason games are skipped
    assert by_id[1].otl == 1 and by_id[1].fantasy_points == 1
    assert by_id[2].win == 1 and by_id[2].shutout == 0  # a shared shutout credits no one
    assert by_id[3].win == by_id[3].loss == by_id[3].shutout == 0


def test_fetch_game_lines_is_deterministic():
    rows = [_sk(p, goals=p % 2) for p in (5, 3, 9, 1)]
    first = fetch_game_lines("2026-10-08", "2026-10-08", scoring=LEAGUE,
                             client=FakeWebAPI([_game(2026020001, away=("EDM", rows, []))]).client())
    second = fetch_game_lines("2026-10-08", "2026-10-08", scoring=LEAGUE,
                              client=FakeWebAPI([_game(2026020001, away=("EDM", rows[::-1], []))]).client())
    assert first == second
    assert [ln.player_id for ln in first] == [1, 3, 5, 9]


def test_fetch_game_lines_uses_league_scoring_by_default():
    api = FakeWebAPI([_game(2026020001, home=("TBL", [], [_gl(8476883, "W", ga=2)]))])
    [line] = fetch_game_lines("2026-10-08", "2026-10-08", client=api.client())
    assert line.fantasy_points == LEAGUE["goalie"]["win"]


def test_transient_errors_are_retried(monkeypatch):
    monkeypatch.setattr(sc.time, "sleep", lambda s: None)
    api = FakeWebAPI([_game(2026020001, away=("EDM", [_sk(8478402, goals=1)], []))], fail_first=2)
    lines = fetch_game_lines("2026-10-08", "2026-10-08", scoring=LEAGUE, client=api.client())
    assert len(lines) == 1


def test_persistent_errors_raise(monkeypatch):
    monkeypatch.setattr(sc.time, "sleep", lambda s: None)
    api = FakeWebAPI([], fail_first=99)
    with pytest.raises(httpx.HTTPStatusError):
        fetch_game_lines("2026-10-08", "2026-10-08", scoring=LEAGUE, client=api.client())


def test_reversed_date_window_is_rejected():
    with pytest.raises(ValueError, match="after end_date"):
        fetch_game_lines("2026-10-09", "2026-10-08", scoring=LEAGUE, client=FakeWebAPI([]).client())


# --- reconcile -----------------------------------------------------------------


def test_reconcile_reports_every_difference():
    lines = [skater(goals=1), skater(assists=1).model_copy(update={"game_id": 2026020002}), goalie(win=1)]
    totals = {
        8478402: PlayerTotal(player_id=8478402, name="A", group="skater", position="C", teams="EDM",
                             gp=2, goals=1, assists=1),
        8476883: PlayerTotal(player_id=8476883, name="B", group="goalie", position="G", teams="TBL",
                             gp=1, win=1),
    }
    assert reconcile(lines, totals) == []
    totals[8476883] = totals[8476883].model_copy(update={"shutout": 1})
    totals[8471214] = PlayerTotal(player_id=8471214, name="C", group="skater", position="L", teams="WSH", gp=1)
    assert reconcile(lines, totals) == [
        "8471214 C: NHL total has 1 GP but no game lines",
        "8476883 B: shutout lines=0 nhl=1",
    ]
