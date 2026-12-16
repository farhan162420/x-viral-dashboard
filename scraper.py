import json
import math
import os
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import httpx

APIFY_TOKEN = os.getenv("APIFY_TOKEN", "").strip()
ACTOR_ID = "kaitoeasyapi~twitter-x-data-tweet-scraper-pay-per-result-cheapest"
APIFY_ENDPOINT = f"https://api.apify.com/v2/acts/{ACTOR_ID}/run-sync-get-dataset-items"

DATA_DIR = Path("data")
VIDEOS_FILE = DATA_DIR / "videos.json"

CATEGORY_QUERIES: dict[str, list[str]] = {
    "Animals": [
        "(dog OR cat OR puppy OR kitten OR wildlife OR bear OR elephant) filter:native_video min_faves:3000 -filter:replies lang:en",
        "(golden retriever OR husky OR orangutan OR owl OR penguin) filter:native_video min_faves:2000 -filter:replies lang:en",
    ],
    "Human Interactions": [
        "(wholesome OR heartwarming OR kindness OR strangers OR reaction OR reunion) filter:native_video min_faves:3000 -filter:replies lang:en",
        "(\"faith in humanity\" OR \"made my day\" OR surprise OR crowd) filter:native_video min_faves:2500 -filter:replies lang:en",
    ],
    "Tech": [
        "(AI OR robotics OR robot OR gadget OR engineering OR apple OR tesla OR spacex) filter:native_video min_faves:2000 -filter:replies lang:en",
        "(humanoid OR drone OR \"3d printed\" OR prototype OR invention) filter:native_video min_faves:1500 -filter:replies lang:en",
    ],
    "Nature": [
        "(nature OR storm OR volcano OR ocean OR aurora OR tornado OR lightning) filter:native_video min_faves:2500 -filter:replies lang:en",
        "(waterfall OR glacier OR timelapse OR meteor OR wildlife) filter:native_video min_faves:2000 -filter:replies lang:en",
    ],
}

MAX_ITEMS_PER_CATEGORY = 15


def _parse_created_at(raw: str | None) -> datetime:
    if not raw:
        return datetime.now(timezone.utc)
    for fmt in ("%a %b %d %H:%M:%S %z %Y", "%Y-%m-%dT%H:%M:%S.%fZ", "%Y-%m-%dT%H:%M:%SZ"):
        try:
            dt = datetime.strptime(raw, fmt)
            return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)
        except ValueError:
            continue
    return datetime.now(timezone.utc)


def _extract_best_mp4(tweet: dict[str, Any]) -> tuple[str | None, str | None]:
    """Extract highest-bitrate MP4 URL and thumbnail from Apify tweet payloads."""
    media_lists = [
        tweet.get("extendedEntities", {}).get("media", []),
        tweet.get("entities", {}).get("media", []),
        tweet.get("media", []),
    ]
    for media_items in media_lists:
        if not isinstance(media_items, list):
            continue
        for item in media_items:
            if not isinstance(item, dict):
                continue
            video_info = item.get("video_info") or item.get("videoInfo") or {}
            variants = video_info.get("variants") or []
            mp4s = [
                v for v in variants
                if isinstance(v, dict)
                and v.get("content_type") == "video/mp4"
                and v.get("url")
            ]
            if mp4s:
                best = max(mp4s, key=lambda v: v.get("bitrate") or 0)
                thumb = item.get("media_url_https") or item.get("media_url")
                return best["url"], thumb
    return None, None


def _compute_velocity(likes: int, retweets: int, views: int, age_hours: float) -> float:
    weighted_engagement = likes + (retweets * 2.5) + (views * 0.015)
    # Gravity decay favors fresh viral spikes over stale multi-day posts
    return round(weighted_engagement / math.pow(max(age_hours, 0.5) + 2.0, 1.35), 2)


def _normalize_tweet(tweet: dict[str, Any], category: str) -> dict[str, Any] | None:
    tweet_id = str(tweet.get("id") or tweet.get("id_str") or "").strip()
    if not tweet_id:
        return None

    video_url, thumbnail = _extract_best_mp4(tweet)
    if not video_url:
        return None

    author = tweet.get("author") or tweet.get("user") or {}
    username = author.get("userName") or author.get("screen_name") or "unknown"
    display_name = author.get("name") or username
    avatar = author.get("profilePicture") or author.get("profile_image_url_https") or ""

    likes = int(tweet.get("likeCount") or tweet.get("favorite_count") or 0)
    retweets = int(tweet.get("retweetCount") or tweet.get("retweet_count") or 0)
    replies = int(tweet.get("replyCount") or tweet.get("reply_count") or 0)
    views = int(tweet.get("viewCount") or tweet.get("views") or 0)

    created_dt = _parse_created_at(tweet.get("createdAt") or tweet.get("created_at"))
    age_hours = max((datetime.now(timezone.utc) - created_dt).total_seconds() / 3600.0, 0.1)
    velocity = _compute_velocity(likes, retweets, views, age_hours)

    tweet_url = tweet.get("url") or f"https://x.com/{username}/status/{tweet_id}"

    return {
        "id": tweet_id,
        "category": category,
        "text": (tweet.get("text") or tweet.get("full_text") or "").strip(),
        "video_url": video_url,
        "thumbnail": thumbnail,
        "tweet_url": tweet_url,
        "author": {
            "name": display_name,
            "username": username,
            "avatar": avatar,
        },
        "metrics": {
            "likes": likes,
            "retweets": retweets,
            "replies": replies,
            "views": views,
        },
        "created_at": created_dt.isoformat(),
        "age_hours": round(age_hours, 1),
        "velocity_score": velocity,
    }


async def _fetch_category(client: httpx.AsyncClient, category: str, queries: list[str]) -> list[dict[str, Any]]:
    payload = {
        "searchTerms": queries,
        "queryType": "Top",
        "maxItems": MAX_ITEMS_PER_CATEGORY,
    }
    response = await client.post(
        APIFY_ENDPOINT,
        params={"token": APIFY_TOKEN, "timeout": 90},
        json=payload,
    )
    response.raise_for_status()
    raw_items = response.json()
    if not isinstance(raw_items, list):
        return []

    seen_ids: set[str] = set()
    cleaned: list[dict[str, Any]] = []
    for item in raw_items:
        if not isinstance(item, dict):
            continue
        normalized = _normalize_tweet(item, category)
        if not normalized or normalized["id"] in seen_ids:
            continue
        seen_ids.add(normalized["id"])
        cleaned.append(normalized)

    cleaned.sort(key=lambda x: x["velocity_score"], reverse=True)
    return cleaned


async def refresh_all_videos() -> dict[str, Any]:
    DATA_DIR.mkdir(parents=True, exist_ok=True)

    if not APIFY_TOKEN:
        return load_cached_videos()

    existing = load_cached_videos()
    existing_by_cat: dict[str, list[dict[str, Any]]] = existing.get("categories", {})
    updated_categories: dict[str, list[dict[str, Any]]] = {}

    async with httpx.AsyncClient(timeout=100.0) as client:
        for category, queries in CATEGORY_QUERIES.items():
            try:
                fresh = await _fetch_category(client, category, queries)
                if fresh:
                    updated_categories[category] = fresh
                else:
                    updated_categories[category] = existing_by_cat.get(category, [])
            except Exception as exc:
                print(f"[scraper] Failed to fetch {category}: {exc}")
                updated_categories[category] = existing_by_cat.get(category, [])

    result = {
        "updated_at": datetime.now(timezone.utc).isoformat(),
        "categories": updated_categories,
    }
    VIDEOS_FILE.write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
    return result


def load_cached_videos() -> dict[str, Any]:
    if VIDEOS_FILE.exists():
        try:
            return json.loads(VIDEOS_FILE.read_text(encoding="utf-8"))
        except Exception:
            pass
    return {
        "updated_at": None,
        "categories": {cat: [] for cat in CATEGORY_QUERIES},
    }
