from __future__ import annotations

import importlib.util
import json
from pathlib import Path

MODULE_PATH = Path(__file__).resolve().parents[1] / "scripts" / "sync_from_compass.py"
SPEC = importlib.util.spec_from_file_location("sync_from_compass", MODULE_PATH)
assert SPEC and SPEC.loader
sync_mod = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(sync_mod)


def _video(
    slug: str,
    *,
    published_at: str,
    source_kind: str | None = None,
    pin_on_root: bool = False,
    featured_on_root: bool = False,
    links: list[dict[str, str]] | None = None,
    title: str | None = None,
) -> dict[str, object]:
    item: dict[str, object] = {
        "slug": slug,
        "title": title or f"标题 {slug}",
        "description": f"描述 {slug}",
        "duration_label": "03:00",
        "upload_date": published_at,
        "published_at": published_at,
        "pin_on_root": pin_on_root,
        "featured_on_root": featured_on_root,
        "platform_links": links
        if links is not None
        else [{"platform": "Bilibili", "label": "B 站", "url": "https://www.bilibili.com/video/BV1xx411c7mD/"}],
    }
    if source_kind is not None:
        item["source_kind"] = source_kind
    return item


def test_select_root_videos_ignores_legacy_featured_and_ranks_studio_newest() -> None:
    videos = [
        _video("old-featured", published_at="2026-12-20T01:00:00Z", featured_on_root=True, source_kind="studio"),
        _video("studio-a", published_at="2026-12-28"),
        _video("studio-b", published_at="2026-12-29T10:00:00Z", source_kind="studio"),
        _video("studio-c", published_at="2026-12-30", source_kind="studio"),
        _video("clipper-new", published_at="2026-12-31T08:00:00Z", source_kind="clipper"),
    ]
    picked = [v["slug"] for v in sync_mod._select_root_videos(videos, limit=3)]
    assert picked == ["studio-c", "studio-b", "studio-a"]


def test_select_root_videos_pin_first_then_studio_then_other_fallback() -> None:
    videos = [
        _video("clipper-pinned", published_at="2026-12-01", source_kind="clipper", pin_on_root=True),
        _video("studio-only", published_at="2026-12-25", source_kind="studio"),
        _video("remixer-new", published_at="2026-12-30", source_kind="remixer"),
        _video("clipper-mid", published_at="2026-12-28", source_kind="clipper"),
    ]
    picked = [v["slug"] for v in sync_mod._select_root_videos(videos, limit=3)]
    assert picked == ["clipper-pinned", "studio-only", "remixer-new"]


def test_select_root_videos_multiple_pins_ordered_by_date_then_slug() -> None:
    videos = [
        _video("pin-alpha", published_at="2026-12-29", source_kind="clipper", pin_on_root=True),
        _video("pin-zeta", published_at="2026-12-29", source_kind="remixer", pin_on_root=True),
        _video("pin-latest", published_at="2026-12-30", source_kind="studio", pin_on_root=True),
        _video("studio-extra", published_at="2026-12-31", source_kind="studio"),
    ]
    picked = [v["slug"] for v in sync_mod._select_root_videos(videos, limit=3)]
    assert picked == ["pin-latest", "pin-zeta", "pin-alpha"]


def test_select_root_videos_strict_bool_pin_on_root() -> None:
    videos = [
        _video("truthy-int", published_at="2026-12-01", source_kind="clipper"),
        _video("studio-1", published_at="2026-12-28", source_kind="studio"),
        _video("studio-2", published_at="2026-12-29", source_kind="studio"),
        _video("studio-3", published_at="2026-12-30", source_kind="studio"),
    ]
    videos[0]["pin_on_root"] = 1
    picked = [v["slug"] for v in sync_mod._select_root_videos(videos, limit=3)]
    assert picked == ["studio-3", "studio-2", "studio-1"]


def test_sync_video_covers_incremental_cleanup_and_check_readonly(tmp_path: Path) -> None:
    root_dir = tmp_path / "root"
    compass_dir = tmp_path / "compass"
    src_covers = compass_dir / "site" / "public" / "video-covers"
    dst_covers = root_dir / "assets" / "video-covers"
    src_covers.mkdir(parents=True)
    dst_covers.mkdir(parents=True)

    (src_covers / "studio-1.webp").write_bytes(b"RIFF_ONE")
    (src_covers / "studio-2.webp").write_bytes(b"RIFF_TWO")
    (src_covers / "unused.webp").write_bytes(b"RIFF_UNUSED")
    (dst_covers / "stale.webp").write_bytes(b"OLD_STALE")
    (dst_covers / "studio-1.webp").write_bytes(b"OUTDATED")

    selected = [
        _video("studio-1", published_at="2026-12-30"),
        _video("studio-2", published_at="2026-12-29"),
        _video("studio-no-cover", published_at="2026-12-28"),
    ]

    # --check mode must detect drift without writing or deleting
    check_changed, avail = sync_mod._sync_video_covers(root_dir, compass_dir, selected, check=True)
    assert avail == {"studio-1", "studio-2"}
    assert "assets/video-covers/studio-1.webp" in check_changed
    assert "assets/video-covers/studio-2.webp" in check_changed
    assert "assets/video-covers/stale.webp" in check_changed
    assert (dst_covers / "stale.webp").exists()
    assert (dst_covers / "studio-1.webp").read_bytes() == b"OUTDATED"

    # write mode syncs only selected covers and removes stale file
    write_changed, avail2 = sync_mod._sync_video_covers(root_dir, compass_dir, selected)
    assert avail2 == {"studio-1", "studio-2"}
    assert len(write_changed) == 3
    assert (dst_covers / "studio-1.webp").read_bytes() == b"RIFF_ONE"
    assert (dst_covers / "studio-2.webp").read_bytes() == b"RIFF_TWO"
    assert not (dst_covers / "stale.webp").exists()
    assert not (dst_covers / "unused.webp").exists()

    # second --check is completely clean
    clean_changed, _ = sync_mod._sync_video_covers(root_dir, compass_dir, selected, check=True)
    assert clean_changed == []


def test_render_featured_videos_html_cover_fallback_and_badges() -> None:
    video_data = {
        "zh_videos": [
            _video(
                "has-cover",
                published_at="2026-12-30T09:00:00Z",
                links=[
                    {"platform": "Bilibili", "url": "https://www.bilibili.com/video/BV1a/"},
                    {"platform": "快手", "url": "https://www.kuaishou.com/short-video/1"},
                    {"platform": "搜狐", "url": "https://www.sohu.com/a/123"},
                    {"platform": "微博", "url": "https://weibo.com/123/abc"},
                ],
            ),
            _video(
                "no-cover-1",
                published_at="2026-12-29",
                links=[{"platform": "Bilibili", "url": "https://www.bilibili.com/video/BV1b/"}],
            ),
            _video(
                "no-cover-2",
                published_at="2026-12-28",
                links=[{"platform": "Bilibili", "url": "https://www.bilibili.com/video/BV1c/"}],
            ),
        ],
        "en_videos": [
            {
                "slug": "has-cover",
                "title": "EN Title",
                "platform_links": [
                    {"platform": "YouTube", "url": "https://www.youtube.com/watch?v=abc"},
                    {"platform": "YouTube Shorts", "url": "https://youtube.com/shorts/def"},
                    {"platform": "X (Twitter)", "url": "https://x.com/user/status/1"},
                    {"platform": "TikTok", "url": "https://www.tiktok.com/@ai_compass_ai/video/1"},
                ],
            }
        ],
    }

    html_out = sync_mod._render_featured_videos_html(video_data, available_covers={"has-cover"})
    assert html_out.count("<article class=\"card video-card\">") == 3
    assert './assets/video-covers/has-cover.webp' in html_out
    assert './assets/editorial-frontier-loop.webp' in html_out
    assert './assets/editorial-agent-sandbox.webp' in html_out
    assert "B 站 · 快手 · 搜狐 · 微博 · YouTube +2" in html_out
    assert '<time class="video-date" datetime="2026-12-30">2026-12-30</time>' in html_out
    assert "width=\"960\" height=\"540\"" in html_out


def test_end_to_end_sync_updates_summary_llms_and_checks_clean(tmp_path: Path) -> None:
    root_dir = tmp_path / "root"
    compass_dir = tmp_path / "compass"
    (root_dir / "ai").mkdir(parents=True)
    (root_dir / ".well-known").mkdir(parents=True)
    gen_dir = compass_dir / "site" / "src" / "data" / "generated"
    dist_dir = compass_dir / "site" / "dist"
    src_covers = compass_dir / "site" / "public" / "video-covers"
    gen_dir.mkdir(parents=True)
    dist_dir.mkdir(parents=True)
    src_covers.mkdir(parents=True)

    (src_covers / "v-new.webp").write_bytes(b"RIFF_NEW")
    (root_dir / "assets" / "video-covers").mkdir(parents=True)
    (root_dir / "assets" / "video-covers" / "v-stale.webp").write_bytes(b"STALE")

    (gen_dir / "site_meta.json").write_text(
        json.dumps({"latest_issue": 72, "brand_profile": {"updated_at": "2026-12-30", "metrics": {"curated_entries_label": "5,100+", "core_topics": 68}}}),
        encoding="utf-8",
    )
    (gen_dir / "weekly_pages.json").write_text(
        json.dumps({"zh_overviews": [{"issue": 72, "slug": "issue-72", "title": "第72期", "summary": "摘要", "total_items": 34, "subpages": []}]}),
        encoding="utf-8",
    )
    (gen_dir / "video_pages.json").write_text(
        json.dumps(
            {
                "zh_videos": [
                    _video("v-old-feat", published_at="2026-12-20", featured_on_root=True),
                    _video("v-mid", published_at="2026-12-28"),
                    _video("v-new", published_at="2026-12-30"),
                    _video("v-clip", published_at="2026-12-31", source_kind="clipper"),
                ],
                "en_videos": [],
            }
        ),
        encoding="utf-8",
    )
    (dist_dir / "llms-full.txt").write_text("Full context body\n", encoding="utf-8")
    (root_dir / "index.html").write_text(
        "<!-- AUTO:ROOT_WEEKLY_BADGE -->x<!-- /AUTO:ROOT_WEEKLY_BADGE -->\n"
        "<!-- AUTO:ROOT_METRICS -->x<!-- /AUTO:ROOT_METRICS -->\n"
        "<!-- AUTO:ROOT_VIDEO_SECTION -->x<!-- /AUTO:ROOT_VIDEO_SECTION -->\n"
        "THIS WEEK IN AI · ISSUE #72\n",
        encoding="utf-8",
    )
    (root_dir / "ai" / "summary.json").write_text(
        json.dumps(
            {
                "description": "收录 5,100+ 一手开源条目，提供 10 个中英双语静态页",
                "description_en": "featuring 5,100+ curated primary-source entries and 10 bilingual static pages",
                "metrics": {},
                "maintainer": {},
                "primary_endpoints": {},
                "discovery": {},
                "pillars": [],
            }
        ),
        encoding="utf-8",
    )
    (root_dir / "ai" / "faq.json").write_text(json.dumps({"faqs": []}), encoding="utf-8")
    (root_dir / "llms.txt").write_text(
        "# AI Compass\n\n- Project llms.txt: https://tingaicompass.github.io/AI-Compass/llms.txt\n\n## Verified Public Channels (Highlights)\n",
        encoding="utf-8",
    )
    (root_dir / ".well-known" / "ai.txt").write_text(
        "Updated: 2026-12-20\nProject-LLMs-Index: https://tingaicompass.github.io/AI-Compass/llms.txt\n",
        encoding="utf-8",
    )

    assert sync_mod.sync_root_site(root_dir, compass_dir, check=True) == 1
    assert (root_dir / "assets" / "video-covers" / "v-stale.webp").exists()

    assert sync_mod.sync_root_site(root_dir, compass_dir) == 0
    assert (root_dir / "assets" / "video-covers" / "v-new.webp").read_bytes() == b"RIFF_NEW"
    assert not (root_dir / "assets" / "video-covers" / "v-stale.webp").exists()

    summary = json.loads((root_dir / "ai" / "summary.json").read_text(encoding="utf-8"))
    assert summary["metrics"]["videos"] == 4
    assert [v["slug"] for v in summary["featured_videos"]] == ["v-new", "v-mid", "v-old-feat"]
    assert summary["featured_videos"][0]["cover_url"] == "https://tingaicompass.github.io/assets/video-covers/v-new.webp"

    llms = (root_dir / "llms.txt").read_text(encoding="utf-8")
    assert "Total published videos: 4" in llms
    assert llms.index("v-clip") < llms.index("v-new") < llms.index("v-mid") < llms.index("v-old-feat")

    assert sync_mod.sync_root_site(root_dir, compass_dir, check=True) == 0
