"""One-off, READ-ONLY probe of Telegram's user-account search for job posts.

Answers three questions before we build anything into the pipeline:
  1. How big is this account's free daily post-search allowance?
  2. Is hashtag search across public channels free / unmetered?
  3. Does messages.searchGlobal return channels the account has NOT joined?

Safety:
  - Never pays: ``allow_paid_stars`` is never sent. A keyword search runs only
    when channels.checkSearchPostsFlood says it is free or a free slot remains.
  - Never writes: no joins, no messages, no reactions, no profile changes.
  - Stops at the first FloodWait instead of retrying.
  - Use a SEPARATE Telegram account, not your main one — accounts that log in
    through API clients get extra scrutiny.

Setup (once):
  1. Create an app at https://my.telegram.org → "API development tools" while
     logged in as the probe account; copy api_id and api_hash.
  2. pip install telethon==1.46.0
  3. export TG_API_ID=... TG_API_HASH=...   (or put them in .env)

Run (from skill/job-search/scripts):
  python probes/telegram_search_probe.py
  python probes/telegram_search_probe.py --hashtags vacancy hiring --queries "python developer" --no-global

The first run asks for the phone number and login code in the terminal and
saves the session to state/telegram_probe.session (gitignored). The report is
printed and written to state/telegram_search_probe.json.
"""
from __future__ import annotations

import argparse
import asyncio
from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import sys

REPO_ROOT = Path(__file__).resolve().parents[4]
STATE_DIR = REPO_ROOT / "state"

DEFAULT_HASHTAGS = ["vacancy", "hiring", "job", "remotejob", "вакансия", "удаленка"]
DEFAULT_QUERIES = ["python developer", "remote engineer"]
PAUSE_S = 2.0


def _load_env() -> None:
    try:
        from dotenv import load_dotenv
        load_dotenv(REPO_ROOT / ".env")
    except ImportError:
        pass


def _first_line(text: str) -> str:
    for line in (text or "").splitlines():
        if line.strip():
            return line.strip()[:100]
    return ""


def summarize_messages(result, max_age_hours: int) -> dict:
    """Turn a messages.Messages* result into a compact, JSON-able summary."""
    chats = {c.id: c for c in getattr(result, "chats", [])}
    cutoff = datetime.now(timezone.utc) - timedelta(hours=max_age_hours)
    msgs = [m for m in getattr(result, "messages", []) if getattr(m, "date", None)]
    channels, samples, fresh = set(), [], 0
    for m in msgs:
        chat = chats.get(getattr(m.peer_id, "channel_id", None))
        handle = (getattr(chat, "username", None) and "@" + chat.username) or (
            getattr(chat, "title", None) or "?")
        channels.add(handle)
        if m.date >= cutoff:
            fresh += 1
        if len(samples) < 3:
            samples.append({"channel": handle, "date": m.date.isoformat(),
                            "first_line": _first_line(getattr(m, "message", ""))})
    dates = sorted(m.date for m in msgs)
    return {
        "returned": len(msgs),
        "total_reported": getattr(result, "count", len(msgs)),
        "distinct_channels": len(channels),
        f"within_{max_age_hours}h": fresh,
        "newest": dates[-1].isoformat() if dates else None,
        "oldest": dates[0].isoformat() if dates else None,
        "has_next_page": getattr(result, "next_rate", None) is not None,
        "samples": samples,
    }


def flood_to_dict(flood) -> dict:
    return {
        "query_is_free": bool(getattr(flood, "query_is_free", False)),
        "total_daily": getattr(flood, "total_daily", None),
        "remains": getattr(flood, "remains", None),
        "wait_till": (datetime.fromtimestamp(flood.wait_till, timezone.utc).isoformat()
                      if getattr(flood, "wait_till", None) else None),
        "stars_amount": getattr(flood, "stars_amount", None),
    }


def may_search_free(flood: dict) -> bool:
    return flood["query_is_free"] or (flood["remains"] or 0) > 0


async def run(args) -> dict:
    from telethon import TelegramClient, errors
    from telethon.tl import functions, types

    api_id, api_hash = os.environ.get("TG_API_ID"), os.environ.get("TG_API_HASH")
    if not api_id or not api_hash:
        sys.exit("Set TG_API_ID and TG_API_HASH (from https://my.telegram.org) first.")

    STATE_DIR.mkdir(exist_ok=True)
    client = TelegramClient(str(STATE_DIR / "telegram_probe"), int(api_id), api_hash)
    await client.start()  # interactive phone + code (+ 2FA password) on first run
    report: dict = {"run_at": datetime.now(timezone.utc).isoformat(), "errors": []}

    async def call(label, request):
        """Run one request; record errors; stop the probe on FloodWait."""
        await asyncio.sleep(PAUSE_S)
        try:
            return await client(request)
        except errors.FloodWaitError as e:
            report["errors"].append({"step": label, "error": "FloodWait", "seconds": e.seconds})
            raise
        except errors.RPCError as e:
            report["errors"].append({"step": label, "error": type(e).__name__, "message": str(e)[:200]})
            return None

    def search_posts(**kw):
        return functions.channels.SearchPostsRequest(
            offset_rate=0, offset_peer=types.InputPeerEmpty(), offset_id=0,
            limit=args.limit, **kw)  # allow_paid_stars deliberately never set

    try:
        me = await client.get_me()
        report["account"] = {"premium": bool(getattr(me, "premium", False))}

        flood = await call("quota_before", functions.channels.CheckSearchPostsFloodRequest())
        report["quota_before"] = flood_to_dict(flood) if flood else None

        report["hashtags"] = {}
        for tag in args.hashtags:
            res = await call(f"hashtag:{tag}", search_posts(hashtag=tag.lstrip("#")))
            report["hashtags"][tag] = summarize_messages(res, args.max_age_hours) if res else None
        flood = await call("quota_after_hashtags", functions.channels.CheckSearchPostsFloodRequest())
        report["quota_after_hashtags"] = flood_to_dict(flood) if flood else None

        report["queries"] = {}
        for q in args.queries:
            check = await call(f"quota:{q}", functions.channels.CheckSearchPostsFloodRequest(query=q))
            check = flood_to_dict(check) if check else None
            entry = {"quota_check": check}
            if check and may_search_free(check):
                res = await call(f"query:{q}", search_posts(query=q))
                entry["result"] = summarize_messages(res, args.max_age_hours) if res else None
            else:
                entry["skipped"] = "not free — would cost Stars"
            report["queries"][q] = entry
        if args.queries:
            flood = await call("quota_after_queries", functions.channels.CheckSearchPostsFloodRequest())
            report["quota_after_queries"] = flood_to_dict(flood) if flood else None

        if not args.no_global and args.queries:
            q = args.queries[0]
            res = await call(f"searchGlobal:{q}", functions.messages.SearchGlobalRequest(
                q=q, filter=types.InputMessagesFilterEmpty(),
                min_date=datetime.now(timezone.utc) - timedelta(hours=args.max_age_hours),
                max_date=None, offset_rate=0, offset_peer=types.InputPeerEmpty(),
                offset_id=0, limit=args.limit, broadcasts_only=True))
            if res:
                joined = {d.entity.id async for d in client.iter_dialogs() if d.is_channel}
                found = {c.id for c in res.chats if isinstance(c, types.Channel)}
                report["search_global"] = {
                    "query": q,
                    **summarize_messages(res, args.max_age_hours),
                    "channels_found": len(found),
                    "channels_not_joined": len(found - joined),
                }
    except errors.FloodWaitError:
        report["stopped"] = "FloodWait — stopped early; see errors"
    finally:
        await client.disconnect()
    return report


def print_summary(report: dict, out: Path) -> None:
    print(f"\nPremium: {report.get('account', {}).get('premium')}")
    for key in ("quota_before", "quota_after_hashtags", "quota_after_queries"):
        if report.get(key):
            q = report[key]
            print(f"{key}: {q['remains']}/{q['total_daily']} free left, "
                  f"stars per paid search: {q['stars_amount']}")
    for tag, s in (report.get("hashtags") or {}).items():
        print(f"#{tag}: " + (f"{s['returned']} posts, {s['distinct_channels']} channels, "
                             f"newest {s['newest']}" if s else "failed"))
    for q, e in (report.get("queries") or {}).items():
        r = e.get("result")
        print(f"'{q}': " + (f"{r['returned']} posts, {r['distinct_channels']} channels"
                            if r else e.get("skipped", "failed")))
    if report.get("search_global"):
        g = report["search_global"]
        print(f"searchGlobal '{g['query']}': {g['channels_found']} channels, "
              f"{g['channels_not_joined']} not joined")
    for err in report["errors"]:
        print("error:", err)
    print(f"\nFull report: {out}")


def main(argv=None) -> None:
    p = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    p.add_argument("--hashtags", nargs="*", default=DEFAULT_HASHTAGS)
    p.add_argument("--queries", nargs="*", default=DEFAULT_QUERIES,
                   help="keyword searches; run only while free")
    p.add_argument("--limit", type=int, default=50)
    p.add_argument("--max-age-hours", type=int, default=48)
    p.add_argument("--no-global", action="store_true", help="skip the searchGlobal check")
    p.add_argument("--out", type=Path, default=STATE_DIR / "telegram_search_probe.json")
    args = p.parse_args(argv)
    _load_env()
    report = asyncio.run(run(args))
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(json.dumps(report, indent=2, ensure_ascii=False))
    print_summary(report, args.out)


if __name__ == "__main__":
    main()
