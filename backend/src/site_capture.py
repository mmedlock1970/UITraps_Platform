"""
Get screenshots of a live web page (and, optionally, related pages) for analysis.

On Railway the main tool has no browser: it asks the separate crawler service (crawler_app.py),
found at CRAWLER_URL and unlocked with CRAWLER_SECRET. Without CRAWLER_URL (local development) it
uses the browser on this machine.

Pages that are really a block screen ("Just a moment…", "Access denied", a captcha) or an error
page are dropped, so nobody is charged for an analysis of a site's robot check.
"""

import base64
import os
import re
from pathlib import Path
from typing import List, Optional, Tuple

# What a site shows an automated browser it has refused (checked against the page title).
_BLOCK_TITLES = re.compile(
    r"just a moment|attention required|access denied|access to this page has been denied|"
    r"are you a robot|are you human|verify you are human|human verification|"
    r"pardon our interruption|request blocked|request rejected|403 forbidden|"
    r"checking your browser|bot protection|ddos protection|"
    r"site can.t be reached|page not found|404 not found",
    re.IGNORECASE,
)

# Words a robot check shows even when the page keeps the site's normal title (Amazon, Target…).
_BLOCK_TEXT = re.compile(
    # Only full-page challenges: not the "I'm not a robot" / "Verify you are human" checkboxes
    # that sit on ordinary contact and sign-in forms.
    r"press (?:&|and) hold to confirm|click the button below to continue shopping|"
    r"unusual traffic from your computer|checking your browser before|"
    r"checking if the site connection is secure|enable javascript and cookies to continue|"
    r"you have been blocked|access to this page has been denied|request unsuccessful\. incapsula",
    re.IGNORECASE,
)

BLOCKED_MESSAGE = (
    "{url} didn't let us in: the site blocks automated browsers, needs a sign-in, or is down. "
    "Nothing was charged. Upload screenshots of the page instead."
)
BUSY_MESSAGE = ("Another website analysis is running right now. Nothing was charged. "
                "Please try again in a few minutes.")
UNAVAILABLE_MESSAGE = ("Website analysis isn't available right now. Nothing was charged. "
                       "Upload screenshots of the page instead.")


# A full-page screenshot of a long site can be 15,000 px tall; the analyzer shrinks each image to
# 1,568 px on its longest side, which would leave a 150 px-wide sliver. So long pages are cut into
# readable sections, top to bottom (a little overlap so nothing is lost at a cut).
SECTION_HEIGHT = 1800
SECTION_OVERLAP = 80
MAX_SECTIONS = 6


def cut_into_sections(path: str, max_sections: int = MAX_SECTIONS) -> Tuple[List[str], bool]:
    """Section images for one page screenshot, and whether the bottom of the page was left out."""
    from PIL import Image

    with Image.open(path) as img:
        img.load()
        w, h = img.size
        if h <= SECTION_HEIGHT * 1.15:
            return [path], False
        step = SECTION_HEIGHT - SECTION_OVERLAP
        paths, top = [], 0
        stem = os.path.splitext(path)[0]
        while top < h and len(paths) < max(1, max_sections):
            bottom = min(h, top + SECTION_HEIGHT)
            out = f"{stem}_part{len(paths) + 1}.png"
            img.crop((0, top, w, bottom)).save(out)
            paths.append(out)
            if bottom >= h:
                break
            top += step
        return paths, bottom < h


def sections_note(site_pages: List[dict]) -> str:
    """Context for the analyzer: which images are parts of one long page."""
    notes = []
    for p in site_pages:
        n = len(p.get("section_paths") or [])
        if n > 1:
            note = (f"The {n} images of {p['url']} are consecutive sections of ONE long web page, "
                    "top to bottom (slight overlap at each cut); treat them as one screen, not a flow.")
            if p.get("cut_short"):
                note += " Only the top part of the page was captured."
            notes.append(note)
    return "\n".join(notes)


class CaptureProblem(Exception):
    """Plain-language reason the page(s) couldn't be captured; nothing has been charged."""


def looks_blocked(page: dict) -> bool:
    status = page.get("http_status")
    if page.get("had_errors") or (isinstance(status, int) and status >= 400):
        return True
    if _BLOCK_TITLES.search(page.get("title") or ""):
        return True
    return bool(_BLOCK_TEXT.search(page.get("visible_text") or ""))


def _remote(url: str, max_pages: int, viewport: Tuple[int, int]) -> dict:
    import requests

    base = os.environ["CRAWLER_URL"].rstrip("/")
    try:
        r = requests.post(
            f"{base}/crawl",
            json={"url": url, "max_pages": max_pages,
                  "viewport_width": viewport[0], "viewport_height": viewport[1]},
            headers={"X-Crawler-Key": os.environ.get("CRAWLER_SECRET", "")},
            # Waiting in line (up to 4 min) + ~30 s a page, with room to spare.
            timeout=(10, 300 + 60 * max_pages),
        )
    except requests.RequestException as e:
        print(f"[site-capture] crawler unreachable: {type(e).__name__}")
        raise CaptureProblem(UNAVAILABLE_MESSAGE)
    if r.status_code == 503:
        raise CaptureProblem(BUSY_MESSAGE)
    if r.status_code == 400:
        try:
            detail = r.json().get("detail")
        except ValueError:
            detail = None
        raise CaptureProblem(detail or BLOCKED_MESSAGE.format(url=url))
    if r.status_code == 502:
        raise CaptureProblem(BLOCKED_MESSAGE.format(url=url))
    if r.status_code != 200:
        print(f"[site-capture] crawler answered {r.status_code}")
        raise CaptureProblem(UNAVAILABLE_MESSAGE)
    return r.json()


def _local(url: str, max_pages: int, viewport: Tuple[int, int], tmp_dir: str) -> dict:
    """Development only: use this machine's browser."""
    import concurrent.futures
    from .web_crawler import WebCrawler

    def run():
        crawler = WebCrawler(max_pages=max_pages, max_depth=1 if max_pages == 1 else 2,
                             viewport_width=viewport[0], viewport_height=viewport[1],
                             verify_ctas=max_pages > 1, request_guard=True,
                             quick_load=True, plain_identity=True)
        result = crawler.crawl(url, os.path.join(tmp_dir, "local"))
        graph = crawler.get_navigation_graph()
        pages = []
        for p in (result.get("pages") or [])[:max_pages]:
            path = p.get("screenshot_path")
            if path and os.path.exists(path):
                with open(path, "rb") as f:
                    shot = base64.b64encode(f.read()).decode("ascii")
                pages.append({"url": p.get("url"), "title": p.get("title", ""),
                              "http_status": p.get("http_status"),
                              "had_errors": bool(p.get("had_errors")),
                              "visible_text": (p.get("visible_text") or "")[:4000],
                              "screenshot_base64": shot})
        return {"pages": pages, "navigation_graph": graph.to_dict() if graph else None}

    try:
        # Playwright's sync API can't run on an event-loop thread: use a worker thread.
        with concurrent.futures.ThreadPoolExecutor(max_workers=1) as ex:
            return ex.submit(run).result()
    except Exception as e:
        print(f"[site-capture] local crawl failed: {type(e).__name__}: {str(e)[:200]}")
        raise CaptureProblem(UNAVAILABLE_MESSAGE)


def capture_site(url: str, max_pages: int, tmp_dir: str,
                 viewport: Tuple[int, int] = (1440, 900), max_images: int = 20):
    """Screenshots of the page(s), ready for SiteAnalyzer.

    Returns (site_pages, navigation_graph). site_pages items have url, title, screenshot_path,
    screenshot_base64, section_paths (the page cut into readable sections; one path for a short
    page) and cut_short; files are written into tmp_dir. All pages together use at most max_images
    section images. Raises CaptureProblem (nothing charged) if no usable page was captured.
    """
    from .navigation_graph import NavigationGraph

    url = url.strip()
    max_pages = max(1, min(10, int(max_pages or 1)))
    data = (_remote(url, max_pages, viewport) if os.environ.get("CRAWLER_URL")
            else _local(url, max_pages, viewport, tmp_dir))

    site_pages: List[dict] = []
    for i, p in enumerate(data.get("pages") or []):
        if not p.get("screenshot_base64") or looks_blocked(p):
            continue
        path = Path(tmp_dir) / f"page_{i + 1}.png"
        path.write_bytes(base64.b64decode(p["screenshot_base64"]))
        site_pages.append({"url": p.get("url") or url, "title": p.get("title", ""),
                           "screenshot_path": str(path),
                           "screenshot_base64": p["screenshot_base64"]})
    if not site_pages:
        raise CaptureProblem(BLOCKED_MESSAGE.format(url=url))
    site_pages = site_pages[:max_pages]
    per_page = max(1, min(MAX_SECTIONS, max_images // len(site_pages)))
    for p in site_pages:
        try:
            p["section_paths"], p["cut_short"] = cut_into_sections(p["screenshot_path"], per_page)
        except Exception as e:   # unreadable image: analyze it whole rather than fail
            print(f"[site-capture] could not cut page into sections: {type(e).__name__}")
            p["section_paths"], p["cut_short"] = [p["screenshot_path"]], False

    graph: Optional[NavigationGraph] = None
    if data.get("navigation_graph"):
        try:
            graph = NavigationGraph.from_dict(data["navigation_graph"])
        except Exception:
            graph = None
    return site_pages, graph
