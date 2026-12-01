"""POST /videos/story: recipe story videos (cover, steps, ingredients + call to action) from image URLs.

Images are downloaded when the request arrives, so a dead link is reported at
once. The top image (and a ready-made cover, when it is the only cover source)
must download; a step, bottom or final image that fails is left out and the
video uses a crop of the top photo instead, with a note in `warnings`.
"""
import asyncio
import hashlib
import io
import logging
from pathlib import Path
from typing import Any
from uuid import uuid4

from fastapi import HTTPException, Request
from PIL import Image
from pydantic import BaseModel, ConfigDict, Field
from slugify import slugify

from api_functions.images import build_absolute_url, safe_filename
from api_functions.remote_media import RemoteMediaError, fetch_image
from api_functions.video_jobs import (
    job_dir,
    job_path,
    new_callback_state,
    now_utc_iso,
    sanitize_job,
    schedule_generation,
    write_job_file,
)
from config.settings import MUSIC_DIR, MUSIC_EXTENSIONS
from scripts.generate_recipe_story_video import StorySpec, StoryStep, validate_spec

logger = logging.getLogger("uvicorn.error").getChild("img_handler.story_videos")


class StoryStepIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    headline: str = Field(min_length=1, max_length=60)
    detail: str = Field(default="", max_length=90)
    image_url: str = ""


class StoryVideoRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    title: str = Field(min_length=1, max_length=120)
    subtitle: str = Field(default="", max_length=80)
    brand: str = Field(default="", max_length=60)
    style: str = "ruled_band"
    accent_hex: str = ""

    top_image_url: str = ""
    bottom_image_url: str = ""
    cover_image_url: str = ""
    final_image_url: str = ""

    steps: list[StoryStepIn] = Field(min_length=1, max_length=4)
    ingredients: list[str] = Field(min_length=1, max_length=40)
    ingredients_title: str = Field(default="What you need", max_length=40)
    max_ingredients: int = Field(default=10, ge=1, le=12)
    more_count: int | None = Field(default=None, ge=0, le=99)
    cta_title: str = Field(default="Full recipe with amounts", max_length=60)
    cta_detail: str = Field(default="Tap Visit", max_length=60)

    music: str = Field(default="", max_length=120)
    music_volume: float = Field(default=0.5, ge=0.0, le=1.0)
    music_start: float = Field(default=0.0, ge=0.0, le=600.0)

    cover_duration: float = 3.0
    step_duration: float = 2.6
    final_duration: float = 4.0
    transition: str = "slide_left"
    transition_duration: float = 0.4
    loop_back: bool = True
    fps: int = 30

    name: str = Field(default="", max_length=80)
    callback_url: str = ""
    callback_bearer_token: str = ""


def list_music_tracks() -> list[str]:
    if not MUSIC_DIR.is_dir():
        return []
    return sorted(
        path.name
        for path in MUSIC_DIR.iterdir()
        if path.is_file() and path.suffix.lower() in MUSIC_EXTENSIONS
    )


def resolve_music(choice: str, seed: str) -> str | None:
    """'' means no music, 'auto' picks a track from the library, anything else names a track in it."""
    choice = (choice or "").strip()
    if not choice:
        return None
    tracks = list_music_tracks()
    if choice == "auto":
        if not tracks:
            raise HTTPException(status_code=400, detail="music is 'auto' but the music library is empty")
        return tracks[int(hashlib.sha256(seed.encode()).hexdigest(), 16) % len(tracks)]
    name = safe_filename(choice)
    if name not in tracks:
        raise HTTPException(status_code=400, detail=f"Unknown music track {name!r}")
    return name


def _fetch_and_check(url: str) -> tuple[bytes, str]:
    data, ext = fetch_image(url)
    try:
        with Image.open(io.BytesIO(data)) as image:
            image.load()
    except Exception as exc:  # truncated or otherwise unreadable image
        raise RemoteMediaError("could not be decoded as an image") from exc
    return data, ext


async def _download(urls: dict[str, str]) -> tuple[dict[str, tuple[bytes, str]], dict[str, str]]:
    async def one(key: str, url: str):
        try:
            return key, await asyncio.to_thread(_fetch_and_check, url), None
        except RemoteMediaError as exc:
            return key, None, str(exc)

    results = await asyncio.gather(*(one(key, url) for key, url in urls.items()))
    fetched = {key: value for key, value, error in results if value is not None}
    errors = {key: error for key, value, error in results if error is not None}
    return fetched, errors


def _field_name(key: str) -> str:
    if key.startswith("step_"):
        return f"steps[{int(key.split('_')[1]) - 1}].image_url"
    return f"{key}_image_url"


async def create_story_video_job(request: Request, body: StoryVideoRequest) -> dict[str, Any]:
    if not body.top_image_url.strip() and not body.cover_image_url.strip():
        raise HTTPException(status_code=400, detail="Give top_image_url (the cover is drawn from it) or cover_image_url")

    spec_check = StorySpec(
        title=body.title,
        subtitle=body.subtitle,
        brand=body.brand,
        style=body.style,
        accent_hex=body.accent_hex or None,
        steps=[StoryStep(headline=step.headline, detail=step.detail) for step in body.steps],
        ingredients=body.ingredients,
        ingredients_title=body.ingredients_title,
        max_ingredients=body.max_ingredients,
        more_count=body.more_count,
        cta_title=body.cta_title,
        cta_detail=body.cta_detail,
        cover_duration=body.cover_duration,
        step_duration=body.step_duration,
        final_duration=body.final_duration,
        transition=body.transition,
        transition_duration=body.transition_duration,
        loop_back=body.loop_back,
        fps=body.fps,
    )
    try:
        validate_spec(spec_check, require_images=False)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    callback_state = new_callback_state(body.callback_url, body.callback_bearer_token)
    job_id = uuid4().hex
    music_file = resolve_music(body.music, seed=job_id)

    urls = {
        key: url.strip()
        for key, url in (
            ("top", body.top_image_url),
            ("bottom", body.bottom_image_url),
            ("cover", body.cover_image_url),
            ("final", body.final_image_url),
            *((f"step_{number}", step.image_url) for number, step in enumerate(body.steps, start=1)),
        )
        if url and url.strip()
    }
    fetched, errors = await _download(urls)

    warnings = []
    if "top" in errors:
        raise HTTPException(status_code=422, detail=f"top_image_url {errors['top']}")
    if "cover" in errors:
        if "top" not in fetched:
            raise HTTPException(status_code=422, detail=f"cover_image_url {errors['cover']}")
        warnings.append(f"cover_image_url {errors['cover']}; the cover was drawn from the top image instead")
    for key, error in errors.items():
        if key in {"top", "cover"}:
            continue
        fallback = {
            "bottom": "the cover's bottom slot shows a tighter crop of the top image instead",
            "final": "the end card's background is the bottom or top image instead",
        }.get(key, "this step shows a crop of the top image instead")
        warnings.append(f"{_field_name(key)} {error}; {fallback}")

    sources = {}
    for key, (data, ext) in fetched.items():
        path = job_dir(job_id) / f"{key}{ext}"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
        sources[key] = str(path)

    stem = slugify(body.name or body.title, max_length=60, word_boundary=True) or "recipe"
    status_url = build_absolute_url(str(request.base_url), f"/videos/story/jobs/{job_id}")
    created_at = now_utc_iso()
    payload = {
        "job_id": job_id,
        "kind": "story",
        "status": "queued",
        "created_at": created_at,
        "updated_at": created_at,
        "base_url": str(request.base_url),
        "status_url": status_url,
        "source": {"slug_stem": stem},
        "sources": sources,
        "parameters": {
            "title": body.title,
            "subtitle": body.subtitle,
            "brand": body.brand,
            "style": body.style,
            "accent_hex": body.accent_hex,
            "steps": [{"headline": step.headline, "detail": step.detail} for step in body.steps],
            "ingredients": body.ingredients,
            "ingredients_title": body.ingredients_title,
            "max_ingredients": body.max_ingredients,
            "more_count": body.more_count,
            "cta_title": body.cta_title,
            "cta_detail": body.cta_detail,
            "music_file": music_file,
            "music_volume": body.music_volume,
            "music_start": body.music_start,
            "cover_duration": body.cover_duration,
            "step_duration": body.step_duration,
            "final_duration": body.final_duration,
            "transition": body.transition,
            "transition_duration": body.transition_duration,
            "loop_back": body.loop_back,
            "fps": body.fps,
        },
        "warnings": warnings,
        "result": None,
        "error": None,
        "callback": callback_state,
    }
    write_job_file(job_path(job_id), payload)
    logger.info(
        "Queued story video job job_id=%s title=%r steps=%s style=%s music=%s warnings=%s callback_url=%s",
        job_id,
        body.title,
        len(body.steps),
        body.style,
        music_file or "-",
        len(warnings),
        callback_state["url"] or "-",
    )
    schedule_generation(job_id)
    return sanitize_job(payload)


def music_library() -> dict[str, Any]:
    tracks = list_music_tracks()
    return {"count": len(tracks), "tracks": tracks}
