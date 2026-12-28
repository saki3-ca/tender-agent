"""Alerts must match what ACNABIN bids for (its proposal tracker, May-December 2026)."""

import asyncio
from datetime import datetime, timedelta

import pytest

from app.classification.relevance import ItClassifier, RelevanceClassifier
from app.db.supabase import Store
from app.parsers.date_cleaner import DHAKA_TZ
from app.pipeline import Monitor
from app.utils.config import config

NOW = datetime(2026, 12, 28, 11, 0, tzinfo=DHAKA_TZ)
SOLAR = ("Design, Supply, Installation, Testing & Commissioning of 20kWp/20kW On-Grid-Connected Hybrid Rooftop Solar PV System "
         "With 16.1kWh LifePO4 Battery Energy Storage System (BESS) & Net Metering at Upazila Parishad Complex Building")


@pytest.mark.parametrize("title", [
    SOLAR,
    "Supply & installation of 1250 kVA substation & related service cable",
    "Design, Supply, Installation, Testing and Commissioning of 33 kV GIS Switching Substation",
    "Design, Supply, Installation, Testing and Commissioning of the Vehicle and Container Recognition System (VCRS)",
])
def test_engineering_work_is_not_it_work(title):
    assert not ItClassifier().classify(title).is_priority
    assert not RelevanceClassifier().classify(title).is_priority


@pytest.mark.parametrize("title", [
    "Procurement and Implementation of Core Banking System (CBS)",
    "Vulnerability Assessment & Penetration Testing (VAPT) services",
    "Enterprise Resource Planning (ERP) software solution",
    "Procurement and Implementation of an Integrated Human Resource Information System (HRIS)",
])
def test_software_and_security_work_still_is(title):
    assert ItClassifier().classify(title).is_priority


def test_small_print_does_not_make_a_supply_tender_priority():
    rc = RelevanceClassifier()
    text = "GIZ supports German development policy. Bidders follow the SOP and submit an audit report. External audit applies."
    assert not rc.classify("10074768_Supply of Waste Collection Van", text).is_priority
    assert rc.classify("Audit of the Solar Home System Project", text).is_priority      # the title names the service
    assert not rc.classify("Call for Proposals for Market Research", "See our SOP and policy development work").is_priority


@pytest.mark.parametrize("title", [
    "Audit MISEREOR Funded Projects", "Tax Services", "VAT opinion related services", "Cash Incentive Audit FY 2027-2028",
    "Business Valuation", "Updating Internal Policies and Guidelines", "ESG-related works", "Performance Audit",
    "CONSULTANCY ON CAPITAL MARKET READINESS", "Income tax & advisory service", "National Consultant- VAT Recovery Consultant",
    "Letter of Invitation for Consultancy Service for the Evaluation of BRAC's Career Hub",
    "Consultancy Service for Assessing the Outcomes, Sustainability and Drivers of Reintegration of Returnee Migrants",
    "Request for proposals: integration of CFQS into Government systems and ensure technical and financial sustainability",
])
def test_services_in_the_proposal_tracker_are_priority(title):
    assert RelevanceClassifier().classify(title).is_priority


class LiveStore(Store):
    """A connected store: tenders already stored, and the alerts sent so far (None = cannot be read)."""
    is_connected = True

    def __init__(self, first_seen, alerts, baseline=False):
        super().__init__()
        self.client, self.alerts, self.first_seen, self.baseline = None, alerts, first_seen, baseline

    def known_tenders(self, ids):
        found = {i: {"id": i, "first_seen": self.first_seen.isoformat(), "is_baseline": self.baseline} for i in ids}
        self._local["tenders"].update({i: dict(r) for i, r in found.items() if i not in self._local["tenders"]})
        return found

    def alerted_keys(self, keys):
        return self.alerts


def _run(store, monkeypatch, deadline="10/01/2027"):
    from tests.test_pipeline import StubCrawler
    monkeypatch.setenv("TELEGRAM_RUN_UPDATES", "0")
    source = next(s for s in config.sources if s["organization_id"] == "bank_13_city")
    page = ("<table><tr><th>SL</th><th>Title</th><th>Publish Date</th><th>Closing Date</th></tr><tr><td>1</td>"
            f"<td>Appointment of External Auditor</td><td>20/12/2026</td><td>{deadline}</td></tr></table>")
    m = Monitor(store, now=NOW)
    m.crawler, sent = StubCrawler({source["url"]: page}), []

    async def send(t):
        sent.append(t)
        return True
    m.alerter.send_new_priority = send
    asyncio.run(m.run([source["id"]]))
    assert len(m.results) == 1 and m.results[0]["is_priority"]
    return sent


def test_tender_recognised_late_is_alerted_once(monkeypatch):
    week_ago = NOW - timedelta(days=7)
    sent = _run(LiveStore(week_ago, set()), monkeypatch)
    assert len(sent) == 1
    done = {f"priority_{sent[0]['id']}"}
    assert _run(LiveStore(week_ago, done), monkeypatch) == []                             # already alerted
    assert _run(LiveStore(week_ago, None), monkeypatch) == []                             # alerts unreadable: do not risk repeats
    assert _run(LiveStore(NOW - timedelta(days=40), set()), monkeypatch) == []               # found long ago
    assert _run(LiveStore(week_ago, set(), baseline=True), monkeypatch) == []


def test_it_only_email_is_not_called_acnabin_priority():
    from app.alerts.email import format_subject
    t = {"organization_name": "ONE Bank", "is_priority": False, "is_ifrs9": False}
    assert format_subject([t]) == "1 new IT tender: ONE Bank"
    assert "ACNABIN priority" in format_subject([{**t, "is_priority": True}, t])


class FakeTable:
    """Records what is asked of the database: columns read, ids, and how writes are returned."""

    def __init__(self, rows, log):
        self.rows, self.log = rows, log

    def select(self, cols):
        self.cols = cols
        return self

    def in_(self, _, ids):
        self.ids = ids
        return self

    def upsert(self, rows, returning="representation"):
        self.cols, self.ids = f"upsert:{returning}", []
        return self

    def execute(self):
        self.log.append((self.cols, list(self.ids)))
        from types import SimpleNamespace
        return SimpleNamespace(data=[self.rows[i] for i in self.ids if i in self.rows])


def test_long_document_text_is_read_once_and_only_for_open_tenders():
    from types import SimpleNamespace
    now = datetime.now(DHAKA_TZ)
    row = {"title": "Audit", "published_date": None, "document_checked": True, "document_text": "text",
           "first_seen": now.isoformat(), "is_baseline": False}
    rows = {"open": {**row, "id": "open", "deadline": (now + timedelta(days=5)).isoformat()},
            "closed": {**row, "id": "closed", "deadline": (now - timedelta(days=5)).isoformat()}}
    log = []
    store = Store()
    store.client = SimpleNamespace(table=lambda name: FakeTable(rows, log))
    for _ in range(2):
        known = store.known_tenders(["open", "closed"])
    assert known["open"]["document_text"] == "text" and known["closed"]["document_text"] is None
    assert [ids for cols, ids in log if "document_text" in cols] == [["open"]]
    assert len(log) == 2
    store.save_tenders([{"id": "open", "title": "Audit"}], ["open"])
    assert log[-1][0] == "upsert:minimal"


def test_blocked_database_is_recognised():
    from types import SimpleNamespace

    class Blocked(Exception):
        code = 402

    def table(_):
        raise Blocked("exceed_egress_quota")
    store = Store()
    assert store.blocked_reason() is None
    store.client = SimpleNamespace(table=table)
    assert "exceed_egress_quota" in store.blocked_reason()
