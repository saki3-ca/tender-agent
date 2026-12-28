"""
Storage for the tender monitor.

With SUPABASE_URL and SUPABASE_SERVICE_ROLE_KEY set, data is written to Supabase
(tables: tenders, source_status, runs, alerts). Without credentials the monitor still
runs and writes its results to data/local_run.json for review.
"""

import json
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional

import httpx

from app.utils.config import BASE_DIR, config
from app.utils.logging import logger

try:
    from supabase import create_client
except ImportError:  # pragma: no cover
    create_client = None

TENDER_COLUMNS = {
    "id", "sector", "organization_id", "organization_name", "organization_type", "is_target_bank",
    "title", "description", "reference_number", "published_date", "deadline", "deadline_has_time",
    "status", "is_priority", "is_ifrs9", "categories", "matched_keywords", "source_id", "source_url",
    "notice_url", "document_url", "document_text", "document_checked", "is_baseline", "first_seen", "last_seen",
    "members_only", "is_it", "it_priority", "it_categories", "it_partners",
}
# Set once when a tender is first discovered, never overwritten afterwards
INSERT_ONLY_COLUMNS = {"first_seen"}


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _chunks(items: List[Any], size: int) -> Iterable[List[Any]]:
    for i in range(0, len(items), size):
        yield items[i:i + size]


def _execute(query: Any, attempts: int = 3) -> Any:
    """Run a Supabase query, retrying network timeouts/drops (slow office internet). Only for idempotent
    queries (selects and upserts): a retried upsert writes the same rows again."""
    for attempt in range(1, attempts + 1):
        try:
            return query.execute()
        except (httpx.TimeoutException, httpx.NetworkError, httpx.RemoteProtocolError) as e:
            if attempt == attempts:
                raise
            logger.warning(f"Supabase request failed ({e!r}); retry {attempt}/{attempts - 1}")
            time.sleep(5 * attempt)


def is_finished(row: Dict[str, Any], now: Optional[datetime] = None) -> bool:
    """A stored tender that cannot be open any more: deadline passed, or no deadline and older than 45 days."""
    now = now or datetime.now(timezone.utc)
    if row.get("deadline"):
        return _parse(row["deadline"]) < now
    started = row.get("published_date") or row.get("first_seen")
    return bool(started) and _parse(started) < now - timedelta(days=45)


def _parse(value: Any) -> datetime:
    dt = value if isinstance(value, datetime) else datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


class Store:
    def __init__(self):
        self.client = None
        self._known: Dict[str, Dict[str, Any]] = {}     # stored tenders already read in this run
        if config.supabase_url and config.supabase_service_role_key and create_client:
            try:
                self.client = create_client(config.supabase_url, config.supabase_service_role_key)
            except Exception as e:
                logger.warning(f"Could not connect to Supabase; using local file output: {e}")
        # Local fallback state
        self._local: Dict[str, Any] = {"tenders": {}, "source_status": {}, "runs": []}

    @property
    def is_connected(self) -> bool:
        return self.client is not None

    def blocked_reason(self) -> Optional[str]:
        """Why Supabase refuses every request (HTTP 402: plan limit used up), or None when it is usable."""
        if not self.client:
            return None
        try:
            self.client.table("runs").select("id").limit(1).execute()
        except Exception as e:  # noqa: BLE001 - other errors are handled where the data is needed
            if str(getattr(e, "code", "")) == "402" or "exceed_" in str(e):
                return str(e)
        return None

    # ------------------------------------------------------------------ tenders
    def known_tenders(self, ids: List[str]) -> Dict[str, Dict[str, Any]]:
        """Existing rows for these ids (to keep first_seen and reuse document results)."""
        if not ids:
            return {}
        if not self.client:
            return {i: self._local["tenders"][i] for i in ids if i in self._local["tenders"]}
        # Read once per run, and the (long) document text only for tenders that can still be open: reading the text
        # of every listed tender twice per run used up the database's monthly data allowance (28 Dec 2026).
        for chunk in _chunks(sorted(set(ids) - set(self._known)), 150):
            res = _execute(self.client.table("tenders").select(
                "id,title,published_date,deadline,deadline_has_time,document_checked,first_seen,is_baseline"
            ).in_("id", chunk))
            rows = {row["id"]: {**row, "document_text": None} for row in res.data or []}
            with_text = sorted(i for i, row in rows.items() if row.get("document_checked") and not is_finished(row))
            for part in _chunks(with_text, 150):
                texts = _execute(self.client.table("tenders").select("id,document_text").in_("id", part))
                for row in texts.data or []:
                    rows[row["id"]]["document_text"] = row.get("document_text")
            self._known.update(rows)
        return {i: self._known[i] for i in set(ids) if i in self._known}

    def open_tenders_for_orgs(self, org_ids: Iterable[str]) -> List[Dict[str, Any]]:
        """Stored tenders of these organizations whose deadline has not long passed (for duplicate checks)."""
        if not self.client:
            return []
        since = (datetime.now(timezone.utc) - timedelta(days=1)).isoformat()
        rows: List[Dict[str, Any]] = []
        for chunk in _chunks(sorted(set(org_ids)), 100):
            res = self.client.table("tenders").select("id,organization_id,title,deadline,source_id")                 .in_("organization_id", chunk).gte("deadline", since).execute()
            rows += res.data or []
        return rows

    def delete_tenders(self, ids: Iterable[str]) -> None:
        if not self.client:
            for i in ids:
                self._local["tenders"].pop(i, None)
            return
        for chunk in _chunks(sorted(set(ids)), 100):
            self.client.table("tenders").delete().in_("id", chunk).execute()

    def save_tenders(self, tenders: List[Dict[str, Any]], known_ids: Iterable[str]) -> None:
        known = set(known_ids)
        rows = [{k: v for k, v in t.items() if k in TENDER_COLUMNS} for t in tenders]
        new_rows = [r for r in rows if r["id"] not in known]
        existing_rows = [{k: v for k, v in r.items() if k not in INSERT_ONLY_COLUMNS} for r in rows if r["id"] in known]
        if not self.client:
            for r in new_rows:
                self._local["tenders"][r["id"]] = r
            for r in existing_rows:
                self._local["tenders"][r["id"]].update(r)
            return
        for batch in (new_rows, existing_rows):
            for chunk in _chunks(batch, 200):
                _execute(self.client.table("tenders").upsert(chunk, returning="minimal"))

    # ----------------------------------------------------------- admin sources
    def admin_sources(self) -> List[Dict[str, Any]]:
        """Sources added or corrected on the dashboard's Admin page."""
        if not self.client:
            return []
        try:
            return self.client.table("admin_sources").select("*").execute().data or []
        except Exception as e:
            logger.warning(f"Could not read admin_sources (run the latest migration?): {e}")
            return []

    # ----------------------------------------------------------- source status
    def source_states(self) -> Dict[str, Dict[str, Any]]:
        if not self.client:
            return dict(self._local["source_status"])
        try:
            res = self.client.table("source_status").select("*").execute()
            return {r["source_id"]: r for r in res.data or []}
        except Exception as e:
            logger.warning(f"Could not read source_status: {e}")
            return {}

    def save_source_states(self, rows: List[Dict[str, Any]]) -> None:
        if not self.client:
            for r in rows:
                self._local["source_status"][r["source_id"]] = r
            return
        for chunk in _chunks(rows, 200):
            _execute(self.client.table("source_status").upsert(chunk, returning="minimal"))

    # -------------------------------------------------------------------- runs
    def delete_source_states(self, source_ids: List[str]) -> None:
        if not self.client:
            for sid in source_ids:
                self._local["source_status"].pop(sid, None)
            return
        try:
            for chunk in _chunks(list(source_ids), 100):
                self.client.table("source_status").delete().in_("source_id", chunk).execute()
        except Exception as e:  # noqa: BLE001
            logger.warning(f"Could not remove stale source_status rows: {e}")

    def last_run_start(self, run_type: str) -> Optional[str]:
        """start_time of the latest run of this type (e.g. 'office_pc'), or None if there never was one."""
        if not self.client:
            return None
        try:
            res = (self.client.table("runs").select("start_time").eq("run_type", run_type)
                   .order("start_time", desc=True).limit(1).execute())
            return res.data[0]["start_time"] if res.data else None
        except Exception as e:  # noqa: BLE001
            logger.warning(f"Could not read the last {run_type} run: {e}")
            return None

    def run_started(self, run_type: str = "monitor") -> Optional[int]:
        if not self.client:
            return None
        try:
            res = self.client.table("runs").insert(
                {"run_type": run_type, "start_time": _now(), "status": "RUNNING"}).execute()
            return res.data[0]["id"] if res.data else None
        except Exception as e:
            logger.warning(f"Could not record run start: {e}")
            return None

    def run_finished(self, run_id: Optional[int], status: str, stats: Dict[str, Any],
                     error_summary: Optional[str] = None) -> None:
        payload = {
            "end_time": _now(),
            "status": status,
            "duration_seconds": stats.get("duration_seconds"),
            "sources_checked": stats.get("sources_ok", 0),
            "sources_failed": stats.get("sources_failed", 0),
            "documents_fetched": stats.get("documents_read", 0),
            "new_candidates": stats.get("new_tenders", 0),
            "alerts_sent": stats.get("alerts_sent", 0),
            "error_summary": error_summary,
        }
        if not self.client or run_id is None:
            self._local["runs"].append(payload)
            return
        try:
            self.client.table("runs").update(payload).eq("id", run_id).execute()
        except Exception as e:
            logger.warning(f"Could not record run end: {e}")

    # ------------------------------------------------------------------ alerts
    def alert_sent(self, dedupe_key: str) -> bool:
        if not self.client:
            return False
        try:
            res = self.client.table("alerts").select("id").eq("dedupe_key", dedupe_key).limit(1).execute()
            return bool(res.data)
        except Exception:
            return False

    def alerted_keys(self, keys: Iterable[str]) -> Optional[set]:
        """Which of these alerts were already sent; None when that cannot be read."""
        if not self.client:
            return set()
        try:
            found = set()
            for chunk in _chunks(sorted(set(keys)), 100):
                rows = self.client.table("alerts").select("dedupe_key").in_("dedupe_key", chunk).execute().data or []
                found |= {r["dedupe_key"] for r in rows}
            return found
        except Exception as e:  # noqa: BLE001
            logger.warning(f"Could not read earlier alerts: {e}")
            return None

    def recent_alert_texts(self, since: datetime) -> List[Dict[str, Any]]:
        """Telegram tender alerts sent since then ({"text", "sent_at"}), to recognise a re-posted tender."""
        if not self.client:
            return []
        try:
            rows = (self.client.table("alerts").select("text:payload->>text,sent_at").eq("channel", "telegram")
                    .gte("sent_at", since.isoformat()).order("sent_at", desc=True).limit(1000).execute().data) or []
            return [{"text": r.get("text") or "", "sent_at": r["sent_at"]} for r in rows]
        except Exception as e:
            logger.warning(f"Could not read earlier alerts: {e}")
            return []

    def record_alert(self, dedupe_key: str, payload: Dict[str, Any], status: str, channel: str = "telegram") -> None:
        if not self.client:
            return
        try:
            self.client.table("alerts").insert({
                "alert_type": "NEW_PRIORITY", "channel": channel, "dedupe_key": dedupe_key,
                "payload": payload, "status": status,
            }).execute()
        except Exception as e:
            logger.warning(f"Could not record alert: {e}")

    # ------------------------------------------------------------------- local
    def write_local_snapshot(self, path: Optional[Path] = None) -> Path:
        path = path or (BASE_DIR / "data" / "local_run.json")
        path.parent.mkdir(parents=True, exist_ok=True)
        with open(path, "w", encoding="utf-8") as f:
            json.dump(self._local, f, ensure_ascii=False, indent=2, default=str)
        return path
