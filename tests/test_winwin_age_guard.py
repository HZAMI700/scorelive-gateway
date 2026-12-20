from __future__ import annotations

from datetime import datetime, timedelta, timezone

from app.winwin_provider import _parse_status


def test_stale_caf_match_3h_old_is_forced_finished():
    old_kickoff = datetime.now(timezone.utc) - timedelta(hours=3, minutes=10)
    st = _parse_status(
        {
            "status": "live",
            "period": "2h",
            "minuteTotal": 90,
            "date": old_kickoff.strftime("%Y-%m-%d"),
            "kickoffTime": old_kickoff.strftime("%H:%M:%S"),
        },
        league_name="دوري أبطال إفريقيا",
    )
    assert st["finished"] is True
    assert st["live"] is False
    assert st["started"] is True
    assert st["minute"] is None


def test_active_caf_match_65m_old_stays_live():
    recent_kickoff = datetime.now(timezone.utc) - timedelta(minutes=65)
    st = _parse_status(
        {
            "status": "live",
            "period": "2h",
            "minuteTotal": 52,
            "date": recent_kickoff.strftime("%Y-%m-%d"),
            "kickoffTime": recent_kickoff.strftime("%H:%M:%S"),
        },
        league_name="دوري أبطال إفريقيا",
    )
    assert st["live"] is True
    assert st["finished"] is False
    assert st["minute"] == 52


def test_fulltime_variants_are_finished():
    for raw_status in ("fulltime", "full_time", "result", "after_pen", "ended_after_penalties"):
        st = _parse_status({"status": raw_status})
        assert st["finished"] is True
        assert st["live"] is False
