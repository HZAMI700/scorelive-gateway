from app.kooora_provider import (
    parse_kooora_match_detail,
    parse_kooora_schedule_next_data,
)


def test_parse_kooora_schedule_and_detail_with_swap() -> None:
    sched_json = {
        "props": {
            "pageProps": {
                "data": [
                    {
                        "matches": [
                            {
                                "id": "OTl7lPdkkZY6eV9Y6VT0p",
                                "status": "LIVE",
                                "startDate": "2026-12-19T16:15:00.000Z",
                                "period": {"type": "SECOND_HALF", "minute": 81, "extra": 0},
                                "teamA": {"id": "a", "name": "النادي الإفريقي"},
                                "teamB": {"id": "b", "name": "مولودية الجزائر"},
                                "score": {"teamA": 0, "teamB": 1},
                            }
                        ]
                    }
                ]
            }
        }
    }
    rows = parse_kooora_schedule_next_data(sched_json)
    assert len(rows) == 1
    assert rows[0]["minute"] == 81
    assert rows[0]["home"] == "النادي الإفريقي"

    detail_json = {
        "props": {
            "pageProps": {
                "data": {
                    "match": {
                        "id": "OTl7lPdkkZY6eV9Y6VT0p",
                        "status": "LIVE",
                        "period": {"type": "SECOND_HALF", "minute": 87, "extra": 0},
                        "score": {"teamA": 0, "teamB": 1},
                        "teamA": {"id": "a", "name": "النادي الإفريقي"},
                        "teamB": {"id": "b", "name": "مولودية الجزائر"},
                        "stats": {
                            "summary": [
                                {"type": "POSSESSION", "teamA": 36, "teamB": 64},
                                {"type": "SHOT_ON_TARGET", "teamA": 2, "teamB": 0},
                                {"type": "CORNER_TOTAL", "teamA": 4, "teamB": 2},
                            ]
                        },
                        "lineups": {
                            "teamA": {
                                "formation": "4231",
                                "lineup": [
                                    {
                                        "person": {"id": "p1", "name": "GK One"},
                                        "shirtNumber": 1,
                                        "position": "GOALKEEPER",
                                        "isCaptain": True,
                                    }
                                ],
                            },
                            "teamB": {"formation": "433", "lineup": []},
                        },
                    },
                    "h2h": {
                        "matches": [
                            {
                                "startDate": "2017-09-24T18:00:00.000Z",
                                "teamA": {"name": "النادي الإفريقي"},
                                "teamB": {"name": "مولودية الجزائر"},
                                "score": {"teamA": 2, "teamB": 0},
                                "competition": {"name": "كأس الكونفدرالية"},
                            }
                        ]
                    },
                }
            }
        }
    }

    # Normal order
    parsed = parse_kooora_match_detail(detail_json, "Club Africain", "MC Alger")
    assert parsed["found"] is True
    assert parsed["status"] == "live"
    assert parsed["minute"] == 87
    assert parsed["home_score"] == 0
    assert parsed["away_score"] == 1
    assert parsed["stats"][0] == {"label": "Possession", "home": "36%", "away": "64%"}
    assert parsed["home_lineup"]["formation"] == "4-2-3-1"
    assert parsed["h2h"][0]["home_name"] == "Club Africain"

    # Swapped order flips scores & stats cleanly
    swapped = parse_kooora_match_detail(detail_json, "MC Alger", "Club Africain")
    assert swapped["home_score"] == 1
    assert swapped["away_score"] == 0
    assert swapped["stats"][0] == {"label": "Possession", "home": "64%", "away": "36%"}
