"""Fetch high-engagement native X videos through Apify's Twitter scraper."""

from __future__ import annotations

import asyncio
import html
import json
import logging
import os
import re
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from pathlib import Path
from typing import Any

import httpx

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
logger = logging.getLogger("viral-x-scraper")

BASE_DIR = Path(__file__).resolve().parent
DATA_DIR = BASE_DIR / "data"
OUTPUT_FILE = DATA_DIR / "videos.json"
APIFY_ENDPOINT = "https://api.apify.com/v2/acts/{actor_id}/run-sync-get-dataset-items"
CATEGORY_HANDLES = {
    "Animals": ["buitengebieden", "AMAZlNGNATURE"],
    "Human": ["GoodNewsMovement", "HumansNoContext"],
    "Tech": ["Rainmaker1973", "engineers_feed"],
    "Nature": ["natureisamazing", "gunsnrosesgirl3"],
}
HANDLE_CATEGORIES = {
    handle.lower(): category
    for category, handles in CATEGORY_HANDLES.items()
    for handle in handles
}
ACTOR_ID = "kaitoeasyapi~twitter-x-data-tweet-scraper-pay-per-result-cheapest"
SEARCH_TERMS = [
    "(dog OR cat OR wildlife) filter:native_video min_faves:3000",
    "(wholesome OR stranger OR reaction) filter:native_video min_faves:3000",
    "(robot OR AI OR gadget OR engineering) filter:native_video min_faves:2000",
    "(nature OR storm OR ocean OR aurora) filter:native_video min_faves:3000",
]
CATEGORY_TERMS = {
    "Animals": {"animal", "animals", "cat", "dog", "wildlife", "pet", "bird", "horse"},
    "Human": {"human", "humans", "people", "person", "wholesome", "impressive", "talent"},
    "Tech": {"tech", "technology", "robot", "robotics", "ai", "engineering", "software"},
    "Nature": {"nature", "landscape", "ocean", "earth", "forest", "space", "mountain"},
}
MP4_RE = re.compile(r"https?://[^\s\"'<>]+?\.mp4(?:\?[^\s\"'<>]*)?", re.I)


def strip_html(value: str) -> str:
    value = re.sub(r"<br\s*/?>", "\n", value or "", flags=re.I)
    return re.sub(r"\s+", " ", html.unescape(re.sub(r"<[^>]+>", "", value))).strip()


def media_candidates(tweet: dict[str, Any]) -> list[dict[str, Any]]:
    candidates: list[dict[str, Any]] = []
    for key in ("mediaDetails", "media", "videos", "extendedEntities", "entities"):
        value = tweet.get(key)
        if isinstance(value, dict):
            value = value.get("media", [])
        if isinstance(value, list):
            candidates.extend(media for media in value if isinstance(media, dict))
    return candidates


def highest_bitrate_mp4(tweet: dict[str, Any]) -> str | None:
    variants: list[tuple[int, str]] = []
    for media in media_candidates(tweet):
        video_info = media.get("video_info") or media.get("videoInfo") or {}
        raw_variants = video_info.get("variants", []) if isinstance(video_info, dict) else []
        if not raw_variants and isinstance(media.get("variants"), list):
            raw_variants = media["variants"]
        for variant in raw_variants:
            if not isinstance(variant, dict):
                continue
            url = str(variant.get("url") or variant.get("src") or "")
            if not url or not MP4_RE.search(url):
                continue
            try:
                bitrate = int(variant.get("bitrate") or 0)
            except (TypeError, ValueError):
                bitrate = 0
            variants.append((bitrate, url))
    if variants:
        return max(variants, key=lambda candidate: candidate[0])[1]
    for media in media_candidates(tweet):
        for key in ("videoUrl", "video_url", "url"):
            url = str(media.get(key) or "")
            if MP4_RE.search(url):
                return url
    for key in ("videoUrl", "video_url", "mp4_url", "mp4Url"):
        url = str(tweet.get(key) or "")
        if MP4_RE.search(url):
            return url
    return None


def tweet_text(tweet: dict[str, Any]) -> str:
    return strip_html(str(tweet.get("text") or tweet.get("fullText") or tweet.get("full_text") or ""))


def classify_category(text: str, fallback: str) -> str:
    words = set(re.findall(r"[a-z0-9]+", text.lower()))
    scores = {category: len(words & terms) for category, terms in CATEGORY_TERMS.items()}
    best = max(scores, key=scores.get)
    return best if scores[best] else fallback


def iso_published(value: Any) -> str:
    if isinstance(value, (int, float)):
        return datetime.fromtimestamp(value, tz=timezone.utc).isoformat()
    raw = str(value or "")
    if raw:
        try:
            return datetime.fromisoformat(raw.replace("Z", "+00:00")).astimezone(timezone.utc).isoformat()
        except ValueError:
            try:
                return parsedate_to_datetime(raw).astimezone(timezone.utc).isoformat()
            except (TypeError, ValueError, OverflowError):
                pass
    return datetime.now(timezone.utc).isoformat()


def normalize(tweet: dict[str, Any], fetched_category: str) -> dict[str, str] | None:
    mp4_url = highest_bitrate_mp4(tweet)
    if not mp4_url:
        return None
    tweet_id = str(tweet.get("id") or tweet.get("id_str") or tweet.get("tweetId") or "")
    if not tweet_id:
        match = re.search(r"/status/(\d+)", str(tweet.get("url") or tweet.get("twitterUrl") or ""))
        tweet_id = match.group(1) if match else mp4_url
    author = tweet.get("author") or tweet.get("user") or {}
    if isinstance(author, dict):
        handle = author.get("userName") or author.get("username") or author.get("screen_name") or "unknown"
    else:
        handle = str(author)
    text = tweet_text(tweet)
    category = HANDLE_CATEGORIES.get(str(handle).lower(), classify_category(text, fetched_category))
    return {
        "id": tweet_id,
        "handle": str(handle).removeprefix("@"),
        "text": text,
        "mp4_url": mp4_url,
        "tweet_url": str(tweet.get("url") or tweet.get("twitterUrl") or tweet.get("tweetUrl") or f"https://x.com/i/status/{tweet_id}"),
        "category": category,
        "published": iso_published(tweet.get("createdAt") or tweet.get("created_at") or tweet.get("date")),
    }


async def scrape() -> list[dict[str, str]]:
    token = os.getenv("APIFY_TOKEN", "").strip()
    if not token:
        raise RuntimeError("APIFY_TOKEN is required")
    payload = {
        "searchTerms": SEARCH_TERMS,
        "maxItems": 40,
        "queryType": "Top",
    }
    logger.info("Apify actor_id=%s input_payload=%s", ACTOR_ID, payload)
    async with httpx.AsyncClient(timeout=120.0, follow_redirects=True, headers={"User-Agent": "viral-x-video-aggregator/1.0"}) as client:
        response = await client.post(
            APIFY_ENDPOINT.format(actor_id=ACTOR_ID),
            params={"token": token},
            json=payload,
        )
        logger.info("Apify status=%s", response.status_code)
        if response.is_error:
            logger.error("Apify error_body=%s", response.text)
        response.raise_for_status()
        raw_items = response.json()
        if not isinstance(raw_items, list):
            logger.warning("Apify raw_item_count=0 raw_item_keys=[] response_type=%s", type(raw_items).__name__)
            raw_items = []
        else:
            keys = sorted({key for item in raw_items if isinstance(item, dict) for key in item.keys()})
            logger.info("Apify raw_item_count=%d raw_item_keys=%s", len(raw_items), keys)
        normalized = []
        for raw in raw_items:
            if isinstance(raw, dict) and "noResults" not in raw:
                author = raw.get("author") or raw.get("user") or {}
                handle = author.get("userName") or author.get("username") or author.get("screen_name") if isinstance(author, dict) else str(author)
                fetched_category = HANDLE_CATEGORIES.get(str(handle).lower(), classify_category(tweet_text(raw), "Human"))
                item = normalize(raw, fetched_category)
                if item:
                    normalized.append(item)
        results = [normalized]
        logger.info("Apify normalized_video_count=%d", len(normalized))
        if not normalized:
            first_keys = sorted(raw_items[0].keys()) if raw_items and isinstance(raw_items[0], dict) else []
            logger.warning("Apify first_raw_item_keys=%s", first_keys)
    merged = {item["id"]: item for group in results for item in group}
    existing = json.loads(OUTPUT_FILE.read_text()) if OUTPUT_FILE.exists() else []
    for item in existing:
        if isinstance(item, dict) and item.get("id") not in merged:
            merged[item["id"]] = item
    videos = sorted(merged.values(), key=lambda item: item.get("published", ""), reverse=True)[:150]
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    OUTPUT_FILE.write_text(json.dumps(videos, indent=2, ensure_ascii=False) + "\n")
    return videos


if __name__ == "__main__":
    asyncio.run(scrape())
