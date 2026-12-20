from __future__ import annotations

from datetime import datetime, timezone

from app.flashscore_provider import parse_flashscore_arabic_html


def test_parse_tunisian_ligue_1_live_and_red_cards():
    html = """
    <div id="score-data">
      <h4>TUNISIA: Ligue Professionnelle 1 <a href="/standings/x/y/">Standings</a></h4>
      <span class="live">45+'</span>Etoile Sahel - Stade Tunisien <a href="/match/hnpldWAD/" class="live">0-1</a><br />
      <span class="live">45+'</span>JS Omrane - Hamam-Sousse<img src="blank.gif" alt="" class="rcard-1"> <a href="/match/IR0a3mIt/" class="live">1-1</a><br />
      <span>14:00</span>Club Africain - Esperance Tunis <a href="/match/abc12345/" class="sched">&nbsp;-&nbsp;</a><br />
      <h4>TUNISIA: Ligue 1 Women <a href="/standings/w/z/">Standings</a></h4>
      <span class="live">30'</span>Women A - Women B <a href="/match/wom99999/" class="live">2-0</a><br />
    </div>
    """
    dt = datetime(2026, 12, 20, 13, 45, tzinfo=timezone.utc)
    matches = parse_flashscore_arabic_html(html, target_date_utc=dt, live_only=False)
    assert len(matches) == 3  # Women excluded
    m0 = matches[0]
    assert m0["league_id"] == "544"
    assert m0["home"]["name"] == "Etoile Sahel"
    assert m0["away"]["name"] == "Stade Tunisien"
    assert m0["home"]["score"] == 0
    assert m0["away"]["score"] == 1
    assert m0["status"]["live"] is True
    assert m0["status"]["minute"] == 45

    m1 = matches[1]
    assert m1["home"]["redCards"] == 1 or m1["away"]["redCards"] == 1

    live_only = parse_flashscore_arabic_html(html, target_date_utc=dt, live_only=True)
    assert len(live_only) == 2
