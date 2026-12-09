#!/usr/bin/env python3
"""Render the animated, terminal-style profile cards shown in README.md.

Writes three self-contained SVGs into profile-card/:

  banner.svg         pixel-font name banner with a typed tagline
  profile-scan.svg   ASCII-art portrait (VISUAL.MAP) + live stats (SYSTEM.INFO)
  contributions.svg  last-year contribution heatmap

Every animation is SMIL/CSS inside the SVG, so each card works as a plain
<img> on GitHub. Stats come from the GitHub GraphQL API and need a token in
GITHUB_TOKEN (the workflow passes one). Without a token, or with --offline,
the cards are drawn with placeholder stats.

Settings live in profile-card/config.json.
"""
from __future__ import annotations

import argparse
import datetime as dt
import io
import json
import os
import sys
import urllib.error
import urllib.request
from pathlib import Path
from xml.sax.saxutils import escape

from PIL import Image, ImageChops, ImageFilter, ImageOps

ROOT = Path(__file__).resolve().parent.parent
OUT_DIR = ROOT / "profile-card"
CONFIG_PATH = OUT_DIR / "config.json"

W = 900  # every card is 900 px wide and scales with width="100%"
FONT = "'JetBrains Mono','Fira Code','SFMono-Regular',Menlo,Consolas,'Liberation Mono',monospace"

C = {
    "bg": "#05090d",
    "win": "#08131a",
    "panel": "#0b1b21",
    "line": "#143236",
    "border": "#1d5a58",
    "accent": "#2dd4bf",
    "accent2": "#5eead4",
    "text": "#dcfffa",
    "muted": "#74a6a0",
    "dim": "#3a625f",
}
LEVELS = ["#0f2328", "#0e6b62", "#12968a", "#22c9b6", "#7ff7e6"]
LEVEL_NAMES = ["NONE", "FIRST_QUARTILE", "SECOND_QUARTILE", "THIRD_QUARTILE", "FOURTH_QUARTILE"]
RAMP = " .:-=+*#%@"
PORTRAIT_REVEAL = 2.9  # seconds the portrait takes to draw itself, top to bottom

# Portrait looks, picked with "portrait_style" in config.json.
#   cols/rows: glyph grid inside the circle
#   crop:      square side as a fraction of the subject height (cut-out portraits only)
#   vignette:  dimming towards the rim, so the face stays the brightest part
#   edge:      weight of the edge map, which outlines the silhouette
#   skin:      weight of the warmth channel (red minus blue), which lifts skin above clothes
#   detail:    local contrast, so eyes and mouth survive the downscale
#   floor:     lowest brightness inside the subject, so dark hair still shows
#   fills:     (colour, upper brightness bound) for each shade, darkest first
_DETAILED_FILLS = ["#0f4a46", "#12625c", "#157a72", "#18968b", "#22b5a6", "#3fd3c2", "#86eadd", "#d4fff8"]
PORTRAIT_STYLES = {
    # Big glyphs, the whole bust, three shades of teal.
    "bold": {"cols": 68, "rows": 40, "crop": 1.0, "vignette": 0.0, "edge": 0.3, "skin": 0.0, "detail": 0.0,
             "floor": 0.12, "fills": [("#1b7f75", 0.45), ("#2dd4bf", 0.78), ("#b4fff4", 1.01)]},
    # Small glyphs, closer on the face, eight shades.
    "detailed": {"cols": 110, "rows": 64, "crop": 0.76, "vignette": 0.1, "edge": 0.05, "skin": 0.5, "detail": 1.8,
                 "floor": 0.1, "fills": [(c, (i + 1) / 8 if i < 7 else 1.01) for i, c in enumerate(_DETAILED_FILLS)]},
}

DEFAULT_CONFIG = {
    "username": "",
    "banner_text": "",
    "tagline": "",
    "role": "",
    "status": "Building | Learning | Shipping",
    "spoken_languages": "",
    "contact": "",
    "portrait": "profile-card/portrait.png",
    "portrait_style": "bold",
}


# --------------------------------------------------------------------------- data

API = "https://api.github.com/graphql"

USER_QUERY = """
query($login: String!) {
  user(login: $login) {
    login name bio avatarUrl(size: 460)
    followers { totalCount }
    contributionsCollection {
      contributionYears
      contributionCalendar {
        totalContributions
        weeks { contributionDays { date contributionCount contributionLevel } }
      }
    }
  }
}
"""

REPO_QUERY = """
query($login: String!, $cursor: String) {
  user(login: $login) {
    repositories(ownerAffiliations: OWNER, privacy: PUBLIC, first: 100, after: $cursor) {
      totalCount
      pageInfo { hasNextPage endCursor }
      nodes {
        isFork
        stargazerCount
        languages(first: 10, orderBy: {field: SIZE, direction: DESC}) {
          edges { size node { name } }
        }
      }
    }
  }
}
"""


def gql(token: str, query: str, variables: dict) -> dict:
    req = urllib.request.Request(
        API,
        data=json.dumps({"query": query, "variables": variables}).encode(),
        headers={
            "Authorization": f"bearer {token}",
            "Content-Type": "application/json",
            "User-Agent": "profile-card-generator",
        },
    )
    with urllib.request.urlopen(req, timeout=30) as resp:
        payload = json.load(resp)
    if payload.get("errors"):
        raise RuntimeError(json.dumps(payload["errors"])[:500])
    return payload["data"]


def placeholder_data(login: str) -> dict:
    return {
        "login": login,
        "name": None,
        "bio": None,
        "avatar_url": f"https://github.com/{login}.png?size=460",
        "followers": None,
        "repos": None,
        "stars": None,
        "languages": [],
        "total_all": None,
        "total_year": None,
        "active_days": None,
        "weeks": [],
        "current_streak": None,
        "longest_streak": None,
        "synced": None,
    }


def streaks(days: dict[str, int], today: dt.date) -> tuple[int, int]:
    """Current and longest run of consecutive days with contributions."""
    longest = run = 0
    prev = None
    for d in sorted(k for k, v in days.items() if v > 0):
        day = dt.date.fromisoformat(d)
        run = run + 1 if prev and (day - prev).days == 1 else 1
        longest = max(longest, run)
        prev = day
    current = 0
    cursor = today if days.get(today.isoformat(), 0) > 0 else today - dt.timedelta(days=1)
    while days.get(cursor.isoformat(), 0) > 0:
        current += 1
        cursor -= dt.timedelta(days=1)
    return current, longest


def fetch_data(login: str, token: str) -> dict:
    user = gql(token, USER_QUERY, {"login": login})["user"]
    if not user:
        raise RuntimeError(f"GitHub user {login!r} not found")

    repos_total = stars = 0
    lang_size: dict[str, int] = {}
    cursor = None
    while True:
        page = gql(token, REPO_QUERY, {"login": login, "cursor": cursor})["user"]["repositories"]
        repos_total = page["totalCount"]
        for repo in page["nodes"]:
            stars += repo["stargazerCount"]
            if repo["isFork"]:
                continue
            for edge in repo["languages"]["edges"]:
                name = edge["node"]["name"]
                lang_size[name] = lang_size.get(name, 0) + edge["size"]
        if not page["pageInfo"]["hasNextPage"]:
            break
        cursor = page["pageInfo"]["endCursor"]

    cc = user["contributionsCollection"]
    years = sorted(cc["contributionYears"])
    daily: dict[str, int] = {}
    total_all = 0
    if years:
        parts = [
            f'y{y}: contributionsCollection(from: "{y}-01-01T00:00:00Z", to: "{y}-12-31T23:59:59Z") '
            "{ contributionCalendar { totalContributions weeks { contributionDays { date contributionCount } } } }"
            for y in years
        ]
        query = "query($login: String!) { user(login: $login) { " + " ".join(parts) + " } }"
        per_year = gql(token, query, {"login": login})["user"]
        for y in years:
            cal = per_year[f"y{y}"]["contributionCalendar"]
            total_all += cal["totalContributions"]
            for week in cal["weeks"]:
                for day in week["contributionDays"]:
                    daily[day["date"]] = daily.get(day["date"], 0) + day["contributionCount"]

    cal = cc["contributionCalendar"]
    weeks = [
        [
            (d["date"], d["contributionCount"], LEVEL_NAMES.index(d["contributionLevel"])
             if d["contributionLevel"] in LEVEL_NAMES else 0)
            for d in w["contributionDays"]
        ]
        for w in cal["weeks"]
    ]
    for week in weeks:  # make sure the last year is covered even if a year query lagged
        for date, count, _ in week:
            daily.setdefault(date, count)

    today = dt.datetime.now(dt.timezone.utc).date()
    current, longest = streaks(daily, today)
    return {
        "login": user["login"],
        "name": user["name"],
        "bio": user["bio"],
        "avatar_url": user["avatarUrl"],
        "followers": user["followers"]["totalCount"],
        "repos": repos_total,
        "stars": stars,
        "languages": [n for n, _ in sorted(lang_size.items(), key=lambda kv: -kv[1])[:3]],
        "total_all": total_all or cal["totalContributions"],
        "total_year": cal["totalContributions"],
        "active_days": sum(1 for v in daily.values() if v > 0),
        "weeks": weeks,
        "current_streak": current,
        "longest_streak": longest,
        "synced": today.isoformat(),
    }


# ----------------------------------------------------------------------- helpers


def esc(text: str) -> str:
    return escape(str(text), {'"': "&quot;"})


def fmt_num(value) -> str:
    return "syncing…" if value is None else f"{value:,}"


def clip_text(text: str, limit: int) -> str:
    text = " ".join(str(text).split())
    return text if len(text) <= limit else text[: limit - 1].rstrip() + "…"


def kt(*times: float, total: float) -> str:
    """keyTimes string for absolute times inside a cycle of length total."""
    return ";".join(f"{min(max(t / total, 0), 1):.4f}" for t in times)


def fade_in(start: float, dur: float = 0.35) -> str:
    """One-shot fade-in that starts hidden at t=0 (still visible without SMIL)."""
    end = start + dur
    return (f'<animate attributeName="opacity" values="0;0;1" keyTimes="{kt(0, start, end, total=end)}" '
            f'dur="{end:.2f}s" fill="freeze"/>')


def loop_visible(on: float, off: float, cycle: float, fade_on: float = 0.12, fade_off: float = 0.5) -> str:
    """Hidden, fade in at `on`, hold, fade out at `off`, repeat every `cycle` seconds."""
    return (f'<animate attributeName="opacity" values="0;0;1;1;0;0" '
            f'keyTimes="{kt(0, on, on + fade_on, off, off + fade_off, cycle, total=cycle)}" '
            f'dur="{cycle}s" repeatCount="indefinite"/>')


def svg_doc(height: int, body: str, title: str, extra_defs: str = "", extra_css: str = "") -> str:
    return f"""<svg xmlns="http://www.w3.org/2000/svg" width="{W}" height="{height}" viewBox="0 0 {W} {height}" role="img" aria-label="{esc(title)}">
<title>{esc(title)}</title>
<style>
  text {{ font-family: {FONT}; }}
  .t-title {{ font-size: 12.5px; fill: {C['muted']}; }}
  .t-head {{ font-size: 11px; font-weight: 700; letter-spacing: 2px; fill: {C['accent']}; }}
  .t-key {{ font-size: 12.5px; fill: {C['muted']}; }}
  .t-val {{ font-size: 12.5px; fill: {C['text']}; }}
  .t-dim {{ font-size: 11px; fill: {C['dim']}; }}
  .t-small {{ font-size: 11px; fill: {C['muted']}; }}
  {extra_css}
</style>
<defs>
  <filter id="glow" x="-20%" y="-20%" width="140%" height="140%">
    <feGaussianBlur stdDeviation="4" result="b"/>
    <feMerge><feMergeNode in="b"/><feMergeNode in="SourceGraphic"/></feMerge>
  </filter>
  <filter id="softglow" x="-10%" y="-10%" width="120%" height="120%">
    <feGaussianBlur stdDeviation="1.2" result="b"/>
    <feMerge><feMergeNode in="b"/><feMergeNode in="SourceGraphic"/></feMerge>
  </filter>
  <pattern id="scanlines" width="4" height="4" patternUnits="userSpaceOnUse">
    <rect width="4" height="1" fill="#000" opacity="0.28"/>
  </pattern>
  {extra_defs}
</defs>
<rect width="{W}" height="{height}" rx="18" fill="{C['bg']}"/>
{body}
</svg>
"""


def window(x: float, y: float, w: float, h: float, command: str, login: str) -> str:
    cx = x + w / 2
    return f"""
<rect x="{x}" y="{y}" width="{w}" height="{h}" rx="14" fill="none" stroke="{C['accent']}" stroke-opacity="0.35" stroke-width="2" filter="url(#glow)"/>
<rect x="{x}" y="{y}" width="{w}" height="{h}" rx="14" fill="{C['win']}" stroke="{C['border']}" stroke-width="1.2"/>
<line x1="{x}" y1="{y + 36}" x2="{x + w}" y2="{y + 36}" stroke="{C['line']}"/>
<circle cx="{x + 20}" cy="{y + 18}" r="5.5" fill="#ff5f57"/>
<circle cx="{x + 38}" cy="{y + 18}" r="5.5" fill="#febc2e"/>
<circle cx="{x + 56}" cy="{y + 18}" r="5.5" fill="#28c840"/>
<text x="{cx}" y="{y + 22.5}" text-anchor="middle" class="t-title"><tspan fill="{C['accent']}">{esc(login)}@github</tspan>:~$ <tspan fill="{C['text']}">{esc(command)}</tspan></text>
<g stroke="{C['muted']}" stroke-width="1.4" stroke-linecap="round" opacity="0.8">
  <path d="M{x + w - 48} {y + 22} l7 -7 l2.5 2.5 l-7 7 h-2.5 z" fill="none"/>
  <line x1="{x + w - 28}" y1="{y + 13}" x2="{x + w - 18}" y2="{y + 13}"/>
  <line x1="{x + w - 28}" y1="{y + 18}" x2="{x + w - 18}" y2="{y + 18}"/>
  <line x1="{x + w - 28}" y1="{y + 23}" x2="{x + w - 18}" y2="{y + 23}"/>
</g>
"""


def panel(x: float, y: float, w: float, h: float, label: str, right: str = "") -> str:
    return f"""
<rect x="{x}" y="{y}" width="{w}" height="{h}" rx="10" fill="{C['panel']}" stroke="{C['border']}" stroke-opacity="0.8"/>
<text x="{x + 16}" y="{y + 22}" class="t-head">{esc(label)}</text>
{right}
<line x1="{x}" y1="{y + 34}" x2="{x + w}" y2="{y + 34}" stroke="{C['line']}"/>
"""


# ---------------------------------------------------------------- ASCII portrait


def load_portrait(cfg: dict, data: dict, override: str | None) -> Image.Image | None:
    candidates = [override] if override else []
    if cfg.get("portrait"):
        candidates.append(str(ROOT / cfg["portrait"]))
    for path in candidates:
        if path and Path(path).is_file():
            return Image.open(path).convert("RGBA")
    try:
        req = urllib.request.Request(data["avatar_url"], headers={"User-Agent": "profile-card-generator"})
        with urllib.request.urlopen(req, timeout=30) as resp:
            return Image.open(io.BytesIO(resp.read())).convert("RGBA")
    except (urllib.error.URLError, OSError) as exc:
        print(f"warning: could not load avatar: {exc}", file=sys.stderr)
        return None


def ascii_portrait(img: Image.Image, style: dict) -> list[list[tuple[str, int]]]:
    """Return rows of (char, shade) inside a circle; shade 0 = blank, 1.. = index into style fills + 1."""
    cols, rows = style["cols"], style["rows"]
    crop, vignette, edge = style["crop"], style["vignette"], style["edge"]
    skin, detail, floor = style["skin"], style["detail"], style["floor"]
    bounds = [bound for _, bound in style["fills"]]
    alpha = img.getchannel("A")
    has_cutout = alpha.getextrema()[0] < 250
    if has_cutout:
        # Frame the head: a square as tall as the subject, centred on the top of it.
        x0, y0, x1, y1 = alpha.point(lambda v: 255 if v > 40 else 0).getbbox()
        side = min(img.width, img.height, int((y1 - y0) * crop))
        band = alpha.crop((0, y0, img.width, y0 + max(1, int((y1 - y0) * 0.3))))
        xs = [x for x in range(band.width) for y in range(0, band.height, 4) if band.getpixel((x, y)) > 128]
        cx = sum(xs) / len(xs) if xs else img.width / 2
        top = max(0, min(img.height - side, y0 - int(side * 0.08)))
        left = int(min(max(0, cx - side / 2), img.width - side))
        img = img.crop((left, top, left + side, top + side))
        alpha = img.getchannel("A")
    else:
        side = min(img.size)
        img = ImageOps.fit(img, (side, side))
        alpha = img.getchannel("A")

    mask = alpha.point(lambda v: 255 if v > 128 else 0) if has_cutout else None
    red, _, blue, _ = img.split()
    luma = ImageOps.equalize(img.convert("L"), mask=mask)
    warmth = ImageOps.equalize(ImageChops.subtract(red, blue), mask=mask)
    gray = Image.blend(luma, warmth, skin)
    if detail:  # local contrast, so eyes and mouth survive the downscale
        gray = gray.filter(ImageFilter.UnsharpMask(radius=max(2, side // 40), percent=int(detail * 100), threshold=0))
    edges = gray.filter(ImageFilter.FIND_EDGES).filter(ImageFilter.GaussianBlur(1))

    small = gray.resize((cols, rows), Image.LANCZOS)
    small_a = alpha.resize((cols, rows), Image.LANCZOS)
    small_e = ImageOps.autocontrast(edges.resize((cols, rows), Image.LANCZOS), cutoff=2)

    out = []
    for y in range(rows):
        row = []
        for x in range(cols):
            dx = (x + 0.5 - cols / 2) / (cols / 2)
            dy = (y + 0.5 - rows / 2) / (rows / 2)
            if dx * dx + dy * dy > 1 or small_a.getpixel((x, y)) < 100:
                row.append((" ", 0))
                continue
            v = small.getpixel((x, y)) / 255 * (1 - edge) + small_e.getpixel((x, y)) / 255 * edge
            v *= 1 - vignette * (dx * dx + dy * dy)
            v = floor + (1 - floor) * v
            ch = RAMP[min(len(RAMP) - 1, int(v * len(RAMP)))]
            shade = 1 + next((i for i, bound in enumerate(bounds) if v < bound), len(bounds) - 1)
            row.append((ch, shade if ch != " " else 0))
        out.append(row)
    return out


def portrait_rows_svg(grid, x0: float, y0: float, cw: float, lh: float, cycle: float, row_step: float) -> str:
    parts = []
    for i, row in enumerate(grid):
        line = "".join(ch for ch, _ in row)
        if not line.strip():
            continue
        start = len(line) - len(line.lstrip())
        end = len(line.rstrip())
        runs, cur, buf = [], None, ""
        for ch, level in row[start:end]:
            level = level or cur or 1  # spaces join the current run
            if level != cur and buf:
                runs.append((cur, buf))
                buf = ""
            cur = level
            buf += ch
        if buf:
            runs.append((cur, buf))
        spans = "".join(f'<tspan class="q{lv}">{esc(txt)}</tspan>' for lv, txt in runs)
        on = 0.6 + i * row_step
        parts.append(
            f'<text x="{x0 + start * cw:.2f}" y="{y0 + (i + 0.8) * lh:.2f}" font-size="{lh:.2f}" '
            f'textLength="{(end - start) * cw:.2f}" lengthAdjust="spacingAndGlyphs" xml:space="preserve">'
            f'{loop_visible(on, cycle - 1.2, cycle)}{spans}</text>'
        )
    return "\n".join(parts)


# ------------------------------------------------------------------ pixel font

GLYPHS = {
    "A": [" ### ", "#   #", "#   #", "#####", "#   #", "#   #", "#   #"],
    "B": ["#### ", "#   #", "#   #", "#### ", "#   #", "#   #", "#### "],
    "C": [" ####", "#    ", "#    ", "#    ", "#    ", "#    ", " ####"],
    "D": ["#### ", "#   #", "#   #", "#   #", "#   #", "#   #", "#### "],
    "E": ["#####", "#    ", "#    ", "#### ", "#    ", "#    ", "#####"],
    "F": ["#####", "#    ", "#    ", "#### ", "#    ", "#    ", "#    "],
    "G": [" ####", "#    ", "#    ", "#  ##", "#   #", "#   #", " ####"],
    "H": ["#   #", "#   #", "#   #", "#####", "#   #", "#   #", "#   #"],
    "I": ["#####", "  #  ", "  #  ", "  #  ", "  #  ", "  #  ", "#####"],
    "J": ["#####", "    #", "    #", "    #", "    #", "#   #", " ### "],
    "K": ["#   #", "#  # ", "# #  ", "##   ", "# #  ", "#  # ", "#   #"],
    "L": ["#    ", "#    ", "#    ", "#    ", "#    ", "#    ", "#####"],
    "M": ["#   #", "## ##", "# # #", "# # #", "#   #", "#   #", "#   #"],
    "N": ["#   #", "##  #", "# # #", "#  ##", "#   #", "#   #", "#   #"],
    "O": [" ### ", "#   #", "#   #", "#   #", "#   #", "#   #", " ### "],
    "P": ["#### ", "#   #", "#   #", "#### ", "#    ", "#    ", "#    "],
    "Q": [" ### ", "#   #", "#   #", "#   #", "# # #", "#  # ", " ## #"],
    "R": ["#### ", "#   #", "#   #", "#### ", "# #  ", "#  # ", "#   #"],
    "S": [" ####", "#    ", "#    ", " ### ", "    #", "    #", "#### "],
    "T": ["#####", "  #  ", "  #  ", "  #  ", "  #  ", "  #  ", "  #  "],
    "U": ["#   #", "#   #", "#   #", "#   #", "#   #", "#   #", " ### "],
    "V": ["#   #", "#   #", "#   #", "#   #", "#   #", " # # ", "  #  "],
    "W": ["#   #", "#   #", "#   #", "# # #", "# # #", "## ##", "#   #"],
    "X": ["#   #", "#   #", " # # ", "  #  ", " # # ", "#   #", "#   #"],
    "Y": ["#   #", "#   #", " # # ", "  #  ", "  #  ", "  #  ", "  #  "],
    "Z": ["#####", "    #", "   # ", "  #  ", " #   ", "#    ", "#####"],
    "0": [" ### ", "#   #", "#  ##", "# # #", "##  #", "#   #", " ### "],
    "1": ["  #  ", " ##  ", "  #  ", "  #  ", "  #  ", "  #  ", " ### "],
    "2": [" ### ", "#   #", "    #", "   # ", "  #  ", " #   ", "#####"],
    "3": ["#### ", "    #", "    #", " ### ", "    #", "    #", "#### "],
    "4": ["   # ", "  ## ", " # # ", "#  # ", "#####", "   # ", "   # "],
    "5": ["#####", "#    ", "#### ", "    #", "    #", "#   #", " ### "],
    "6": [" ### ", "#    ", "#    ", "#### ", "#   #", "#   #", " ### "],
    "7": ["#####", "    #", "   # ", "  #  ", " #   ", " #   ", " #   "],
    "8": [" ### ", "#   #", "#   #", " ### ", "#   #", "#   #", " ### "],
    "9": [" ### ", "#   #", "#   #", " ####", "    #", "    #", " ### "],
    "-": ["     ", "     ", "     ", " ### ", "     ", "     ", "     "],
    "_": ["     ", "     ", "     ", "     ", "     ", "     ", "#####"],
    ".": ["     ", "     ", "     ", "     ", "     ", "     ", "  #  "],
    "!": ["  #  ", "  #  ", "  #  ", "  #  ", "  #  ", "     ", "  #  "],
    " ": ["   "] * 7,
}


def pixel_bitmap(text: str) -> list[str]:
    rows = [""] * 7
    for i, ch in enumerate(text.upper()):
        glyph = GLYPHS.get(ch, GLYPHS[" "])
        for r in range(7):
            rows[r] += ("" if i == 0 else " ") + glyph[r]
    return rows


# ----------------------------------------------------------------------- cards


def render_banner(data: dict, cfg: dict) -> str:
    login = data["login"]
    text = (cfg.get("banner_text") or login).upper()
    tagline = cfg.get("tagline") or cfg.get("role") or data.get("bio") or cfg.get("status") or ""
    tagline = clip_text(tagline, 90)
    bitmap = pixel_bitmap(text)
    cols = len(bitmap[0])
    step = min(16.0, 820 / cols)
    size = step * 0.82
    gx = (W - cols * step) / 2
    gy = 60.0

    off_cells, lit_cols, clip_cells = [], {}, []
    for r, row in enumerate(bitmap):
        for c, ch in enumerate(row):
            x, y = gx + c * step, gy + r * step
            rect = f'<rect x="{x:.1f}" y="{y:.1f}" width="{size:.1f}" height="{size:.1f}" rx="{size * 0.18:.1f}"/>'
            if ch == "#":
                lit_cols.setdefault(c, []).append(rect)
                clip_cells.append(rect)
            else:
                off_cells.append(rect)

    lit = "\n".join(
        f'<g>{fade_in(0.25 + c * 0.028, 0.25)}{"".join(rects)}</g>' for c, rects in sorted(lit_cols.items())
    )
    left, right = gx - 30, gx + cols * step + 30
    shimmer_cycle = 6.0

    char_w = 7.8
    typed = f"> {tagline}"
    tw = len(typed) * char_w
    tx = (W - tw) / 2
    ty = gy + 7 * step + 34
    t0 = 1.6
    per_char = 0.035
    widths = ";".join(f"{i * char_w:.1f}" for i in range(len(typed) + 1))
    xs = ";".join(f"{tx + i * char_w + 3:.1f}" for i in range(len(typed) + 1))
    type_dur = t0 + len(typed) * per_char
    type_times = ";".join(f"{(t0 + i * per_char) / type_dur:.4f}" for i in range(len(typed) + 1))
    # keyTimes for discrete animations must start at 0: prepend the "before typing" state.
    widths = "0;" + widths
    xs = f"{tx + 3:.1f};" + xs
    type_times = "0;" + type_times

    defs = f"""
  <linearGradient id="pix" x1="0" y1="0" x2="0" y2="1">
    <stop offset="0" stop-color="{C['accent2']}"/><stop offset="0.55" stop-color="{C['accent']}"/><stop offset="1" stop-color="#0d9488"/>
  </linearGradient>
  <linearGradient id="shine" x1="0" y1="0" x2="1" y2="0">
    <stop offset="0" stop-color="#fff" stop-opacity="0"/><stop offset="0.5" stop-color="#fff" stop-opacity="0.85"/><stop offset="1" stop-color="#fff" stop-opacity="0"/>
  </linearGradient>
  <clipPath id="letters">{''.join(clip_cells)}</clipPath>
  <clipPath id="typed"><rect x="{tx:.1f}" y="{ty - 16:.1f}" width="{tw:.1f}" height="24">
    <animate attributeName="width" values="{widths}" keyTimes="{type_times}" dur="{type_dur:.2f}s" calcMode="discrete" fill="freeze"/>
  </rect></clipPath>"""

    h = int(ty + 34)
    body = f"""
{window(8, 8, W - 16, h - 16, f'figlet -f pixel "{text.lower()}"', login)}
<g fill="{C['line']}" opacity="0.55">{''.join(off_cells)}</g>
<g fill="url(#pix)" filter="url(#glow)">
  <animateTransform attributeName="transform" type="translate" values="0 0;0 0;3 0;-2 0;0 0;0 0" keyTimes="0;0.90;0.905;0.91;0.915;1" dur="7s" repeatCount="indefinite"/>
{lit}
</g>
<g clip-path="url(#letters)">
  <rect x="{left - 90:.1f}" y="{gy - 4:.1f}" width="90" height="{7 * step + 8:.1f}" fill="url(#shine)" opacity="0.55">
    <animate attributeName="x" values="{left - 90:.1f};{left - 90:.1f};{right:.1f};{right:.1f}" keyTimes="0;0.35;0.75;1" dur="{shimmer_cycle}s" repeatCount="indefinite"/>
  </rect>
</g>
<text x="{tx:.1f}" y="{ty:.1f}" font-size="13" textLength="{tw:.1f}" lengthAdjust="spacingAndGlyphs" xml:space="preserve" fill="{C['text']}" clip-path="url(#typed)"><tspan fill="{C['accent']}">&gt;</tspan>{esc(typed[1:])}</text>
<rect x="{tx + tw + 3:.1f}" y="{ty - 12:.1f}" width="8" height="15" fill="{C['accent']}">
  <animate attributeName="x" values="{xs}" keyTimes="{type_times}" dur="{type_dur:.2f}s" calcMode="discrete" fill="freeze"/>
  <animate attributeName="opacity" values="1;1;0;0" keyTimes="0;0.5;0.5;1" dur="1.05s" repeatCount="indefinite"/>
</rect>
<rect x="8" y="44" width="{W - 16}" height="{h - 52}" fill="url(#scanlines)" opacity="0.35"/>
"""
    return svg_doc(h, body, f"{text} — {tagline}", defs)


def render_profile_scan(data: dict, cfg: dict, portrait: Image.Image | None) -> str:
    login = data["login"]
    H = 500
    cycle = 14.0

    # ---- left: VISUAL.MAP
    lx, ly, lw, lh_ = 24, 60, 404, 416
    cx, cy, r = lx + lw / 2, ly + 34 + (lh_ - 34) / 2, 170
    style_name = cfg.get("portrait_style") or "bold"
    if style_name not in PORTRAIT_STYLES:
        print(f"warning: unknown portrait_style {style_name!r}, using 'bold' "
              f"(choose from: {', '.join(PORTRAIT_STYLES)})", file=sys.stderr)
        style_name = "bold"
    style = PORTRAIT_STYLES[style_name]
    cols, rows = style["cols"], style["rows"]
    row_step = PORTRAIT_REVEAL / rows
    shade_css = " ".join(f".q{i + 1} {{ fill: {c}; }}" for i, (c, _) in enumerate(style["fills"]))
    cw, lh = 2 * r / cols, 2 * r / rows
    ax, ay = cx - r, cy - r
    if portrait is not None:
        grid = ascii_portrait(portrait, style)
        art = portrait_rows_svg(grid, ax, ay, cw, lh, cycle, row_step)
        src_note = f"{cols}×{rows} glyphs · ramp &quot;{esc(RAMP.strip())}&quot;"
    else:
        art = f'<text x="{cx}" y="{cy}" text-anchor="middle" class="t-head">NO SIGNAL</text>'
        src_note = "portrait unavailable"

    ticks = "".join(
        f'<line x1="{cx + (r + 10) * dx}" y1="{cy + (r + 10) * dy}" x2="{cx + (r + 18) * dx}" y2="{cy + (r + 18) * dy}"/>'
        for dx, dy in ((0, -1), (1, 0), (0, 1), (-1, 0))
    )
    scan_top, scan_bot = ay - 6, ay + 2 * r
    left = f"""
{panel(lx, ly, lw, lh_, "VISUAL.MAP", f'<text x="{lx + lw - 16}" y="{ly + 22}" text-anchor="end" class="t-dim">{src_note}</text>')}
<circle cx="{cx}" cy="{cy}" r="{r + 4}" fill="url(#disc)" stroke="{C['accent']}" stroke-opacity="0.45" stroke-width="1.2">
  <animate attributeName="stroke-opacity" values="0.25;0.7;0.25" dur="3.2s" repeatCount="indefinite"/>
</circle>
<g fill="none" stroke="{C['accent']}" stroke-opacity="0.35" stroke-width="1">
  <circle cx="{cx}" cy="{cy}" r="{r + 10}" stroke-dasharray="2 9">
    <animateTransform attributeName="transform" type="rotate" from="0 {cx} {cy}" to="360 {cx} {cy}" dur="40s" repeatCount="indefinite"/>
  </circle>
  {ticks}
</g>
<g filter="url(#softglow)">
{art}
</g>
<rect x="{ax - 8}" y="{scan_top}" width="{2 * r + 16}" height="6" fill="url(#scanbar)" opacity="0">
  <animate attributeName="y" values="{scan_top};{scan_top};{scan_bot};{scan_bot}" keyTimes="{kt(0, 0.6, 0.6 + rows * row_step, cycle, total=cycle)}" dur="{cycle}s" repeatCount="indefinite"/>
  <animate attributeName="opacity" values="0;0;0.9;0.9;0;0" keyTimes="{kt(0, 0.55, 0.65, 0.5 + rows * row_step, 0.7 + rows * row_step, cycle, total=cycle)}" dur="{cycle}s" repeatCount="indefinite"/>
</rect>
"""

    # ---- right: SYSTEM.INFO
    rx, ry, rw, rh = 444, 60, 432, 416
    role = cfg.get("role") or (data.get("bio") or "").split("\n")[0] or "Developer"
    rows_info = [
        ("Subject", data.get("name") or login),
        ("Handle", f"@{login}"),
        ("Role", role),
        ("Status", cfg.get("status") or "Online"),
        *([("Languages", cfg["spoken_languages"])] if cfg.get("spoken_languages") else []),
        ("Code", ", ".join(data["languages"]) if data["languages"] else "syncing…"),
        ("Repositories", fmt_num(data["repos"])),
        ("Contributions", fmt_num(data["total_all"])),
        ("Stars", fmt_num(data["stars"])),
        ("Followers", fmt_num(data["followers"])),
        ("Active Days", fmt_num(data["active_days"])),
        ("Contact", cfg.get("contact") or f"github.com/{login}"),
    ]
    top = ry + 34
    row_h = min(31.0, (rh - 34 - 40) / len(rows_info))
    kx, vx = rx + 18, rx + 132
    vmax = rx + rw - 18 - vx
    char_w = 7.55  # approximate advance of the 12.5px monospace value font
    info, clips = [], []
    for i, (key, value) in enumerate(rows_info):
        y = top + i * row_h
        base = y + row_h * 0.65
        t = 0.8 + i * 0.18
        value = clip_text(value, 44)
        # Squeeze values that would overflow the panel instead of cutting them off.
        fit = (f' textLength="{vmax}" lengthAdjust="spacingAndGlyphs"'
               if len(value) * char_w > vmax else "")
        clips.append(
            f'<clipPath id="v{i}"><rect x="{vx}" y="{y + 3:.1f}" width="{vmax}" height="{row_h - 4:.1f}">'
            f'<animate attributeName="width" values="0;0;{vmax}" keyTimes="{kt(0, t + 0.1, t + 0.6, total=t + 0.6)}" '
            f'dur="{t + 0.6:.2f}s" fill="freeze"/></rect></clipPath>'
        )
        info.append(
            f'<g>{fade_in(t, 0.3)}'
            f'<text x="{kx}" y="{base:.1f}" class="t-key">{esc(key)}</text>'
            f'<text x="{vx}" y="{base:.1f}" class="t-val"{fit} clip-path="url(#v{i})">{esc(value)}</text>'
            + (f'<line x1="{rx + 12}" y1="{y + row_h:.1f}" x2="{rx + rw - 12}" y2="{y + row_h:.1f}" stroke="{C["line"]}"/>'
               if i < len(rows_info) - 1 else "")
            + "</g>"
        )
    done_t = 0.8 + len(rows_info) * 0.18 + 0.5
    status_line = f"scan complete · synced {data['synced']}" if data["synced"] else "awaiting first sync"
    live = f"""<g>
  <circle cx="{rx + rw - 64}" cy="{ry + 18}" r="4" fill="{C['accent']}"><animate attributeName="opacity" values="1;0.2;1" dur="1.6s" repeatCount="indefinite"/></circle>
  <text x="{rx + rw - 16}" y="{ry + 22}" text-anchor="end" class="t-head">LIVE</text>
</g>"""
    right = f"""
{panel(rx, ry, rw, rh, "SYSTEM.INFO", live)}
{''.join(info)}
<g>{fade_in(done_t, 0.3)}
  <text x="{kx}" y="{ry + rh - 16}" class="t-small"><tspan fill="{C['accent']}">&gt;</tspan> {esc(status_line)}</text>
  <rect x="{kx + (len(status_line) + 3) * 6.7:.1f}" y="{ry + rh - 27}" width="7" height="13" fill="{C['accent']}">
    <animate attributeName="opacity" values="1;1;0;0" keyTimes="0;0.5;0.5;1" dur="1.05s" repeatCount="indefinite"/>
  </rect>
</g>
"""
    defs = f"""
  <radialGradient id="disc" cx="0.5" cy="0.45" r="0.6">
    <stop offset="0" stop-color="#0f3337"/><stop offset="1" stop-color="#081419"/>
  </radialGradient>
  <linearGradient id="scanbar" x1="0" y1="0" x2="0" y2="1">
    <stop offset="0" stop-color="{C['accent2']}" stop-opacity="0"/><stop offset="0.6" stop-color="{C['accent2']}" stop-opacity="0.9"/><stop offset="1" stop-color="#fff" stop-opacity="0.2"/>
  </linearGradient>
  {''.join(clips)}"""
    body = f"""
{window(8, 8, W - 16, H - 16, "./profile-scan --live", login)}
{left}
{right}
<rect x="8" y="44" width="{W - 16}" height="{H - 52}" fill="url(#scanlines)" opacity="0.3"/>
"""
    return svg_doc(H, body, f"Profile scan of @{login}", defs, shade_css)


def calendar_weeks(data: dict) -> list[list[tuple[str, int, int]]]:
    if data["weeks"]:
        return data["weeks"]
    # Offline: an empty grid for the last 53 weeks, Sunday-first like GitHub.
    today = dt.datetime.now(dt.timezone.utc).date()
    start = today - dt.timedelta(days=(today.weekday() + 1) % 7 + 52 * 7)
    weeks, day = [], start
    while day <= today:
        week = []
        for _ in range(7):
            if day <= today:
                week.append((day.isoformat(), 0, 0))
            day += dt.timedelta(days=1)
        weeks.append(week)
    return weeks


def render_contributions(data: dict, cfg: dict) -> str:
    login = data["login"]
    weeks = calendar_weeks(data)
    step, cell = 15, 12
    grid_w = len(weeks) * step - (step - cell)
    gx = (W - grid_w) / 2 + 12
    gy = 84
    cycle = 12.0

    base, cols, months = [], [], []
    last_month, last_label_col = None, -10
    for c, week in enumerate(weeks):
        lit = []
        first = dt.date.fromisoformat(week[0][0])
        if first.month != last_month:
            if c - last_label_col >= 3 and c < len(weeks) - 1:
                months.append(f'<text x="{gx + c * step}" y="{gy - 10}" class="t-small">{first.strftime("%b")}</text>')
                last_label_col = c
            last_month = first.month
        for date, count, level in week:
            r = dt.date.fromisoformat(date).isoweekday() % 7  # Sunday = row 0
            x, y = gx + c * step, gy + r * step
            base.append(f'<rect x="{x}" y="{y}" width="{cell}" height="{cell}" rx="2.5"/>')
            if level > 0:
                lit.append(f'<rect x="{x}" y="{y}" width="{cell}" height="{cell}" rx="2.5" fill="{LEVELS[level]}">'
                           f'<title>{count} contributions on {date}</title></rect>')
        if lit:
            on = 0.4 + c * 0.04
            cols.append(f'<g>{loop_visible(on, cycle - 0.8, cycle, 0.15, 0.5)}{"".join(lit)}</g>')

    days = "".join(
        f'<text x="{gx - 8}" y="{gy + r * step + 10}" text-anchor="end" class="t-dim">{label}</text>'
        for r, label in ((1, "Mon"), (3, "Wed"), (5, "Fri"))
    )
    head_x0, head_x1 = gx - 4, gx + grid_w + 4
    head = f"""<rect x="{head_x0}" y="{gy - 4}" width="2" height="{7 * step + 5}" fill="{C['accent2']}" filter="url(#glow)" opacity="0">
  <animate attributeName="x" values="{head_x0};{head_x0};{head_x1};{head_x1}" keyTimes="{kt(0, 0.4, 0.4 + len(weeks) * 0.04, cycle, total=cycle)}" dur="{cycle}s" repeatCount="indefinite"/>
  <animate attributeName="opacity" values="0;0;1;1;0;0" keyTimes="{kt(0, 0.35, 0.45, 0.35 + len(weeks) * 0.04, 0.55 + len(weeks) * 0.04, cycle, total=cycle)}" dur="{cycle}s" repeatCount="indefinite"/>
</rect>"""

    fy = gy + 7 * step + 30
    if data["total_year"] is None:
        summary = '<tspan fill="{0}">awaiting first sync</tspan>'.format(C["muted"])
    else:
        summary = (f'<tspan fill="{C["text"]}" font-weight="700">{data["total_year"]:,}</tspan> contributions in the last year'
                   f'  <tspan fill="{C["dim"]}">│</tspan>  current streak <tspan fill="{C["text"]}">{data["current_streak"]}d</tspan>'
                   f'  <tspan fill="{C["dim"]}">│</tspan>  longest <tspan fill="{C["text"]}">{data["longest_streak"]}d</tspan>')
    lx = gx + grid_w - 5 * step - 34
    legend = "".join(
        f'<rect x="{lx + i * step}" y="{fy - 10}" width="{cell}" height="{cell}" rx="2.5" fill="{LEVELS[i]}"/>'
        for i in range(5)
    )
    H = int(fy + 26)
    body = f"""
{window(8, 8, W - 16, H - 16, "./contributions --last-year", login)}
{''.join(months)}
{days}
<g fill="{LEVELS[0]}">{''.join(base)}</g>
{''.join(cols)}
{head}
<text x="{gx}" y="{fy}" class="t-small">{summary}</text>
<text x="{lx - 8}" y="{fy}" text-anchor="end" class="t-dim">less</text>
{legend}
<text x="{lx + 5 * step + 4}" y="{fy}" class="t-dim">more</text>
<rect x="8" y="44" width="{W - 16}" height="{H - 52}" fill="url(#scanlines)" opacity="0.3"/>
"""
    return svg_doc(H, body, f"Contribution activity of @{login} over the last year")


# -------------------------------------------------------------------------- main


def load_config() -> dict:
    cfg = dict(DEFAULT_CONFIG)
    if CONFIG_PATH.is_file():
        cfg.update({k: v for k, v in json.loads(CONFIG_PATH.read_text()).items() if not k.startswith("_")})
    return cfg


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("--login", help="GitHub username (default: config, then $PROFILE_LOGIN / repo owner)")
    parser.add_argument("--offline", action="store_true", help="skip the API and render placeholder stats")
    parser.add_argument("--avatar", help="image to turn into the ASCII portrait (overrides config)")
    parser.add_argument("--out", default=str(OUT_DIR), help="output directory")
    args = parser.parse_args()

    cfg = load_config()
    login = (args.login or cfg.get("username") or os.environ.get("PROFILE_LOGIN")
             or os.environ.get("GITHUB_REPOSITORY_OWNER"))
    if not login:
        parser.error("no username: set it in profile-card/config.json or pass --login")

    token = os.environ.get("GITHUB_TOKEN") or os.environ.get("GH_TOKEN")
    if args.offline or not token:
        if not args.offline:
            print("warning: no GITHUB_TOKEN, rendering placeholder stats", file=sys.stderr)
        data = placeholder_data(login)
    else:
        data = fetch_data(login, token)

    portrait = load_portrait(cfg, data, args.avatar)
    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    cards = {
        "banner.svg": render_banner(data, cfg),
        "profile-scan.svg": render_profile_scan(data, cfg, portrait),
        "contributions.svg": render_contributions(data, cfg),
    }
    for name, svg in cards.items():
        (out / name).write_text(svg, encoding="utf-8")
        print(f"wrote {out / name} ({len(svg.encode()) // 1024} KB)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
