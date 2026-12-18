import pytest

from app.scores365_provider import (
    Scores365Provider,
    _is_non_senior,
    _parse_minute_and_half,
    compute_momentum_and_xg,
)


def _sample_game():
    return {
        "id": 999001,
        "statusGroup": 4,
        "gameTime": 90.0,
        "homeCompetitor": {
            "id": 100,
            "name": "Real Madrid",
            "score": 2.0,
            "lineups": {
                "members": [
                    {"id": 1, "status": 1, "ranking": 8.4},
                    {"id": 2, "status": 1, "ranking": 7.1},
                    {"id": 3, "status": 2, "ranking": 6.5},
                ]
            },
        },
        "awayCompetitor": {
            "id": 200,
            "name": "Barcelona",
            "score": 1.0,
            "lineups": {
                "members": [
                    {"id": 11, "status": 1, "ranking": 6.2},
                    {"id": 12, "status": 1, "ranking": 7.4},
                ]
            },
        },
        "members": [
            {"id": 1, "competitorId": 100, "name": "Vinicius Junior", "shortName": "Vinicius", "jerseyNumber": 7},
            {"id": 2, "competitorId": 100, "name": "Jude Bellingham", "shortName": "Bellingham", "jerseyNumber": 5},
            {"id": 3, "competitorId": 100, "name": "Brahim Diaz", "shortName": "Diaz", "jerseyNumber": 21},
            {"id": 11, "competitorId": 200, "name": "Pedri Gonzalez", "shortName": "Pedri", "jerseyNumber": 8},
            {"id": 12, "competitorId": 200, "name": "Lamine Yamal", "shortName": "Yamal", "jerseyNumber": 19},
        ],
        "chartEvents": {
            "events": [
                # 1st half: Home scores at 45+2' -> clamped to minute 45, half 1 (MUST NOT bleed into 46'!)
                {"competitorNum": 1, "time": "10'", "status": 6, "xg": "0.18", "xgot": "0.22", "outcome": {"name": "Saved"}},
                {"competitorNum": 1, "time": "12'", "status": 6, "xg": "0.42", "xgot": "0.55", "outcome": {"name": "Goal"}},
                {"competitorNum": 1, "time": "45+2'", "status": 6, "xg": "0.50", "xgot": "0.60", "outcome": {"name": "Goal"}},
                # 2nd half: Away surge around 70'
                {"competitorNum": 2, "time": "68'", "status": 8, "xg": "0.25", "xgot": "0.30", "outcome": {"name": "Saved"}},
                {"competitorNum": 2, "time": "70'", "status": 8, "xg": "0.60", "xgot": "0.75", "outcome": {"name": "Goal"}},
                {"competitorNum": 2, "time": "71'", "status": 8, "xg": "0.15", "xgot": "0.10", "outcome": {"name": "Blocked"}},
                # Period 5 shootout shot MUST be excluded from both momentum & xG!
                {"competitorNum": 1, "time": "P", "status": 13, "xg": "0.79", "xgot": "0.90", "outcome": {"name": "Goal"}},
            ]
        },
        "events": [
            {"competitorId": 100, "gameTime": 12.0, "addedTime": 0, "statusId": 6, "playerId": 1, "eventType": {"id": 1, "name": "Goal"}},
            {"competitorId": 100, "gameTime": 45.0, "addedTime": 2, "statusId": 6, "playerId": 2, "eventType": {"id": 1, "name": "Goal"}},
            {"competitorId": 200, "gameTime": 70.0, "addedTime": 0, "statusId": 8, "playerId": 12, "eventType": {"id": 1, "name": "Goal"}},
            {"competitorId": 200, "gameTime": 82.0, "addedTime": 0, "statusId": 8, "playerId": 11, "eventType": {"id": 3, "name": "Red Card"}},
        ],
    }


def test_safeguard_halftime_boundary_and_zero_noise():
    res = compute_momentum_and_xg(_sample_game(), swapped=False)
    assert res["has_momentum"] is True
    assert res["has_xg_flow"] is True
    mom = {p["minute"]: p["value"] for p in res["momentum"]}
    assert len(mom) == 90

    # Minute 45 has huge home goal spike
    assert mom[45] > 70
    # SAFEGUARD #2: Minute 46 MUST NOT receive any spillover from 45'!
    assert mom[46] == 0
    # Quiet midfield minute 30 has ZERO fake noise!
    assert mom[30] == 0
    # Away goal surge at 70' is strongly negative
    assert mom[70] < -70
    # Opponent red card at 82' gives positive home momentum spike
    assert mom[82] > 20

    # Period 5 shootout shot (0.79 xG) was EXCLUDED from home_xg!
    # Expected home_xg = 0.18 + 0.42 + 0.50 = 1.10; away_xg = 0.25 + 0.60 + 0.15 = 1.00
    assert res["home_xg"] == pytest.approx(1.10, abs=0.01)
    assert res["away_xg"] == pytest.approx(1.00, abs=0.01)


def test_safeguard_home_away_swap_inverts_everything():
    normal = compute_momentum_and_xg(_sample_game(), swapped=False)
    swapped = compute_momentum_and_xg(_sample_game(), swapped=True)

    for pn, ps in zip(normal["momentum"], swapped["momentum"]):
        assert pn["minute"] == ps["minute"]
        assert pn["value"] == -ps["value"]

    assert swapped["home_xg"] == normal["away_xg"]
    assert swapped["away_xg"] == normal["home_xg"]
    assert swapped["home_team_rating"] == normal["away_team_rating"]
    assert swapped["away_team_rating"] == normal["home_team_rating"]
    assert swapped["motm"]["name"] == "Vinicius Junior"
    assert swapped["motm"]["side"] == "away"
    assert normal["motm"]["side"] == "home"


def test_safeguard_reject_women_youth_and_wrong_score():
    prov = Scores365Provider()
    comps = {1: "Liga F Women", 2: "UEFA Youth League", 3: "La Liga"}
    games = [
        {
            "id": 10,
            "competitionId": 1,
            "statusGroup": 4,
            "homeCompetitor": {"id": 1, "name": "Barcelona (W)", "score": 3.0},
            "awayCompetitor": {"id": 2, "name": "Real Madrid (W)", "score": 0.0},
        },
        {
            "id": 11,
            "competitionId": 2,
            "statusGroup": 4,
            "homeCompetitor": {"id": 3, "name": "Barcelona U19", "score": 2.0},
            "awayCompetitor": {"id": 4, "name": "Real Madrid U19", "score": 1.0},
        },
        {
            "id": 12,
            "competitionId": 3,
            "statusGroup": 4,
            "homeCompetitor": {"id": 5, "name": "Real Madrid", "score": 2.0},
            "awayCompetitor": {"id": 6, "name": "Barcelona", "score": 1.0},
        },
    ]
    assert _is_non_senior("Barcelona (W)") is True
    assert _is_non_senior("Barcelona B") is True
    assert _is_non_senior("Real Madrid") is False

    # Asking for Barcelona (home) vs Real Madrid (away) -> matches senior game 12 as SWAPPED!
    matched = prov._match_candidate(games, comps, home="Barcelona", away="Real Madrid", home_score=1, away_score=2)
    assert matched == (12, True)

    # Wrong score rejects finished mismatch!
    mismatch = prov._match_candidate(games, comps, home="Barcelona", away="Real Madrid", home_score=5, away_score=0)
    assert mismatch is None


def test_safeguard_sparse_match_hides_momentum():
    sparse = _sample_game()
    sparse["chartEvents"] = {"events": []}
    sparse["events"] = [sparse["events"][0]]  # Only 1 event -> below MIN_EVENTS_FOR_MOMENTUM
    res = compute_momentum_and_xg(sparse)
    assert res["has_momentum"] is False
    assert res["momentum"] == []
    assert res["has_xg_flow"] is False
    assert res["xg_flow"] == []


def test_parse_minute_and_half_edge_cases():
    assert _parse_minute_and_half("45+3'", status_id=6) == (45, 1)
    assert _parse_minute_and_half("90+6'", status_id=8) == (90, 2)
    assert _parse_minute_and_half("105+1'", status_id=10) == (105, 3)
    assert _parse_minute_and_half("P", period="5") is None
    assert _parse_minute_and_half("120'", status_id=13) is None


def test_momentum_endpoint_in_fastapi(monkeypatch):
    try:
        from fastapi.testclient import TestClient
        from app.main import GatewaySettings, create_app
    except ModuleNotFoundError as exc:
        pytest.skip(f"Optional server dependency missing in local env: {exc}")

    app = create_app(GatewaySettings(data_provider="espn"))
    with TestClient(app) as client:
        async def fake_momentum(**kwargs):
            return {"source": "365scores", "found": True, "has_momentum": True, "momentum": [{"minute": 1, "value": 15}]}

        monkeypatch.setattr(app.state.gateway.scores365, "get_match_momentum", fake_momentum)
        r = client.get("/fallback/momentum?home=Real+Madrid&away=Barcelona&date=2026-12-17")
        assert r.status_code == 200
        body = r.json()
        assert body["found"] is True
        assert body["momentum"][0]["value"] == 15
