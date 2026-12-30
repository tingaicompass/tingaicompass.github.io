#!/usr/bin/env python3
"""Sync latest weekly issue, metrics, and featured videos from a local AI-Compass checkout into tingaicompass.github.io.

Usage:
    python3 scripts/sync_from_compass.py [--compass-dir ../AI-Compass] [--dry-run] [--check]

This script updates only the marked AUTO regions in index.html plus issue/entry/page metrics in
ai/summary.json, ai/faq.json, and llms.txt without touching verification files or custom layout.
"""

from __future__ import annotations

import argparse
import hashlib
import html
import importlib.util
import json
import re
import sys
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urljoin, urlparse

import yaml

DEMOS_URL = "https://tingaicompass.github.io/AI-Compass/demos/"
ROOT_VIDEO_LIMIT = 3
ROOT_VIDEO_MAX_BADGES = 5
VIDEO_COVER_REL_DIR = Path("assets/video-covers")
COMPASS_VIDEO_COVER_REL_DIR = Path("site/public/video-covers")
SAFE_SLUG_RE = re.compile(r"^[a-z0-9][a-z0-9_-]*$")

ROOT_VIDEO_THUMBS: tuple[tuple[str, str, str], ...] = (
    ("./assets/editorial-agent-sandbox.webp", "chip-blue", "AI 工程与安全实战拆解封面"),
    ("./assets/editorial-frontier-loop.webp", "chip-emerald", "前沿模型架构与显存优化拆解封面"),
)

ROOT_VIDEO_CHIP_CLASSES: tuple[str, ...] = ("chip-blue", "chip-emerald", "chip-indigo")

PLATFORM_LABELS: dict[str, str] = {
    "bilibili": "B 站",
    "b站": "B 站",
    "b 站": "B 站",
    "kuaishou": "快手",
    "快手": "快手",
    "douyin": "抖音",
    "抖音": "抖音",
    "sohu": "搜狐",
    "搜狐": "搜狐",
    "搜狐号": "搜狐",
    "weibo": "微博",
    "微博": "微博",
    "zhihu": "知乎",
    "知乎": "知乎",
    "xiaohongshu": "小红书",
    "小红书": "小红书",
    "baijiahao": "百家号",
    "百家号": "百家号",
    "toutiao": "头条",
    "今日头条": "头条",
    "头条": "头条",
    "youtube": "YouTube",
    "youtube shorts": "YouTube",
    "youtube_shorts": "YouTube",
    "x": "X",
    "twitter": "X",
    "x (twitter)": "X",
    "tiktok": "TikTok",
}

BLOCKED_VIDEO_ID_HASHES = frozenset(
    {
        "6b397be52ac0f735",
        "b360b39bb1b3a14d",
    }
)

# SHA-256[:16] of lowercased forbidden creator-backend hostnames (fallback when privacy_guard is unavailable)
BLOCKED_ADMIN_HOST_HASHES = frozenset(
    {
        "4f572e3c720f6052",
        "e2836dc4588dcf47",
        "73c358b010fc4b81",
        "195482f7eb3aae51",
        "b6e345ed4e4427c0",
        "904d5be30a19c2ab",
        "ea918ce7e5bf1e22",
        "62978e01d2007914",
        "0a7e3717c924d1ad",
    }
)


def _replace_marker(text: str, marker: str, replacement: str) -> str:
    pattern = re.compile(
        rf"(<!--\s*AUTO:{re.escape(marker)}\s*-->)(.*?)(<!--\s*/AUTO:{re.escape(marker)}\s*-->)",
        re.DOTALL,
    )
    match = pattern.search(text)
    if not match:
        raise ValueError(f"Missing AUTO marker: {marker}")
    return text[:match.start(2)] + replacement + text[match.end(2):]


def _extract_entries_count(readme_path: Path, site_meta: dict[str, object] | None = None) -> str:
    if site_meta:
        bp = site_meta.get("brand_profile")
        if isinstance(bp, dict):
            metrics = bp.get("metrics")
            if isinstance(metrics, dict) and metrics.get("curated_entries_label"):
                return str(metrics["curated_entries_label"]).strip()
    if not readme_path.exists():
        return "5,100+"
    raw = readme_path.read_text(encoding="utf-8")
    m = re.search(r"<!--\s*AUTO:TOTAL_ENTRIES\s*-->\s*([^<]+?)\s*<!--\s*/AUTO:TOTAL_ENTRIES\s*-->", raw)
    return m.group(1).strip() if m else "5,100+"


def _count_astro_dist_pages(compass_dir: Path) -> int | None:
    dist_dir = compass_dir / "site" / "dist"
    if not dist_dir.is_dir():
        return None
    count = 0
    for html_file in dist_dir.rglob("*.html"):
        name = html_file.name.lower()
        if name in {"404.html", "500.html"} or re.match(r"^google[0-9a-f]+\.html$", name):
            continue
        count += 1
    return count if count > 0 else None


def _extract_highlights(weekly_md: Path) -> list[dict[str, str]]:
    if not weekly_md.exists():
        return []
    lines = weekly_md.read_text(encoding="utf-8").splitlines()
    in_highlights = False
    items: list[dict[str, str]] = []
    cur: dict[str, str] | None = None
    for line in lines:
        stripped = line.strip()
        if stripped.startswith("## 本期看点"):
            in_highlights = True
            continue
        if in_highlights and stripped.startswith("#"):
            break
        if not in_highlights:
            continue
        m_item = re.match(r"^(\d{2})\.\s+\[([^\]]+)\]\((#item-[a-zA-Z0-9]+)\)\s*·\s*`([^`]+)`", stripped)
        if m_item:
            if cur:
                items.append(cur)
            category = m_item.group(4).split("/")[-1].strip()
            cur = {
                "num": m_item.group(1),
                "title": m_item.group(2).strip(),
                "anchor": m_item.group(3).strip(),
                "tag": category[:8],
                "desc": "",
            }
            continue
        if cur and stripped.startswith("- 值得关注："):
            cur["desc"] = stripped.removeprefix("- 值得关注：").strip()
    if cur:
        items.append(cur)
    return items


def _count_original_blogs(compass_dir: Path, interview_data: dict[str, object]) -> int:
    coding_dir = compass_dir / "11.blog" / "1.coding"
    coding_count = 0
    if coding_dir.is_dir():
        coding_count = sum(
            1
            for p in coding_dir.rglob("*.md")
            if p.name.lower() not in {"readme.md", "index.md"}
        )
    zh_articles = [a for a in (interview_data.get("zh_articles") or []) if isinstance(a, dict)]
    open_interview_count = sum(1 for a in zh_articles if a.get("track") in {"classic", "modern"})
    total = coding_count + open_interview_count
    return total if total > 0 else 155


def _validate_video_payload(video_data: dict[str, object], compass_dir: Path) -> None:
    raw_dump = json.dumps(video_data, ensure_ascii=False)
    guard_path = compass_dir / "tools" / "privacy_guard.py"
    if guard_path.is_file():
        spec = importlib.util.spec_from_file_location("_ai_compass_privacy_guard", guard_path)
        if spec and spec.loader:
            mod = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(mod)
            violations = mod.scan_text("video_pages.json", raw_dump)
            if violations:
                raise ValueError(f"Privacy guard blocked video_pages.json: {violations[0]['rule']}")
    for url in re.findall(r"https?://[^\s\"'<>]+", raw_dump):
        host = (urlparse(url).hostname or "").lower()
        if host and hashlib.sha256(host.encode("utf-8")).hexdigest()[:16] in BLOCKED_ADMIN_HOST_HASHES:
            raise ValueError(f"Forbidden creator admin URL detected in video_pages.json: {host}")
    for token in re.findall(r"[A-Za-z0-9_-]{8,16}", raw_dump):
        digest = hashlib.sha256(token.lower().encode("utf-8")).hexdigest()[:16]
        if digest in BLOCKED_VIDEO_ID_HASHES:
            raise ValueError("Placeholder demo video ID detected in video_pages.json; aborting sync")


def _video_published_at(video: dict[str, object]) -> str:
    return str(video.get("published_at") or video.get("upload_date") or video.get("lastmod") or "").strip()


def _video_date_label(video: dict[str, object]) -> str:
    raw = _video_published_at(video)
    m = re.match(r"^(\d{4}-\d{2}-\d{2})", raw)
    return m.group(1) if m else raw[:10]


def _video_published_sort_value(video: dict[str, object]) -> str:
    raw = _video_published_at(video)
    if not raw:
        return ""
    if re.fullmatch(r"\d{4}-\d{2}-\d{2}", raw):
        return f"{raw}T00:00:00Z"
    try:
        dt = datetime.fromisoformat(raw.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    except ValueError:
        return raw


def _video_source_kind(video: dict[str, object]) -> str:
    kind = str(video.get("source_kind") or "").strip().lower()
    return kind or "studio"


def _select_root_videos(
    zh_videos: list[dict[str, object]],
    limit: int = ROOT_VIDEO_LIMIT,
) -> list[dict[str, object]]:
    """Select root-page videos by priority: pin_on_root -> studio -> other sources (newest first)."""
    if limit <= 0:
        return []
    candidates = [v for v in zh_videos if isinstance(v, dict) and str(v.get("slug") or "").strip()]
    ordered = sorted(
        candidates,
        key=lambda v: (_video_published_sort_value(v), str(v.get("slug") or "").strip()),
        reverse=True,
    )

    selected: list[dict[str, object]] = []
    seen_slugs: set[str] = set()

    def _take_where(predicate) -> None:
        for video in ordered:
            if len(selected) >= limit:
                return
            slug = str(video.get("slug") or "").strip()
            if slug in seen_slugs:
                continue
            if predicate(video):
                selected.append(video)
                seen_slugs.add(slug)

    # Priority 1: explicit pin_on_root (strict bool True; legacy featured_on_root is ignored)
    _take_where(lambda v: v.get("pin_on_root") is True)
    # Priority 2: studio deep-dive videos (missing source_kind defaults to "studio")
    _take_where(lambda v: _video_source_kind(v) == "studio")
    # Priority 3: remaining clipper / remixer / other videos
    _take_where(lambda _v: True)
    return selected[:limit]


def _is_safe_public_url(url: str) -> bool:
    if not url:
        return False
    parsed = urlparse(url)
    if parsed.scheme not in {"http", "https"}:
        return False
    host = (parsed.hostname or "").lower()
    if not host:
        return False
    return hashlib.sha256(host.encode("utf-8")).hexdigest()[:16] not in BLOCKED_ADMIN_HOST_HASHES


def _normalize_platform_label(raw_platform: str) -> str:
    cleaned = str(raw_platform or "").strip()
    if not cleaned:
        return ""
    lowered = cleaned.lower()
    if lowered in PLATFORM_LABELS:
        return PLATFORM_LABELS[lowered]
    if "youtube" in lowered:
        return "YouTube"
    if lowered.startswith("x ") or lowered == "x" or "twitter" in lowered:
        return "X"
    if "tiktok" in lowered:
        return "TikTok"
    if "bilibili" in lowered:
        return "B 站"
    return cleaned


def _extract_links_iterable(video: dict[str, object] | None) -> list[tuple[str, str]]:
    if not isinstance(video, dict):
        return []
    pairs: list[tuple[str, str]] = []
    raw_platform_links = video.get("platform_links")
    if isinstance(raw_platform_links, list):
        for lnk in raw_platform_links:
            if isinstance(lnk, dict):
                pairs.append((str(lnk.get("platform") or ""), str(lnk.get("url") or "")))
    elif isinstance(video.get("links"), list):
        for lnk in video.get("links") or []:
            if isinstance(lnk, dict):
                pairs.append((str(lnk.get("platform") or ""), str(lnk.get("url") or "")))
    elif isinstance(video.get("links"), dict):
        for key, url in (video.get("links") or {}).items():
            pairs.append((str(key), str(url or "")))
    if not pairs and video.get("embed_platform"):
        watch_url = str(video.get("watch_url") or "")
        if not watch_url or _is_safe_public_url(watch_url):
            pairs.append((str(video.get("embed_platform") or ""), watch_url))
    return pairs


def _collect_video_badges(
    zh_video: dict[str, object],
    en_video: dict[str, object] | None = None,
    max_badges: int = ROOT_VIDEO_MAX_BADGES,
) -> tuple[list[str], str]:
    badge_labels: list[str] = []
    for raw_platform, url in _extract_links_iterable(zh_video) + _extract_links_iterable(en_video):
        if url and not _is_safe_public_url(url):
            continue
        label = _normalize_platform_label(raw_platform)
        if label and label not in badge_labels:
            badge_labels.append(label)
    if len(badge_labels) > max_badges:
        shown = badge_labels[:max_badges]
        extra = len(badge_labels) - max_badges
        return badge_labels, " · ".join(shown) + f" +{extra}"
    return badge_labels, " · ".join(badge_labels)


def _sync_video_covers(
    root_dir: Path,
    compass_dir: Path,
    selected_videos: list[dict[str, object]],
    *,
    dry_run: bool = False,
    check: bool = False,
) -> tuple[list[str], set[str]]:
    """Incrementally copy selected 16:9 WebP covers from AI-Compass and remove stale covers."""
    src_dir = compass_dir / COMPASS_VIDEO_COVER_REL_DIR
    dst_dir = root_dir / VIDEO_COVER_REL_DIR

    expected_covers: dict[str, bytes] = {}
    if src_dir.is_dir():
        for video in selected_videos:
            slug = str(video.get("slug") or "").strip()
            if not slug or not SAFE_SLUG_RE.fullmatch(slug):
                continue
            src_file = src_dir / f"{slug}.webp"
            if src_file.is_file():
                expected_covers[src_file.name] = src_file.read_bytes()

    changed: list[str] = []
    for filename, src_bytes in sorted(expected_covers.items()):
        dst_file = dst_dir / filename
        if not dst_file.is_file() or dst_file.read_bytes() != src_bytes:
            changed.append(f"{VIDEO_COVER_REL_DIR.as_posix()}/{filename}")
            if not dry_run and not check:
                dst_dir.mkdir(parents=True, exist_ok=True)
                dst_file.write_bytes(src_bytes)

    if dst_dir.is_dir():
        for existing in sorted(dst_dir.glob("*.webp")):
            if existing.name not in expected_covers:
                changed.append(f"{VIDEO_COVER_REL_DIR.as_posix()}/{existing.name}")
                if not dry_run and not check:
                    existing.unlink()
        if not dry_run and not check:
            try:
                if not any(dst_dir.iterdir()):
                    dst_dir.rmdir()
            except OSError:
                pass

    available_slugs = {Path(name).stem for name in expected_covers}
    return changed, available_slugs


def _render_featured_videos_html(
    video_data: dict[str, object],
    *,
    available_covers: set[str] | None = None,
    selected_videos: list[dict[str, object]] | None = None,
    limit: int = ROOT_VIDEO_LIMIT,
) -> str:
    zh_videos = [v for v in (video_data.get("zh_videos") or []) if isinstance(v, dict)]
    en_by_slug = {
        str(v.get("slug")): v
        for v in (video_data.get("en_videos") or [])
        if isinstance(v, dict)
    }
    featured = selected_videos if selected_videos is not None else _select_root_videos(zh_videos, limit=limit)
    if not featured:
        raise ValueError("No videos available in video_pages.json")

    cover_slugs = available_covers or set()
    cards: list[str] = []
    for idx, v in enumerate(featured):
        slug = str(v["slug"]).strip()
        title = str(v["title"])
        desc = str(v["description"])
        duration_label = str(v.get("duration_label") or "04:00")
        pub_date = _video_date_label(v)
        page_url = f"https://tingaicompass.github.io/AI-Compass/zh/videos/{slug}/"
        fallback_src, fallback_chip_cls, alt_fallback = ROOT_VIDEO_THUMBS[idx % len(ROOT_VIDEO_THUMBS)]
        chip_cls = ROOT_VIDEO_CHIP_CLASSES[idx % len(ROOT_VIDEO_CHIP_CLASSES)] if available_covers is not None else fallback_chip_cls

        if slug in cover_slugs:
            thumb_src = f"./assets/video-covers/{slug}.webp"
            thumb_cls = "video-cover-img"
            thumb_w, thumb_h = 960, 540
            thumb_alt = f"{title} 视频封面"
        else:
            thumb_src = fallback_src
            thumb_cls = "editorial-media-img"
            thumb_w, thumb_h = 1120, 630
            thumb_alt = alt_fallback

        en_v = en_by_slug.get(slug)
        _, badge_text = _collect_video_badges(v, en_v, max_badges=ROOT_VIDEO_MAX_BADGES)
        badge_html = (
            f'<span class="chip {chip_cls} video-badges">{html.escape(badge_text)}</span>'
            if badge_text
            else ""
        )
        date_html = (
            f'<time class="video-date" datetime="{html.escape(pub_date)}">{html.escape(pub_date)}</time>'
            if pub_date
            else ""
        )

        cards.append(
            "            <article class=\"card video-card\">\n"
            "              <div class=\"video-thumb\">\n"
            f"                <img class=\"{thumb_cls}\" src=\"{html.escape(thumb_src)}\" width=\"{thumb_w}\" height=\"{thumb_h}\" loading=\"lazy\" decoding=\"async\" alt=\"{html.escape(thumb_alt)}\">\n"
            f"                <span class=\"play-pill\">▶ {html.escape(duration_label)}</span>\n"
            "              </div>\n"
            "              <div class=\"video-meta\">\n"
            f"                <h3><a class=\"card-link\" href=\"{html.escape(page_url)}\">{html.escape(title)}</a></h3>\n"
            f"                <p>{html.escape(desc)}</p>\n"
            "                <div class=\"video-meta-foot\">\n"
            f"                  {badge_html}\n"
            f"                  {date_html}\n"
            "                </div>\n"
            "              </div>\n"
            "            </article>"
        )

    return "\n          <div class=\"video-stack\">\n" + "\n".join(cards) + "\n          </div>\n          "


def _render_llms_demos_block(demos_data: dict[str, object]) -> str:
    links: list[str] = []
    for demo in demos_data.get("demos") or []:
        if not isinstance(demo, dict):
            continue
        slug = str(demo.get("slug") or "").strip()
        url = str(demo.get("url") or demo.get("path") or "").strip()
        if url:
            url = urljoin(DEMOS_URL, re.sub(r"^/?(?:AI-Compass/)?demos/", "", url))
        if not _is_safe_public_url(url):
            url = f"{DEMOS_URL}{slug}/" if slug else DEMOS_URL
        titles = (str(demo.get(key) or "").strip() for key in ("title_en", "title_zh"))
        title = " / ".join(filter(None, titles)) or slug or url
        links.append(f"- [{title}]({url})")
    if not links:
        links.append(f"- [3D Interactive Principle Lab (/demos/)]({DEMOS_URL})")
    return "\n## Interactive Demos\n\n" + "\n".join(links) + "\n"


def _render_llms_deep_dives_block(deep_dive_data: dict[str, object]) -> str:
    zh_articles = [a for a in (deep_dive_data.get("zh_articles") or []) if isinstance(a, dict)]
    en_by_slug = {
        str(a.get("slug")): a
        for a in (deep_dive_data.get("en_articles") or [])
        if isinstance(a, dict)
    }
    lines: list[str] = ["\n## Technical Deep-Dives (ZH & EN)\n"]
    if not zh_articles:
        lines.append("- [Technical Deep-Dives Index (ZH)](https://tingaicompass.github.io/AI-Compass/zh/deep-dives/) · [EN](https://tingaicompass.github.io/AI-Compass/en/deep-dives/)")
    else:
        for zh in zh_articles:
            slug = str(zh.get("slug") or "").strip()
            if not slug:
                continue
            en = en_by_slug.get(slug)
            title = str((en or {}).get("title") or zh.get("title") or slug).strip()
            zh_url = f"https://tingaicompass.github.io/AI-Compass/zh/deep-dives/{slug}/"
            if en:
                en_url = f"https://tingaicompass.github.io/AI-Compass/en/deep-dives/{slug}/"
                lines.append(f"- [{title} (EN)]({en_url}) · [ZH]({zh_url})")
            else:
                lines.append(f"- [{title} (ZH)]({zh_url})")
    return "\n".join(lines) + "\n"


def _render_llms_videos_block(video_data: dict[str, object]) -> str:
    zh_videos = [v for v in (video_data.get("zh_videos") or []) if isinstance(v, dict)]
    en_videos = [v for v in (video_data.get("en_videos") or []) if isinstance(v, dict)]
    zh_by_slug = {str(v.get("slug")): v for v in zh_videos if v.get("slug")}
    en_by_slug = {str(v.get("slug")): v for v in en_videos if v.get("slug")}

    ordered_entries: list[dict[str, object]] = []
    seen_slugs: set[str] = set()
    for v in sorted(
        zh_videos + en_videos,
        key=lambda item: (_video_published_sort_value(item), str(item.get("slug") or "")),
        reverse=True,
    ):
        slug = str(v.get("slug") or "").strip()
        if slug and slug not in seen_slugs:
            ordered_entries.append(v)
            seen_slugs.add(slug)

    featured_slugs = {str(v.get("slug") or "").strip() for v in _select_root_videos(zh_videos, limit=ROOT_VIDEO_LIMIT)}
    lines: list[str] = [
        "\n## Technical Video Breakdowns (ZH & EN)\n",
    ]
    if not ordered_entries:
        lines.append("- [Technical Videos (ZH)](https://tingaicompass.github.io/AI-Compass/zh/videos/) · [EN](https://tingaicompass.github.io/AI-Compass/en/videos/)")
    else:
        lines.append(
            f"> Total published videos: {len(ordered_entries)} (host root features latest {min(ROOT_VIDEO_LIMIT, len(featured_slugs))}).\n"
        )
        for entry in ordered_entries:
            slug = str(entry.get("slug") or "").strip()
            zh = zh_by_slug.get(slug)
            en = en_by_slug.get(slug)
            zh_url = f"https://tingaicompass.github.io/AI-Compass/zh/videos/{slug}/"
            en_url = f"https://tingaicompass.github.io/AI-Compass/en/videos/{slug}/"
            pub_date = _video_date_label(zh or en or entry)
            date_suffix = f" ({pub_date})" if pub_date else ""
            if en and zh:
                title = str(en.get("title") or zh.get("title") or slug).strip()
                lines.append(f"- [{title} (EN)]({en_url}) · [ZH]({zh_url}){date_suffix}")
            elif en:
                title = str(en.get("title") or slug).strip()
                lines.append(f"- [{title} (EN)]({en_url}){date_suffix}")
            elif zh:
                title = str(zh.get("title") or slug).strip()
                lines.append(f"- [{title} (ZH)]({zh_url}){date_suffix}")
    return "\n".join(lines) + "\n"


def _load_top_topics(compass_dir: Path) -> tuple[list[dict[str, object]], list[dict[str, object]]]:
    """Load Top 6 bilingual topic frontmatter from AI-Compass Astro content collection."""
    topics_root = compass_dir / "site" / "src" / "content" / "topics"
    result: dict[str, list[dict[str, object]]] = {"zh": [], "en": []}
    for locale in ("zh", "en"):
        loc_dir = topics_root / locale
        if not loc_dir.is_dir():
            continue
        items: list[dict[str, object]] = []
        for md_path in sorted(loc_dir.glob("*.md")):
            raw = md_path.read_text(encoding="utf-8")
            m = re.match(r"^---\n(.*?)\n---\n", raw, re.DOTALL)
            if not m:
                continue
            meta = yaml.safe_load(m.group(1))
            if isinstance(meta, dict) and meta.get("topicSlug"):
                items.append(meta)
        items.sort(key=lambda x: int(x.get("order", 99)))
        result[locale] = items
    return result["zh"], result["en"]


def _render_top_topics_html(zh_topics: list[dict[str, object]]) -> str:
    if not zh_topics:
        return ""
    cards: list[str] = []
    for t in zh_topics:
        slug = str(t.get("topicSlug") or "").strip()
        topic_id = str(t.get("topicId") or "").strip()
        badge = str(t.get("badge") or "").strip()
        short_title = str(t.get("shortTitle") or t.get("title") or slug).strip()
        summary = str(t.get("tldrSummary") or t.get("description") or "").strip()
        if len(summary) > 84:
            summary = summary[:84].rstrip("，。；、 ") + "…"
        zh_url = f"https://tingaicompass.github.io/AI-Compass/zh/topics/{slug}/"
        en_url = f"https://tingaicompass.github.io/AI-Compass/en/topics/{slug}/"
        gh_url = str(t.get("githubUrl") or "https://github.com/tingaicompass/AI-Compass").strip()
        cards.append(
            "        <article class=\"card topic-quick-card\">\n"
            "          <div class=\"topic-quick-head\">\n"
            f"            <span class=\"chip chip-blue\">{html.escape(topic_id)}</span>\n"
            f"            <span class=\"chip chip-emerald\">{html.escape(badge)}</span>\n"
            "          </div>\n"
            f"          <h3><a class=\"card-link\" href=\"{html.escape(zh_url)}\">{html.escape(short_title)}</a></h3>\n"
            f"          <p>{html.escape(summary)}</p>\n"
            "          <div class=\"topic-quick-foot\">\n"
            f"            <a href=\"{html.escape(en_url)}\" lang=\"en\">EN Hub →</a>\n"
            f"            <a href=\"{html.escape(gh_url)}\" rel=\"noopener noreferrer\" target=\"_blank\">GitHub 原文 ↗</a>\n"
            "          </div>\n"
            "        </article>"
        )

    return (
        "\n      <div class=\"sec-head\">\n"
        "        <div>\n"
        "          <div class=\"sec-kicker\">TOP 6 TOPIC HUBS · 双语交互选型专题</div>\n"
        "          <h2 class=\"sec-title\">Top 6 热门专题速选卡：30 秒对比 + 标签筛选直达</h2>\n"
        "          <p class=\"sec-desc\">把 GitHub 访问量最高的 6 大核心清单升级为双语可筛选选型页，支持全站原生中文毫秒搜索。</p>\n"
        "        </div>\n"
        "        <div style=\"display:flex;flex-wrap:wrap;gap:0.85rem;align-items:center;\">\n"
        "          <a class=\"sec-more\" href=\"https://tingaicompass.github.io/AI-Compass/zh/?search=1\">⌘K 全站搜索 →</a>\n"
        "          <a class=\"sec-more\" href=\"https://tingaicompass.github.io/AI-Compass/zh/topics/\">全部 6 大专题 →</a>\n"
        "        </div>\n"
        "      </div>\n"
        "      <div class=\"top-topics-grid\">\n"
        + "\n".join(cards)
        + "\n      </div>\n      "
    )


def _render_llms_topics_block(
    zh_topics: list[dict[str, object]], en_topics: list[dict[str, object]]
) -> str:
    en_by_slug = {str(t.get("topicSlug")): t for t in en_topics if t.get("topicSlug")}
    lines: list[str] = ["\n## Top 6 Bilingual Topic Hubs (ZH & EN)\n"]
    if not zh_topics:
        lines.append(
            "- [Top 6 Topic Hubs (ZH)](https://tingaicompass.github.io/AI-Compass/zh/topics/) · [EN](https://tingaicompass.github.io/AI-Compass/en/topics/)"
        )
    else:
        for zh in zh_topics:
            slug = str(zh.get("topicSlug") or "").strip()
            if not slug:
                continue
            en = en_by_slug.get(slug)
            en_title = str((en or {}).get("title") or zh.get("title") or slug).strip()
            en_url = f"https://tingaicompass.github.io/AI-Compass/en/topics/{slug}/"
            zh_url = f"https://tingaicompass.github.io/AI-Compass/zh/topics/{slug}/"
            lines.append(f"- [{en_title} (EN)]({en_url}) · [ZH]({zh_url})")
    return "\n".join(lines) + "\n"


def _build_root_llms_full_txt(compass_dir: Path, latest_issue: int) -> str:
    dist_full = compass_dir / "site" / "dist" / "llms-full.txt"
    if not dist_full.is_file():
        raise FileNotFoundError(
            f"Missing built AI-Compass llms-full.txt at {dist_full}; run `npm run build` in AI-Compass/site first."
        )
    body = dist_full.read_text(encoding="utf-8").strip()
    guard_path = compass_dir / "tools" / "privacy_guard.py"
    if guard_path.is_file():
        spec = importlib.util.spec_from_file_location("_ai_compass_privacy_guard_full", guard_path)
        if spec and spec.loader:
            mod = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(mod)
            violations = mod.scan_text("llms-full.txt", body)
            if violations:
                raise ValueError(f"Privacy guard blocked llms-full.txt: {violations[0]['rule']}")
    header = (
        "# AI Compass (tingaicompass.github.io) — Full Bilingual Knowledge Context\n\n"
        "> Canonical host-root mirror of https://tingaicompass.github.io/AI-Compass/llms-full.txt "
        f"(Latest Weekly Issue #{latest_issue}). Includes Top 6 bilingual Topic Hubs, full comparison tables, "
        "technical deep-dives, video breakdowns, and site-wide FAQs.\n\n"
        "- Host Root Portal: https://tingaicompass.github.io/\n"
        "- Host Root Concise Index: https://tingaicompass.github.io/llms.txt\n"
        "- Project Docs Full Context: https://tingaicompass.github.io/AI-Compass/llms-full.txt\n"
        "- Full-Site Native Search: https://tingaicompass.github.io/AI-Compass/zh/?search=1\n\n"
        "---\n\n"
    )
    return header + body + "\n"


def _sync_llms_txt(
    orig_llms: str,
    *,
    latest_issue: int,
    zh_topics: list[dict[str, object]],
    en_topics: list[dict[str, object]],
    deep_dive_data: dict[str, object],
    video_data: dict[str, object],
    demos_data: dict[str, object],
) -> str:
    updated = re.sub(r"Latest — Issue \d+", f"Latest — Issue {latest_issue}", orig_llms)
    if updated and not updated.endswith("\n"):
        updated += "\n"

    if "https://tingaicompass.github.io/llms-full.txt" not in updated:
        updated = updated.replace(
            "- Project llms.txt: https://tingaicompass.github.io/AI-Compass/llms.txt\n",
            "- Project llms.txt: https://tingaicompass.github.io/AI-Compass/llms.txt\n"
            "- Full Context (llms-full.txt): https://tingaicompass.github.io/llms-full.txt · https://tingaicompass.github.io/AI-Compass/llms-full.txt\n"
            "- Top 6 Bilingual Topic Hubs: https://tingaicompass.github.io/AI-Compass/zh/topics/ · https://tingaicompass.github.io/AI-Compass/en/topics/\n"
            "- Full-Site Native Search: https://tingaicompass.github.io/AI-Compass/zh/?search=1\n",
            1,
        )

    # Check only the index, since the generated demo list also links to /demos/.
    header = re.split(r"(?m)^[ \t]*(?:##[ \t]|<!--\s*AUTO:)", updated, maxsplit=1)[0]
    if not re.search(r"Interactive 3D Lab|/AI-Compass/demos/", header, re.IGNORECASE):
        project = re.search(r"(?im)^[ \t]*-[ \t]+Project llms\.txt[ \t]*:.*\n", header)
        pos = project.end() if project else len(header)
        lab_link = f"- Interactive 3D Lab: {DEMOS_URL}\n"
        updated = updated[:pos] + lab_link + ("" if project else "\n") + updated[pos:]

    # Remove legacy hardcoded per-article deep-dive bullets inside ## Core Resources to prevent duplication
    updated = re.sub(
        r"^- \[[^\]]+\]\(https://tingaicompass\.github\.io/AI-Compass/(?:zh|en)/deep-dives/[a-z0-9-]+/\).*$\n?",
        "",
        updated,
        flags=re.MULTILINE,
    )

    topics_block = _render_llms_topics_block(zh_topics, en_topics)
    deep_dives_block = _render_llms_deep_dives_block(deep_dive_data)
    videos_block = _render_llms_videos_block(video_data)

    if "<!-- AUTO:ROOT_LLMS_TOPICS -->" in updated:
        updated = _replace_marker(updated, "ROOT_LLMS_TOPICS", topics_block)
    else:
        marker_section = (
            "<!-- AUTO:ROOT_LLMS_TOPICS -->"
            f"{topics_block}"
            "<!-- /AUTO:ROOT_LLMS_TOPICS -->\n\n"
        )
        anchor = "<!-- AUTO:ROOT_LLMS_DEEP_DIVES -->"
        if anchor in updated:
            updated = updated.replace(anchor, marker_section + anchor, 1)
        else:
            updated = updated.rstrip() + "\n\n" + marker_section

    demos_block = _render_llms_demos_block(demos_data)
    if re.search(r"<!--\s*AUTO:ROOT_LLMS_DEMOS\s*-->", updated):
        updated = _replace_marker(updated, "ROOT_LLMS_DEMOS", demos_block)
    else:
        marker_section = f"<!-- AUTO:ROOT_LLMS_DEMOS -->{demos_block}<!-- /AUTO:ROOT_LLMS_DEMOS -->\n\n"
        anchor = "<!-- AUTO:ROOT_LLMS_TOPICS -->"
        updated = updated.replace(anchor, marker_section + anchor, 1)

    if "<!-- AUTO:ROOT_LLMS_DEEP_DIVES -->" in updated:
        updated = _replace_marker(updated, "ROOT_LLMS_DEEP_DIVES", deep_dives_block)
    else:
        marker_section = (
            "<!-- AUTO:ROOT_LLMS_DEEP_DIVES -->"
            f"{deep_dives_block}"
            "<!-- /AUTO:ROOT_LLMS_DEEP_DIVES -->\n\n"
        )
        anchor = "## Verified Public Channels (Highlights)"
        if anchor in updated:
            updated = updated.replace(anchor, marker_section + anchor, 1)
        else:
            updated = updated.rstrip() + "\n\n" + marker_section

    if "<!-- AUTO:ROOT_LLMS_VIDEOS -->" in updated:
        updated = _replace_marker(updated, "ROOT_LLMS_VIDEOS", videos_block)
    else:
        marker_section = (
            "<!-- AUTO:ROOT_LLMS_VIDEOS -->"
            f"{videos_block}"
            "<!-- /AUTO:ROOT_LLMS_VIDEOS -->\n\n"
        )
        anchor = "## Verified Public Channels (Highlights)"
        if anchor in updated:
            updated = updated.replace(anchor, marker_section + anchor, 1)
        else:
            updated = updated.rstrip() + "\n\n" + marker_section

    return updated


def sync_root_site(root_dir: Path, compass_dir: Path, dry_run: bool = False, check: bool = False) -> int:
    gen_dir = compass_dir / "site/src/data/generated"
    meta_path = gen_dir / "site_meta.json"
    weekly_json_path = gen_dir / "weekly_pages.json"
    interview_json_path = gen_dir / "interview_pages.json"
    video_json_path = gen_dir / "video_pages.json"
    deep_dive_json_path = gen_dir / "deep_dive_pages.json"
    demos_json_path = gen_dir / "demos_pages.json"
    if not meta_path.exists() or not weekly_json_path.exists() or not video_json_path.exists():
        print(f"[error] AI-Compass generated metadata not found under: {compass_dir}", file=sys.stderr)
        return 2

    site_meta = json.loads(meta_path.read_text(encoding="utf-8"))
    weekly_data = json.loads(weekly_json_path.read_text(encoding="utf-8"))
    interview_data = (
        json.loads(interview_json_path.read_text(encoding="utf-8"))
        if interview_json_path.exists()
        else {"zh_articles": [], "en_articles": []}
    )
    deep_dive_data = (
        json.loads(deep_dive_json_path.read_text(encoding="utf-8"))
        if deep_dive_json_path.exists()
        else {"zh_articles": [], "en_articles": []}
    )
    demos_data = (
        json.loads(demos_json_path.read_text(encoding="utf-8"))
        if demos_json_path.is_file()
        else {"total_demos": 0, "demos": []}
    )
    video_data = json.loads(video_json_path.read_text(encoding="utf-8"))
    _validate_video_payload(video_data, compass_dir)
    zh_topics, en_topics = _load_top_topics(compass_dir)

    latest_issue = int(site_meta["latest_issue"])
    brand_profile = site_meta.get("brand_profile") or {}
    bios = brand_profile.get("bios") or {}
    bp_metrics = brand_profile.get("metrics") or {}
    topics_count = int(bp_metrics.get("core_topics") or site_meta.get("route_counts", {}).get("topics", 68))
    lastmod_date = str(brand_profile.get("updated_at") or site_meta.get("meta_lastmod", ""))[:10] or "2026-12-29"
    entries_label = _extract_entries_count(compass_dir / "README.md", site_meta)
    original_blogs_count = _count_original_blogs(compass_dir, interview_data)
    same_as_list = (site_meta.get("entities") or {}).get("schema_org", {}).get("person", {}).get("sameAs") or []
    same_as_count = len(same_as_list) if isinstance(same_as_list, list) and same_as_list else 25
    bio_long = str(
        bios.get("long")
        or "一线 AI / Agent 工程实践者，开源项目 AI Compass 作者（累计收录 5,100+ 一手开源工具、论文与实战项目，持续周更前沿速览）。专注大模型落地、Agent 架构源码拆解与大厂高频工程面经。"
    )
    bio_en = str(
        bios.get("en")
        or "Creator of AI-Compass (5,100+ verified open-source AI resources & weekly engineering digest). Hands-on teardowns of LLMs, AI Agents, and Coding Agents — real code and real benchmarks."
    )

    overviews = weekly_data.get("zh_overviews", [])
    latest_ov = next((x for x in overviews if int(x.get("issue", 0)) == latest_issue), overviews[0])
    issue_slug = latest_ov["slug"]
    issue_url = f"https://tingaicompass.github.io/AI-Compass/zh/weekly/{issue_slug}/"
    total_items = int(latest_ov.get("total_items", 34))
    subpages = latest_ov.get("subpages", [])
    raw_title = re.sub(r"^AI[- ]Compass前沿速览[：:]\s*", "", str(latest_ov.get("title", ""))).strip()
    summary_text = str(latest_ov.get("summary", "")).strip()

    # Exact bilingual static HTML page count: prefer live Astro dist count, fallback to 13 hub routes + dynamic routes
    dist_pages = _count_astro_dist_pages(compass_dir)
    bilingual_pages = (
        dist_pages
        if dist_pages is not None
        else (
            13
            + len(weekly_data.get("zh_overviews", []))
            + len(weekly_data.get("zh_subpages", []))
            + len(weekly_data.get("en_overviews", []))
            + len(interview_data.get("zh_articles", []))
            + len(interview_data.get("en_articles", []))
            + len(video_data.get("zh_videos", []))
            + len(video_data.get("en_videos", []))
            + len(deep_dive_data.get("zh_articles", []))
            + len(deep_dive_data.get("en_articles", []))
        )
    )

    index_path = root_dir / "index.html"
    orig_index = index_path.read_text(encoding="utf-8")

    # 1. Update weekly badge, metrics & featured videos in index.html
    badge_html = (
        f'<a class="live-pill" href="{html.escape(issue_url)}">'
        f'<span class="live-dot" aria-hidden="true"></span>'
        f'第 {latest_issue} 期前沿周报已更新 · {html.escape(lastmod_date)}</a>'
    )
    metrics_html = (
        "\n          <ul class=\"hero-metrics\" role=\"list\">\n"
        f"            <li class=\"metric-item\"><strong>{html.escape(entries_label)}</strong><span>一手精选开源条目</span></li>\n"
        f"            <li class=\"metric-item\"><strong>{latest_issue} 期</strong><span>连续周更前沿速览</span></li>\n"
        f"            <li class=\"metric-item\"><strong>{topics_count} 专题</strong><span>五大技术全栈覆盖</span></li>\n"
        f"            <li class=\"metric-item\"><strong>{bilingual_pages} 页</strong><span>中英双语零框架静站</span></li>\n"
        "          </ul>\n          "
    )
    zh_videos = [v for v in (video_data.get("zh_videos") or []) if isinstance(v, dict)]
    en_by_slug = {
        str(v.get("slug")): v
        for v in (video_data.get("en_videos") or [])
        if isinstance(v, dict)
    }
    featured_videos = _select_root_videos(zh_videos, limit=ROOT_VIDEO_LIMIT)
    cover_changed, available_covers = _sync_video_covers(
        root_dir,
        compass_dir,
        featured_videos,
        dry_run=dry_run,
        check=check,
    )
    videos_html = _render_featured_videos_html(
        video_data,
        available_covers=available_covers,
        selected_videos=featured_videos,
        limit=ROOT_VIDEO_LIMIT,
    )
    top_topics_html = _render_top_topics_html(zh_topics)

    updated_index = _replace_marker(orig_index, "ROOT_WEEKLY_BADGE", badge_html)
    updated_index = _replace_marker(updated_index, "ROOT_METRICS", metrics_html)
    updated_index = _replace_marker(updated_index, "ROOT_VIDEO_SECTION", videos_html)
    if top_topics_html and "<!-- AUTO:ROOT_TOP_TOPICS -->" in updated_index:
        updated_index = _replace_marker(updated_index, "ROOT_TOP_TOPICS", top_topics_html)
    updated_index = re.sub(r"包含 \d+ 个零框架依赖的静态 HTML 页面", f"包含 {bilingual_pages} 个零框架依赖的静态 HTML 页面", updated_index)
    updated_index = re.sub(r"\d+ 页中英双语知识库", f"{bilingual_pages} 页中英双语知识库", updated_index)
    updated_index = re.sub(
        r"\d,\d{3}\+(?=(?:</strong>)?\s*(?:一手精选开源|精选 AI 开源|一手开源条目|一手开源工具))",
        entries_label,
        updated_index,
    )
    updated_index = re.sub(r"\d+ 篇原创博客", f"{original_blogs_count} 篇原创博客", updated_index)
    updated_index = re.sub(r"\d+ 条已核验(?: <code>)?Person\.sameAs(?:</code>)? 链接", f"{same_as_count} 条已核验 Person.sameAs 链接", updated_index)

    # Refresh weekly spotlight if latest_issue changed from current HTML
    current_issue_match = re.search(r"THIS WEEK IN AI · ISSUE #(\d+)", orig_index)
    current_issue_in_html = int(current_issue_match.group(1)) if current_issue_match else latest_issue
    if current_issue_in_html != latest_issue:
        highlights = _extract_highlights(compass_dir / "weeklyHighlights" / f"{latest_issue}.md")
        side_items = highlights[5:9] if len(highlights) >= 9 else highlights[1:5]
        side_lis = []
        for it in side_items:
            gh_anchor = f"https://github.com/tingaicompass/AI-Compass/blob/main/weeklyHighlights/{latest_issue}.md{it['anchor']}"
            side_lis.append(
                "              <li class=\"brief-item\">\n"
                f"                <span class=\"brief-num\">{html.escape(it['num'])}</span>\n"
                "                <div>\n"
                f"                  <a class=\"brief-title\" href=\"{html.escape(gh_anchor)}\">{html.escape(it['title'])}</a>\n"
                f"                  <span class=\"brief-desc\">{html.escape(it['desc'][:76])}</span>\n"
                "                </div>\n"
                f"                <span class=\"brief-tag\">{html.escape(it['tag'])}</span>\n"
                "              </li>"
            )
        sub_links = []
        for sp in subpages[:2]:
            sp_url = f"https://tingaicompass.github.io/AI-Compass/zh/weekly/{sp['slug']}/"
            sp_label = re.sub(r"^第\s*\d+\s*期专题[：:]\s*[\d.]+\s*", "", str(sp.get("title", "")))
            sub_links.append(f'<a href="{html.escape(sp_url)}">{html.escape(sp_label)}</a>')
        sub_links.append('<a href="https://github.com/tingaicompass/AI-Compass/blob/main/weeklyHighlights/latest.md">GitHub 原文 ↗</a>')
        sec_sub_url = (
            f"https://tingaicompass.github.io/AI-Compass/zh/weekly/{subpages[2]['slug']}/"
            if len(subpages) > 2
            else issue_url
        )
        side_lead_title = highlights[3]["title"] if len(highlights) > 3 else raw_title
        side_lead_desc = highlights[3]["desc"] if len(highlights) > 3 else summary_text[:90]
        issue_section_html = f"""
      <div class="sec-head">
        <div>
          <div class="sec-kicker">THIS WEEK IN AI · ISSUE #{latest_issue}</div>
          <h2 class="sec-title">第 {latest_issue} 期前沿主线速览</h2>
          <p class="sec-desc">本期共收录 {total_items} 条一手信号（{len(subpages)} 个拆分子专题），全部附原始论文与仓库溯源。</p>
        </div>
        <a class="sec-more" href="https://tingaicompass.github.io/AI-Compass/zh/weekly/">浏览全部 {latest_issue} 期周报档案 →</a>
      </div>

      <div class="editorial-grid">
        <article class="card feature-story">
          <div class="feature-media">
            <img class="editorial-media-img" src="./assets/editorial-frontier-loop.webp" width="1120" height="630" loading="lazy" alt="AI Compass 第 {latest_issue} 期前沿速览概念视觉">
            <span class="media-overlay-tag">第 {latest_issue} 期头版特稿 · 每周前沿主线</span>
          </div>
          <div class="feature-body">
            <h3><a class="card-link" href="{html.escape(issue_url)}">{html.escape(raw_title)}</a></h3>
            <p>{html.escape(summary_text[:220])}</p>
            <div class="feature-foot">
              <span>{html.escape(lastmod_date)} · weeklyHighlights/{latest_issue}.md</span>
              <div class="feature-foot-links">{''.join(sub_links)}</div>
            </div>
          </div>
        </article>

        <div class="side-stack">
          <article class="card side-visual-card">
            <img class="editorial-media-img" src="./assets/editorial-agent-sandbox.webp" width="1120" height="630" loading="lazy" alt="AI 工程安全与架构前沿视觉">
            <div class="side-visual-body">
              <span class="chip chip-amber" style="align-self:flex-start;">本期精选焦点</span>
              <h3><a class="card-link" href="{html.escape(sec_sub_url)}">{html.escape(side_lead_title)}</a></h3>
              <p>{html.escape(side_lead_desc[:100])}</p>
            </div>
          </article>

          <div class="card brief-list-card">
            <ul class="brief-list" role="list">
{chr(10).join(side_lis)}
            </ul>
          </div>
        </div>
      </div>
      """
        updated_index = _replace_marker(updated_index, "ROOT_ISSUE_SECTION", issue_section_html)
        updated_index = re.sub(r"第 \d+ 期", f"第 {latest_issue} 期", updated_index)
        updated_index = re.sub(r"issue-\d+/", f"{issue_slug}/", updated_index)

    # 2. Update ai/summary.json
    summary_path = root_dir / "ai/summary.json"
    orig_summary = summary_path.read_text(encoding="utf-8")
    summary_obj = json.loads(orig_summary)
    summary_obj["updated_at"] = lastmod_date
    summary_obj["metrics"]["curated_entries"] = entries_label
    summary_obj["metrics"]["core_topics"] = topics_count
    summary_obj["metrics"]["latest_weekly_issue"] = latest_issue
    unique_video_slugs = {
        str(v.get("slug"))
        for v in (video_data.get("zh_videos") or []) + (video_data.get("en_videos") or [])
        if isinstance(v, dict) and v.get("slug")
    }
    summary_obj["metrics"]["interview_guides_zh"] = len(interview_data.get("zh_articles", []))
    summary_obj["metrics"]["interview_guides_en"] = len(interview_data.get("en_articles", []))
    summary_obj["metrics"]["deep_dives"] = len(deep_dive_data.get("zh_articles", []))
    summary_obj["metrics"]["deep_dives_en"] = sum(
        1
        for a in (deep_dive_data.get("en_articles") or [])
        if isinstance(a, dict) and a.get("has_full_body")
    )
    summary_obj["metrics"]["videos"] = len(unique_video_slugs)
    summary_obj["metrics"]["interactive_demos"] = int(demos_data.get("total_demos") or len(demos_data.get("demos") or []))
    summary_obj["metrics"]["bilingual_static_pages"] = bilingual_pages
    featured_summary: list[dict[str, object]] = []
    for fv in featured_videos:
        slug = str(fv.get("slug") or "").strip()
        en_fv = en_by_slug.get(slug)
        badge_labels, _ = _collect_video_badges(fv, en_fv, max_badges=ROOT_VIDEO_MAX_BADGES)
        entry_summary: dict[str, object] = {
            "slug": slug,
            "title_zh": str(fv.get("title") or slug),
            "source_kind": _video_source_kind(fv),
            "published_at": _video_date_label(fv),
            "duration_label": str(fv.get("duration_label") or ""),
            "platforms": badge_labels,
            "url_zh": f"https://tingaicompass.github.io/AI-Compass/zh/videos/{slug}/",
        }
        if en_fv and en_fv.get("title"):
            entry_summary["title_en"] = str(en_fv["title"])
            entry_summary["url_en"] = f"https://tingaicompass.github.io/AI-Compass/en/videos/{slug}/"
        if slug in available_covers:
            entry_summary["cover_url"] = f"https://tingaicompass.github.io/assets/video-covers/{slug}.webp"
        featured_summary.append(entry_summary)
    summary_obj["featured_videos"] = featured_summary
    summary_obj["maintainer"]["bio_zh"] = bio_long
    summary_obj["maintainer"]["bio_en"] = bio_en
    summary_obj["maintainer"]["brand_profile"] = (
        "https://github.com/tingaicompass/AI-Compass/blob/main/content-meta/brand_profile.yaml"
    )
    summary_obj["primary_endpoints"]["latest_weekly_page"] = issue_url
    summary_obj["primary_endpoints"]["topics_zh"] = "https://tingaicompass.github.io/AI-Compass/zh/topics/"
    summary_obj["primary_endpoints"]["topics_en"] = "https://tingaicompass.github.io/AI-Compass/en/topics/"
    summary_obj["primary_endpoints"]["site_search"] = "https://tingaicompass.github.io/AI-Compass/zh/?search=1"
    summary_obj["primary_endpoints"]["deep_dives_zh"] = "https://tingaicompass.github.io/AI-Compass/zh/deep-dives/"
    summary_obj["primary_endpoints"]["deep_dives_en"] = "https://tingaicompass.github.io/AI-Compass/en/deep-dives/"
    summary_obj["primary_endpoints"]["demos"] = DEMOS_URL
    summary_obj["description"] = re.sub(
        r"收录 \d,\d{3}\+ 一手开源条目",
        f"收录 {entries_label} 一手开源条目",
        str(summary_obj["description"]),
    )
    summary_obj["description"] = re.sub(
        r"提供 \d+ 个中英双语静态页",
        f"提供 {bilingual_pages} 个中英双语静态页",
        str(summary_obj["description"]),
    )
    summary_obj["description_en"] = re.sub(
        r"featuring \d,\d{3}\+ curated primary-source entries",
        f"featuring {entries_label} curated primary-source entries",
        str(summary_obj["description_en"]),
    )
    summary_obj["description_en"] = re.sub(
        r"and \d+ bilingual static pages",
        f"and {bilingual_pages} bilingual static pages",
        str(summary_obj["description_en"]),
    )
    summary_obj["discovery"]["llms_full_txt"] = "https://tingaicompass.github.io/llms-full.txt"
    summary_obj["discovery"]["project_llms_full_txt"] = "https://tingaicompass.github.io/AI-Compass/llms-full.txt"
    summary_obj["discovery"]["project_ai_txt"] = "https://tingaicompass.github.io/AI-Compass/.well-known/ai.txt"
    summary_obj["discovery"]["project_summary_json"] = "https://tingaicompass.github.io/AI-Compass/ai/summary.json"
    summary_obj["discovery"]["project_faq_json"] = "https://tingaicompass.github.io/AI-Compass/ai/faq.json"
    for pillar in summary_obj.get("pillars", []):
        if isinstance(pillar, dict) and pillar.get("id") == "04" and isinstance(pillar.get("summary"), str):
            pillar["summary"] = re.sub(
                r"\d+ 篇原创技术博客",
                f"{original_blogs_count} 篇原创技术博客",
                pillar["summary"],
            )
    updated_summary = json.dumps(summary_obj, ensure_ascii=False, indent=2) + "\n"

    # 3. Update ai/faq.json
    faq_path = root_dir / "ai/faq.json"
    orig_faq = faq_path.read_text(encoding="utf-8")
    faq_obj = json.loads(orig_faq)
    faq_obj["updated_at"] = lastmod_date
    for item in faq_obj.get("faqs", []):
        if isinstance(item, dict) and isinstance(item.get("answer"), str):
            item["answer"] = re.sub(
                r"涵盖 \d,\d{3}\+ 一手开源条目",
                f"涵盖 {entries_label} 一手开源条目",
                item["answer"],
            )
            item["answer"] = re.sub(
                r"包含 \d+ 个零框架依赖的静态 HTML 页面",
                f"包含 {bilingual_pages} 个零框架依赖的静态 HTML 页面",
                item["answer"],
            )
            item["answer"] = re.sub(r"第 \d+ 期", f"第 {latest_issue} 期", item["answer"])
            item["answer"] = re.sub(
                r"\d+ 条已核验 Person\.sameAs 链接",
                f"{same_as_count} 条已核验 Person.sameAs 链接",
                item["answer"],
            )
    updated_faq = json.dumps(faq_obj, ensure_ascii=False, indent=2) + "\n"

    # 4. Update llms.txt, llms-full.txt & .well-known/ai.txt
    llms_path = root_dir / "llms.txt"
    orig_llms = llms_path.read_text(encoding="utf-8")
    updated_llms = _sync_llms_txt(
        orig_llms,
        latest_issue=latest_issue,
        zh_topics=zh_topics,
        en_topics=en_topics,
        deep_dive_data=deep_dive_data,
        video_data=video_data,
        demos_data=demos_data,
    )

    llms_full_path = root_dir / "llms-full.txt"
    orig_llms_full = llms_full_path.read_text(encoding="utf-8") if llms_full_path.exists() else ""
    updated_llms_full = _build_root_llms_full_txt(compass_dir, latest_issue)

    ai_txt_path = root_dir / ".well-known/ai.txt"
    orig_ai_txt = ai_txt_path.read_text(encoding="utf-8")
    updated_ai_txt = re.sub(r"^Updated:\s*\d{4}-\d{2}-\d{2}$", f"Updated: {lastmod_date}", orig_ai_txt, flags=re.MULTILINE)
    # Keep one canonical endpoint alongside the other project discovery links.
    ai_lines = [
        line for line in updated_ai_txt.splitlines()
        if not re.match(r"\s*Project-Interactive-Demos\s*:", line, re.IGNORECASE)
    ]
    pos = next((i + 1 for i, line in enumerate(ai_lines) if line.startswith("Bilingual-Knowledge-Hub:")), len(ai_lines))
    ai_lines.insert(pos, f"Project-Interactive-Demos: {DEMOS_URL}")
    updated_ai_txt = "\n".join(ai_lines) + "\n"
    if "LLMs-Full-Context:" not in updated_ai_txt:
        updated_ai_txt = updated_ai_txt.replace(
            "Project-LLMs-Index: https://tingaicompass.github.io/AI-Compass/llms.txt\n",
            "Project-LLMs-Index: https://tingaicompass.github.io/AI-Compass/llms.txt\n"
            "LLMs-Full-Context: https://tingaicompass.github.io/llms-full.txt\n"
            "Project-LLMs-Full-Context: https://tingaicompass.github.io/AI-Compass/llms-full.txt\n",
            1,
        )

    changed: list[str] = list(cover_changed)
    targets = [
        (index_path, orig_index, updated_index),
        (summary_path, orig_summary, updated_summary),
        (faq_path, orig_faq, updated_faq),
        (llms_path, orig_llms, updated_llms),
        (llms_full_path, orig_llms_full, updated_llms_full),
        (ai_txt_path, orig_ai_txt, updated_ai_txt),
    ]
    for path, old, new in targets:
        if old != new:
            changed.append(str(path.relative_to(root_dir)))
            if not dry_run and not check:
                path.write_text(new, encoding="utf-8")

    if check and changed:
        print(f"[check-failed] Out-of-sync files: {', '.join(changed)}")
        return 1
    if changed:
        action = "Would update" if dry_run else "Updated"
        print(
            f"[ok] {action}: {', '.join(changed)} "
            f"(issue #{latest_issue}, entries {entries_label}, pages {bilingual_pages})"
        )
    else:
        print(
            f"[ok] Already in sync "
            f"(issue #{latest_issue}, entries {entries_label}, topics {topics_count}, pages {bilingual_pages})"
        )
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description="Sync AI-Compass weekly & video metadata to host-root site.")
    default_root = Path(__file__).resolve().parents[1]
    default_compass = default_root.parent / "AI-Compass"
    parser.add_argument("--root", type=Path, default=default_root, help="Host-root site directory")
    parser.add_argument("--compass-dir", type=Path, default=default_compass, help="Local AI-Compass repository directory")
    parser.add_argument("--dry-run", action="store_true", help="Report changes without writing files")
    parser.add_argument("--check", action="store_true", help="Exit 1 if any file is out of sync")
    args = parser.parse_args()
    return sync_root_site(args.root.resolve(), args.compass_dir.resolve(), dry_run=args.dry_run, check=args.check)


if __name__ == "__main__":
    raise SystemExit(main())
