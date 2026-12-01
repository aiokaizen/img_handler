#!/usr/bin/env python3
"""
Recipe story video for Pinterest video pins.

Scenes, in order:
  cover  the pin cover, drawn by one of the pin effects (or a ready-made cover image)
  steps  one to four step scenes: a moving photo over a text panel
  final  ingredient names, "+ N more", and a call-to-action band

The frame is 2:3 (1000x1500) and the video runs about 15 seconds at the
defaults. Everything is readable with the sound off; a music track is optional
and is mixed in after the frames are encoded. The last transition slides back
to the cover, so the loop Pinterest plays has no visible jump.

CLI (spec is the same JSON the /videos/story endpoint takes; image fields may
be local paths or URLs):

    python -m scripts.generate_recipe_story_video spec.json --output out.mp4 [--music track.mp3]
"""
import argparse
import colorsys
import json
import math
import subprocess
from dataclasses import dataclass, field
from functools import lru_cache
from pathlib import Path
from typing import Callable

import imageio.v2 as imageio
import imageio_ffmpeg
import numpy as np
from PIL import Image, ImageDraw, ImageFilter, ImageOps

from api_functions.effects.black_bar import render as render_black_bar
from api_functions.effects.colors import (
    contrasting_text_color,
    derive_palette,
    extract_dominant_colors,
    luminance,
    parse_hex_color,
)
from api_functions.effects.frosted_glass import render as render_frosted_glass
from api_functions.effects.layout import DEFAULT_FRAMING, Framing, OutputSize, cover_crop
from api_functions.effects.title_panel import DEFAULT_ACCENTS as TITLE_PANEL_ACCENTS
from api_functions.effects.title_panel import VALID_STYLES as TITLE_PANEL_STYLES
from api_functions.effects.title_panel import render as render_title_panel
from api_functions.img_processing import (
    BRUSH_SCRIPT_FONT,
    DEFAULT_CONDENSED_FONT,
    DEFAULT_SUBTITLE_FONT,
    DEFAULT_TITLE_FONT,
    GEOMETRIC_BOLD_FONT,
    GEOMETRIC_ITALIC_FONT,
    SERIF_DISPLAY_FONT,
    load_font,
)

RGB = tuple[int, int, int]

W, H = 1000, 1500  # pin_2x3

COVER_STYLES = (*TITLE_PANEL_STYLES, "frosted_glass", "black_bar")
TRANSITION_NAMES = ("slide_left", "fade", "cut")

MAX_STEPS = 4
MAX_INGREDIENTS_SHOWN = 12
LIMITS = {
    "cover_duration": (1.0, 8.0),
    "step_duration": (1.5, 6.0),
    "final_duration": (2.0, 10.0),
    "transition_duration": (0.1, 1.0),
}

# Step scene geometry
PHOTO_H = 920
PANEL_Y = PHOTO_H
PANEL_H = H - PHOTO_H
RULE_H = 10
MARGIN_X = 72
BAR_W, BAR_H, BAR_GAP = 56, 8, 12
BARS_CENTER_Y = H - 58

# Final scene
ROW_GAP = 26

# Photos that have no step picture of their own get a tighter crop of the main
# photo, centered on a different spot for each step.
FALLBACK_FOCI = ((0.32, 0.42), (0.68, 0.58), (0.5, 0.36), (0.4, 0.66))
FALLBACK_ZOOM = 1.45


# --------------------------------------------------------------------------
# Spec
# --------------------------------------------------------------------------


@dataclass
class StoryStep:
    headline: str
    detail: str = ""
    image: Image.Image | None = None


@dataclass
class StorySpec:
    title: str
    steps: list[StoryStep]
    ingredients: list[str]
    top_image: Image.Image | None = None
    bottom_image: Image.Image | None = None
    cover_image: Image.Image | None = None
    final_image: Image.Image | None = None
    subtitle: str = ""
    brand: str = ""
    style: str = "ruled_band"
    accent_hex: str | None = None
    ingredients_title: str = "What you need"
    max_ingredients: int = 10
    more_count: int | None = None
    cta_title: str = "Full recipe with amounts"
    cta_detail: str = "Tap Visit"
    cover_duration: float = 3.0
    step_duration: float = 2.6
    final_duration: float = 4.0
    transition: str = "slide_left"
    transition_duration: float = 0.4
    loop_back: bool = True
    fps: int = 30


def validate_spec(spec: StorySpec, *, require_images: bool = True) -> None:
    """Raise ValueError on the first bad field. `require_images=False` checks the text and timing only."""
    if not spec.title.strip():
        raise ValueError("title must not be empty")
    if spec.style not in COVER_STYLES:
        raise ValueError(f"Unsupported style {spec.style!r} (valid: {', '.join(COVER_STYLES)})")
    if require_images and spec.cover_image is None and spec.top_image is None:
        raise ValueError("Give a top image (the cover is drawn from it) or a ready-made cover image")
    if not 1 <= len(spec.steps) <= MAX_STEPS:
        raise ValueError(f"Give 1 to {MAX_STEPS} steps")
    for number, step in enumerate(spec.steps, start=1):
        if not step.headline.strip():
            raise ValueError(f"Step {number} has an empty headline")
    if not [item for item in spec.ingredients if item.strip()]:
        raise ValueError("Give at least one ingredient")
    if not 1 <= spec.max_ingredients <= MAX_INGREDIENTS_SHOWN:
        raise ValueError(f"max_ingredients must be between 1 and {MAX_INGREDIENTS_SHOWN}")
    if spec.more_count is not None and spec.more_count < 0:
        raise ValueError("more_count must not be negative")
    if spec.transition not in TRANSITION_NAMES:
        raise ValueError(f"Unsupported transition {spec.transition!r} (valid: {', '.join(TRANSITION_NAMES)})")
    for name, (low, high) in LIMITS.items():
        value = getattr(spec, name)
        if not low <= value <= high:
            raise ValueError(f"{name} must be between {low} and {high} seconds")
    if not 24 <= spec.fps <= 60:
        raise ValueError("fps must be between 24 and 60")
    if spec.accent_hex:
        parse_hex_color(spec.accent_hex)


# --------------------------------------------------------------------------
# Type and theme
# --------------------------------------------------------------------------


@dataclass(frozen=True)
class Face:
    path: str
    variant: str | None = None
    axes: tuple[tuple[str, float], ...] = ()
    upper: bool = False
    tracking: float = 0.0  # extra letter spacing, in em

    def font(self, size: int):
        return _font(self, size)

    def text(self, value: str) -> str:
        return value.upper() if self.upper else value


@lru_cache(maxsize=256)
def _font(face: Face, size: int):
    return load_font(face.path, size, variant=face.variant, axes=dict(face.axes) or None)


SERIF_BOLD = Face(SERIF_DISPLAY_FONT, axes=(("Optical Size", 48), ("Weight", 700), ("Softness", 0), ("Wonky", 0)))
PLAYFAIR_BOLD = Face(DEFAULT_TITLE_FONT, variant="Bold")
GEO_CAPS = Face(GEOMETRIC_BOLD_FONT, upper=True, tracking=0.02)
GEO_ITALIC_CAPS = Face(GEOMETRIC_ITALIC_FONT, upper=True, tracking=0.12)
CONDENSED_CAPS = Face(DEFAULT_CONDENSED_FONT, upper=True, tracking=0.02)
SANS_MEDIUM = Face(DEFAULT_SUBTITLE_FONT, variant="Medium")
SANS_SEMIBOLD = Face(DEFAULT_SUBTITLE_FONT, variant="SemiBold")
SANS_BOLD = Face(DEFAULT_SUBTITLE_FONT, variant="Bold")
SANS_BOLD_CAPS = Face(DEFAULT_SUBTITLE_FONT, variant="Bold", upper=True, tracking=0.16)
SCRIPT = Face(BRUSH_SCRIPT_FONT)


@dataclass(frozen=True)
class Theme:
    panel: RGB
    ink: RGB
    muted: RGB
    accent: RGB
    kicker_color: RGB
    on_accent: RGB
    headline: Face
    kicker: Face
    body: Face = SANS_MEDIUM
    cta: Face = SANS_BOLD


WHITE: RGB = (255, 255, 255)
INK: RGB = (16, 14, 12)


def mix(a: RGB, b: RGB, amount: float) -> RGB:
    """`amount` of the way from a to b."""
    return tuple(round(x + (y - x) * amount) for x, y in zip(a, b))


def photo_accent(images: list[Image.Image]) -> RGB:
    """The most common clearly colored tone of the photos (the plain dominant color is often a grey)."""
    colors = extract_dominant_colors(*images, k=8)
    for color in colors:
        hue, saturation, value = colorsys.rgb_to_hsv(*(channel / 255 for channel in color))
        if saturation >= 0.3 and 0.25 <= value <= 0.85:
            return color
    return derive_palette(*images)["primary"]


def build_theme(style: str, accent_hex: str | None, palette_images: list[Image.Image]) -> Theme:
    accent_override = parse_hex_color(accent_hex) if accent_hex else None

    if style == "black_bar":
        panel, ink = (15, 15, 15), (245, 245, 245)
        accent = accent_override or (245, 245, 245)
        headline, kicker = CONDENSED_CAPS, SANS_BOLD_CAPS
    elif style == "frosted_glass":
        accent = accent_override or photo_accent(palette_images)
        panel, ink = mix(accent, WHITE, 0.9), INK
        headline, kicker = PLAYFAIR_BOLD, SANS_BOLD_CAPS
    else:
        panel, ink = WHITE, INK
        accent = accent_override or TITLE_PANEL_ACCENTS[style]
        headline = GEO_CAPS if style in {"boxed_banner", "band_footer"} else SERIF_BOLD
        kicker = {"boxed_banner": GEO_ITALIC_CAPS, "diagonal_script": SCRIPT}.get(style, SANS_BOLD_CAPS)

    muted = mix(ink, panel, 0.38)
    # A pale accent (gold on white, say) is too faint for small text on the panel.
    kicker_color = accent if abs(luminance(accent) - luminance(panel)) >= 0.35 else mix(accent, ink, 0.5)
    return Theme(
        panel=panel,
        ink=ink,
        muted=muted,
        accent=accent,
        kicker_color=kicker_color,
        on_accent=contrasting_text_color(accent),
        headline=headline,
        kicker=kicker,
    )


# --------------------------------------------------------------------------
# Text
# --------------------------------------------------------------------------


def text_width(font, text: str, tracking_px: float) -> float:
    return font.getlength(text) + tracking_px * max(0, len(text) - 1)


def draw_text(draw: ImageDraw.ImageDraw, x: float, baseline: float, text: str, font, fill, tracking_px: float = 0.0) -> None:
    if not tracking_px:
        draw.text((x, baseline), text, font=font, fill=fill, anchor="ls")
        return
    for char in text:
        draw.text((x, baseline), char, font=font, fill=fill, anchor="ls")
        x += font.getlength(char) + tracking_px


def _split_balanced(words: tuple[str, ...], lines: int, width: Callable[[str], float]) -> list[str]:
    @lru_cache(maxsize=None)
    def best(start: int, k: int) -> tuple[float, tuple[str, ...]]:
        if k == 1:
            line = " ".join(words[start:])
            return width(line), (line,)
        result = None
        for end in range(start + 1, len(words) - k + 2):
            line = " ".join(words[start:end])
            rest_width, rest = best(end, k - 1)
            candidate = (max(width(line), rest_width), (line, *rest))
            if result is None or candidate[0] < result[0]:
                result = candidate
        return result

    return list(best(0, lines)[1])


def wrap_balanced(text: str, font, tracking_px: float, max_width: float, max_lines: int) -> list[str] | None:
    """Fewest lines (balanced in width) that fit, or None if max_lines aren't enough."""
    words = tuple(text.split())
    if not words:
        return []

    def width(value: str) -> float:
        return text_width(font, value, tracking_px)

    for count in range(1, min(max_lines, len(words)) + 1):
        lines = _split_balanced(words, count, width)
        if max(width(line) for line in lines) <= max_width:
            return lines
    return None


def ellipsize(text: str, font, tracking_px: float, max_width: float) -> str:
    if text_width(font, text, tracking_px) <= max_width:
        return text
    while text and text_width(font, text + "…", tracking_px) > max_width:
        text = text[:-1].rstrip()
    return text + "…"


@dataclass
class TextBlock:
    face: Face
    font: object
    size: int
    lines: list[str]
    tracking_px: float
    pitch: int
    ink_top: int     # first line's ink top relative to its baseline (negative)
    ink_bottom: int  # last line's ink bottom relative to its baseline

    @property
    def height(self) -> int:
        if not self.lines:
            return 0
        return (len(self.lines) - 1) * self.pitch + self.ink_bottom - self.ink_top

    def width(self) -> float:
        return max((text_width(self.font, line, self.tracking_px) for line in self.lines), default=0)

    def draw(self, draw: ImageDraw.ImageDraw, *, top: float, fill, x: float | None = None, center_x: float | None = None) -> None:
        baseline = top - self.ink_top
        for line in self.lines:
            if center_x is not None:
                line_x = center_x - text_width(self.font, line, self.tracking_px) / 2
            else:
                line_x = x
            draw_text(draw, line_x, baseline, line, self.font, fill, self.tracking_px)
            baseline += self.pitch


def fit_block(
    face: Face,
    text: str,
    *,
    max_width: float,
    max_lines: int,
    size: int,
    min_size: int,
    line_height: float = 1.12,
) -> TextBlock:
    """Largest size from `size` down to `min_size` at which the text fits; ellipsized at the minimum."""
    value = face.text(" ".join((text or "").split()))
    current = size
    while True:
        font = face.font(current)
        tracking_px = face.tracking * current
        lines = wrap_balanced(value, font, tracking_px, max_width, max_lines)
        if lines is not None or current <= min_size:
            break
        current = max(min_size, int(current * 0.94))

    if lines is None:
        # Still too long at the smallest size: greedy wrap, cut the last line.
        lines, line = [], ""
        for word in value.split():
            trial = f"{line} {word}".strip()
            if text_width(font, trial, tracking_px) <= max_width or not line:
                line = trial
            else:
                lines.append(line)
                line = word
        lines.append(line)
        if len(lines) > max_lines:
            lines = lines[: max_lines - 1] + [" ".join(lines[max_lines - 1:])]
        lines[-1] = ellipsize(lines[-1], font, tracking_px, max_width)

    probe = "".join(sorted(set("".join(lines)))) or "H"
    top = min(font.getbbox(probe, anchor="ls")[1], font.getbbox("H", anchor="ls")[1])
    bottom = max(font.getbbox(probe, anchor="ls")[3], 0)
    return TextBlock(
        face=face,
        font=font,
        size=current,
        lines=lines,
        tracking_px=tracking_px,
        pitch=round(current * line_height),
        ink_top=top,
        ink_bottom=bottom,
    )


# --------------------------------------------------------------------------
# Motion helpers
# --------------------------------------------------------------------------


def clamp01(value: float) -> float:
    return max(0.0, min(1.0, value))


def ease_in_out(value: float) -> float:
    value = clamp01(value)
    return 4 * value**3 if value < 0.5 else 1 - (-2 * value + 2) ** 3 / 2


def ease_out(value: float) -> float:
    return 1 - (1 - clamp01(value)) ** 3


def window(t: float, start: float, length: float) -> float:
    """0 before `start`, 1 after `start + length`, eased in between."""
    return ease_out((t - start) / length) if length > 0 else float(t >= start)


def camera(base: Image.Image, out_size: tuple[int, int], zoom: float, fx: float = 0.0, fy: float = 0.0) -> Image.Image:
    """View of `base` (already at the output's aspect) zoomed by `zoom`; fx, fy in -1..1 place the window."""
    base_w, base_h = base.size
    win_w, win_h = base_w / zoom, base_h / zoom
    left = (base_w - win_w) * (0.5 + 0.5 * max(-1.0, min(1.0, fx)))
    top = (base_h - win_h) * (0.5 + 0.5 * max(-1.0, min(1.0, fy)))
    return base.transform(
        out_size,
        Image.Transform.EXTENT,
        (left, top, left + win_w, top + win_h),
        resample=Image.Resampling.BICUBIC,
    )


def scaled_alpha(layer: Image.Image, amount: float) -> Image.Image | None:
    """Copy of an RGBA layer with its alpha multiplied by `amount` (None when invisible)."""
    if amount >= 0.999:
        return layer
    if amount <= 0.001:
        return None
    out = layer.copy()
    out.putalpha(layer.getchannel("A").point(lambda value: round(value * amount)))
    return out


def paste_layer(canvas: Image.Image, layer: Image.Image | None, x: int, y: int) -> None:
    if layer is not None:
        canvas.paste(layer, (x, y), layer)


# --------------------------------------------------------------------------
# Scenes
# --------------------------------------------------------------------------


class Scene:
    duration: float

    def render(self, t: float) -> Image.Image:  # pragma: no cover - interface
        raise NotImplementedError


class CoverScene(Scene):
    """The pin cover with a slow push in. Frame 0 is the cover itself."""

    def __init__(self, cover: Image.Image, duration: float):
        self.cover = cover
        self.duration = duration

    def render(self, t: float) -> Image.Image:
        progress = t / self.duration
        zoom = 1.0 + 0.035 * ease_in_out(min(progress, 1.15))
        if zoom <= 1.0001:
            return self.cover.copy()
        return camera(self.cover, (W, H), zoom)


class StepScene(Scene):
    def __init__(self, *, photo: Image.Image, framing: Framing, step: StoryStep, index: int, count: int, theme: Theme, duration: float):
        self.duration = duration
        self.index = index
        self.photo_base = cover_crop(photo, (round(W * 1.12), round(PHOTO_H * 1.12)), framing)
        self.panel = self._panel_background(theme, index, count)
        self.text_layer = self._text_layer(theme, step, index, count)
        static = self.panel.convert("RGBA")
        static.alpha_composite(self.text_layer)
        self.panel_with_text = static.convert("RGB")

    @staticmethod
    def _panel_background(theme: Theme, index: int, count: int) -> Image.Image:
        panel = Image.new("RGB", (W, PANEL_H), theme.panel)
        draw = ImageDraw.Draw(panel)
        draw.rectangle((0, 0, W, RULE_H - 1), fill=theme.accent)

        total = count * BAR_W + (count - 1) * BAR_GAP
        x = (W - total) / 2
        y = BARS_CENTER_Y - PANEL_Y - BAR_H / 2
        for bar in range(count):
            if bar == index:
                fill = theme.kicker_color
            elif bar < index:
                fill = mix(theme.panel, theme.kicker_color, 0.45)
            else:
                fill = mix(theme.panel, theme.ink, 0.16)
            draw.rounded_rectangle((x, y, x + BAR_W, y + BAR_H), radius=BAR_H // 2, fill=fill)
            x += BAR_W + BAR_GAP
        return panel

    @staticmethod
    def _text_layer(theme: Theme, step: StoryStep, index: int, count: int) -> Image.Image:
        layer = Image.new("RGBA", (W, PANEL_H), (0, 0, 0, 0))
        draw = ImageDraw.Draw(layer)
        max_width = W - 2 * MARGIN_X

        kicker_text = f"Step {index + 1} of {count}"
        kicker_size = 50 if theme.kicker is SCRIPT else 30
        kicker = fit_block(theme.kicker, kicker_text, max_width=max_width, max_lines=1, size=kicker_size, min_size=24)
        headline = fit_block(theme.headline, step.headline, max_width=max_width, max_lines=2, size=88, min_size=56, line_height=1.1)
        detail = None
        if step.detail.strip():
            detail = fit_block(theme.body, step.detail, max_width=max_width, max_lines=2, size=38, min_size=30, line_height=1.3)

        gap_kicker, gap_detail = 30, 24
        total = kicker.height + gap_kicker + headline.height + (gap_detail + detail.height if detail else 0)
        area_top = RULE_H + 36
        area_bottom = BARS_CENTER_Y - PANEL_Y - 44
        top = area_top + max(0, (area_bottom - area_top - total) / 2)

        kicker.draw(draw, top=top, center_x=W / 2, fill=theme.kicker_color + (255,))
        top += kicker.height + gap_kicker
        headline.draw(draw, top=top, center_x=W / 2, fill=theme.ink + (255,))
        if detail:
            top += headline.height + gap_detail
            detail.draw(draw, top=top, center_x=W / 2, fill=theme.muted + (255,))
        return layer

    def render(self, t: float) -> Image.Image:
        progress = t / self.duration
        drift = ease_in_out(min(progress, 1.15))
        if self.index % 2 == 0:
            zoom, fx = 1.0 + 0.08 * drift, -0.35 + 0.7 * drift
        else:
            zoom, fx = 1.08 - 0.08 * drift, 0.35 - 0.7 * drift

        frame = Image.new("RGB", (W, H))
        frame.paste(camera(self.photo_base, (W, PHOTO_H), zoom, fx=fx), (0, 0))

        text_in = window(t, 0.12, 0.45)
        if text_in >= 0.999:
            frame.paste(self.panel_with_text, (0, PANEL_Y))
        else:
            frame.paste(self.panel, (0, PANEL_Y))
            paste_layer(frame, scaled_alpha(self.text_layer, text_in), 0, PANEL_Y + round((1 - text_in) * 22))
        return frame


class FinalScene(Scene):
    """Blurred photo, ingredient card, call-to-action band, brand."""

    CARD_X = 48
    CARD_W = W - 2 * 48
    CARD_PAD_X = 46
    CARD_PAD_TOP = 60
    CARD_PAD_BOTTOM = 52
    COLUMN_GAP = 30
    BULLET_R = 8
    BULLET_INDENT = 32

    def __init__(self, *, background: Image.Image, spec: StorySpec, theme: Theme, duration: float):
        self.duration = duration
        base = cover_crop(background, (round(W * 1.1), round(H * 1.1)))
        base = base.filter(ImageFilter.GaussianBlur(radius=18))
        self.background = Image.blend(base, Image.new("RGB", base.size, (0, 0, 0)), 0.45)

        names = [" ".join(item.split()) for item in spec.ingredients if item.strip()]
        shown = names[: spec.max_ingredients]
        more = spec.more_count if spec.more_count is not None else len(names) - len(shown)

        self.card, self.items, self.more_layer, more_y = self._card(theme, spec.ingredients_title, shown, more)
        self.cta = self._cta(theme, spec.cta_title, spec.cta_detail)
        self.brand = self._brand(spec.brand)

        group_h = self.card.height + 40 + self.cta.height
        area_top, area_bottom = 70, H - (110 if self.brand else 70)
        self.card_y = round(area_top + max(0, (area_bottom - area_top - group_h) / 2))
        self.cta_y = self.card_y + self.card.height + 40
        self.more_y = more_y

    def _card(self, theme: Theme, heading_text: str, shown: list[str], more: int):
        inner_w = self.CARD_W - 2 * self.CARD_PAD_X
        heading = fit_block(theme.headline, heading_text, max_width=inner_w, max_lines=1, size=70, min_size=48)

        column_w = (inner_w - self.COLUMN_GAP) / 2
        text_w = column_w - self.BULLET_INDENT
        split = math.ceil(len(shown) / 2)
        columns = [shown[:split], shown[split:]]

        # Largest size at which every name fits on one line; below 36 px long names wrap instead.
        def one_line(candidate: int) -> bool:
            font = theme.body.font(candidate)
            tracking_px = theme.body.tracking * candidate
            return all(text_width(font, theme.body.text(name), tracking_px) <= text_w for name in shown)

        size = next((candidate for candidate in range(44, 35, -2) if one_line(candidate)), 36)
        while True:
            blocks = [
                [fit_block(theme.body, name, max_width=text_w, max_lines=2, size=size, min_size=size, line_height=1.22) for name in column]
                for column in columns
            ]
            # Each column stacks on its own, so a wrapped name doesn't open a gap in the other column.
            items_h = max(
                sum(block.height for block in column) + ROW_GAP * max(0, len(column) - 1)
                for column in blocks
            )
            if items_h <= 640 or size <= 28:
                break
            size -= 2

        more_block = None
        if more > 0:
            label = f"+ {more} more in the full recipe"
            more_block = fit_block(SANS_SEMIBOLD, label, max_width=inner_w, max_lines=1, size=34, min_size=26)

        rule_gap, items_gap, more_gap = 26, 36, 30
        card_h = (
            self.CARD_PAD_TOP + heading.height + rule_gap + 6 + items_gap + items_h
            + ((more_gap + more_block.height) if more_block else 0) + self.CARD_PAD_BOTTOM
        )
        card = Image.new("RGBA", (self.CARD_W, card_h), (0, 0, 0, 0))
        draw = ImageDraw.Draw(card)
        draw.rounded_rectangle((0, 0, self.CARD_W - 1, card_h - 1), radius=30, fill=theme.panel + (246,))

        y = self.CARD_PAD_TOP
        heading.draw(draw, top=y, center_x=self.CARD_W / 2, fill=theme.ink + (255,))
        y += heading.height + rule_gap
        draw.rounded_rectangle((self.CARD_W / 2 - 48, y, self.CARD_W / 2 + 48, y + 6), radius=3, fill=theme.kicker_color + (255,))
        y += 6 + items_gap

        items = []  # (layer, x, y) relative to the card, in reading order
        for column_index, column in enumerate(blocks):
            x = self.CARD_PAD_X + column_index * (column_w + self.COLUMN_GAP)
            row_y = y
            for block in column:
                tile = Image.new("RGBA", (round(column_w), block.height + 8), (0, 0, 0, 0))
                tile_draw = ImageDraw.Draw(tile)
                # Bullet centered on the first line's lowercase letters.
                cy = (2 - block.ink_top) - block.size * 0.36
                tile_draw.ellipse(
                    (4, cy - self.BULLET_R, 4 + 2 * self.BULLET_R, cy + self.BULLET_R),
                    fill=theme.kicker_color + (255,),
                )
                block.draw(tile_draw, top=2, x=self.BULLET_INDENT, fill=theme.ink + (255,))
                items.append((tile, round(x), round(row_y)))
                row_y += block.height + ROW_GAP

        more_layer, more_y = None, 0
        if more_block:
            more_y = y + items_h + more_gap
            more_layer = Image.new("RGBA", (self.CARD_W, more_block.height + 6), (0, 0, 0, 0))
            more_block.draw(ImageDraw.Draw(more_layer), top=2, center_x=self.CARD_W / 2, fill=theme.muted + (255,))
        return card, items, more_layer, more_y

    def _cta(self, theme: Theme, title: str, detail: str) -> Image.Image:
        inner_w = self.CARD_W - 2 * 44
        title_block = fit_block(theme.cta, title, max_width=inner_w, max_lines=2, size=60, min_size=40, line_height=1.15)
        detail_block = None
        if detail.strip():
            detail_block = fit_block(SANS_MEDIUM, detail, max_width=inner_w, max_lines=1, size=40, min_size=30)
        pad, gap = 42, 16
        height = pad * 2 + title_block.height + ((gap + detail_block.height) if detail_block else 0)
        layer = Image.new("RGBA", (self.CARD_W, height), (0, 0, 0, 0))
        draw = ImageDraw.Draw(layer)
        draw.rounded_rectangle((0, 0, self.CARD_W - 1, height - 1), radius=26, fill=theme.accent + (255,))
        title_block.draw(draw, top=pad, center_x=self.CARD_W / 2, fill=theme.on_accent + (255,))
        if detail_block:
            detail_color = mix(theme.on_accent, theme.accent, 0.18)
            detail_block.draw(draw, top=pad + title_block.height + gap, center_x=self.CARD_W / 2, fill=detail_color + (255,))
        return layer

    @staticmethod
    def _brand(brand: str) -> Image.Image | None:
        if not brand.strip():
            return None
        block = fit_block(SANS_SEMIBOLD, brand, max_width=W * 0.7, max_lines=1, size=30, min_size=22)
        layer = Image.new("RGBA", (W, block.height + 8), (0, 0, 0, 0))
        block.draw(ImageDraw.Draw(layer), top=2, center_x=W / 2, fill=(255, 255, 255, 225))
        return layer

    def render(self, t: float) -> Image.Image:
        progress = t / self.duration
        zoom = 1.0 + 0.06 * ease_in_out(min(progress, 1.15))
        frame = camera(self.background, (W, H), zoom)

        card_in = window(t, 0.05, 0.45)
        card_dy = round((1 - card_in) * 40)
        paste_layer(frame, scaled_alpha(self.card, card_in), self.CARD_X, self.card_y + card_dy)
        for number, (tile, x, y) in enumerate(self.items):
            item_in = window(t, 0.3 + 0.06 * number, 0.3)
            paste_layer(frame, scaled_alpha(tile, item_in * card_in), self.CARD_X + x, self.card_y + y + card_dy)
        if self.more_layer is not None:
            more_in = window(t, 0.3 + 0.06 * len(self.items), 0.3)
            paste_layer(frame, scaled_alpha(self.more_layer, more_in), self.CARD_X, self.card_y + self.more_y + card_dy)

        cta_in = window(t, 0.95, 0.4)
        paste_layer(frame, scaled_alpha(self.cta, cta_in), self.CARD_X, self.cta_y + round((1 - cta_in) * 26))
        if self.brand is not None:
            paste_layer(frame, self.brand, 0, H - 62 - self.brand.height // 2)
        return frame


# --------------------------------------------------------------------------
# Transitions
# --------------------------------------------------------------------------


def transition_slide_left(a: Image.Image, b: Image.Image, progress: float) -> Image.Image:
    offset = round(W * ease_in_out(progress))
    out = Image.new("RGB", (W, H))
    out.paste(a, (-offset, 0))
    out.paste(b, (W - offset, 0))
    return out


def transition_fade(a: Image.Image, b: Image.Image, progress: float) -> Image.Image:
    return Image.blend(a, b, ease_in_out(progress))


def transition_cut(a: Image.Image, b: Image.Image, progress: float) -> Image.Image:
    return b


TRANSITIONS = {
    "slide_left": transition_slide_left,
    "fade": transition_fade,
    "cut": transition_cut,
}


# --------------------------------------------------------------------------
# Cover
# --------------------------------------------------------------------------


def render_cover(spec: StorySpec) -> Image.Image:
    if spec.cover_image is not None:
        return cover_crop(spec.cover_image, (W, H))

    top = spec.top_image
    bottom = spec.bottom_image if spec.bottom_image is not None else spec.top_image
    # With one photo, the bottom slot shows a tighter crop so the two halves differ.
    bottom_framing = DEFAULT_FRAMING if spec.bottom_image is not None else Framing(zoom=1.35, focus_y=0.62)
    common = dict(
        image_top=top,
        image_bottom=bottom,
        title=spec.title.strip(),
        subtitle=spec.subtitle.strip(),
        brand=spec.brand.strip(),
        output_size=OutputSize.PIN_2X3,
        bottom_framing=bottom_framing,
    )
    if spec.style == "frosted_glass":
        image = render_frosted_glass(primary_hex=spec.accent_hex or None, **common)
    elif spec.style == "black_bar":
        image = render_black_bar(**common)
    else:
        image = render_title_panel(style=spec.style, accent_hex=spec.accent_hex or None, **common)
    return image.convert("RGB")


# --------------------------------------------------------------------------
# Render
# --------------------------------------------------------------------------


def _rgb(image: Image.Image | None) -> Image.Image | None:
    return None if image is None else ImageOps.exif_transpose(image).convert("RGB")


def build_scenes(spec: StorySpec) -> tuple[list[Scene], list[int]]:
    """Scenes in play order, plus the 1-based numbers of steps that fell back to a crop of the main photo."""
    validate_spec(spec)
    spec.top_image = _rgb(spec.top_image)
    spec.bottom_image = _rgb(spec.bottom_image)
    spec.cover_image = _rgb(spec.cover_image)
    spec.final_image = _rgb(spec.final_image)
    for step in spec.steps:
        step.image = _rgb(step.image)

    cover = render_cover(spec)
    main_photo = spec.top_image if spec.top_image is not None else cover
    palette_images = [img for img in (spec.top_image, spec.bottom_image) if img is not None] or [cover]
    theme = build_theme(spec.style, spec.accent_hex, palette_images)

    scenes: list[Scene] = [CoverScene(cover, spec.cover_duration)]
    fallbacks = []
    count = len(spec.steps)
    for index, step in enumerate(spec.steps):
        if step.image is not None:
            photo, framing = step.image, DEFAULT_FRAMING
        else:
            fx, fy = FALLBACK_FOCI[index % len(FALLBACK_FOCI)]
            photo, framing = main_photo, Framing(zoom=FALLBACK_ZOOM, focus_x=fx, focus_y=fy)
            fallbacks.append(index + 1)
        scenes.append(StepScene(photo=photo, framing=framing, step=step, index=index, count=count, theme=theme, duration=spec.step_duration))

    background = spec.final_image or spec.bottom_image or main_photo
    scenes.append(FinalScene(background=background, spec=spec, theme=theme, duration=spec.final_duration))
    return scenes, fallbacks


def iter_frames(scenes: list[Scene], *, fps: int, transition: str, transition_duration: float, loop_back: bool):
    blend = TRANSITIONS[transition]
    overlap = 0 if transition == "cut" else max(1, round(transition_duration * fps))

    for number, scene in enumerate(scenes):
        previous = scenes[number - 1] if number else None
        for frame_index in range(max(1, round(scene.duration * fps))):
            t = frame_index / fps
            frame = scene.render(t)
            if previous is not None and frame_index < overlap:
                # The outgoing scene keeps moving while it slides out.
                outgoing = previous.render(previous.duration + t)
                frame = blend(outgoing, frame, (frame_index + 1) / (overlap + 1))
            yield frame

    if loop_back and overlap:
        last, first_frame = scenes[-1], scenes[0].render(0.0)
        for frame_index in range(overlap):
            t = frame_index / fps
            yield blend(last.render(last.duration + t), first_frame, (frame_index + 1) / (overlap + 1))


def mix_music(
    video_path: Path,
    music_path: Path,
    *,
    duration: float,
    volume: float = 0.5,
    start: float = 0.0,
    fade_in: float = 0.4,
    fade_out: float = 1.2,
) -> None:
    """Lay a music track under the video (looped if short), with fades, in place."""
    ffmpeg = imageio_ffmpeg.get_ffmpeg_exe()
    muxed = video_path.with_name(f"{video_path.stem}.music{video_path.suffix}")
    fade_out_start = max(0.0, duration - fade_out)
    audio_filter = (
        f"volume={volume:.3f},"
        f"afade=t=in:st=0:d={fade_in:.2f},"
        f"afade=t=out:st={fade_out_start:.2f}:d={fade_out:.2f}"
    )
    command = [
        ffmpeg, "-y", "-loglevel", "error",
        "-i", str(video_path),
        "-stream_loop", "-1", "-ss", f"{max(0.0, start):.2f}", "-i", str(music_path),
        "-map", "0:v:0", "-map", "1:a:0",
        "-c:v", "copy",
        "-af", audio_filter,
        "-c:a", "aac", "-b:a", "160k", "-ar", "44100",
        "-t", f"{duration:.3f}",
        "-movflags", "+faststart",
        str(muxed),
    ]
    try:
        subprocess.run(command, check=True, capture_output=True, timeout=180)
    except subprocess.CalledProcessError as exc:
        muxed.unlink(missing_ok=True)
        message = (exc.stderr or b"").decode(errors="replace").strip().splitlines()
        raise ValueError(f"Could not add the music track: {message[-1] if message else exc}") from exc
    muxed.replace(video_path)


def generate_recipe_story_video(
    spec: StorySpec,
    *,
    output_path: Path,
    music_path: Path | None = None,
    music_volume: float = 0.5,
    music_start: float = 0.0,
) -> dict:
    output_path = Path(output_path).expanduser().resolve()
    output_path.parent.mkdir(parents=True, exist_ok=True)
    if music_path is not None and not Path(music_path).is_file():
        raise ValueError(f"Music file not found: {music_path}")
    if not 0.0 <= music_volume <= 1.0:
        raise ValueError("music_volume must be between 0 and 1")

    scenes, fallbacks = build_scenes(spec)

    writer = imageio.get_writer(
        output_path,
        fps=spec.fps,
        codec="libx264",
        quality=None,
        pixelformat="yuv420p",
        macro_block_size=None,
        ffmpeg_log_level="error",
        ffmpeg_params=["-crf", "20", "-preset", "medium", "-movflags", "+faststart"],
    )
    frames = 0
    try:
        for frame in iter_frames(
            scenes,
            fps=spec.fps,
            transition=spec.transition,
            transition_duration=spec.transition_duration,
            loop_back=spec.loop_back,
        ):
            writer.append_data(np.asarray(frame))
            frames += 1
    finally:
        writer.close()

    duration = frames / spec.fps
    if music_path is not None:
        mix_music(output_path, Path(music_path), duration=duration, volume=music_volume, start=music_start)

    return {
        "duration_seconds": round(duration, 2),
        "frames": frames,
        "width": W,
        "height": H,
        "steps": len(spec.steps),
        "fallback_steps": fallbacks,
        "music": Path(music_path).name if music_path is not None else None,
    }


# --------------------------------------------------------------------------
# CLI
# --------------------------------------------------------------------------


def _load_image_ref(value: str | None, base_dir: Path) -> Image.Image | None:
    if not value:
        return None
    if value.startswith(("http://", "https://")):
        import io

        from api_functions.remote_media import fetch_image

        data, _ = fetch_image(value)
        return Image.open(io.BytesIO(data))
    path = Path(value).expanduser()
    if not path.is_absolute():
        path = base_dir / path
    return Image.open(path)


def spec_from_json(data: dict, base_dir: Path) -> StorySpec:
    def ref(name: str) -> str | None:
        return data.get(name) or data.get(f"{name}_url")

    steps = [
        StoryStep(
            headline=item.get("headline", ""),
            detail=item.get("detail", ""),
            image=_load_image_ref(item.get("image") or item.get("image_url"), base_dir),
        )
        for item in data.get("steps", [])
    ]
    optional = {
        key: data[key]
        for key in (
            "subtitle", "brand", "style", "ingredients_title", "max_ingredients", "more_count",
            "cta_title", "cta_detail", "cover_duration", "step_duration", "final_duration",
            "transition", "transition_duration", "loop_back", "fps",
        )
        if key in data and data[key] is not None
    }
    return StorySpec(
        title=data.get("title", ""),
        steps=steps,
        ingredients=list(data.get("ingredients", [])),
        top_image=_load_image_ref(ref("top_image"), base_dir),
        bottom_image=_load_image_ref(ref("bottom_image"), base_dir),
        cover_image=_load_image_ref(ref("cover_image"), base_dir),
        final_image=_load_image_ref(ref("final_image"), base_dir),
        accent_hex=data.get("accent_hex") or None,
        **optional,
    )


def main() -> None:
    parser = argparse.ArgumentParser(description="Render a recipe story video (cover, steps, ingredients + CTA) from a JSON spec.")
    parser.add_argument("spec", type=Path, help="JSON spec, same fields as POST /videos/story")
    parser.add_argument("--output", type=Path, default=None, help="Output MP4 (default: videos/<spec stem>.mp4)")
    parser.add_argument("--music", type=Path, default=None, help="Optional music file to mix in")
    parser.add_argument("--music-volume", type=float, default=0.5)
    parser.add_argument("--music-start", type=float, default=0.0, help="Seconds into the track to start from")
    args = parser.parse_args()

    spec_path = args.spec.expanduser().resolve()
    spec = spec_from_json(json.loads(spec_path.read_text(encoding="utf-8")), spec_path.parent)
    output = args.output or Path("videos") / f"{spec_path.stem}.mp4"
    result = generate_recipe_story_video(
        spec,
        output_path=output,
        music_path=args.music,
        music_volume=args.music_volume,
        music_start=args.music_start,
    )
    print(json.dumps({"output": str(Path(output).resolve()), **result}, indent=2))


if __name__ == "__main__":
    main()
