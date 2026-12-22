"""
UI Traps crawler service — runs on its own on Railway, separate from the main tool.

It owns the (heavy) headless browser so the main tool doesn't have to. The main tool sends it a
public web address; it opens the page(s), takes screenshots and sends them back. It does no AI
analysis and holds no subscriber data, keys or database access.

Safety:
  * Only the main tool may use it: every /crawl call must carry CRAWLER_SECRET in X-Crawler-Key.
    With no secret configured it refuses everything.
  * One crawl at a time (a browser uses a lot of memory). Others wait up to CRAWL_QUEUE_WAIT
    seconds, then get "busy" (503) and the main tool tells the user to try again shortly.
  * Only public addresses: the starting address is checked, and the browser refuses any request
    (redirect, image, script) to a private or internal address.
  * The browser doesn't pretend to be a person's browser (CRAWLER_IDENTITY=plain, the default):
    a site that refuses automated visitors is told no, not tricked.
  * Screenshots are written to a temporary folder that's deleted as soon as the reply is sent.

Start locally:  uvicorn crawler_app:app --port 8100   (with CRAWLER_SECRET set)
"""

import asyncio
import base64
import hmac
import os
import tempfile
import time
from typing import Optional

from fastapi import FastAPI, Header, HTTPException
from pydantic import BaseModel, Field

# In the crawler's own container these files sit next to this one; in the main repo they're in src/.
try:
    import url_safety
    from web_crawler import WebCrawler
except ImportError:  # running from the backend folder (tests, local dev)
    from src import url_safety  # type: ignore
    from src.web_crawler import WebCrawler  # type: ignore

MAX_PAGES = 10

app = FastAPI(title="UI Traps crawler", docs_url=None, redoc_url=None, openapi_url=None)
_one_at_a_time = asyncio.Semaphore(1)


class CrawlRequest(BaseModel):
    url: str
    max_pages: int = Field(1, ge=1, le=MAX_PAGES)
    viewport_width: int = Field(1440, ge=320, le=2560)
    viewport_height: int = Field(900, ge=320, le=2000)


def _queue_wait() -> float:
    try:
        return max(1.0, float(os.environ.get("CRAWL_QUEUE_WAIT", "240")))
    except ValueError:
        return 240.0


def _check_key(given: Optional[str]) -> None:
    secret = os.environ.get("CRAWLER_SECRET", "")
    if not secret or not given or not hmac.compare_digest(given.encode(), secret.encode()):
        raise HTTPException(status_code=401, detail="Not allowed.")


def _run_crawl(req: CrawlRequest) -> dict:
    """Blocking: open the page(s) and return pages with screenshots (base64) + the site map."""
    with tempfile.TemporaryDirectory() as tmp:
        crawler = WebCrawler(
            max_pages=req.max_pages,
            max_depth=1 if req.max_pages == 1 else 2,
            viewport_width=req.viewport_width,
            viewport_height=req.viewport_height,
            verify_ctas=req.max_pages > 1,   # one page: don't go clicking its links
            request_guard=True,
            quick_load=True,
            # "plain" (default): the browser says what it really is. Borrowed-identity disguises
            # set off some sites' protection (uitraps.com's host refuses them, for one).
            plain_identity=os.environ.get("CRAWLER_IDENTITY", "plain").lower() != "disguised",
        )
        result = crawler.crawl(req.url.strip(), tmp)
        pages = []
        for p in (result.get("pages") or [])[: req.max_pages]:
            path = p.get("screenshot_path")
            if not path or not os.path.exists(path):
                continue
            with open(path, "rb") as f:
                shot = base64.b64encode(f.read()).decode("ascii")
            pages.append({
                "url": p.get("url"),
                "title": p.get("title", ""),
                "http_status": p.get("http_status"),
                "had_errors": bool(p.get("had_errors")),
                "visible_text": (p.get("visible_text") or "")[:4000],
                "screenshot_base64": shot,
            })
        graph = crawler.get_navigation_graph()
        return {"pages": pages, "navigation_graph": graph.to_dict() if graph else None}


@app.get("/health")
async def health():
    return {"status": "ok", "busy": _one_at_a_time.locked()}


@app.post("/crawl")
async def crawl(req: CrawlRequest, x_crawler_key: Optional[str] = Header(None)):
    _check_key(x_crawler_key)
    problem = await asyncio.get_running_loop().run_in_executor(None, url_safety.problem_with, req.url)
    if problem:
        raise HTTPException(status_code=400, detail=problem)

    try:
        await asyncio.wait_for(_one_at_a_time.acquire(), timeout=_queue_wait())
    except asyncio.TimeoutError:
        raise HTTPException(status_code=503, detail="busy")
    started = time.monotonic()
    try:
        # Playwright's sync API can't run on the event-loop thread: use a worker thread.
        result = await asyncio.get_running_loop().run_in_executor(None, _run_crawl, req)
    except Exception as e:
        print(f"[crawler] crawl failed: {type(e).__name__}: {str(e)[:200]}")
        raise HTTPException(status_code=502, detail="The page couldn't be opened.")
    finally:
        _one_at_a_time.release()
    print(f"[crawler] {len(result['pages'])} page(s) in {time.monotonic() - started:.0f}s")
    return result
