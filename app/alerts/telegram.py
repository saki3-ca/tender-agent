"""
Telegram alert for newly discovered, active Priority tenders.
Sent once per tender (deduplicated through the alerts table). Does nothing if
TELEGRAM_BOT_TOKEN / TELEGRAM_CHAT_ID are not configured.
"""

import html
import re
from typing import Any, Dict, List, Optional

import httpx

from app.utils.config import config
from app.utils.logging import logger


def _fmt_deadline(t: Dict[str, Any]) -> str:
    d = t.get("deadline")
    if not d:
        return "Not stated"
    return d.strftime("%d %b %Y %H:%M") if t.get("deadline_has_time") else d.strftime("%d %b %Y")


def format_message(t: Dict[str, Any]) -> str:
    lines = [
        ("<b>New ACNABIN priority tender</b>" if t.get("is_priority") else "<b>New IT priority tender</b>") + (" — IFRS 9 / ECL" if t.get("is_ifrs9") else ""),
        f"<b>{html.escape(t['organization_name'])}</b>",
        html.escape(t["title"]),
        f"Relevance: {html.escape(', '.join((t.get('categories') or []) + (t.get('it_categories') or [])))}",
        f"Published: {t['published_date'].strftime('%d %b %Y') if t.get('published_date') else 'Not stated'}",
        f"Deadline: {_fmt_deadline(t)}",
        f"Source: {html.escape(t.get('document_url') or t.get('notice_url') or t['source_url'])}",
    ]
    if config.dashboard_base_url:
        page = "it" if not t.get("is_priority") else "bank" if t["sector"] == "BANK" else "ngo"
        lines.append(f"Dashboard: {config.dashboard_base_url}/{page}.html?tab=priority")
    return "\n".join(lines)


def _safe(e: Exception) -> str:
    """Error text without the bot token (httpx errors include the request URL, which contains it)."""
    text = f"{type(e).__name__}: {e}"
    token = config.telegram_bot_token
    return text.replace(token, "***") if token else text


def _key(text: str) -> str:
    return re.sub(r"[\W_]+", " ", html.unescape(re.sub(r"</?b>", "", text or ""))).strip().casefold()


def earlier_alert(t: Dict[str, Any], sent: List[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    """The earlier alert ({"text", "sent_at"}) for the same tender with the same deadline, else None: job sites post
    a notice again under a new number, and the World Bank and BPPA list the same one. A re-post with another deadline
    is news and is not matched. A short title ("Vendor Enlistment Circular") must also have the same organization."""
    title, org = _key(t["title"]), _key(t["organization_name"])
    for alert in sent:
        lines = alert["text"].split("\n")
        if len(lines) < 4 or "priority tender" not in lines[0]:
            continue
        old = _key(lines[2])
        same_title = title == old or (min(len(title), len(old)) >= 60 and (title.startswith(old) or old.startswith(title)))
        deadline = next((l[10:21] for l in lines if l.startswith("Deadline: ")), "")
        if same_title and (len(title) >= 40 or org == _key(lines[1])) and deadline == _fmt_deadline(t)[:11]:
            return alert
    return None


class TelegramAlerter:
    def __init__(self, store):
        self.store = store
        # A run without the live database (--local, tests) must not send: nothing would record what was sent
        self.enabled = bool(getattr(store, "is_connected", True)
                            and config.settings.get("alerts", {}).get("enabled", True)
                            and config.telegram_bot_token and config.telegram_chat_id)

    async def send_text(self, dedupe_key: str, text: str) -> bool:
        """A plain message (e.g. 'office PC stopped'), sent once per dedupe_key."""
        if not self.enabled or self.store.alert_sent(dedupe_key):
            return False
        try:
            async with httpx.AsyncClient(timeout=15.0) as client:
                resp = await client.post(f"https://api.telegram.org/bot{config.telegram_bot_token}/sendMessage",
                                         json={"chat_id": config.telegram_status_chat_id, "text": text})
                resp.raise_for_status()
            self.store.record_alert(dedupe_key, {"text": text}, "SENT")
            return True
        except Exception as e:  # noqa: BLE001
            logger.warning(f"Telegram message failed: {_safe(e)}")
            return False

    async def send_status(self, text: str) -> bool:
        """Run report: sent every time (no dedupe, not recorded in the alerts table)."""
        if not self.enabled:
            return False
        try:
            async with httpx.AsyncClient(timeout=15.0) as client:
                resp = await client.post(f"https://api.telegram.org/bot{config.telegram_bot_token}/sendMessage",
                                         json={"chat_id": config.telegram_status_chat_id, "text": text,
                                               "disable_web_page_preview": True})
                resp.raise_for_status()
            return True
        except Exception as e:  # noqa: BLE001
            logger.warning(f"Telegram run report failed: {_safe(e)}")
            return False

    async def send_new_priority(self, tender: Dict[str, Any]) -> bool:
        if not self.enabled:
            return False
        key = f"priority_{tender['id']}"
        if self.store.alert_sent(key):
            return False
        text = format_message(tender)
        try:
            async with httpx.AsyncClient(timeout=15.0) as client:
                resp = await client.post(
                    f"https://api.telegram.org/bot{config.telegram_bot_token}/sendMessage",
                    json={"chat_id": config.telegram_chat_id, "text": text, "parse_mode": "HTML",
                          "disable_web_page_preview": True},
                )
                resp.raise_for_status()
            self.store.record_alert(key, {"text": text}, "SENT")
            return True
        except Exception as e:
            logger.warning(f"Telegram alert failed: {_safe(e)}")
            return False
