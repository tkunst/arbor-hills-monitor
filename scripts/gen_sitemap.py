#!/usr/bin/env python3
"""gen_sitemap.py — regenerate site/sitemap.xml from the pages actually in site/.

A page is listed iff it declares a `<link rel="canonical">` on
https://arborhillsmonitor.org/ and is not marked `noindex`. The listed URL IS
that canonical href, so the sitemap, the canonical tags, and (by the link
convention) the internal links all name one URL form per page by construction —
there is no second list to drift. A page with no canonical (e.g. the
thermal-map-embed iframe target) stays out of the sitemap.

Video entries come the same way: every schema.org VideoObject in a listed
page's JSON-LD becomes a <video:video> child of that page's <url>, so the
video sitemap can't drift from the structured data on the watch page.

Run by findings-feed.yml right after the Public Records feed regenerates, so
every new page-N.html lands in the sitemap the same day it's published.
tests/test_sitemap.py fails CI if the committed sitemap.xml is stale, so a new
hand-authored page can't ship without its sitemap entry either.

Usage: python3 scripts/gen_sitemap.py   (stdlib only, no credentials)
"""
from __future__ import annotations

import json
import os
import re
import sys
from xml.sax.saxutils import escape

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SITE_DIR = os.path.join(REPO_ROOT, "site")
SITE_ORIGIN = "https://arborhillsmonitor.org/"

_CANONICAL_RE = re.compile(
    r'<link\s+rel="canonical"\s+href="([^"]+)"', re.IGNORECASE)
_NOINDEX_RE = re.compile(
    r'<meta\s+name="robots"\s+content="[^"]*noindex', re.IGNORECASE)
_JSONLD_RE = re.compile(
    r'<script[^>]*\btype=["\']application/ld\+json["\'][^>]*>(.*?)</script>', re.DOTALL)
_DURATION_RE = re.compile(r"^PT(?:(\d+)H)?(?:(\d+)M)?(?:(\d+)S)?$")


def canonical_url(page_html: str) -> str | None:
    """The page's own canonical URL if it should be in the sitemap, else None."""
    if _NOINDEX_RE.search(page_html):
        return None
    m = _CANONICAL_RE.search(page_html)
    if not m or not m.group(1).startswith(SITE_ORIGIN):
        return None
    return m.group(1)


def _walk(node):
    if isinstance(node, dict):
        yield node
        for v in node.values():
            yield from _walk(v)
    elif isinstance(node, list):
        for v in node:
            yield from _walk(v)


def _seconds(iso: str) -> int:
    m = _DURATION_RE.match(iso)
    if not m:
        raise ValueError(f"unsupported VideoObject duration {iso!r}")
    h, mi, se = (int(g or 0) for g in m.groups())
    return h * 3600 + mi * 60 + se


def page_videos(page_html: str) -> list[dict]:
    """Every VideoObject in the page's JSON-LD, as video-sitemap fields."""
    videos = []
    for block in _JSONLD_RE.findall(page_html):
        for node in _walk(json.loads(block)):
            t = node.get("@type")
            if "VideoObject" not in ([t] if isinstance(t, str) else (t or [])):
                continue
            thumb = node["thumbnailUrl"]
            videos.append({
                "thumbnail_loc": thumb[0] if isinstance(thumb, list) else thumb,
                "title": node["name"],
                "description": node["description"][:2048],
                "content_loc": node["contentUrl"],
                "duration": _seconds(node["duration"]),
                "publication_date": node["uploadDate"],
            })
    return videos


def _natural_key(url: str) -> list:
    # page-2.html before page-10.html; the homepage sorts first (shortest path).
    return [int(t) if t.isdigit() else t for t in re.split(r"(\d+)", url)]


_VIDEO_FIELDS = ("thumbnail_loc", "title", "description", "content_loc",
                 "duration", "publication_date")


def build_sitemap(urls, videos: dict | None = None) -> str:
    """videos: {page url: [page_videos() dicts]}; pages without videos stay one line."""
    videos = videos or {}
    xmlns = 'xmlns="http://www.sitemaps.org/schemas/sitemap/0.9"'
    if any(videos.values()):
        xmlns += ' xmlns:video="http://www.google.com/schemas/sitemap-video/1.1"'
    lines = [
        '<?xml version="1.0" encoding="UTF-8"?>',
        f'<urlset {xmlns}>',
    ]
    for url in sorted(set(urls), key=_natural_key):
        if not videos.get(url):
            lines.append(f"  <url><loc>{url}</loc></url>")
            continue
        lines.append(f"  <url><loc>{url}</loc>")
        for v in videos[url]:
            lines.append("    <video:video>")
            for k in _VIDEO_FIELDS:
                lines.append(f"      <video:{k}>{escape(str(v[k]))}</video:{k}>")
            lines.append("    </video:video>")
        lines.append("  </url>")
    lines.append("</urlset>")
    return "\n".join(lines) + "\n"


def collect_pages(site_dir: str) -> tuple[list[str], dict]:
    """(sitemap URLs, {url: VideoObjects on that page})."""
    urls, videos = [], {}
    for root, _dirs, files in os.walk(site_dir):
        for name in files:
            if not name.endswith(".html"):
                continue
            with open(os.path.join(root, name), encoding="utf-8") as f:
                page_html = f.read()
            url = canonical_url(page_html)
            if url:
                urls.append(url)
                found = page_videos(page_html)
                if found:
                    videos[url] = found
    return urls, videos


def collect_urls(site_dir: str) -> list[str]:
    return collect_pages(site_dir)[0]


def main() -> None:
    site_dir = sys.argv[1] if len(sys.argv) > 1 else SITE_DIR
    urls, videos = collect_pages(site_dir)
    with open(os.path.join(site_dir, "sitemap.xml"), "w", encoding="utf-8") as f:
        f.write(build_sitemap(urls, videos))
    n_videos = sum(len(v) for v in videos.values())
    print(f"Wrote sitemap.xml with {len(set(urls))} URL(s), {n_videos} video(s)")


if __name__ == "__main__":
    main()
