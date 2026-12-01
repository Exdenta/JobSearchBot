"""Telegram posts found through TGStat's free web search, via the Chrome collector.

Module key: ``tgstat``

TGStat (tgstat.ru) indexes public Telegram channels in real time. Its free,
signed-in web search returns the 20 newest posts per query from the last 7
days, with no paging and no filters. The search form is POST-only and the
paid API is the only route TGStat's terms allow for automation, so this
source works only through the local Chrome collector, in the user's own
signed-in session, and only when the operator opts in with
``OINK_TGSTAT_SEARCH=1`` (see README "TGStat search").

Queries come from each profile's ``search_seeds.social.tgstat_queries``
(profile builder rule 24c), else ``DEFAULTS["tgstat_queries"]``. Each post
becomes a Job at its ``t.me/<channel>/<id>`` link; the AI scorer is the only
relevance gate.
"""
from __future__ import annotations

import logging
import os

import forensic
from dedupe import Job

log = logging.getLogger(__name__)


def opted_in() -> bool:
    return os.environ.get("OINK_TGSTAT_SEARCH", "").strip() == "1"


def fetch(filters: dict) -> list[Job]:
    browser = os.environ.get("OINK_SOCIAL_BROWSER_ENABLED", "").strip() == "1"
    if not (browser and opted_in()):
        forensic.log_step("tgstat.fetch", output={
            "jobs": 0, "skipped": "needs OINK_SOCIAL_BROWSER_ENABLED=1 and OINK_TGSTAT_SEARCH=1",
        })
        return []
    from social_browser import fetch_cached
    cap = int(filters.get("tgstat_max_posts") or filters.get("max_per_source") or 36)
    try:
        return fetch_cached("tgstat", {**filters, "max_per_source": cap})
    except Exception as exc:
        log.warning("tgstat: browser cache failed (%s)", type(exc).__name__)
        return []
