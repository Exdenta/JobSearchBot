"""TGStat search via the Chrome collector: receiver validation, cache → Job, opt-in, wiring."""
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import shutil
import subprocess
import sys

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import forensic
import social_browser as sb
from sources import _detail_fetch, tgstat

EXTENSION_DIR = Path(__file__).resolve().parents[4] / "chrome-extension"


def tg_post(**changes):
    value = {
        "id": "remote_python_jobs/1459", "title": "", "author": "remote_python_jobs",
        "text": "#vacancy #remote\n🐍 Senior Python Developer\nCompany: Acme\nApply: https://jobs.acme.io/py",
        "display_name": "Remote Python Jobs", "subreddit": "",
        "url": "https://t.me/remote_python_jobs/1459",
        "created_at": datetime.now(timezone.utc).isoformat(),
        "external_url": "https://jobs.acme.io/py",
    }
    value.update(changes)
    return value


@pytest.fixture(autouse=True)
def isolated(monkeypatch, tmp_path):
    monkeypatch.setenv("STATE_DIR", str(tmp_path))
    monkeypatch.setenv("OINK_SOCIAL_BROWSER_ENABLED", "1")
    monkeypatch.setenv("OINK_TGSTAT_SEARCH", "1")
    monkeypatch.setattr(forensic, "log_step", lambda *a, **k: None)
    monkeypatch.setattr(_detail_fetch, "fetch_many_bodies", lambda *a, **kw: {})


def test_normalize_accepts_canonical_telegram_post():
    item = sb.normalize_post("tgstat", tg_post(url="https://t.me/remote_python_jobs/1459/"))
    assert item["url"] == "https://t.me/remote_python_jobs/1459"
    assert item["id"] == "remote_python_jobs/1459"


@pytest.mark.parametrize("changes", [
    {"url": "https://tgstat.ru/channel/@remote_python_jobs/1459"},
    {"url": "https://t.me/other_channel/1459"},
    {"url": "https://t.me/remote_python_jobs/9999"},
    {"id": "remote_python_jobs/9999"},
    {"author": "other_channel"},
    {"author": "@remote_python_jobs"},
    {"text": ""},
    {"url": "https://t.me/ab/1"},  # channel names are at least 5 characters
])
def test_normalize_rejects_mismatched_or_empty_posts(changes):
    assert sb.normalize_post("tgstat", tg_post(**changes)) is None


def test_cache_yields_telegram_job_with_title_and_link():
    cache = sb.SocialCache()
    assert cache.ingest("tgstat", [tg_post()]) == 1
    [job] = cache.fetch("tgstat", {})
    assert job.source == "tgstat"
    assert job.url == "https://t.me/remote_python_jobs/1459"
    assert job.title == "Senior Python Developer"  # hashtags / emoji skipped
    assert job.company == "@remote_python_jobs"
    assert job.snippet.startswith("Telegram channel: @remote_python_jobs (Remote Python Jobs), found via TGStat search")
    assert job.snippet.endswith("Link: https://jobs.acme.io/py")


def test_source_reads_cache_with_its_own_cap():
    cache = sb.SocialCache()
    now = datetime.now(timezone.utc)
    posts = [tg_post(id=f"remote_python_jobs/{i}", url=f"https://t.me/remote_python_jobs/{i}",
                     created_at=(now - timedelta(minutes=i)).isoformat()) for i in range(1, 51)]
    assert cache.ingest("tgstat", posts) == 50
    jobs = tgstat.fetch({"max_per_source": 10, "tgstat_max_posts": 40})
    assert len(jobs) == 40
    assert jobs[0].external_id == "remote_python_jobs/1"  # newest first


@pytest.mark.parametrize("env", ["OINK_TGSTAT_SEARCH", "OINK_SOCIAL_BROWSER_ENABLED"])
def test_source_is_off_without_both_opt_ins(monkeypatch, env):
    sb.SocialCache().ingest("tgstat", [tg_post()])
    monkeypatch.delenv(env)
    assert tgstat.fetch({}) == []


def test_collection_config_sends_queries_only_when_opted_in(monkeypatch):
    from defaults import DEFAULTS
    config = sb.collection_config()
    assert config["tgstat_queries"] == DEFAULTS["tgstat_queries"]
    assert config["tgstat_max_posts"] == DEFAULTS["tgstat_max_posts"]
    monkeypatch.delenv("OINK_TGSTAT_SEARCH")
    assert sb.collection_config()["tgstat_queries"] == []
    monkeypatch.setenv("OINK_TGSTAT_SEARCH", "1")
    monkeypatch.setitem(DEFAULTS["sources"], "tgstat", False)
    assert sb.collection_config()["tgstat_queries"] == []


def test_collection_config_rejects_out_of_bounds_tgstat(monkeypatch):
    from defaults import DEFAULTS
    monkeypatch.setitem(DEFAULTS, "tgstat_max_posts", 500)
    with pytest.raises(ValueError, match="protocol bounds"):
        sb.collection_config()


def test_source_is_wired():
    import search_jobs
    import bot
    from defaults import DEFAULTS
    assert search_jobs.SOURCES["tgstat"] is tgstat
    assert "tgstat" in search_jobs._LOCAL_ONLY_SOURCES
    assert DEFAULTS["sources"]["tgstat"] is True
    assert "tgstat" in dict(bot._SOURCES_CATALOG)


@pytest.mark.skipif(shutil.which("node") is None, reason="node not installed")
def test_extension_protocol_handles_tgstat():
    script = """
import {normalizeConfig, sourcePages, tgstatQuery, parseTgstatDate, normalizePost} from './protocol.js';
const base = {reddit_subreddits: [], x_search_queries: [], max_per_source: 36, max_age_hours: 48};
const config = normalizeConfig({...base, tgstat_queries: ['python developer remote', 'вакансия python'], tgstat_max_posts: 120});
const now = Date.parse('2026-12-01T08:00:00Z');
const post = {id: 'jobs_chan/12', author: 'jobs_chan', text: 'Python dev', title: '',
  url: 'https://t.me/jobs_chan/12', created_at: new Date().toISOString(), external_url: ''};
let rejected = false;
try { normalizeConfig({...base, tgstat_queries: ['x'.repeat(201)]}); } catch { rejected = true; }
console.log(JSON.stringify({
  legacy: normalizeConfig(base).tgstat_queries,
  queries: sourcePages('tgstat', config).map(tgstatQuery),
  hidden: sourcePages('tgstat', config).every((u) => new URL(u).search === ''),
  dates: [parseTgstatDate('1 Dec, 09:50', now), parseTgstatDate('27 Dec 2025, 10:00', now),
          parseTgstatDate('31 Dec, 23:00', Date.parse('2027-01-01T01:00:00Z')), parseTgstatDate('yesterday', now)],
  ok: normalizePost('tgstat', post, config)?.url,
  wrongChannel: normalizePost('tgstat', {...post, url: 'https://t.me/other_chan/12'}, config),
  rejected,
}));
"""
    out = subprocess.run(["node", "--input-type=module", "-e", script], cwd=EXTENSION_DIR,
                         capture_output=True, text=True, timeout=30, check=True).stdout
    result = json.loads(out)
    assert result == {
        "legacy": [],
        "queries": ["python developer remote", "вакансия python"],
        "hidden": True,
        "dates": ["2026-12-01T06:50:00.000Z", "2025-12-27T07:00:00.000Z", "2026-12-31T20:00:00.000Z", ""],
        "ok": "https://t.me/jobs_chan/12",
        "wrongChannel": None,
        "rejected": True,
    }
