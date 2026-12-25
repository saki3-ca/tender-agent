"""Newspaper scans: what was wrongly alerted on 24-25 December 2026, and what must still be."""

from datetime import date, datetime

import pytest

from app.alerts.telegram import earlier_alert, format_message
from app.classification.relevance import ItClassifier, RelevanceClassifier
from app.parsers.date_cleaner import DHAKA_TZ
from app.parsers.epaper_ocr import ocr_items
from app.parsers.html_parser import Listing
from app.pipeline import Monitor

BCB = ("Interested participants may submit EOI along with Financial Proposal via password protected email at sponsorship. "
       "rights@bcb-cricket.com The EOI needs to be accompanied with the following documents: 01. Company Profile. "
       "02. Updated auditor's report on financial statements. (In case of a consortium, each party's auditor’s report needs "
       "to be submitted individually.) 03. Bank Solvency Certificate along with Bank statement")
ACME = ("Independent Directors Das Debs Prashad (chairman of the audit and NRC committees), Ehsan Ul Fattah, Nominee "
        "Government of the People’s Republic of Bangladesh Office of the Range https vipolicedig.khulnadiv.gov.bd "
        "Invitation for e-Tender Memo No 44")
GARBLED = "ince Sor) Wee nee fos Were cue erm Per ace ete Upazila Parishad AMEND Ne) es 970.0007 Otttine Tender Notice RFQ"


@pytest.mark.parametrize("text", [BCB, ACME, GARBLED])
def test_stray_words_on_a_scanned_page_are_not_priority(text):
    assert ocr_items(text, only_priority=True) == []


@pytest.mark.parametrize("text,words", [
    ("Request for Expression of Interest (EOI) for appointment of external auditor for the year 2026-27. Ref: 12", "external auditor"),
    ("Tender Notice. Sealed proposals are invited from chartered accountants firms for VAT & Tax consulting services", "chartered"),
    ("২০২৬-২০২৭ অর্থবছরের জন্য বিভিন্ন অডিট ফার্মের নিকট হতে দরপত্র জমা দেওয়ার আহ্বান করা যাচ্ছে", "অডিট ফার্ম"),
])
def test_real_requests_on_a_scanned_page_are_priority_and_readable(text, words):
    items = ocr_items(text, only_priority=True)
    assert len(items) == 1
    assert items[0]["title"].startswith("Possible ") and words in items[0]["title"]


@pytest.mark.parametrize("scan,expected", [("plain", False), ("request", True), (None, True)])
def test_plain_scan_blocks_are_never_priority(scan, expected):
    m = Monitor.__new__(Monitor)
    m.today, m.now = date(2026, 12, 25), datetime(2026, 12, 25, 8, tzinfo=DHAKA_TZ)
    m.classifier, m.it_classifier = RelevanceClassifier(), ItClassifier()
    listing = Listing(title="EOI for external audit and penetration testing", row_text="", source_url="u")
    if scan:
        listing.extra["ocr"] = scan
    org = {"organization_id": "x", "name": "X", "sector": "NGO", "is_target_bank": False}
    t = m._build({"id": "src_epaper_x", "url": "u"}, org, listing, "t", "OPEN", "", "", False, False)
    assert t["is_priority"] is expected
    assert t["it_priority"] is (scan is None) and t["_it_alert"] is (scan is None)


def _tender(title, org="POPI", deadline=datetime(2026, 12, 31, 23, 59, tzinfo=DHAKA_TZ)):
    return {"id": "t", "title": title, "organization_name": org, "deadline": deadline, "deadline_has_time": False,
            "is_priority": True, "is_ifrs9": False, "categories": ["Audit & Assurance"], "it_categories": [],
            "published_date": date(2026, 12, 16), "document_url": None, "notice_url": None, "source_url": "u", "sector": "NGO"}


def test_reposted_tender_is_not_alerted_again():
    sent = [{"text": format_message(_tender(t, o)), "sent_at": "2026-12-17"} for t, o in [
        ("Vendor Enlistment Circular", "POPI"),
        ("Consulting Services for Feasibility, Detailed Design & Financing Options for Integrated Multimodal Transport", "BPPA")]]
    assert earlier_alert(_tender("Vendor Enlistment Circular"), sent)
    assert earlier_alert(_tender("Consulting services for feasibility, detailed design & financing options for integrated "
                                 "multimodal transport", "World Bank"), sent)
    assert not earlier_alert(_tender("Vendor Enlistment Circular", "Room to Read"), sent)       # another organization
    assert not earlier_alert(_tender("Vendor Enlistment Circular",
                                     deadline=datetime(2027, 1, 20, tzinfo=DHAKA_TZ)), sent)    # deadline changed
    assert not earlier_alert(_tender("Appointment of external auditor"), sent)
    assert not earlier_alert(_tender("x"), [{"text": "ACNABIN Tender Monitor: the office PC has not run", "sent_at": "x"}])
