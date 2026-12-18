import pytest

from app.filgoal_provider import (
    parse_filgoal_arabic_date,
    parse_filgoal_match_h2h_html,
    parse_filgoal_schedule_html,
)


def test_parse_filgoal_arabic_date() -> None:
    assert parse_filgoal_arabic_date("03 مارس 2012") == "2012-03-03"
    assert parse_filgoal_arabic_date("18 يناير 2026") == "2026-01-18"
    assert parse_filgoal_arabic_date("٢٠ فبراير ٢٠٢٤") == "2024-02-20"
    assert parse_filgoal_arabic_date("كأس خادم الحرمين الشريفين 2016") == "2016-01-01"
    assert parse_filgoal_arabic_date("") == ""


def test_parse_filgoal_schedule_skips_non_football() -> None:
    sample_html = """
    <a href="/matches/379633/مباراة-الأهلي-كرة-طائرة-صدى-كروزيرو-كرة-طائرة">
      <div class="c-i-next"><div class="f"><strong>الأهلي</strong></div><div class="s"><strong>كروزيرو</strong></div></div>
    </a>
    <a href="/matches/379249/مباراة-الزمالك-يانج-أفريكانز-في-دوري-أبطال-إفريقيا">
      <div class="c-i-next"><div class="f"><strong>الزمالك</strong></div><div class="s"><strong>يانج أفريكانز</strong></div></div>
    </a>
    """
    items = parse_filgoal_schedule_html(sample_html)
    assert len(items) == 1
    assert items[0]["id"] == "379249"
    assert items[0]["home"] == "الزمالك"
    assert items[0]["away"] == "يانج أفريكانز"


def test_parse_filgoal_match_h2h_deduplicates_and_aligns_english_names() -> None:
    sample_html = """
    <div class="mc-block">
      <p class="t">أبرز مواجهات الفريقين</p>
      <div class="c-i-hightest">
        <a href="https://www.filgoal.com/matches/details/123800/test">
          <div class="f"><strong>الزمالك</strong></div>
          <div class="m"><b>1</b><h2>دوري أبطال إفريقيا</h2><b>0</b></div>
          <div class="s"><strong>يانج أفريكانز</strong></div>
        </a>
      </div>
      <div class="c-i-hightest y">
        <a href="https://www.filgoal.com/matches/details/999999/test">
          <div class="f"><strong>الزمالك</strong></div>
          <div class="m"><b>3</b><h2>دوري أبطال إفريقيا 2005</h2><b>1</b></div>
          <div class="s"><strong>يانج أفريكانز</strong></div>
        </a>
      </div>
    </div>
    <div class="mc-block">
      <h1><span>اللقاءات السابقة بين الفريقين</span></h1>
      <a href="https://www.filgoal.com/matches/details/123800/test">
        <div class="c-i-next">
          <div class="f"><strong>الزمالك</strong><b>1</b></div>
          <div class="m"><h2>دوري أبطال إفريقيا</h2><h3>03 مارس 2012</h3></div>
          <div class="s"><strong>يانج أفريكانز</strong><b>0</b></div>
        </div>
      </a>
      <a href="https://www.filgoal.com/matches/details/123733/test">
        <div class="c-i-next">
          <div class="f"><strong>يانج أفريكانز</strong><b>1</b></div>
          <div class="m"><h2>دوري أبطال إفريقيا</h2><h3>18 فبراير 2012</h3></div>
          <div class="s"><strong>الزمالك</strong><b>1</b></div>
        </div>
      </a>
    </div>
    """
    meetings = parse_filgoal_match_h2h_html(sample_html, "Zamalek", "Young Africans")
    assert len(meetings) == 3
    # Sorted descending by date, match 123800 NOT duplicated
    assert meetings[0] == {
        "date": "2012-03-03",
        "home_name": "Zamalek",
        "away_name": "Young Africans",
        "home_score": 1,
        "away_score": 0,
        "competition": "دوري أبطال إفريقيا",
    }
    assert meetings[1]["date"] == "2012-02-18"
    assert meetings[1]["home_name"] == "Young Africans"
    assert meetings[1]["away_name"] == "Zamalek"
    assert meetings[2]["date"] == "2005-01-01"
    assert meetings[2]["home_score"] == 3
    assert meetings[2]["away_score"] == 1
