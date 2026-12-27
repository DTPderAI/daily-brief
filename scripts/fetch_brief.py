#!/usr/bin/env python3
"""
Daily Brief RSS aggregator (stdlib only).
Fetches curated English feeds across 4 pillars, selects 3 top fresh stories
per pillar (12 total), optionally summarizes via GEMINI_API_KEY if set,
and writes data/brief.json + data/archive/YYYY-MM-DD.json.
"""

from __future__ import annotations

import datetime as dt
import email.utils
import html
import json
import os
import re
import ssl
import sys
import urllib.error
import urllib.request
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import Any

ICT = dt.timezone(dt.timedelta(hours=7))
USER_AGENT = "DailyBriefBot/1.0 (+https://github.com/DTPderAI/daily-brief)"
MAX_PER_TOPIC = 3
MAX_SUMMARY_CHARS = 240

TOPICS: list[dict[str, Any]] = [
    {
        "id": "ai",
        "title": "AI & Frontier",
        "subtitle": "Models, agents, research & practical breakthroughs",
        "accent": "#2563eb",
        "feeds": [
            ("TechCrunch AI", "https://techcrunch.com/category/artificial-intelligence/feed/"),
            ("MIT Tech Review", "https://www.technologyreview.com/topic/artificial-intelligence/feed"),
            ("The Verge AI", "https://www.theverge.com/rss/ai-artificial-intelligence/index.xml"),
            ("Hugging Face", "https://huggingface.co/blog/feed.xml"),
            ("OpenAI News", "https://openai.com/news/rss.xml"),
        ],
    },
    {
        "id": "tech",
        "title": "Technology",
        "subtitle": "Software, hardware, platforms & engineering shifts",
        "accent": "#0f766e",
        "feeds": [
            ("Ars Technica", "https://feeds.arstechnica.com/arstechnica/technology-lab"),
            ("The Verge", "https://www.theverge.com/rss/index.xml"),
            ("TechCrunch", "https://techcrunch.com/feed/"),
            ("Hacker News", "https://hnrss.org/frontpage?count=12"),
        ],
    },
    {
        "id": "markets",
        "title": "Markets & Macro",
        "subtitle": "Global equities, rates, commodities & economy",
        "accent": "#b45309",
        "feeds": [
            ("CNBC Markets", "https://search.cnbc.com/rs/search/combinedcms/view.xml?partnerId=wrss01&id=15839135"),
            ("CNBC Economy", "https://search.cnbc.com/rs/search/combinedcms/view.xml?partnerId=wrss01&id=20910258"),
            ("MarketWatch", "https://feeds.content.dowjones.io/public/rss/mw_marketpulse"),
            ("Yahoo Finance", "https://finance.yahoo.com/rss/topstories"),
        ],
    },
    {
        "id": "trends",
        "title": "Emerging Trends",
        "subtitle": "Rising ideas, startups, culture & future signals",
        "accent": "#7c3aed",
        "feeds": [
            ("Hacker News Best", "https://hnrss.org/best?count=12"),
            ("MIT Tech Review", "https://www.technologyreview.com/feed/"),
            ("Wired", "https://www.wired.com/feed/rss"),
            ("TechCrunch Startups", "https://techcrunch.com/category/startups/feed/"),
        ],
    },
]

TAG_RE = re.compile(r"<[^>]+>")
WS_RE = re.compile(r"\s+")
NOISE_RE = re.compile(
    r"(Article URL:|Comments URL:|Points:\s*\d+|#\s*Comments:\s*\d+|The post .+ appeared first on .+\.?)",
    re.IGNORECASE,
)


def strip_html(raw: str) -> str:
    if not raw:
        return ""
    text = html.unescape(raw)
    text = TAG_RE.sub(" ", text)
    text = html.unescape(text)
    text = NOISE_RE.sub(" ", text)
    text = WS_RE.sub(" ", text).strip()
    return text


def truncate_clean(text: str, limit: int = MAX_SUMMARY_CHARS) -> str:
    if len(text) <= limit:
        return text
    cut = text[:limit].rsplit(" ", 1)[0].rstrip(" ,;:-")
    return cut + "…"


def parse_date(raw: str | None) -> dt.datetime | None:
    if not raw:
        return None
    raw = raw.strip()
    try:
        parsed = email.utils.parsedate_to_datetime(raw)
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=dt.timezone.utc)
        return parsed.astimezone(ICT)
    except Exception:
        pass
    try:
        iso = raw.replace("Z", "+00:00")
        parsed = dt.datetime.fromisoformat(iso)
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=dt.timezone.utc)
        return parsed.astimezone(ICT)
    except Exception:
        return None


def fetch_url(url: str, timeout: int = 12) -> bytes:
    req = urllib.request.Request(
        url,
        headers={
            "User-Agent": USER_AGENT,
            "Accept": "application/rss+xml, application/atom+xml, application/xml, text/xml;q=0.9, */*;q=0.8",
        },
    )
    ctx = ssl.create_default_context()
    with urllib.request.urlopen(req, timeout=timeout, context=ctx) as resp:
        return resp.read()


def local_name(tag: str) -> str:
    return tag.split("}", 1)[-1].lower() if "}" in tag else tag.lower()


def parse_feed(xml_bytes: bytes, source_name: str) -> list[dict[str, Any]]:
    items: list[dict[str, Any]] = []
    try:
        root = ET.fromstring(xml_bytes)
    except ET.ParseError:
        return items

    for elem in root.iter():
        lname = local_name(elem.tag)
        if lname not in ("item", "entry"):
            continue

        title = ""
        link = ""
        summary = ""
        published: dt.datetime | None = None

        for child in elem:
            cname = local_name(child.tag)
            text = (child.text or "").strip()
            if cname == "title" and not title:
                title = strip_html(text)
            elif cname == "link":
                href = child.attrib.get("href", "").strip()
                rel = child.attrib.get("rel", "alternate").lower()
                if href and (not link or rel == "alternate"):
                    link = href
                elif text and not link:
                    link = text
            elif cname in ("description", "summary", "content", "encoded") and not summary:
                cleaned = strip_html(text)
                if len(cleaned) >= 24:
                    summary = cleaned
            elif cname in ("pubdate", "published", "updated") and published is None:
                published = parse_date(text)

        if not title or not link.startswith(("http://", "https://")):
            continue
        lower_link = link.lower()
        if any(skip in lower_link for skip in ("/make-it/", "/review/", "/shopping/", "/select/")):
            continue

        if not summary:
            summary = f"Latest coverage from {source_name}. Click through or save the link to Antigravity for a full deep read."

        items.append(
            {
                "title": title,
                "url": link,
                "source": source_name,
                "summary": truncate_clean(summary),
                "published_at": published.isoformat() if published else None,
                "published_ts": published.timestamp() if published else 0.0,
            }
        )
    return items


def norm_key(title: str) -> str:
    return re.sub(r"[^a-z0-9]+", "", title.lower())[:60]


def select_topic_stories(
    topic: dict[str, Any], seen_urls: set[str], seen_titles: set[str]
) -> list[dict[str, Any]]:
    candidates: list[dict[str, Any]] = []
    for source_name, feed_url in topic["feeds"]:
        try:
            raw = fetch_url(feed_url)
            candidates.extend(parse_feed(raw, source_name))
        except Exception as exc:
            print(f"[warn] {topic['id']}/{source_name}: {exc}", file=sys.stderr)

    candidates.sort(key=lambda x: x["published_ts"], reverse=True)

    picked: list[dict[str, Any]] = []
    used_sources: set[str] = set()

    # Pass 1: maximize source diversity
    for item in candidates:
        tkey = norm_key(item["title"])
        if item["url"] in seen_urls or tkey in seen_titles:
            continue
        if item["source"] in used_sources:
            continue
        picked.append(item)
        used_sources.add(item["source"])
        seen_urls.add(item["url"])
        seen_titles.add(tkey)
        if len(picked) >= MAX_PER_TOPIC:
            return picked

    # Pass 2: fill remaining slots if fewer than 3 distinct sources returned items
    for item in candidates:
        if len(picked) >= MAX_PER_TOPIC:
            break
        tkey = norm_key(item["title"])
        if item["url"] in seen_urls or tkey in seen_titles:
            continue
        picked.append(item)
        seen_urls.add(item["url"])
        seen_titles.add(tkey)

    return picked


def optional_gemini_polish(topics_out: list[dict[str, Any]]) -> bool:
    api_key = os.environ.get("GEMINI_API_KEY", "").strip()
    if not api_key:
        return False

    flat = []
    for t in topics_out:
        for idx, s in enumerate(t["stories"]):
            flat.append({"id": f"{t['id']}_{idx}", "title": s["title"], "summary": s["summary"]})

    prompt = (
        "Rewrite each news summary into 1-2 crisp, neutral executive sentences (max 38 words) in clear English. "
        "Keep strictly factual using only the provided text. Return ONLY a JSON object mapping each id to the rewritten summary.\n\n"
        + json.dumps(flat, ensure_ascii=False)
    )
    payload = json.dumps(
        {
            "contents": [{"parts": [{"text": prompt}]}],
            "generationConfig": {"responseMimeType": "application/json", "temperature": 0.2},
        }
    ).encode("utf-8")
    url = f"https://generativelanguage.googleapis.com/v1beta/models/gemini-2.5-flash:generateContent?key={api_key}"
    req = urllib.request.Request(
        url, data=payload, headers={"Content-Type": "application/json"}, method="POST"
    )
    try:
        with urllib.request.urlopen(req, timeout=25) as resp:
            data = json.loads(resp.read().decode("utf-8"))
        text = data["candidates"][0]["content"]["parts"][0]["text"]
        polished = json.loads(text)
        for t in topics_out:
            for idx, s in enumerate(t["stories"]):
                key = f"{t['id']}_{idx}"
                if isinstance(polished.get(key), str) and polished[key].strip():
                    s["summary"] = polished[key].strip()
        return True
    except Exception as exc:
        print(f"[warn] Gemini polish skipped: {exc}", file=sys.stderr)
        return False


def main() -> int:
    out_root = Path(sys.argv[1]) if len(sys.argv) > 1 else Path(__file__).resolve().parent.parent
    data_dir = out_root / "data"
    archive_dir = data_dir / "archive"
    data_dir.mkdir(parents=True, exist_ok=True)
    archive_dir.mkdir(parents=True, exist_ok=True)

    now = dt.datetime.now(ICT)
    seen_urls: set[str] = set()
    seen_titles: set[str] = set()
    topics_out: list[dict[str, Any]] = []

    for topic in TOPICS:
        stories = select_topic_stories(topic, seen_urls, seen_titles)
        for rank, s in enumerate(stories, start=1):
            s["rank"] = rank
            s.pop("published_ts", None)
        topics_out.append(
            {
                "id": topic["id"],
                "title": topic["title"],
                "subtitle": topic["subtitle"],
                "accent": topic["accent"],
                "stories": stories,
            }
        )

    ai_polished = optional_gemini_polish(topics_out)
    total_stories = sum(len(t["stories"]) for t in topics_out)

    brief = {
        "edition_date": now.strftime("%Y-%m-%d"),
        "edition_label": now.strftime("%A, %B %d, %Y"),
        "updated_at": now.isoformat(),
        "timezone": "Asia/Ho_Chi_Minh (ICT, UTC+7)",
        "ai_polished": ai_polished,
        "total_stories": total_stories,
        "topics": topics_out,
    }

    (data_dir / "brief.json").write_text(json.dumps(brief, ensure_ascii=False, indent=2), encoding="utf-8")
    (archive_dir / f"{brief['edition_date']}.json").write_text(
        json.dumps(brief, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    print(f"[ok] Wrote {total_stories} stories across {len(topics_out)} topics (ai_polished={ai_polished})")
    return 0 if total_stories > 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
