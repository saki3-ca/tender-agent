"""Tenders that other teams logged first in December 2026 although the agent had read (or could have read) them."""

from datetime import date, datetime, timedelta

import pytest

from app.classification.relevance import ItClassifier, RelevanceClassifier
from app.parsers.date_cleaner import DHAKA_TZ, extract_dates
from app.parsers.html_parser import Listing, is_weak_title
from app.pipeline import Monitor, derive_title
from app.utils.config import config

TODAY = date(2026, 12, 14)
PREMIER = ("Standard Request for Proposal (RFP)\nFor\nSelection of Consulting Firm for IFRS 9 Financial Instruments\n"
           "Implementation, ECL Model Development, Validation and\nRegulatory Compliance under Bangladesh Bank Guidelines\n"
           "The Premier Bank PLC.\nin compliance with:\n• BRPD Circular Letter No. 03 dated 23 January 2025\n"
           "• BRPD Circular No. 06 dated 08 March 2026\n")
HRIS = ("Head Office, Dhaka\n\nREQUEST FOR PROPOSAL (RFP)\n\nProcurement, Implementation, Customization, Integration,\n"
        "Training and Support of an Integrated Human Resource Information\nSystem (HRIS)\n\nRFP Reference: Premier/HRD/2026/7778\n")
VAPT = ("Tender Notice\nFacility Management Division, Head Office, Dhaka.\nInvitation for Tender\n"
        "for Vulnerability Assessment & Penetration Testing (VAPT) services\nSealed Quotations are hereby invited\n")


@pytest.fixture
def monitor():
    m = Monitor.__new__(Monitor)
    m.today, m.now = TODAY, datetime(2026, 12, 14, 15, 36, tzinfo=DHAKA_TZ)
    m.classifier, m.it_classifier = RelevanceClassifier(), ItClassifier()
    return m


def _source(**extra):
    return {"id": "src_x", "url": "https://bank.example/tender", **extra}


def _build(monitor, title, doc):
    listing = Listing(title=title, row_text=title, source_url="https://bank.example/tender",
                      document_url="https://bank.example/a.pdf")
    listing.title_is_weak = is_weak_title(title)
    org = {"organization_id": "b", "name": "Bank", "sector": "BANK", "is_target_bank": False}
    return monitor._build(_source(), org, listing, "t_1", "OPEN", "", doc, True, False)


def test_date_of_a_cited_circular_is_not_the_publication_date(monitor):
    assert extract_dates(PREMIER, TODAY).published is None
    assert extract_dates("Memo No. 12 dated 10 December 2026", TODAY).published == date(2026, 12, 10)
    tender = _build(monitor, "Click to download the Tender Notice", PREMIER)
    assert tender["published_date"] is None and tender["is_priority"] and tender["is_ifrs9"]
    assert tender["title"].startswith("Selection of Consulting Firm for IFRS 9")


@pytest.mark.parametrize("title,doc,word", [
    ("Click to download the Tender Notice", HRIS, "Human Resource Information"),
    ("For Better View", VAPT, "Penetration Testing"),
])
def test_link_text_titles_are_replaced_and_it_work_alerts(monitor, title, doc, word):
    assert is_weak_title(title)
    assert word in derive_title(doc)
    tender = _build(monitor, title, doc)
    assert word in tender["title"] and tender["it_priority"] and tender["_it_alert"]


def test_notices_found_after_a_failed_read_are_new_when_they_say_so(monitor):
    failed = {"ok": False, "first_ok": "2026-11-01T00:00:00+00:00", "url": "https://bank.example/tender"}
    new = lambda source, state, **kw: monitor._evidently_new(  # noqa: E731
        source, state, Listing(title="x", row_text="x", source_url="u", **kw), "", "")
    assert new(_source(type="epaper_jugantor"), None)
    assert new(_source(), failed, published=TODAY)
    assert not new(_source(), failed, published=TODAY - timedelta(days=60))
    assert new(_source(), failed, deadline=monitor.now + timedelta(days=5))
    assert not new(_source(), None, deadline=monitor.now + timedelta(days=5))   # first read of a new page
    assert not new(_source(), failed)


@pytest.mark.parametrize("title", [
    "Request for Expression of Interest for The Selection of VAT & Tax consulting firm of BTCL",
    "Engagement of a Consulting Firm for the Development of CDIP’s ESG Policy and Operational Guidelines",
    "National Consultant- VAT Recovery Consultant",
    "External Evaluation of Capacity Building and Assessment of Partner NGOs Project",
    "Updating Internal Policies and Guidelines",
])
def test_missed_services_are_priority(title):
    assert RelevanceClassifier().classify(title).is_priority


@pytest.mark.parametrize("title", [
    "Supply of office furniture", "Construction of drainage and road", "Procurement of 200 laptops",
    "Tender for supply of printed forms including VAT and tax", "Interior decoration of Pekua branch",
])
def test_ordinary_purchases_are_not_priority(title):
    assert not RelevanceClassifier().classify(title).is_priority


def test_newspaper_groups_cover_every_paper_once():
    papers = sorted(s["id"] for s in config.sources if s.get("type", "").startswith("epaper_") and s.get("enabled", True))
    groups = [papers[k - 1::4] for k in range(1, 5)]
    assert sorted(sum(groups, [])) == papers and max(map(len, groups)) <= 4


@pytest.mark.parametrize("title", ["RFQ for the Crest [BPD/2026/RFQ-3455]",
                                   "Consultancy Firm for Study on Climate Risk and Public Health Vulnerability Assessment"])
def test_crests_and_climate_studies_are_not_it_work(title):
    assert not ItClassifier().classify(title).is_priority
