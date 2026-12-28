"""
Tender monitoring pipeline (one run).

    SOURCE CONFIGURATION      config/sources.json (+ organizations / 30 target banks)
      → FETCH                 source page (failures recorded per source, never fatal)
      → EXTRACT               tender listings from the page
      → ENRICH                notice detail page / tender document (dates, real title, scope)
      → DATES                 publication date + deadline (parsed, never guessed)
      → STATUS / ACTIVE       open vs closed/cancelled/awarded; ACTIVE rule
      → GENERAL               every active tender
      → RELEVANCE             ACNABIN services → Priority; IFRS 9 / ECL flag
      → DEDUPLICATE
      → STORE                 tenders + source_status (dashboard reads v_active_tenders)

General is decided before relevance: relevance never removes a tender from General.
"""

import asyncio
import json
import os
import re
import time
from datetime import date, datetime, timedelta, timezone
from datetime import time as dtime

from bs4 import BeautifulSoup
from typing import Any, Dict, List, Optional, Tuple

from app.alerts.email import EmailAlerter
from app.alerts.telegram import TelegramAlerter, earlier_alert, format_message
from app.classification.dedupe import dedupe, same_notice, tender_id
from app.classification.relevance import ItClassifier, RelevanceClassifier
from app.classification.status import StatusDetector, is_active
from app.crawler import alltender
from app.crawler.crawler import TenderCrawler
from app.crawler.epaper.bangladeshtoday import BangladeshTodayEpaperCrawler
from app.crawler.epaper.bdpratidin import BdPratidinEpaperCrawler
from app.crawler.epaper.dhakatribune import DhakaTribuneEpaperCrawler
from app.crawler.epaper.financialexpress import FinancialExpressEpaperCrawler
from app.crawler.epaper.generic import GenericEpaperCrawler
from app.crawler.epaper.jugantor import JugantorEpaperCrawler
from app.crawler.epaper.prothomalo import ProthomAloEpaperCrawler
from app.crawler.epaper.protidinerbangladesh import ProtidinerBangladeshEpaperCrawler
from app.parsers import epaper_gemini
from app.db.supabase import Store, is_finished

from app.parsers.date_cleaner import DHAKA_TZ, deadline_datetime, extract_dates, find_dates, parse_first_date
from app.parsers.document_parser import extract_document_text, is_readable_document
from app.parsers.html_parser import (
    HtmlNoticeExtractor, Listing, clean_html_text, is_document_url, is_weak_title, page_document_links,
)
from app.utils.config import config
from app.utils.logging import logger

BANGLADESH = re.compile(
    r"bangladesh|dhaka|cox'?s\s*bazar|chatt?ogram|chittagong|sylhet|rajshahi|khulna|barisal|barishal|"
    r"rangpur|mymensingh|rohingya|ukhia|teknaf|বাংলাদেশ|ঢাকা", re.I)

TITLE_PATTERNS = [
    # Bangladesh e-GP notice PDF where the label and value columns are interleaved:
    #   "Package No. and <first line of description>\nDescription : <rest>\nCategory :"
    re.compile(r"Package\s+No\.?\s+and\s+(?!Description)(.{5,200}?)\n\s*Description\s*:\s*(.{0,300}?)\s*(?:\n\s*Category\s*:|\Z)",
               re.I | re.S),
    # Bangladesh e-GP notice: "Tender/Proposal Package No. and Description : <multi-line text> Category :"
    re.compile(r"No\.?\s*and\s*Description\s*:\s*(.{10,500}?)\s*(?:\n\s*Category\s*:|\n\s*Scheduled|\Z)", re.I | re.S),
    re.compile(r"(?:subject|sub|name of (?:the )?(?:work|works|services?|assignment|package|goods|procurement)|"
               r"title of (?:the )?(?:assignment|tender|work|consultancy)|description of (?:the )?(?:works?|goods|services?)|"
               r"বিষয়)\s*[:：ঃ\-–]\s*(.{10,220})", re.I),
    re.compile(r"^\s*((?:invitation for|request for|tender (?:notice )?for|procurement of|supply of|selection of|"
               r"hiring of|appointment of|expression of interest for|terms of reference for).{10,200})$", re.I | re.M),
]
# A heading with the subject on the next lines: "REQUEST FOR PROPOSAL (RFP)\nProcurement, Implementation, ...",
# "Invitation for Tender\nfor Vulnerability Assessment & Penetration Testing"
TITLE_PATTERNS.insert(-1, re.compile(
    r"^.{0,20}(?:invitation for (?:re-?)?tenders?|request for proposals?(?:[ \t]*\(RFP\))?)[ \t]*\n+\s*(?:for\s+)?"
    r"((?:(?!sealed|rfp |tender ref|ref|issue|date|the |[A-Z]\.|\d).{4,120}(?:\n|\Z)){1,3})", re.I | re.M))
DOC_TEXT_KEEP = 6000         # characters of document text stored for re-classification
STORE_EXPIRED_DAYS = 30      # expired tenders older than this are not stored
STALE_TEXT_DATE_DAYS = 45    # an older "publication date" found only inside a document is a date it cites, not its own
LATE_ALERT_DAYS = 21         # a tender recognised as Priority this long after it was found is still alerted once
REPEAT_ALERT_DAYS = 45       # a tender alerted this recently is not alerted again when it is re-posted unchanged
WEAK_TITLE_TEXT = 1500       # characters of the notice classified with a title such as "Click to download"


DAY_START_HOUR, NIGHT_START_HOUR = 9, 19   # Dhaka: 09:00-19:00 every 30 min (GitHub) / 10 min (office PC), else hourly


def is_night(now: Optional[datetime] = None) -> bool:
    """19:00-09:00 Dhaka: few notices are posted, so sources are read once an hour (pg_cron jobs tender-monitor /
    tender-monitor-night; the office PC task skips runs within the hour)."""
    hour = (now or datetime.now(DHAKA_TZ)).astimezone(DHAKA_TZ).hour
    return not DAY_START_HOUR <= hour < NIGHT_START_HOUR


def derive_title(text: str) -> Optional[str]:
    """A descriptive title from notice/document text, e.g. the 'Subject:' line."""
    head = (text or "")[:5000]
    for pattern in TITLE_PATTERNS:
        m = pattern.search(head)
        if m:
            title = re.sub(r"\s+", " ", " ".join(g for g in m.groups() if g)).strip(" .:-–")
            title = re.split(r"\s(?:Ref|Memo|Date)\s*[:.]", title)[0]
            # drop trailing dates/times copied from a table row ("... for 14-Oct-2026 14-Oct-2026")
            title = re.split(r"\s[0-9lI]{1,2}[-/.](?:\d{1,2}|[A-Za-z]{3})[-/.]\d{2,4}", title)[0].strip(" .:-–")
            if len(title) > 200:
                title = title[:200].rsplit(" ", 1)[0] + "…"
            # a fragment starting mid-sentence ("main line with ... for") is not a usable title
            if len(title.split()) >= 3 and not title[0].islower() and not is_weak_title(title):
                return title
    return None


def is_readable(text: str) -> bool:
    """False for text extracted from PDFs with broken font encoding (e.g. 't;.1;+ :i'..')."""
    words = re.findall(r"\S+", text or "")
    if len(words) < 5:
        return False
    wordlike = sum(1 for w in words if re.fullmatch(r"\(?[^\W\d_][\wঀ-৿'’&/-]*[.,;:)।]*|\d[\d,./-]*", w))
    return wordlike / len(words) >= 0.6


def _excerpt(text: str, title: str, limit: int = 400) -> Optional[str]:
    t = re.sub(r"\s+", " ", text or "").strip()
    if not t or not is_readable(t[:limit]):
        return None
    if title and t.lower().startswith(title.lower()[:40]):
        t = t[len(title):].strip(" |:-")
    return t[:limit] or None


def _clean_name(name: str) -> str:
    return re.sub(r"\s+", " ", name.replace("\u2019", "'")).strip()


def _norm_org(name: str) -> str:
    return re.sub(r"[^a-z0-9]+", " ", (name or "").lower().replace("&", " and ")).strip()


_ORG_NAME_INDEX: Dict[str, str] = {}
_FINANCIAL_ORG = re.compile(r"\bbank\b|leasing|financ|insurance|securities|investment", re.I)
_IT_ORG = re.compile(r"\b(?:software|technolog|computer|cyber|telecom|ict|data center|informatics|digital|basis|bcc|doict|ictd)\b", re.I)


def _org_keys(name: str) -> List[str]:
    """Name variants used for matching: as written, without "(…)", without a trailing "Bangladesh"."""
    keys = []
    for variant in (name, re.sub(r"\(.*?\)", "", name)):
        key = _norm_org(variant)
        keys += [key, re.sub(r" (?:bangladesh|bd)$", "", key)]
    return [k for k in dict.fromkeys(keys) if len(k) >= 3]


def organization_for_name(name: str) -> Dict[str, Any]:
    """Configured organization with this name (or alias); otherwise a new one, sector guessed from the name."""
    if not _ORG_NAME_INDEX:
        names = [(o["organization_id"], [o["canonical_name"], *o.get("aliases", [])]) for o in config.organizations]
        names += [(b["id"], [b["canonical_name"], *b.get("aliases", [])]) for b in config.ifrs9_banks]
        for oid, variants in names:
            for n in variants:
                for key in _org_keys(n):
                    _ORG_NAME_INDEX.setdefault(key, oid)
    # "World Health Organization (WHO)": the acronym in brackets is tried last
    for key in _org_keys(name) + [_norm_org(a) for a in re.findall(r"\((.*?)\)", name)]:
        oid = _ORG_NAME_INDEX.get(key)
        if oid and config.organization(oid):
            return config.organization(oid)
    slug = _norm_org(name).replace(" ", "_")[:50]
    sector = "BANK" if _FINANCIAL_ORG.search(name) else "IT" if _IT_ORG.search(name) else "NGO"
    return {"organization_id": f"ext_{slug}", "name": name, "type": None,
            "sector": sector, "is_target_bank": False}


def source_org(source: Dict[str, Any]) -> Dict[str, Any]:
    """Organization of a source: from config, or given by the Admin page for new organizations."""
    return source.get("_org") or config.organization(source["organization_id"])


def merge_admin_sources(config_sources: List[Dict[str, Any]], admin_rows: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """
    Applies the dashboard Admin page entries to config/sources.json:
      - a row whose source_id exists in the config replaces that source's URL / options;
      - any other row is a new source (for an existing organization, or a new one).
    """
    by_id = {s["id"]: dict(s) for s in config_sources}
    for row in admin_rows:
        sid, url = row.get("source_id"), (row.get("url") or "").strip()
        if not sid or not re.match(r"https?://", url):
            continue
        options = {k: row[k] for k in ("requires_js", "verify_ssl", "country_filter", "enabled") if row.get(k) is not None}
        if sid in by_id:
            base = by_id[sid]
            # Special handling is kept if either the config or the admin entry asks for it
            base.update(
                url=url, admin=True,
                enabled=options.get("enabled", base.get("enabled", True)),
                requires_js=bool(base.get("requires_js") or options.get("requires_js")),
                country_filter=bool(base.get("country_filter") or options.get("country_filter")),
                verify_ssl=bool(base.get("verify_ssl", True) and options.get("verify_ssl", True)),
            )
            continue
        org = config.organization(row["organization_id"]) if row.get("organization_id") else None
        if org is None:
            slug = re.sub(r"[^a-z0-9]+", "_", (row.get("organization_name") or "org").lower()).strip("_")[:40]
            org = {"organization_id": row.get("organization_id") or f"admin_{slug}",
                   "name": row.get("organization_name") or "Unnamed organization",
                   "type": None, "sector": row.get("sector") or "NGO", "is_target_bank": False}
        by_id[sid] = {"id": sid, "url": url, "organization_id": org["organization_id"], "tier": 1,
                      "admin": True, "_org": org, **options}
    return list(by_id.values())


class Monitor:
    def __init__(self, store: Optional[Store] = None, now: Optional[datetime] = None, run_type: str = "monitor"):
        self.store = store or Store()
        self.run_type = run_type  # "monitor" (GitHub / normal) or "office_pc" (the PC task; used as its heartbeat)
        self.now = now or datetime.now(DHAKA_TZ)
        self.today = self.now.astimezone(DHAKA_TZ).date()
        self.crawler = TenderCrawler()
        self.classifier = RelevanceClassifier()
        self.it_classifier = ItClassifier()
        self.status_detector = StatusDetector()
        self.alerter = TelegramAlerter(self.store)
        self.emailer = EmailAlerter(self.store)
        self.max_docs = int(config.crawler_setting("max_documents_per_source", 25))
        self.doc_chars = int(config.crawler_setting("document_text_chars", 20000))
        self.concurrency = int(config.crawler_setting("concurrent_sources", 6))
        self.deadline_ts = time.monotonic() + config.run_time_budget_minutes * 60 - 30
        self.epaper_pages: Dict[str, Dict[str, int]] = {}   # newspaper source id -> pages read (for the report)
        self.stats = {"sources_total": 0, "sources_ok": 0, "sources_failed": 0, "sources_skipped": 0,
                      "listings": 0, "documents_read": 0, "tenders_stored": 0, "active_general": 0,
                      "active_priority": 0, "active_ifrs9": 0, "new_tenders": 0, "alerts_sent": 0, "emails_sent": 0}

    # ------------------------------------------------------------------- run
    async def run(self, source_ids: Optional[List[str]] = None, sector: Optional[str] = None,
                  epaper: Optional[bool] = None, group: Optional[Tuple[int, int]] = None) -> Dict[str, Any]:
        """epaper=True: only newspaper e-paper sources; False: all others; None: both.
        group=(k, n): only the k-th of n equal shares of the sources (parallel newspaper jobs)."""
        started = time.monotonic()
        run_id = self.store.run_started(self.run_type)
        sources = [s for s in merge_admin_sources(config.sources, self.store.admin_sources())
                   if s.get("enabled", True)]
        # A source that was disabled or removed keeps its last result in source_status, so the Sources page
        # would show its old error for ever. Drop those rows (based on the full enabled list, not the filtered run).
        enabled_ids = {s["id"] for s in sources}
        stale = [sid for sid in self.store.source_states() if sid not in enabled_ids]
        if stale:
            logger.info(f"Removing the stored status of {len(stale)} disabled/removed sources")
            self.store.delete_source_states(stale)
        # Sites that never answer GitHub's servers are read by the office PC task (run_monitor.py --office-pc);
        # the GitHub run skips them instead of recording a TIMEOUT for them every hour.
        if os.getenv("GITHUB_ACTIONS") == "true" and not source_ids:
            # local_pc newspapers answer GitHub with HTTP 403 every time: only the PCs read them
            sources = [s for s in sources if not s.get("office_pc") and not s.get("local_pc")]
        if source_ids:
            sources = [s for s in sources if s["id"] in source_ids]
        if sector:
            sources = [s for s in sources if source_org(s)["sector"] == sector]
        if epaper is not None:
            sources = [s for s in sources if s.get("type", "").startswith("epaper_") == epaper]
        if group:
            sources = sorted(sources, key=lambda s: s["id"])[group[0] - 1::group[1]]
        self.stats["sources_total"] = len(sources)
        states = self.store.source_states()
        # Newspapers all start together: they are slow, and behind the usual limit the last ones never got a turn
        # (Gemini and OCR have their own limits). Gemini gets the first half of the run; after that pages are read by
        # OCR alone, so every paper is finished within the budget.
        papers_only = bool(sources) and all(s.get("type", "").startswith("epaper_") for s in sources)
        sem = asyncio.Semaphore(len(sources) if papers_only else self.concurrency)
        epaper_gemini.set_stop_time(time.monotonic() + max(0.0, self.deadline_ts - time.monotonic()) * 0.5)
        self.partial_sources: set = set()

        async def guarded(source):
            async with sem:
                if not source_ids and self._too_soon(source, states.get(source["id"])):
                    return None
                if time.monotonic() > self.deadline_ts:
                    return [], self._state_row(source, states.get(source["id"]), None, "SKIPPED_TIME_BUDGET", 0)
                try:
                    # Hard stop at the run's time budget: one slow source (e.g. a newspaper with many pages) must not
                    # hold the whole run until the job is killed, which loses every other source's results too.
                    return await asyncio.wait_for(self.process_source(source, states.get(source["id"])),
                                                  timeout=max(60.0, self.deadline_ts - time.monotonic()))
                except asyncio.TimeoutError:
                    logger.error(f"Source {source['id']} stopped: run time budget reached")
                    return [], self._state_row(source, states.get(source["id"]), None, "TIMEOUT_RUN_BUDGET", 0)
                except Exception as e:  # noqa: BLE001 - one source must never stop the run
                    logger.error(f"Source {source['id']} failed: {e}", extra={"source_id": source["id"]})
                    return [], self._state_row(source, states.get(source["id"]), None, f"ERROR: {str(e)[:200]}", 0)

        results = await asyncio.gather(*(guarded(s) for s in sources))
        await self.crawler.close()

        all_tenders: List[Dict[str, Any]] = []
        state_rows = []
        for result in results:
            if result is None:          # not due yet (min_interval_hours); last result is kept
                continue
            tenders, state = result
            all_tenders.extend(tenders)
            state_rows.append(state)
            if state["error"] == "SKIPPED_TIME_BUDGET":
                self.stats["sources_skipped"] += 1
            elif state["ok"]:
                self.stats["sources_ok"] += 1
            else:
                self.stats["sources_failed"] += 1

        all_tenders = self._drop_stored_twins(dedupe(all_tenders))
        known = self.store.known_tenders([t["id"] for t in all_tenders])
        for t in all_tenders:
            if t["id"] in known:
                t["first_seen"] = _to_dt(known[t["id"]].get("first_seen")) or t["first_seen"]
                # keep the first-seen baseline flag; evidence of old dates can still mark it as not new
                t["is_baseline"] = bool(known[t["id"]].get("is_baseline")) or t.get("_old_dates", False)
            t["_active"] = is_active(t["status"], t["published_date"], t["deadline"],
                                     t["first_seen"], t["is_baseline"], self.now)
        new_ids = {t["id"] for t in all_tenders} - set(known)
        self.stats["new_tenders"] = len(new_ids)

        stored = [self._row(t) for t in all_tenders]
        try:
            self.store.save_tenders(stored, known.keys())
            self.store.save_source_states(state_rows)
        except Exception as e:
            logger.error(f"Saving results failed: {e}")
            self.store.run_finished(run_id, "FAILED", self.stats, error_summary=str(e)[:500])
            raise
        self.stats["tenders_stored"] = len(stored)
        # The run messages count what is new AND still open; a page read for the first time also lists old notices
        self.new_open = sum(1 for t in all_tenders if t["id"] in new_ids and t["_active"] and not t["is_baseline"])
        # Tenders stored earlier but recognised as Priority only now (document read later, rules improved), or whose
        # alert failed, are alerted once: UNDP's VAT recovery consultant (14 Dec 2026) was Priority, never alerted.
        late = {t["id"] for t in all_tenders
                if t["_active"] and (t["is_priority"] or t["_it_alert"]) and not t["is_baseline"]
                and t["id"] not in new_ids and t["first_seen"] >= self.now - timedelta(days=LATE_ALERT_DAYS)
                and not (t["deadline"] and t["deadline"] < self.now + timedelta(hours=12))}
        if late:
            sent_keys = self.store.alerted_keys(f"priority_{i}" for i in late)
            # when earlier alerts cannot be read, no late alert: better none than a repeat of every open tender
            late = {i for i in late if f"priority_{i}" not in sent_keys} if sent_keys is not None else set()
        alerted: Optional[List[Dict[str, Any]]] = None

        for t in all_tenders:
            if not t["_active"]:
                continue
            self.stats["active_general"] += 1
            if t["is_priority"]:
                self.stats["active_priority"] += 1
                if t["is_ifrs9"]:
                    self.stats["active_ifrs9"] += 1
            # IT Priority (VAPT, ERP, HRIS, IT audit ... for ACNABIN or an MoU partner) alerts like Priority does
            if ((t["is_priority"] or t["_it_alert"]) and not t["is_baseline"]
                    and (t["id"] in new_ids or t["id"] in late)):
                if alerted is None:
                    alerted = self.store.recent_alert_texts(self.now - timedelta(days=REPEAT_ALERT_DAYS))
                if earlier_alert(t, alerted):
                    logger.info(f"Not alerted again (same tender and deadline): {t['title'][:100]}")
                    continue
                alerted.append({"text": format_message(t), "sent_at": self.now.isoformat()})
                if await self.alerter.send_new_priority(t):
                    self.stats["alerts_sent"] += 1
                self.emailer.add(t)
        self.stats["emails_sent"] = await self.emailer.flush()
        if os.getenv("GITHUB_ACTIONS") == "true":
            await self.check_office_pc()

        self.stats["duration_seconds"] = round(time.monotonic() - started, 1)
        failed = [f"{s['source_id']}: {s['error']}" for s in state_rows if not s["ok"]]
        self.store.run_finished(run_id, "COMPLETED", self.stats,
                                error_summary="; ".join(failed)[:2000] if failed else None)
        self.results = all_tenders
        self.source_results = state_rows
        await self.report_run(state_rows, epaper)
        return self.stats

    def _run_label(self, epaper: Optional[bool]) -> str:
        if self.run_type == "office_pc":
            return "Office PC (GitHub-blocked sites)"
        if self.run_type == "bdjobs":
            return "BDJobs (every 5 min)"
        if self.run_type == "office_pc_newspapers":
            return "Office PC (newspapers)"
        if epaper:
            return "Newspapers"
        return "GitHub (every 30 min)" if os.getenv("GITHUB_ACTIONS") == "true" else f"Run ({self.run_type})"

    async def report_run(self, state_rows: List[Dict[str, Any]], epaper: Optional[bool],
                         crashed: Optional[str] = None) -> None:
        """One Telegram message per run (set TELEGRAM_RUN_UPDATES=0 to turn off). Local test runs are silent."""
        if os.getenv("TELEGRAM_RUN_UPDATES", "1") == "0" or not self.store.is_connected:
            return
        s = self.stats
        when = datetime.now(DHAKA_TZ).strftime("%d %b %H:%M")
        label = self._run_label(epaper)
        if crashed:
            await self.alerter.send_status(f"❌ {label} run {when} CRASHED\n{crashed[:500]}")
            return
        failed = [r for r in state_rows if not r["ok"] and r.get("error") != "SKIPPED_TIME_BUDGET"]
        checked = s["sources_ok"] + s["sources_failed"]
        if checked == 0 and not s["sources_skipped"]:
            return      # nothing was due (e.g. a backup newspaper run after the papers were read): no message
        if epaper and not s["sources_ok"] and datetime.now(DHAKA_TZ).hour >= 9:
            return      # a retry that read nothing: the 08:00 message already named the papers that failed
        if self.run_type == "bdjobs" and not failed and not getattr(self, "new_open", 0):
            # BDJobs runs every 5 minutes: a short "checked" message on every other run (:00, :10, :20 ...)
            # so the team can see it is working; new tenders and failures are reported on every run.
            if datetime.now(DHAKA_TZ).minute // 5 % 2 == 0:
                await self.alerter.send_status(f"✅ BDJobs checked {when}: {s['listings']} notices on BDJobs, "
                                               f"no new tender")
            return
        paper_ids = {src["id"] for src in config.sources if src.get("type", "").startswith("epaper_")}
        if any(r["source_id"] in paper_ids for r in state_rows):
            await self.alerter.send_status(self._newspaper_report(
                [r for r in state_rows if r["source_id"] in paper_ids], when))
            if epaper:
                return  # a newspaper-only run: the newspaper message is its report
        icon = "✅" if not failed else ("⚠️" if s["sources_ok"] else "❌")
        lines = [f"{icon} {label} run {when}",
                 f"Sites: {s['sources_ok']}/{checked} OK" + (f", {len(failed)} failed" if failed else "")
                 + (f", {s['sources_skipped']} skipped (time)" if s["sources_skipped"] else ""),
                 f"New open tenders: {getattr(self, 'new_open', 0)} | Priority alerts: {s['alerts_sent']} | {s['duration_seconds']:.0f}s"]
        if failed:
            names = {src["id"]: source_org(src)["name"] for src in config.sources if config.organization(src["organization_id"])}
            lines.append("Failed:")
            for r in failed[:10]:
                lines.append(f"• {names.get(r['source_id'], r['source_id'])}: {str(r.get('error'))[:60]}")
            if len(failed) > 10:
                lines.append(f"• … and {len(failed) - 10} more")
        await self.alerter.send_status("\n".join(lines))

    def _newspaper_report(self, state_rows: List[Dict[str, Any]], when: str) -> str:
        """Separate Telegram message for newspaper reads: one line per paper (pages read, tenders, failures)."""
        found: Dict[str, List[int]] = {}
        for t in getattr(self, "results", None) or []:
            n = found.setdefault(t["source_id"], [0, 0])
            n[0] += 1
            n[1] += 1 if t.get("is_priority") else 0
        names = {src["id"]: source_org(src)["name"].replace(" E-Paper", "").replace(" e-Paper", "")
                 for src in config.sources if config.organization(src["organization_id"])}
        rows = state_rows
        ok = [r for r in rows if r["ok"]]
        lines = [f"{'📰✅' if len(ok) == len(rows) else '📰⚠️'} Newspapers read {when} ({self._run_label(None)}): "
                 f"{len(ok)}/{len(rows)} OK"]
        for r in sorted(rows, key=lambda r: (not r["ok"], names.get(r["source_id"], r["source_id"]))):
            name = names.get(r["source_id"], r["source_id"])
            if not r["ok"]:
                lines.append(f"❌ {name}: {str(r.get('error'))[:70]}")
                continue
            pages = self.epaper_pages.get(r["source_id"], {})
            tenders, priority = found.get(r["source_id"], [0, 0])
            extra = f", {pages['ocr_only']} by OCR (Gemini slow)" if pages.get("ocr_only") else ""
            lines.append(f"✅ {name}: {pages.get('read', 0)} pages{extra} | {tenders} tenders"
                         + (f", {priority} PRIORITY" if priority else ""))
        return "\n".join(lines)

    OFFICE_PC_SILENT_MINUTES = 30
    OFFICE_PC_SILENT_MINUTES_NIGHT = 75     # at night the office PC reads once an hour (see is_night)

    async def check_office_pc(self) -> None:
        """Run from GitHub: if the office PC task has run before but not in the last 30 minutes, send one
        Telegram message + email for this outage (the dedupe key is the last run time, so no repeats)."""
        last = _to_dt(self.store.last_run_start("office_pc"))
        if not last:
            return  # the office PC was never set up
        silent = datetime.now(timezone.utc) - last
        self.stats["office_pc_last_run"] = last.astimezone(DHAKA_TZ).strftime("%d %b %H:%M")
        limit = self.OFFICE_PC_SILENT_MINUTES_NIGHT if is_night() else self.OFFICE_PC_SILENT_MINUTES
        if silent < timedelta(minutes=limit):
            return
        when = last.astimezone(DHAKA_TZ).strftime("%d %b %Y %H:%M")
        key = f"office_pc_down_{last.isoformat()}"
        text = (f"ACNABIN Tender Monitor: the office PC has not run since {when} (Dhaka time, "
                f"{int(silent.total_seconds() // 60)} minutes ago). Janata Bank, Islami Bank and the other office-PC "
                "sources are not being read. Check that the PC is on, awake and online.")
        await self.alerter.send_text(key, text)     # Telegram only: email is for tenders

    # ---------------------------------------------------------------- source
    async def process_source(self, source: Dict[str, Any], state: Optional[Dict[str, Any]]
                             ) -> Tuple[List[Dict[str, Any]], Dict[str, Any]]:
        if source.get("type") == "bdjobs_json":
            status_code, error, pairs = await self._bdjobs_listings(source)
        elif source.get("type") == "worldbank_json":
            status_code, error, pairs = await self._worldbank_listings(source)
        elif source.get("type") == "alltender":
            status_code, error, pairs = await self._alltender_listings(source)
        elif source.get("type") == "alltender_category":
            status_code, error, pairs = await self._alltender_listings(source)
        elif source.get("type") == "epaper_prothomalo":
            status_code, error, pairs = await self._epaper_listings(source, ProthomAloEpaperCrawler(), "Prothom Alo")
        elif source.get("type") == "epaper_financialexpress":
            status_code, error, pairs = await self._epaper_listings(source, FinancialExpressEpaperCrawler(), "The Financial Express")
        elif source.get("type") == "epaper_bangladeshtoday":
            status_code, error, pairs = await self._epaper_listings(source, BangladeshTodayEpaperCrawler(), "The Bangladesh Today")
        elif source.get("type") == "epaper_protidinerbangladesh":
            status_code, error, pairs = await self._epaper_listings(source, ProtidinerBangladeshEpaperCrawler(), "Protidiner Bangladesh")
        elif source.get("type") == "epaper_dhakatribune":
            status_code, error, pairs = await self._epaper_listings(source, DhakaTribuneEpaperCrawler(), "Dhaka Tribune")
        elif source.get("type") == "epaper_jugantor":
            status_code, error, pairs = await self._epaper_listings(source, JugantorEpaperCrawler(), "Daily Jugantor")
        elif source.get("type") == "epaper_bdpratidin":
            status_code, error, pairs = await self._epaper_listings(source, BdPratidinEpaperCrawler(), "Bangladesh Pratidin")
        elif source.get("type") == "epaper_generic":
            status_code, error, pairs = await self._epaper_listings(
                source, GenericEpaperCrawler(source), source.get("newspaper") or source["id"])
        else:
            status_code, error, pairs = await self._page_listings(source)

        if error:
            logger.warning(f"{source['id']}: {error}", extra={"url": source["url"], "status": status_code})
            return [], self._state_row(source, state, status_code, error, 0)
        listings = [l for l, _ in pairs]
        self.stats["listings"] += len(listings)
        # Aggregators link to full notice pages: their text counts as notice text, not as a tender document
        notice_pages = bool(source.get("notice_pages"))
        max_docs = int(source["max_documents"]) if "max_documents" in source else self.max_docs
        # Notices found on the first successful crawl of a page are the baseline: without a date
        # we cannot tell whether they are new, so they are not treated as recently published.
        # A notice is "new" only if the same page was read successfully, with listings, in the previous run.
        baseline = not (state and state.get("first_ok") and state.get("url") == source["url"]
                        and state.get("ok") and (state.get("listings_found") or 0) > 0)

        candidate_ids = [self._listing_id(org, l) for l, org in pairs]
        known = self.store.known_tenders(candidate_ids)
        docs_budget = max_docs
        tenders: List[Dict[str, Any]] = []
        for (listing, org), tid in zip(pairs, candidate_ids):
            prev = known.get(tid)
            finished = bool(prev) and is_finished(prev, self.now)
            if finished and not (listing.deadline and listing.deadline >= self.now):
                continue        # closed and already stored: nothing to update (a new deadline re-opens it)
            status = self.status_detector.status(f"{listing.title} {listing.row_text}")
            detail_text, doc_text = "", ""
            if prev and prev.get("document_checked") and not finished:
                if notice_pages:
                    detail_text = prev.get("document_text") or ""
                else:
                    doc_text = prev.get("document_text") or ""
                listing.published = listing.published or _to_date(prev.get("published_date"))
                if listing.deadline is None and prev.get("deadline"):
                    listing.deadline = _to_dt(prev["deadline"])
                    listing.deadline_has_time = bool(prev.get("deadline_has_time"))
                if listing.title_is_weak and prev.get("title") and not is_weak_title(prev["title"]):
                    listing.title, listing.title_is_weak = prev["title"], False
                document_checked = True
            elif status == "OPEN" and docs_budget > 0 and self._worth_enriching(listing):
                docs_budget -= 1
                detail_text, doc_text = await self._enrich(listing, source, follow_documents=not notice_pages)
                document_checked = True
            else:
                document_checked = False

            if source.get("country_filter") and not BANGLADESH.search(
                    " ".join([listing.title, listing.row_text, detail_text, doc_text[:4000]])):
                continue

            old_dates = self._only_old_dates(listing)
            tender = self._build(source, org, listing, tid, status, detail_text, doc_text, document_checked,
                                 (baseline and not self._evidently_new(source, state, listing, detail_text, doc_text))
                                 or old_dates)
            if tender:
                tender["_old_dates"] = old_dates
            if tender:
                tenders.append(tender)
        # A newspaper cut off by the time budget keeps what was found, but is not "ok": the next run reads it again.
        cut = "PARTIAL_TIME_BUDGET" if source["id"] in self.partial_sources else None
        return tenders, self._state_row(source, state, status_code, cut, len(listings))

    async def _page_listings(self, source: Dict[str, Any]):
        """Listings from an organization's own tender page; all belong to that organization."""
        page = await self.crawler.fetch_page(source)
        if not page.ok:
            return page.status, page.error, []
        org = source_org(source)
        listings = HtmlNoticeExtractor(page.final_url or source["url"], today=self.today).extract(page.text)
        return page.status, None, [(l, org) for l in listings]

    async def _bdjobs_listings(self, source: Dict[str, Any]):
        """
        Bdjobs.com "Tender/EOI" section (the JSON feed behind bdjobs.com/h/). Each notice is attributed
        to the organization that published it; the Bdjobs notice page is the link.
        """
        # The feed is served with "Cache-Control: max-age=3600": a unique query string asks for the current copy,
        # not one cached up to an hour (NETZ's audit RFP, posted 13:06 on 24 Nov 2026, was found at 13:41).
        url = f"{source['url']}{'&' if '?' in source['url'] else '?'}t={int(time.time())}"
        res = await self.crawler.fetch(url, verify_ssl=source.get("verify_ssl", True), binary=True)
        if not res.ok:
            return res.status, res.error, []
        try:
            data = json.loads(res.content.decode("utf-8-sig"))
        except ValueError as e:
            return res.status, f"INVALID_JSON: {e}", []
        pairs = []
        for company in data if isinstance(data, list) else []:
            name = _clean_name((company.get("CompanyName") or {}).get("En") or "")
            if not name:
                continue
            org = organization_for_name(name)
            published = _to_date(company.get("PublishedOn"))
            deadline = _to_date(company.get("Deadline"))
            for t in company.get("Tenders") or []:
                title = re.sub(r"\s+", " ", (t.get("Titles") or {}).get("En") or "").strip()
                link = (t.get("Link") or "").strip()
                if len(title) < 5 or not link.startswith("http"):
                    continue
                listing = Listing(title=title, row_text=f"{name} {title}", source_url=source["url"], link=link)
                listing.published = published if published and published <= self.today else None
                if deadline:
                    listing.deadline, listing.deadline_has_time = deadline_datetime(deadline, None)
                listing.title_is_weak = is_weak_title(title)
                pairs.append((listing, org))
        return res.status, None, pairs

    WB_SKIP_TYPES = ("contract award", "general procurement notice")

    async def _worldbank_listings(self, source: Dict[str, Any]):
        """
        World Bank procurement notices for Bangladesh projects (search.worldbank.org procnotices API):
        Requests for Expression of Interest (consultancy), Invitations for Bids, RFPs. Contract awards and
        general procurement notices are left out. The full notice text is the row text, so the
        Priority rules see the scope; the implementing agency is named in the title.
        """
        res = await self.crawler.fetch(source["url"], verify_ssl=source.get("verify_ssl", True), binary=True)
        if not res.ok:
            return res.status, res.error, []
        try:
            notices = json.loads(res.content.decode("utf-8-sig")).get("procnotices") or []
        except (ValueError, AttributeError) as e:
            return res.status, f"INVALID_JSON: {e}", []
        org = source_org(source)
        pairs = []
        for n in notices:
            kind = str(n.get("notice_type") or "")
            if kind.lower().startswith(self.WB_SKIP_TYPES) or str(n.get("notice_status") or "Published") != "Published":
                continue
            title = re.sub(r"\s+", " ", str(n.get("bid_description") or "")).strip()
            nid = str(n.get("id") or "")
            if len(title) < 5 or not re.fullmatch(r"[A-Za-z0-9_-]+", nid):
                continue
            agency = re.sub(r"\s+", " ", str(n.get("contact_organization") or "")).strip()
            body = BeautifulSoup(str(n.get("notice_text") or ""), "html.parser").get_text(" ")
            # Drop the procurement-category code lists ("...;Computer audit services;Computer testing services;...")
            # that goods notices carry: they would make an equipment purchase look like audit work.
            body = re.sub(r"(?:[^;.:]{3,90};){3,}[^;.:]{3,90}", " ", body)
            row_text = " | ".join(x for x in (kind, agency, str(n.get("project_name") or ""),
                                               str(n.get("procurement_method_name") or ""),
                                               re.sub(r"\s+", " ", body)[:4000]) if x)
            listing = Listing(title=f"{title} ({agency})" if agency else title, row_text=row_text,
                              source_url=source["url"],
                              link=f"https://projects.worldbank.org/en/projects-operations/procurement-detail/{nid}")
            listing.reference = str(n.get("bid_reference_no") or "") or None
            try:
                published = datetime.strptime(str(n.get("noticedate")), "%d-%b-%Y").date()
                listing.published = published if published <= self.today else None
            except ValueError:
                pass
            deadline = _to_date(n.get("submission_deadline_date"))
            if deadline:
                hhmm = re.fullmatch(r"(\d{1,2}):(\d{2})", str(n.get("submission_deadline_time") or "").strip())
                at = dtime(int(hhmm.group(1)), int(hhmm.group(2))) if hhmm and int(hhmm.group(1)) < 24 else None
                listing.deadline, listing.deadline_has_time = deadline_datetime(deadline, at)
            pairs.append((listing, org))
        return res.status, None, pairs

    async def _alltender_listings(self, source: Dict[str, Any]):
        """Alltender.com (see app/crawler/alltender.py): the account's "My Tenders" list, or the live
        tenders of one sub-category ("type": "alltender_category"). From "My Tenders", government
        tenders are outside the Bank / NGO scope and are left out; from an IT category they are kept
        under IT Services."""
        if source.get("type") == "alltender_category":
            status, error, items = await alltender.fetch_category(int(source["category_id"]))
        else:
            status, error, items = await alltender.fetch_my_tenders()
        if error:
            return status, error, []
        pairs = []
        for item in items:
            sector = alltender.sector(item) or source.get("default_sector")
            if not sector:
                continue
            name = alltender.organization_name(item)
            org = organization_for_name(name)
            if org["organization_id"].startswith("ext_"):
                org = {**org, "sector": sector}
            f = item.fields
            title = f["Name of Work"].rstrip(".")
            row_text = " | ".join(f"{k}: {v}" for k, v in f.items() if k != "For More Details")
            listing = Listing(title=title, row_text=row_text, source_url=source["url"], link=item.link)
            published = parse_first_date(f.get("Published in", ""), self.today)
            if published and published.value <= self.today:
                listing.published = published.value
            closing = parse_first_date(f.get("Closing date", ""), self.today)
            if closing:
                listing.deadline, listing.deadline_has_time = deadline_datetime(closing.value, None)
            pairs.append((listing, org))
        return status, None, pairs

    async def _epaper_listings(self, source: Dict[str, Any], crawler: Any, newspaper: str
                               ) -> Tuple[int, Optional[str], List[Tuple[Listing, Dict[str, Any]]]]:
        """Crawls today's digital e-paper edition and extracts tenders via Gemini Vision."""
        if not config.gemini_api_keys:
            return 0, "GEMINI_API_KEY not set", []
        parser = crawler.parser
        try:
            status, error, items = await asyncio.wait_for(
                crawler.crawl_edition(target_date=self.today),
                timeout=max(30.0, self.deadline_ts - time.monotonic() - 45))
        except asyncio.TimeoutError:
            # Keep the notices from the pages already read instead of losing the whole edition.
            status, error, items = 200, None, [i for i in parser.found if "_page_no" in i]
            if not items:
                return status, f"TIMEOUT_RUN_BUDGET: {parser.pages_read} pages read, no tender in them", []
            self.partial_sources.add(source["id"])
            logger.warning(f"{source['id']}: run time budget reached, keeping {len(items)} notices found so far")
        if error:
            return status, error, []
        # An error (not "no listings") lets the next run retry despite min_interval_hours.
        self.epaper_pages[source["id"]] = {"read": parser.pages_read, "ocr_only": parser.pages_ocr_only,
                                           "failed": parser.pages_failed}
        if parser.pages_read == 0:
            if parser.pages_failed:
                return status, f"GEMINI_FAILED on {parser.pages_failed} pages: {parser.last_error}", []
            return status, "NO_PAGES: no page images found for the edition", []
        pairs = []
        for item in items:
            org_name = item.get("organization") or "Unknown Organization"
            org = organization_for_name(org_name)
            cat = (item.get("category") or "").lower()
            org_type = (item.get("organization_type") or "").lower()
            if "bank" in org_type or "bank" in org_name.lower():
                sector = "BANK"
            elif "ngo" in org_type or "ngo" in org_name.lower() or "charity" in org_name.lower():
                sector = "NGO"
            elif "it" in cat or "software" in cat or "ict" in cat:
                sector = "IT"
            else:
                sector = org["sector"] if org["sector"] in ("BANK", "NGO", "IT") else "NGO"

            if org["organization_id"].startswith("ext_"):
                org = {**org, "sector": sector}

            title = (item.get("title") or "").strip()
            page_no = item.get("_page_no", "")
            page_title = item.get("_page_title", "")
            paper_name = item.get("_newspaper") or newspaper
            row_text = (f"via E-Paper: {paper_name} (Page {page_no} {page_title}) | {org_name} | "
                        f"{item.get('details', '')} | {item.get('contact', '')}")
            link = item.get("_page_url") or source["url"]
            doc_url = item.get("_image_url")
            listing = Listing(
                title=title,
                row_text=row_text,
                source_url=source["url"],
                link=link,
                document_url=doc_url,
                reference=item.get("ref_no")
            )
            if item.get("_ocr"):
                listing.extra["ocr"] = "request" if item.get("_request") else "plain"
                if item.get("_request"):
                    listing.title = f"{title} (scan of {paper_name}, page {page_no}: open the page to check)"
            if item.get("publication_date"):
                p_date = parse_first_date(item["publication_date"], self.today)
                # an older date is a misread year ("2023") or a memo date: a notice in today's paper is new
                if p_date and self.today - timedelta(days=30) <= p_date.value <= self.today:
                    listing.published = p_date.value
            if not listing.published:
                listing.published = self.today
            if item.get("deadline"):
                info = extract_dates(item["deadline"], self.today)
                if info.deadline:
                    listing.deadline, listing.deadline_has_time = info.deadline, info.deadline_has_time
                else:
                    d_date = parse_first_date(item["deadline"], self.today)
                    if d_date:
                        listing.deadline, listing.deadline_has_time = deadline_datetime(d_date.value, None)
            pairs.append((listing, org))
        return status, None, pairs


    def _only_old_dates(self, listing: Listing) -> bool:

        """The listing shows dates, all older than the recent window: it is evidently not a new notice."""
        if listing.published or listing.deadline:
            return False
        dates = [f.value for f in find_dates(f"{listing.title} {listing.row_text}", self.today)]
        cutoff = self.today - timedelta(days=config.recent_publication_days)
        return bool(dates) and all(d < cutoff for d in dates)

    def _evidently_new(self, source: Dict[str, Any], state: Optional[Dict[str, Any]], listing: Listing,
                       detail_text: str, doc_text: str) -> bool:
        """The notice itself shows that it is new, although the last read of this source failed or was empty.
        Without this, everything found after a failed read was "baseline" and never alerted: BTCL's VAT & Tax EOI
        (Jugantor, 15 Dec 2026) was stored silently, as was every newspaper notice after a bad day."""
        if source.get("type", "").startswith("epaper_"):
            return True                                   # only today's edition is read
        info = extract_dates("\n".join(t for t in (detail_text, doc_text) if t), self.today)
        published = listing.published or info.published
        if published:
            return published >= self.today - timedelta(days=config.recent_publication_days)
        deadline = listing.deadline or info.deadline
        return bool(state and state.get("first_ok") and state.get("url") == source["url"]
                    and deadline and deadline >= self.now)

    def _worth_enriching(self, listing: Listing) -> bool:
        """Only potentially active notices are worth downloading."""
        if listing.deadline is not None:
            return listing.deadline >= self.now
        if listing.published is not None:
            return listing.published >= self.today - timedelta(days=45)
        return True

    async def _enrich(self, listing: Listing, source: Dict[str, Any], follow_documents: bool = True) -> Tuple[str, str]:
        """Text of the notice detail page and of the tender document, if any."""
        verify = source.get("verify_ssl", True)
        detail_text, doc_text = "", ""
        if listing.link and not is_document_url(listing.link):
            page = await self.crawler.fetch(listing.link, verify_ssl=verify)
            if page.ok and "html" in (page.content_type or "html"):
                detail_text = clean_html_text(page.text, max_chars=8000)
                if not listing.document_url and follow_documents:
                    docs = page_document_links(page.text, page.final_url or listing.link)
                    listing.document_url = docs[0] if docs else None
        if listing.document_url and is_readable_document(listing.document_url):
            doc = await self.crawler.fetch(listing.document_url, verify_ssl=verify, binary=True)
            if doc.ok:
                doc_text = extract_document_text(doc.content, listing.document_url, doc.content_type,
                                                 max_chars=self.doc_chars)
                if doc_text:
                    self.stats["documents_read"] += 1
        return detail_text, doc_text

    # ----------------------------------------------------------------- build
    @staticmethod
    def _listing_id(org: Dict[str, Any], listing: Listing) -> str:
        return tender_id(org["organization_id"], listing.title, listing.deadline, listing.document_url, listing.link)

    def _build(self, source, org, listing: Listing, tid: str, status: str, detail_text: str,
               doc_text: str, document_checked: bool, baseline: bool) -> Optional[Dict[str, Any]]:
        extra_text = "\n".join(t for t in (detail_text, doc_text) if t)
        weak_title_text = ""
        if extra_text:
            info = extract_dates(extra_text, self.today)
            if listing.deadline is None and info.deadline:
                listing.deadline, listing.deadline_has_time = info.deadline, info.deadline_has_time
            # Premier Bank's IFRS 9 RFP (14 Dec 2026) cites a circular "dated 23 January 2025": taken as the
            # publication date, it made the tender look expired and no alert was sent.
            if (listing.published is None and info.published
                    and info.published >= self.today - timedelta(days=STALE_TEXT_DATE_DAYS)):
                listing.published = info.published
            weak_title_text = extra_text[:WEAK_TITLE_TEXT] if listing.title_is_weak else ""
            if listing.title_is_weak:
                better = derive_title(detail_text) or derive_title(doc_text)
                if better:
                    # a memo number used as the title becomes the reference ("SBPLC/EED/ED/Godown/2026/140")
                    if not listing.reference and re.search(r"\d", listing.title) and len(listing.title.split()) <= 3:
                        listing.reference = listing.title
                    listing.title, listing.title_is_weak = better, False

        if listing.deadline and listing.deadline < self.now - timedelta(days=STORE_EXPIRED_DAYS):
            return None  # long expired: not worth storing

        description = _excerpt(detail_text, listing.title) or _excerpt(doc_text, listing.title)
        rel = self.classifier.classify(
            listing.title,
            description="\n".join([listing.row_text, detail_text[:3000], weak_title_text]),
            document_text=doc_text,
        )
        # IT subject and IT Priority are read from the title and listing line only: notice pages are full
        # of submission boilerplate ("apply through the tender web portal", "visit our website").
        it = self.it_classifier.classify(
            listing.title, f"{listing.row_text}\n{weak_title_text}", it_source=bool(source.get("it_source")) or org["sector"] == "IT")
        # Text scanned from a whole newspaper page mixes several notices and news: it is Priority only when it asks
        # for a service (epaper_ocr.service_request), and never IT Priority.
        scan = listing.extra.get("ocr")
        is_priority, it_priority = rel.is_priority and scan != "plain", it.is_priority and not scan
        now_utc = datetime.now(timezone.utc)
        tender = {
            "id": tid,
            "sector": org["sector"],
            "organization_id": org["organization_id"],
            "organization_name": org["name"],
            "organization_type": org.get("type"),
            "is_target_bank": org["is_target_bank"],
            "title": listing.title[:500],
            "title_is_weak": listing.title_is_weak,
            "description": description,
            "reference_number": listing.reference,
            "published_date": listing.published,
            "deadline": listing.deadline,
            "deadline_has_time": listing.deadline_has_time,
            "status": status,
            "is_priority": is_priority,
            "is_ifrs9": rel.is_ifrs9,
            "categories": rel.categories,
            "matched_keywords": rel.matched_keywords,
            "is_it": it.is_it,
            "it_priority": it_priority,
            "it_categories": it.categories,
            "it_partners": it.partners,
            "source_id": source["id"],
            "source_url": source.get("public_url") or source["url"],
            "notice_url": listing.link,
            "document_url": listing.document_url,
            "document_text": ((detail_text if source.get("notice_pages") else doc_text) or doc_text
                              or detail_text)[:DOC_TEXT_KEEP] or None,
            "document_checked": document_checked,
            "is_baseline": baseline,
            "first_seen": now_utc,
            "last_seen": now_utc,
            "members_only": bool(source.get("members_only")),
            # An IT alert needs the title itself to be about IT work: notice texts mention systems and consultants a lot
            "_it_alert": it_priority and self.it_classifier.classify(listing.title).is_priority,
            "_aggregator": bool(source.get("notice_pages") or source.get("aggregator")),
        }
        return tender

    def _drop_stored_twins(self, tenders: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        """dedupe() keeps the official copy of a notice within one run. Aggregator sources (Bdjobs,
        Alltender) and official pages are not always read in the same run, so the stored tenders are
        checked too: an aggregator copy of a stored official notice is dropped (and deleted if stored),
        and a stored aggregator copy of a notice now found on the official page is deleted."""
        if not tenders:
            return tenders
        try:
            stored = self.store.open_tenders_for_orgs({t["organization_id"] for t in tenders})
        except Exception as e:  # noqa: BLE001 - duplicate cleanup must never stop a run
            logger.warning(f"Duplicate check against stored tenders skipped: {e}")
            return tenders
        aggregators = {s["id"] for s in config.sources if s.get("aggregator") or s.get("notice_pages")}
        run_ids = {t["id"] for t in tenders}
        for row in stored:
            row["deadline"] = _to_dt(row["deadline"]).astimezone(DHAKA_TZ)
        official = [r for r in stored if r["source_id"] not in aggregators and r["id"] not in run_ids]
        copies = [r for r in stored if r["source_id"] in aggregators]
        keep, delete = [], set()
        for t in tenders:
            if t.get("_aggregator"):
                if any(same_notice(t, r) for r in official):
                    delete.add(t["id"])
                    continue
            else:
                delete |= {r["id"] for r in copies if same_notice(t, r)}
            keep.append(t)
        delete -= {t["id"] for t in keep}
        stored_ids = {r["id"] for r in stored}
        if delete & stored_ids:
            self.store.delete_tenders(delete & stored_ids)
            logger.info(f"Removed {len(delete & stored_ids)} aggregator copies of official notices")
        return keep

    def _too_soon(self, source: Dict[str, Any], state: Optional[Dict[str, Any]]) -> bool:
        """Sources with "min_interval_hours" are read at most that often (after a successful read)."""
        hours = source.get("min_interval_hours")
        last = _to_dt(state.get("last_ok")) if state and state.get("ok") else None
        return bool(hours and last and datetime.now(timezone.utc) - last < timedelta(hours=float(hours)))

    def _state_row(self, source, state, http_status, error, listings_found) -> Dict[str, Any]:
        org = source_org(source)
        now_iso = datetime.now(timezone.utc).isoformat()
        prev = state or {}
        ok = error is None
        return {
            "source_id": source["id"],
            "organization_id": org["organization_id"],
            "organization_name": org["name"],
            "sector": org["sector"],
            "is_target_bank": org["is_target_bank"],
            "url": source["url"],
            "last_checked": now_iso if error != "SKIPPED_TIME_BUDGET" else prev.get("last_checked"),
            "first_ok": (prev.get("first_ok") if prev.get("url") == source["url"] else None) or (now_iso if ok else None),
            "last_ok": now_iso if ok else prev.get("last_ok"),
            "ok": ok,
            "http_status": http_status,
            "error": error,
            "listings_found": listings_found,
            "consecutive_failures": 0 if ok else int(prev.get("consecutive_failures") or 0) + 1,
        }

    @staticmethod
    def _row(t: Dict[str, Any]) -> Dict[str, Any]:
        row = {k: v for k, v in t.items() if not k.startswith("_") and k != "title_is_weak"}
        for k in ("published_date", "deadline", "first_seen", "last_seen"):
            if isinstance(row.get(k), (date, datetime)):
                row[k] = row[k].isoformat()
        return row


def _to_date(value) -> Optional[date]:
    if not value:
        return None
    return value if isinstance(value, date) else date.fromisoformat(str(value)[:10])


def _to_dt(value) -> Optional[datetime]:
    if not value:
        return None
    if isinstance(value, datetime):
        return value
    return datetime.fromisoformat(str(value).replace("Z", "+00:00"))
