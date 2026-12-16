from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path

from fastapi import FastAPI, HTTPException, Query
from fastapi.responses import FileResponse

from scraper import scrape

BASE_DIR = Path(__file__).resolve().parent
VIDEO_FILE = BASE_DIR / "data" / "videos.json"
app = FastAPI(title="Viral X Videos")


def load_videos() -> list[dict]:
    if not VIDEO_FILE.exists():
        return []
    return json.loads(VIDEO_FILE.read_text())


async def refresh_on_startup() -> None:
    try:
        await scrape()
    except Exception as exc:
        print(f"Startup refresh failed: {exc}")


@app.on_event("startup")
async def refresh_if_empty() -> None:
    if not load_videos():
        asyncio.create_task(refresh_on_startup())


@app.get("/")
async def index() -> FileResponse:
    return FileResponse(BASE_DIR / "index.html")


@app.get("/api/videos")
async def videos(category: str = Query("All")) -> list[dict]:
    items = load_videos()
    return items if category == "All" else [item for item in items if item.get("category") == category]


@app.post("/api/refresh")
async def refresh(secret: str = Query("")) -> dict[str, int]:
    expected = os.getenv("REFRESH_SECRET", "")
    if not expected or secret != expected:
        raise HTTPException(status_code=403, detail="Invalid refresh secret")
    before = {item["id"] for item in load_videos()}
    items = await asyncio.to_thread(asyncio.run, scrape())
    return {"added": len({item["id"] for item in items} - before), "total": len(items)}
