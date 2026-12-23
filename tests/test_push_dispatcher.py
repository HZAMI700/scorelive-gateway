from app.push_dispatcher import (
    MatchSnapshot,
    build_event_key,
    diff_match_events,
    render_push_payload,
    select_unique_recipients,
)


def _snap(**overrides):
    data = dict(
        match_id="fs_99",
        league_name="CAF Champions League",
        home_team_id="t_esp",
        away_team_id="t_ahly",
        home_team_name="Esperance",
        away_team_name="Al Ahly",
        home_score=0,
        away_score=0,
        status="upcoming",
        minute=0,
        goals=[],
        red_cards=[],
        emitted_keys=[],
        updated_at_ms=1,
    )
    data.update(overrides)
    return MatchSnapshot(**data)


def test_lifecycle_transitions_fire_once():
    r1, k1 = diff_match_events(_snap(), _snap(status="live", minute=1))
    assert [e["type"] for e in r1] == ["match_start"]

    r1_dup, _ = diff_match_events(_snap(status="live", minute=1, emitted_keys=k1), _snap(status="live", minute=4))
    assert r1_dup == []

    r2, k2 = diff_match_events(_snap(status="live", minute=45, emitted_keys=k1), _snap(status="ht", minute=45))
    assert [e["type"] for e in r2] == ["half_time"]

    r3, _ = diff_match_events(_snap(status="ht", minute=45, emitted_keys=k2), _snap(status="finished", minute=90))
    assert [e["type"] for e in r3] == ["match_over"]


def test_goal_bundles_assist_in_same_push():
    gk = build_event_key("goal", True, 27, "Youcef Belaili")
    evs, _ = diff_match_events(
        _snap(status="live", minute=26, emitted_keys=["match_start"]),
        _snap(
            status="live",
            minute=27,
            home_score=1,
            goals=[
                {
                    "key": gk,
                    "kind": "goal",
                    "minute": 27,
                    "teamId": "t_esp",
                    "isHome": True,
                    "playerId": "p_belaili",
                    "playerName": "Youcef Belaili",
                    "assistPlayerId": "p_sasse",
                    "assistPlayerName": "Yan Sasse",
                }
            ],
        ),
    )
    assert len(evs) == 1
    assert evs[0]["type"] == "goal"
    ar = render_push_payload(evs[0], "ar")
    assert "هدف!" in ar["title"]
    assert "Yan Sasse" in ar["body"]
    assert ar["data"]["route"] == "/match/fs_99"


def test_zero_duplicates_when_following_both_teams_and_players():
    gk = build_event_key("goal", True, 52, "Yan Sasse")
    evs, _ = diff_match_events(
        _snap(status="live", minute=50, emitted_keys=["match_start"]),
        _snap(
            status="live",
            minute=52,
            home_score=1,
            goals=[
                {
                    "key": gk,
                    "kind": "goal",
                    "minute": 52,
                    "teamId": "t_esp",
                    "isHome": True,
                    "playerId": "p_sasse",
                    "playerName": "Yan Sasse",
                    "assistPlayerId": "p_belaili",
                    "assistPlayerName": "Youcef Belaili",
                }
            ],
        ),
    )
    subs = [
        {
            "uid": "u1",
            "tokens": ["tok1"],
            "teamIds": ["t_esp", "t_ahly"],
            "playerIds": ["p_sasse", "p_belaili"],
            "eventPrefs": {"goal": True, "assist": True},
            "localeCode": "en",
            "notificationsEnabled": True,
        }
    ]
    recips = select_unique_recipients(subs, evs[0])
    assert len(recips) == 1
    assert select_unique_recipients(subs, evs[0], {recips[0]["sentKey"]}) == []


def test_var_cancelled_goal_reuses_collapse_tag():
    gk = build_event_key("goal", False, 65, "Wessam Abou Ali")
    g = {
        "key": gk,
        "kind": "goal",
        "minute": 65,
        "teamId": "t_ahly",
        "isHome": False,
        "playerName": "Wessam Abou Ali",
    }
    r1, k1 = diff_match_events(
        _snap(status="live", minute=64, emitted_keys=["match_start"]),
        _snap(status="live", minute=65, away_score=1, goals=[g]),
    )
    r2, _ = diff_match_events(
        _snap(status="live", minute=65, away_score=1, goals=[g], emitted_keys=k1),
        _snap(status="live", minute=68, away_score=0, goals=[]),
    )
    assert len(r2) == 1
    assert r2[0]["correction"] == "cancelled"
    assert r2[0]["collapseTag"] == r1[0]["collapseTag"]
    assert "VAR" in render_push_payload(r2[0], "en")["title"]


def test_unfollow_stops_red_card_immediately():
    rk = build_event_key("red_card", True, 80, "Amine Tougai")
    evs, _ = diff_match_events(
        _snap(status="live", minute=79, emitted_keys=["match_start"]),
        _snap(
            status="live",
            minute=80,
            red_cards=[
                {
                    "key": rk,
                    "kind": "red_card",
                    "minute": 80,
                    "teamId": "t_esp",
                    "isHome": True,
                    "playerName": "Amine Tougai",
                }
            ],
        ),
    )
    assert evs[0]["type"] == "red_card"
    active = [{"uid": "u2", "tokens": ["t2"], "teamIds": ["t_esp"], "playerIds": [], "eventPrefs": {"red_card": True}, "localeCode": "fr", "notificationsEnabled": True}]
    assert len(select_unique_recipients(active, evs[0])) == 1
    unfollowed = [{**active[0], "teamIds": []}]
    assert select_unique_recipients(unfollowed, evs[0]) == []
    muted = [{**active[0], "eventPrefs": {"red_card": False}}]
    assert select_unique_recipients(muted, evs[0]) == []
