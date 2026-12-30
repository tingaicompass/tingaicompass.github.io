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
from pathlib import Path
from urllib.parse import urlparse

import yaml

ROOT_VIDEO_THUMBS: tuple[tuple[str, str, str], ...] = (
    ("./assets/editorial-agent-sandbox.webp", "chip-blue", "AI 工程与安全实战拆解封面"),
    ("./assets/editorial-frontier-loop.webp", "chip-emerald", "前沿模型架构与显存优化拆解封面"),
)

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
    if not pattern.search(text):
        raise ValueError(f"Missing AUTO marker: {marker}")
    return pattern.sub(rf"\1{replacement}\3", text, count=1)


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


def _render_featured_videos_html(video_data: dict[str, object]) -> str:
    zh_videos = [v for v in (video_data.get("zh_videos") or []) if isinstance(v, dict)]
    en_by_slug = {
        str(v.get("slug")): v
        for v in (video_data.get("en_videos") or [])
        if isinstance(v, dict)
    }
    featured = [v for v in zh_videos if v.get("featured_on_root")][:2]
    if not featured:
        featured = zh_videos[:2]
    if not featured:
        raise ValueError("No videos available in video_pages.json")

    cards: list[str] = []
    for idx, v in enumerate(featured):
        slug = str(v["slug"])
        title = str(v["title"])
        desc = str(v["description"])
        duration_label = str(v.get("duration_label") or "04:00")
        page_url = f"https://tingaicompass.github.io/AI-Compass/zh/videos/{slug}/"
        thumb_src, chip_cls, alt_fallback = ROOT_VIDEO_THUMBS[idx % len(ROOT_VIDEO_THUMBS)]

        # Dynamically combine domestic + overseas platform badge list
        badge_labels: list[str] = []
        for lnk in (v.get("platform_links") or []):
            p_raw = str(lnk.get("platform") or "").strip() if isinstance(lnk, dict) else ""
            label = "B 站" if p_raw.lower() == "bilibili" else p_raw
            if label and label not in badge_labels:
                badge_labels.append(label)
        if not badge_labels:
            badge_labels.append("B 站")
        en_v = en_by_slug.get(slug)
        if en_v:
            en_platforms = [str(l.get("platform") or "") for l in (en_v.get("platform_links") or []) if isinstance(l, dict)]
            if any("YouTube" in p for p in en_platforms):
                badge_labels.append("YouTube")
            if any(p.startswith("X") for p in en_platforms):
                badge_labels.append("X")
            if any("TikTok" in p for p in en_platforms):
                badge_labels.append("TikTok")
        badge_text = " · ".join(badge_labels)

        cards.append(
            "            <article class=\"card video-card\">\n"
            "              <div class=\"video-thumb\">\n"
            f"                <img class=\"editorial-media-img\" src=\"{thumb_src}\" width=\"1120\" height=\"630\" loading=\"lazy\" alt=\"{html.escape(alt_fallback)}\">\n"
            f"                <span class=\"play-pill\">▶ {html.escape(duration_label)}</span>\n"
            "              </div>\n"
            "              <div class=\"video-meta\">\n"
            f"                <h3><a class=\"card-link\" href=\"{html.escape(page_url)}\">{html.escape(title)}</a></h3>\n"
            f"                <p>{html.escape(desc)}</p>\n"
            f"                <span class=\"chip {chip_cls}\">{html.escape(badge_text)}</span>\n"
            "              </div>\n"
            "            </article>"
        )

    return "\n          <div class=\"video-stack\">\n" + "\n".join(cards) + "\n          </div>\n          "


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

    ordered_slugs: list[str] = []
    for v in zh_videos + en_videos:
        slug = str(v.get("slug") or "").strip()
        if slug and slug not in ordered_slugs:
            ordered_slugs.append(slug)

    lines: list[str] = ["\n## Technical Video Breakdowns (ZH & EN)\n"]
    if not ordered_slugs:
        lines.append("- [Technical Videos (ZH)](https://tingaicompass.github.io/AI-Compass/zh/videos/) · [EN](https://tingaicompass.github.io/AI-Compass/en/videos/)")
    else:
        for slug in ordered_slugs:
            zh = zh_by_slug.get(slug)
            en = en_by_slug.get(slug)
            zh_url = f"https://tingaicompass.github.io/AI-Compass/zh/videos/{slug}/"
            en_url = f"https://tingaicompass.github.io/AI-Compass/en/videos/{slug}/"
            if en and zh:
                title = str(en.get("title") or zh.get("title") or slug).strip()
                lines.append(f"- [{title} (EN)]({en_url}) · [ZH]({zh_url})")
            elif en:
                title = str(en.get("title") or slug).strip()
                lines.append(f"- [{title} (EN)]({en_url})")
            elif zh:
                title = str(zh.get("title") or slug).strip()
                lines.append(f"- [{title} (ZH)]({zh_url})")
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
) -> str:
    updated = re.sub(r"Latest — Issue \d+", f"Latest — Issue {latest_issue}", orig_llms)

    if "https://tingaicompass.github.io/llms-full.txt" not in updated:
        updated = updated.replace(
            "- Project llms.txt: https://tingaicompass.github.io/AI-Compass/llms.txt\n",
            "- Project llms.txt: https://tingaicompass.github.io/AI-Compass/llms.txt\n"
            "- Full Context (llms-full.txt): https://tingaicompass.github.io/llms-full.txt · https://tingaicompass.github.io/AI-Compass/llms-full.txt\n"
            "- Top 6 Bilingual Topic Hubs: https://tingaicompass.github.io/AI-Compass/zh/topics/ · https://tingaicompass.github.io/AI-Compass/en/topics/\n"
            "- Full-Site Native Search: https://tingaicompass.github.io/AI-Compass/zh/?search=1\n",
            1,
        )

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
    videos_html = _render_featured_videos_html(video_data)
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
    summary_obj["metrics"]["bilingual_static_pages"] = bilingual_pages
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
    )

    llms_full_path = root_dir / "llms-full.txt"
    orig_llms_full = llms_full_path.read_text(encoding="utf-8") if llms_full_path.exists() else ""
    updated_llms_full = _build_root_llms_full_txt(compass_dir, latest_issue)

    ai_txt_path = root_dir / ".well-known/ai.txt"
    orig_ai_txt = ai_txt_path.read_text(encoding="utf-8")
    updated_ai_txt = re.sub(r"^Updated:\s*\d{4}-\d{2}-\d{2}$", f"Updated: {lastmod_date}", orig_ai_txt, flags=re.MULTILINE)
    if "LLMs-Full-Context:" not in updated_ai_txt:
        updated_ai_txt = updated_ai_txt.replace(
            "Project-LLMs-Index: https://tingaicompass.github.io/AI-Compass/llms.txt\n",
            "Project-LLMs-Index: https://tingaicompass.github.io/AI-Compass/llms.txt\n"
            "LLMs-Full-Context: https://tingaicompass.github.io/llms-full.txt\n"
            "Project-LLMs-Full-Context: https://tingaicompass.github.io/AI-Compass/llms-full.txt\n",
            1,
        )

    changed: list[str] = []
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
