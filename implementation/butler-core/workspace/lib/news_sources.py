"""Deterministic evidence collector for Boris's AI Butler News video.

Mirrors the Bamberg collector: fetch structured feeds BEFORE the editorial
worker runs so the episode is built from a complete evidence pack, and learn
sources adaptively — domains the episodes actually cite get RSS-discovered and
join the permanent fetch list with growing confidence (Boris 2026-07-20:
«постепенно собирай сайты с высокой уверенностью»).

Sections (Boris 2026-07-20): local Gurnee/Lake County → Illinois → US → world,
then AI, software development, science, business, markets, crypto.
"""
from __future__ import annotations

import datetime as dt
import json
import os
import re
import xml.etree.ElementTree as ET
import zoneinfo
from collections import Counter
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

import requests

CT = zoneinfo.ZoneInfo("America/Chicago")
USER_AGENT = os.environ.get(
    "BUTLER_USER_AGENT",
    "AIButlerNewsCollector/1.0 (personal news service; https://github.com/t-boris/iButler)",
)
WORKSPACE = Path.home() / ".openclaw" / "workspace-butler"
EVIDENCE_DIR = WORKSPACE / "state" / "news-evidence"
STATS_PATH = WORKSPACE / "state" / "news-source-stats.json"
ADAPTIVE_PATH = WORKSPACE / "state" / "news-adaptive-feeds.json"
RUNS_ROOT = WORKSPACE / "runs" / "news-video"

CORE_FEEDS: dict[str, dict[str, str]] = {
    # section -> feeds
    "local": {
        "lake-mchenry-scanner": "https://www.lakemchenryscanner.com/feed/",
        "google-news-gurnee-lake-county": (
            "https://news.google.com/rss/search?q=(Gurnee%20OR%20%22Lake%20County%22)%20Illinois%20when:2d&hl=en-US&gl=US&ceid=US:en"
        ),
    },
    "state": {
        "google-news-illinois": (
            "https://news.google.com/rss/search?q=Illinois%20(Pritzker%20OR%20Springfield%20OR%20law%20OR%20tax%20OR%20Chicago)%20when:2d&hl=en-US&gl=US&ceid=US:en"
        ),
    },
    "us": {
        "google-news-us-top": "https://news.google.com/rss?hl=en-US&gl=US&ceid=US:en",
    },
    "world": {
        "google-news-world": (
            "https://news.google.com/rss/headlines/section/topic/WORLD?hl=en-US&gl=US&ceid=US:en"
        ),
    },
    "ukraine": {
        "google-news-ukraine-war": (
            "https://news.google.com/rss/search?q=(Ukraine%20OR%20Russia)%20(strike%20OR%20front%20OR%20offensive%20OR%20talks%20OR%20sanctions)%20when:1d&hl=en-US&gl=US&ceid=US:en"
        ),
    },
    "ai": {
        "techcrunch-ai": "https://techcrunch.com/category/artificial-intelligence/feed/",
        "google-news-ai": (
            "https://news.google.com/rss/search?q=(OpenAI%20OR%20Anthropic%20OR%20%22open%20source%20model%22%20OR%20LLM%20OR%20%22AI%20model%22)%20when:1d&hl=en-US&gl=US&ceid=US:en"
        ),
    },
    "swdev": {
        "hn-frontpage": "https://hnrss.org/frontpage",
        "google-news-swdev": (
            "https://news.google.com/rss/search?q=(GitHub%20OR%20TypeScript%20OR%20Python%20OR%20Kubernetes%20OR%20%22developer%20tools%22%20OR%20framework%20release)%20when:2d&hl=en-US&gl=US&ceid=US:en"
        ),
    },
    "science": {
        "sciencedaily-top": "https://www.sciencedaily.com/rss/top/science.xml",
    },
    "business": {
        "google-news-business": (
            "https://news.google.com/rss/headlines/section/topic/BUSINESS?hl=en-US&gl=US&ceid=US:en"
        ),
    },
    "markets": {
        "cnbc-markets": "https://www.cnbc.com/id/20910258/device/rss/rss.html",
    },
    "crypto": {
        "coindesk": "https://www.coindesk.com/arc/outboundfeeds/rss/",
    },
}

ADAPTIVE_EXCLUDE = {
    "commons.wikimedia.org", "news.google.com", "youtube.com", "youtu.be",
    "openstreetmap.org", "vault", "brightsky.dev", "api.brightsky.dev",
}
ADAPTIVE_MIN_CITATIONS = 3
ADAPTIVE_WINDOW_DAYS = 14
MAX_ITEMS_PER_FEED = 20

# AI search layer (Boris 2026-07-20: «поиск не только через Сонет — x.ai или
# Perplexity»): a Perplexity sonar sweep per section supplements the RSS pack
# with live-search candidates. Findings are CANDIDATES ONLY — the editorial
# worker must still open and verify the cited publisher pages.
PPLX_API = "https://api.perplexity.ai/chat/completions"
PPLX_MODEL = "sonar"
PPLX_QUERIES: dict[str, str] = {
    "local": "Most important verified news from Gurnee and Lake County, Illinois in the last 24 hours",
    "state": "Most important Illinois state news (politics, laws, taxes, Chicago) in the last 24 hours",
    "us": "Top verified US national news stories of the last 12 hours",
    "world": "Top verified world news stories of the last 12 hours",
    "ukraine": "Latest verified factual developments in the Russia-Ukraine war in the last 24 hours: strikes, front line, talks, sanctions — facts and numbers only",
    "ai": "Most significant AI industry news of the last 24 hours: model releases, OpenAI, Anthropic, Google, open source models",
    "swdev": "Most significant software development news of the last 24 hours: language/framework/tool releases, GitHub, developer ecosystem",
    "science": "Most significant peer-reviewed science news of the last 48 hours",
    "business": "Top verified business news of the last 24 hours",
    "markets": "US stock market today: index levels, notable movers, macro data released today, with numbers",
    "crypto": "Top verified cryptocurrency news of the last 24 hours with prices",
}


def _perplexity_key() -> str | None:
    try:
        cfg = json.loads((Path.home() / ".openclaw" / "openclaw.json").read_text(encoding="utf-8"))
        return cfg["plugins"]["entries"]["perplexity"]["config"]["webSearch"]["apiKey"]
    except (OSError, KeyError, ValueError):
        return None


def perplexity_search(query: str, api_key: str) -> dict[str, Any]:
    resp = requests.post(
        PPLX_API,
        headers={"Authorization": f"Bearer {api_key}", "User-Agent": USER_AGENT},
        json={
            "model": PPLX_MODEL,
            "messages": [
                {
                    "role": "system",
                    "content": (
                        "You are a news scout. Report only stories you can cite with a source URL. "
                        "For each story: headline, one factual sentence, publisher. No opinion."
                    ),
                },
                {"role": "user", "content": f"{query}. List up to 6 stories."},
            ],
            "max_tokens": 700,
        },
        timeout=90,
    )
    resp.raise_for_status()
    data = resp.json()
    return {
        "summary": (data.get("choices") or [{}])[0].get("message", {}).get("content", ""),
        "results": [
            {
                "title": r.get("title", ""),
                "url": r.get("url", ""),
                "date": r.get("date", ""),
            }
            for r in (data.get("search_results") or data.get("citations") or [])
            if isinstance(r, dict)
        ][:10],
    }


def _get(url: str, timeout: int = 20) -> requests.Response:
    return requests.get(url, headers={"User-Agent": USER_AGENT}, timeout=timeout)


def _text(node: ET.Element | None) -> str:
    return (node.text or "").strip() if node is not None else ""


def fetch_feed(url: str) -> list[dict[str, str]]:
    resp = _get(url)
    resp.raise_for_status()
    root = ET.fromstring(resp.content.lstrip())
    entries = []
    for item in root.iter("item"):
        source = item.find("source")
        entries.append(
            {
                "title": _text(item.find("title")),
                "link": _text(item.find("link")),
                "published": _text(item.find("pubDate")),
                "publisher": _text(source) or urlparse(_text(item.find("link"))).netloc,
            }
        )
        if len(entries) >= MAX_ITEMS_PER_FEED:
            break
    return entries


def _domain(url: str) -> str:
    netloc = urlparse(url).netloc.lower()
    return netloc[4:] if netloc.startswith("www.") else netloc


def discover_feed(domain: str) -> str | None:
    base = f"https://{domain}"
    try:
        html = _get(base, timeout=15).text[:200_000]
        match = re.search(
            r'<link[^>]+type="application/(?:rss|atom)\+xml"[^>]+href="([^"]+)"', html
        ) or re.search(
            r'<link[^>]+href="([^"]+)"[^>]+type="application/(?:rss|atom)\+xml"', html
        )
        if match:
            href = match.group(1)
            if href.startswith("http"):
                return href
            return base + (href if href.startswith("/") else "/" + href)
    except Exception:  # noqa: BLE001
        pass
    for path in ("/feed/", "/rss", "/feed", "/rss.xml"):
        try:
            resp = _get(base + path, timeout=10)
            if resp.status_code == 200 and b"<rss" in resp.content[:2000]:
                return base + path
        except Exception:  # noqa: BLE001
            continue
    return None


def update_source_stats() -> dict[str, Any]:
    """Citation counting over recent episodes; promote hot domains to feeds."""
    cutoff = dt.datetime.now(CT).date() - dt.timedelta(days=ADAPTIVE_WINDOW_DAYS)
    counts: Counter[str] = Counter()
    for episode_path in sorted(RUNS_ROOT.glob("*/episode.json")):
        try:
            episode = json.loads(episode_path.read_text(encoding="utf-8"))
            as_of = str(episode.get("as_of", ""))[:10]
            if as_of and as_of < cutoff.isoformat():
                continue
            for source in episode.get("sources", []):
                url = str(source.get("url", ""))
                if url.startswith("http"):
                    counts[_domain(url)] += 1
        except (OSError, ValueError):
            continue
    STATS_PATH.parent.mkdir(parents=True, exist_ok=True)
    STATS_PATH.write_text(
        json.dumps(
            {
                "updated_at": dt.datetime.now().astimezone().isoformat(),
                "window_days": ADAPTIVE_WINDOW_DAYS,
                "citations": dict(counts.most_common()),
            },
            indent=2, ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    adaptive = {}
    if ADAPTIVE_PATH.is_file():
        adaptive = json.loads(ADAPTIVE_PATH.read_text(encoding="utf-8"))
    known = {
        _domain(u) for feeds in CORE_FEEDS.values() for u in feeds.values()
    } | {
        _domain(f["feed"]) for f in adaptive.values() if isinstance(f, dict) and f.get("feed")
    }
    promoted = []
    for domain, count in counts.items():
        if (
            count < ADAPTIVE_MIN_CITATIONS
            or domain in known
            or domain in adaptive
            or domain in ADAPTIVE_EXCLUDE
        ):
            continue
        feed = discover_feed(domain)
        adaptive[domain] = {
            "citations": count,
            "feed": feed,
            "confidence": "high" if count >= 2 * ADAPTIVE_MIN_CITATIONS else "growing",
            "discovered_at": dt.datetime.now().astimezone().isoformat(),
        }
        if feed:
            promoted.append({"domain": domain, "feed": feed, "citations": count})
    ADAPTIVE_PATH.write_text(json.dumps(adaptive, indent=2, ensure_ascii=False), encoding="utf-8")
    return {"citations": dict(counts.most_common(10)), "promoted_now": promoted}


def collect(slot: str) -> dict[str, Any]:
    if slot not in ("morning", "evening"):
        raise ValueError(f"invalid slot: {slot}")
    adaptive_feeds: dict[str, str] = {}
    if ADAPTIVE_PATH.is_file():
        for domain, meta in json.loads(ADAPTIVE_PATH.read_text(encoding="utf-8")).items():
            if isinstance(meta, dict) and meta.get("feed"):
                adaptive_feeds[f"adaptive-{domain}"] = meta["feed"]
    pack: dict[str, Any] = {
        "schema_version": "butler-news-evidence/v1",
        "generated_at": dt.datetime.now().astimezone().isoformat(),
        "slot": slot,
        "sections": {},
        "adaptive_extras": {},
        "feed_errors": {},
    }
    for section, feeds in CORE_FEEDS.items():
        pack["sections"][section] = {}
        for name, url in feeds.items():
            try:
                pack["sections"][section][name] = fetch_feed(url)
            except Exception as exc:  # noqa: BLE001
                pack["feed_errors"][name] = str(exc)
    for name, url in adaptive_feeds.items():
        try:
            pack["adaptive_extras"][name] = fetch_feed(url)
        except Exception as exc:  # noqa: BLE001
            pack["feed_errors"][name] = str(exc)
    pplx_key = _perplexity_key()
    pack["ai_search"] = {}
    if pplx_key:
        for section, query in PPLX_QUERIES.items():
            try:
                pack["ai_search"][section] = perplexity_search(query, pplx_key)
            except Exception as exc:  # noqa: BLE001
                pack["feed_errors"][f"pplx-{section}"] = str(exc)
    else:
        pack["feed_errors"]["pplx"] = "no perplexity api key in openclaw.json"
    try:
        pack["adaptive"] = update_source_stats()
    except Exception as exc:  # noqa: BLE001
        pack["adaptive_error"] = str(exc)
    EVIDENCE_DIR.mkdir(parents=True, exist_ok=True)
    out_path = EVIDENCE_DIR / f"{dt.datetime.now(CT).date().isoformat()}-{slot}.json"
    out_path.write_text(json.dumps(pack, indent=2, ensure_ascii=False), encoding="utf-8")
    pack["evidence_path"] = str(out_path)
    return pack
