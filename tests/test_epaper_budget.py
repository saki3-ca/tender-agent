import asyncio
import time

import pytest

from app.parsers import epaper_gemini
from app.pipeline import Monitor


class SlowCrawler:
    """Reads one page, then hangs, like a newspaper that does not fit in the run's time budget."""

    def __init__(self):
        self.parser = epaper_gemini.GeminiEpaperParser(api_keys=["k"])

    async def crawl_edition(self, target_date=None):
        item = {"organization": "Power Division", "title": "RFP for Performance Audit", "_page_no": "3"}
        self.parser.found.append(item)
        self.parser.pages_read = 1
        await asyncio.sleep(3600)


@pytest.mark.asyncio
async def test_cut_off_newspaper_keeps_what_it_found(monkeypatch):
    monitor = Monitor.__new__(Monitor)
    monitor.deadline_ts, monitor.partial_sources, monitor.epaper_pages = time.monotonic(), set(), {}
    monitor.today = __import__("datetime").date(2026, 12, 14)
    monkeypatch.setattr(type(__import__("app.pipeline").pipeline.config), "gemini_api_keys",
                        property(lambda self: ["k"]), raising=False)
    real_wait_for = asyncio.wait_for
    monkeypatch.setattr("app.pipeline.asyncio.wait_for", lambda aw, timeout: real_wait_for(aw, 0.05))
    source = {"id": "src_epaper_x", "url": "https://example.test/"}

    status, error, pairs = await monitor._epaper_listings(source, SlowCrawler(), "Paper X")

    assert error is None and [listing.title for listing, _ in pairs] == ["RFP for Performance Audit"]
    assert monitor.partial_sources == {"src_epaper_x"}


@pytest.mark.asyncio
async def test_gemini_not_asked_after_stop_time(monkeypatch):
    async def no_ocr(_):
        return None

    async def fail(*a, **k):
        raise AssertionError("Gemini must not be called")

    monkeypatch.setattr(epaper_gemini.epaper_ocr, "ocr_text", no_ocr)
    monkeypatch.setattr("httpx.AsyncClient.post", fail)
    epaper_gemini.set_stop_time(time.monotonic() - 1)
    try:
        assert await epaper_gemini.GeminiEpaperParser(api_keys=["k"]).extract_tenders_from_image(b"x") == []
    finally:
        epaper_gemini.set_stop_time(None)
