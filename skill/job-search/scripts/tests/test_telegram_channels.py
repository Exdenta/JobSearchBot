"""Telegram channel preview adapter: parsing, age cutoff, paging, round-robin, wiring."""
from datetime import datetime, timedelta, timezone
from pathlib import Path
import sys

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import forensic
from sources import telegram_channels as tg


def _iso(hours_ago: float) -> str:
    return (datetime.now(timezone.utc) - timedelta(hours=hours_ago)).isoformat()


def _msg(channel, pid, text_html, hours_ago=1.0, media_only=False):
    body = "" if media_only else f'<div class="tgme_widget_message_text js-message_text">{text_html}</div>'
    return f"""
<div class="tgme_widget_message_wrap js-widget_message_wrap">
 <div class="tgme_widget_message js-widget_message" data-post="{channel}/{pid}">
  {body}
  <div class="tgme_widget_message_footer"><a class="tgme_widget_message_date" href="https://t.me/{channel}/{pid}">
   <time datetime="{_iso(hours_ago)}" class="time">10:00</time></a></div>
 </div>
</div>"""


def _page(*msgs):
    # Telegram renders oldest first.
    return "<html><body><section class='tgme_channel_history'>" + "".join(msgs) + "</section></body></html>"


class FakeResp:
    def __init__(self, status=200, text=""):
        self.status_code = status
        self.text = text

    def raise_for_status(self):
        if self.status_code >= 400:
            raise tg.requests.HTTPError(str(self.status_code))


@pytest.fixture(autouse=True)
def isolated(monkeypatch):
    monkeypatch.setattr(forensic, "log_step", lambda *a, **k: None)
    monkeypatch.setattr(tg, "PAGE_PAUSE_S", 0)
    monkeypatch.setattr(tg, "enrich_with_linked_pages", lambda jobs, links, **k: (jobs, 0))

    def unexpected(*a, **k):
        raise AssertionError("unexpected network")
    monkeypatch.setattr(tg.requests, "get", unexpected)


def test_normalize_channel_forms():
    assert tg.normalize_channel("@remoteit") == "remoteit"
    assert tg.normalize_channel("https://t.me/s/job_python") == "job_python"
    assert tg.normalize_channel("t.me/devjobs/123") == "devjobs"
    assert tg.normalize_channel("telegram.me/cryptojobslist?x=1") == "cryptojobslist"
    assert tg.normalize_channel("bad name!") == ""
    assert tg.normalize_channel("") == ""


def test_parse_preview_extracts_text_links_and_skips_media():
    html = _page(
        _msg("chan", 10, "photo", media_only=True),
        _msg("chan", 11, '💼 Senior Rust Engineer<br/>🏛️ at Acme<br/>Apply → '
                         '<a href="https://jobs.acme.io/rust">jobs.acme.io</a>'),
    )
    posts = tg.parse_preview(html, "chan")
    assert [p["id"] for p in posts] == [11]
    assert posts[0]["text"].splitlines()[0] == "💼 Senior Rust Engineer"
    assert posts[0]["links"] == ["https://jobs.acme.io/rust"]


def test_title_skips_hashtags_and_leading_emoji():
    assert tg._title_from("#senior #remote\n\n🚀 Python Dev | Acme") == "Python Dev | Acme"
    assert tg._title_from("SENIOR QA ENGINEER | REMOTE #remote #fulltime") == "SENIOR QA ENGINEER | REMOTE"
    assert tg._title_from("#only #tags") == ""


def test_post_to_job_uses_post_url_and_external_apply_link():
    post = {"channel": "chan", "id": 7, "posted_at": _iso(1),
            "text": "Backend Engineer\nApply: https://t.me/chan_bot",
            "links": ["https://t.me/chan_bot", "https://boards.greenhouse.io/x/1"]}
    job, link = tg.post_to_job(post)
    assert job.source == "telegram_channels"
    assert job.external_id == "chan/7"
    assert job.url == "https://t.me/chan/7"
    assert job.company == "@chan"
    assert job.snippet.startswith("Telegram channel: @chan\nBackend Engineer")
    assert link == "https://boards.greenhouse.io/x/1"  # t.me links are not external


def test_fetch_round_robins_channels_and_respects_cap(monkeypatch):
    pages = {
        "aaa_jobs": _page(*[_msg("aaa_jobs", i, f"A role {i}") for i in range(1, 6)]),
        "bbb_jobs": _page(*[_msg("bbb_jobs", i, f"B role {i}") for i in range(1, 6)]),
    }
    monkeypatch.setattr(tg.requests, "get",
                        lambda url, **k: FakeResp(text=pages[url.rsplit("/", 1)[1]]))
    jobs = tg.fetch({"telegram_channels": ["aaa_jobs", "@bbb_jobs"], "max_per_source": 4,
                     "telegram_channel_pages": 1, "max_age_hours": 48})
    assert [j.title for j in jobs] == ["A role 5", "B role 5", "A role 4", "B role 4"]


def test_fetch_stops_at_age_cutoff_and_pages_back(monkeypatch):
    calls = []

    def fake_get(url, params=None, **k):
        calls.append(params)
        if not params:
            return FakeResp(text=_page(_msg("chan_x", 20, "New 20", 1), _msg("chan_x", 21, "New 21", 1)))
        assert params == {"before": 20}
        return FakeResp(text=_page(_msg("chan_x", 18, "Old 18", 100), _msg("chan_x", 19, "New 19", 2)))

    monkeypatch.setattr(tg.requests, "get", fake_get)
    jobs = tg.fetch({"telegram_channels": ["chan_x"], "max_per_source": 36,
                     "telegram_channel_pages": 5, "max_age_hours": 48})
    assert [j.title for j in jobs] == ["New 21", "New 20", "New 19"]
    assert len(calls) == 2  # cutoff reached on page 2 — no third request


def test_fetch_skips_channel_without_preview_and_survives_errors(monkeypatch):
    def fake_get(url, **k):
        name = url.rsplit("/", 1)[1]
        if name == "private_chan":
            return FakeResp(status=302)
        if name == "broken_chan":
            return FakeResp(status=500)
        return FakeResp(text=_page(_msg("good_chan", 1, "Data Engineer")))

    monkeypatch.setattr(tg.requests, "get", fake_get)
    jobs = tg.fetch({"telegram_channels": ["private_chan", "broken_chan", "good_chan"],
                     "max_per_source": 36, "max_age_hours": 48})
    assert [j.title for j in jobs] == ["Data Engineer"]


def test_source_is_wired_into_registry_and_defaults():
    import search_jobs
    from defaults import DEFAULTS
    assert search_jobs.SOURCES["telegram_channels"] is tg
    assert "telegram_channels" in search_jobs._LOCAL_ONLY_SOURCES
    assert DEFAULTS["sources"]["telegram_channels"] is True
    assert all(tg.normalize_channel(c) for c in DEFAULTS["telegram_channels"])
