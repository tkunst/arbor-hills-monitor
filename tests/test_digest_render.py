"""digest_render: the Sunday digest's text and HTML bodies (layout B, 2026-11-26)."""
import smtplib
from datetime import date
from types import SimpleNamespace

import digest_render as dr
import email_alerts as ea


def _it(name, date_filed="2026-11-20", doc_type="evidence", severity="routine",
        document_date="", risks=("R8",), corr=False, link="https://drive.google.com/x",
        kdp="Key point.", sent_at=None):
    meta = {"date_filed": date_filed, "document_name": name, "document_date": document_date}
    if sent_at:
        meta["urgent_sent_at"] = sent_at
    parsed = SimpleNamespace(doc_type=doc_type, severity=severity, risks=list(risks),
                             key_data_point=kdp, summary=kdp, is_correspondence=corr)
    return {"parsed": parsed, "metadata": meta, "link": link}


def _week():
    items = [
        _it("Letter A", doc_type="procedural", severity="notable", corr=True, document_date="2026-11-19"),
        _it("Permit step", doc_type="procedural", date_filed="2026-10-28", document_date="2026-11-23"),
        _it("Notice old", doc_type="procedural", date_filed="2026-11-23", document_date="2026-08-04"),
        _it("RCA", severity="notable", document_date="2026-09-25"),
        _it("Handout", doc_type="opinion", date_filed="2026-09-09"),
    ]
    recap = [_it("Hot well", severity="urgent", document_date="2026-11-21",
                 sent_at="2026-11-24T14:05:00")]
    return items, recap


def test_sections_order_and_newest_first():
    items, recap = _week()
    keys = [(k, [it["metadata"]["document_name"] for it in its]) for k, _l, its in dr.sections(items, recap)]
    assert keys == [
        ("urgent", ["Hot well"]),
        ("correspondence", ["Letter A"]),
        ("deadlines", ["Permit step", "Notice old"]),   # by document date, not filed date
        ("notable", ["RCA"]),
        ("routine", ["Handout"]),
    ]


def test_count_line_matches_sections():
    items, recap = _week()
    assert dr.count_line(items, recap) == (
        "5 new documents · 1 urgent from the past two weeks · 1 correspondence · "
        "2 deadlines and notices · 2 notable")   # Letter A (correspondence) counts too
    assert dr.count_line(items[1:2], None) == "1 new document · 1 deadlines and notices · 0 notable"


def test_count_line_notable_counts_a_notable_procedural_row():
    # 12/20/2026 digest: the only notable item was an EGLE letter listed under
    # "Deadlines and notices", and the header said "0 notable" (Trisha 12/19).
    items = [_it("Vent letter", doc_type="procedural", severity="notable"),
             _it("Asbestos notice", doc_type="procedural")]
    assert dr.count_line(items, []) == "2 new documents · 2 deadlines and notices · 1 notable"


def test_no_risk_codes_in_either_part():
    items, recap = _week()
    text = dr.render_text(items, recap, send_date=date(2026, 11, 29))
    html = dr.render_html(items, recap, send_date=date(2026, 11, 29))
    for body in (text, html):
        assert "R8" not in body


def test_text_lists_dates_and_labels_filed_fallback():
    items, recap = _week()
    text = dr.render_text(items, recap, send_date=date(2026, 11, 29))
    assert text.startswith("Arbor Hills Monitor weekly digest, Sunday, November 29, 2026\n")
    assert "  - 2026-11-23  Permit step" in text
    assert "  - filed 2026-09-09  Handout" in text
    assert "urgent alert sent 2026-11-24" in text
    assert "—" not in text.replace(" · ", "")       # no em-dashes in our own text


def test_html_escapes_untrusted_text_and_blocks_non_http_links():
    bad = _it('<script>alert(1)</script> & "quote"', kdp="<img src=x onerror=alert(1)>",
              link="javascript:alert(1)")
    html = dr.render_html([bad])
    assert "<script>" not in html and "<img src=x" not in html
    assert "&lt;script&gt;" in html
    assert "javascript:" not in html
    good = dr.render_html([_it("ok", link="https://drive.google.com/file/d/1/view")])
    assert 'href="https://drive.google.com/file/d/1/view"' in good


def test_html_has_footer_slot_logo_preheader_and_auto_summary_note():
    items, recap = _week()
    html = dr.render_html(items, recap, send_date=date(2026, 11, 29))
    assert html.count(dr.FOOTER_SLOT) == 1
    assert dr.LOGO_URL in html and 'alt=""' in html
    assert "Weekly digest &middot; Sunday, November 29, 2026" in html
    assert dr.AUTO_SUMMARY_NOTE in html


def test_size_guard_keeps_footer_and_urgent_under_gmail_clip():
    items = [_it(f"Routine doc {i:03d} " + "x" * 80, date_filed=f"2020-01-{1 + i % 28:02d}",
                 kdp="y" * 200) for i in range(200)]
    recap = [_it("Hot well", severity="urgent", sent_at="2026-11-24T14:05:00")]
    html = dr.render_html(items, recap)
    assert len(html.encode()) <= dr.HTML_BUDGET_BYTES
    assert dr.FOOTER_SLOT in html
    assert "Hot well" in html
    assert "more, listed in the plain-text version" in html
    assert "Other new documents: routine <span" in html and "(200)" in html
    text = dr.render_text(items, recap)
    assert all(f"Routine doc {i:03d}" in text for i in range(200))


def test_wds_and_old_records_render():
    wds = _it("[WDS] Evaluation record (updated)", date_filed="2019-11-07", document_date="")
    del wds["metadata"]["document_date"]                     # pre-field record shape
    text = dr.render_text([wds])
    html = dr.render_html([wds])
    assert "  - filed 2019-11-07  [WDS] Evaluation record (updated)" in text
    assert "[WDS] Evaluation record (updated)" in html


def test_announcement_box_links_urls():
    html = dr.render_html([_it("d")], announcement="New tool: https://policy.arborhillsmonitor.org/capacity/")
    assert 'href="https://policy.arborhillsmonitor.org/capacity/"' in html
    assert ">Announcement<" in html


# --- send_email multipart --------------------------------------------------

class _Srv:
    def __init__(self):
        self.messages = []

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def starttls(self, context=None):
        pass

    def login(self, u, p):
        pass

    def send_message(self, msg):
        self.messages.append(msg)


def _smtp(monkeypatch):
    for k, v in {"SMTP_HOST": "h", "SMTP_USER": "u", "SMTP_PASSWORD": "p",
                 "SMTP_FROM": "monitor@trishakunst.com"}.items():
        monkeypatch.setenv(k, v)
    for k in ("UNSUBSCRIBED_EMAILS", "MONITOR_OWNER_EMAILS", "ALERT_RECIPIENTS_EXTRA"):
        monkeypatch.delenv(k, raising=False)
    srv = _Srv()
    monkeypatch.setattr(smtplib, "SMTP", lambda host, port, timeout=30: srv)
    return srv


_CFG = {"unsubscribe": {"mailto": "unsub@x.org", "owner_addresses": ["owner@x.org"]}}


def test_send_email_without_html_stays_plain_text(monkeypatch):
    srv = _smtp(monkeypatch)
    ea.send_email("s", "BODY", _CFG, recipients=["owner@x.org", "ally@y.org"])
    for m in srv.messages:
        assert m.get_content_type() == "text/plain"
    ally = [m for m in srv.messages if m["To"] == "ally@y.org"][0]
    assert "(this address: ally@y.org)" in ally.get_content()   # other streams unchanged


def test_send_email_with_html_is_multipart_and_footers_non_owners_only(monkeypatch):
    srv = _smtp(monkeypatch)
    html = dr.render_html([_it("d")])
    ea.send_email("s", "BODY", _CFG, recipients=["owner@x.org", "ally@y.org"], html=html,
                  footer_show_address=False)
    by = {m["To"]: m for m in srv.messages}
    for m in by.values():
        assert m.get_content_type() == "multipart/alternative"
    ally_html = by["ally@y.org"].get_body(("html",)).get_content()
    owner_html = by["owner@x.org"].get_body(("html",)).get_content()
    assert "unsub@x.org" in ally_html and "To unsubscribe" in ally_html
    assert "To unsubscribe" not in owner_html
    assert dr.FOOTER_SLOT not in ally_html and dr.FOOTER_SLOT not in owner_html
    assert "(this address:" not in by["ally@y.org"].get_body(("plain",)).get_content()


def test_partial_hand_curated_dates_render_like_full_ones():
    month = _it("Guidance", document_date="2016-09")
    year = _it("Old memo", document_date="2016")
    html = dr.render_html([month, year])
    assert 'width:56px;">Sep<br>2016</td>' in html
    assert 'width:56px;">2016</td>' in html


def test_digest_promos_render_one_featured_box_each_and_dedupe():
    import email_alerts as ea
    cfg = {"digest_promos": {"until": "2026-12-06", "items": [
        {"site": "monitor", "url": "https://a.example/fc/#item-1", "title": "Fact check", "desc": "D1"},
        {"site": "policy", "url": "https://p.example/x.html", "title": "Policy X", "desc": "D2"},
        {"site": "policy", "url": "", "title": "no url, skipped"}]}}
    promos = ea.active_digest_promos(cfg, today=date(2026, 12, 6))
    assert [p["title"] for p in promos] == ["Fact check", "Policy X"]
    assert ea.active_digest_promos(cfg, today=date(2026, 12, 7)) == []
    assert ea.active_digest_promos({"digest_promos": {"until": "bad", "items": []}}) == []
    new = [{"site": "monitor", "url": "https://a.example/fc/", "title": "FC", "desc": ""},
           {"site": "monitor", "url": "https://a.example/new/", "title": "New", "desc": ""}]
    assert [p["title"] for p in ea.without_promoted(new, promos)] == ["New"]
    labels = {"monitor": ("a.example", ""), "policy": ("p.example", "Resident's views.")}
    html = dr.render_html([], None, send_date=date(2026, 12, 6), promos=promos, labels=labels)
    assert html.count("Featured") == 2 and "Resident&#x27;s views." in html
    text = dr.render_text([], None, promos=promos, labels=labels)
    assert "FEATURED:" in text and "https://p.example/x.html" in text


def test_new_pages_exclude_urls_and_one_per_title():
    import site_pages as sp
    sm = "<urlset><url><loc>https://a.example/pr/page-2.html</loc></url><url><loc>https://a.example/pr/page-3.html</loc></url><url><loc>https://a.example/v/x/</loc></url><url><loc>https://a.example/v/y/</loc></url></urlset>"
    pages_html = {"https://a.example/pr/page-2.html": "<h1>Public Records</h1>",
                  "https://a.example/pr/page-3.html": "<h1>Public Records</h1>",
                  "https://a.example/v/x/": "<h1>Video X</h1>", "https://a.example/v/y/": "<h1>Video Y</h1>"}
    get = lambda u: sm if u.endswith("sitemap.xml") else pages_html[u]
    cfg = {"digest_new_pages": {"enabled": True, "exclude_urls": ["https://a.example/v/x/"],
                                "sites": [{"key": "m", "sitemap": "https://a.example/sitemap.xml"}]}}
    pages, base = sp.find_new_pages(cfg, {"m": []}, get=get)
    assert [p["title"] for p in pages] == ["Public Records", "Video Y"]
    assert pages[0]["url"] == "https://a.example/pr/"
    assert len(base["m"]) == 4  # excluded pages still enter the baseline


# --- Open public comment periods, first under "Deadlines and notices" -------
# (Trisha 2026-12-13)

_ROP = {"key": "notice:1", "facility": "Arbor Hills Landfill, Inc.", "srn": "N2688",
        "what": "Air Renewable Operating Permit (ROP) renewal", "opened": "2026-11-30",
        "closes": "2026-12-30", "link": "https://mienviro.michigan.gov/x", "closed": False}


def test_comment_periods_come_first_in_deadlines_and_are_not_documents():
    proc = _it("Slides", doc_type="procedural", severity="notable", document_date="2026-12-09")
    rows = dr.comment_period_items([_ROP])
    secs = dict((k, its) for k, _l, its in dr.sections([proc], [], rows))
    assert secs["deadlines"][0]["kind"] == "comment_period"
    assert secs["deadlines"][1] is proc
    line = dr.count_line([proc], [], comment_periods=rows)
    assert line.startswith("1 new document ·") and "2 deadlines and notices" in line


def test_comment_period_row_wording_and_dates():
    rows = dr.comment_period_items([_ROP])
    proc = _it("Slides", doc_type="procedural", severity="notable")
    text = dr.render_text([proc], [], comment_periods=rows)
    assert ("comments close 2026-12-30  Air Renewable Operating Permit (ROP) renewal: "
            "Arbor Hills Landfill, Inc. (N2688)") in text
    assert ("Opportunity for public comment: Arbor Hills Landfill, Inc. (N2688). "
            "Comments close December 30, 2026.") in text
    assert "public comment period · opened November 30, 2026" in text
    html = dr.render_html([proc], [], comment_periods=rows)
    assert "Closes<br>Dec 30<br>2026" in html
    assert "—" not in text and "—" not in html


def test_comment_periods_are_never_trimmed():
    rows = dr.comment_period_items([_ROP])
    many = [_it(f"Doc {i}", doc_type="procedural", kdp="x" * 400) for i in range(200)]
    html = dr.render_html(many, [], budget=20_000, comment_periods=rows)
    assert "Opportunity for public comment" in html
    assert "more, listed in the plain-text version" in html


def test_open_for_digest_filters_closed_past_and_related():
    import public_comment_feed as pcf
    recs = [
        _ROP,
        dict(_ROP, key="notice:2", closes="2026-12-12"),               # deadline passed
        dict(_ROP, key="notice:3", closed=True),                       # page says closed
        dict(_ROP, key="notice:4", srn="COLDR", facility="Coldwater"), # not a core site
        dict(_ROP, key="notice:5", closes="2026-12-20"),               # sooner
        dict(_ROP, key="rop:6", closes=""),                            # undated stays, last
    ]
    page = pcf.render_state_block(recs)
    got = pcf.open_for_digest(page, "2026-12-13", ["N2688"])
    assert [r["key"] for r in got] == ["notice:5", "notice:1", "rop:6"]
    assert pcf.open_for_digest(page, "2026-12-13", []) == []


def test_comment_period_only_digest_renders_and_gets_its_own_subject(monkeypatch):
    rows = dr.comment_period_items([_ROP])
    text = dr.render_text([], [], comment_periods=rows)
    assert "No new Arbor Hills" not in text
    assert "Opportunity for public comment: Arbor Hills Landfill, Inc. (N2688)" in text
    sent = {}
    monkeypatch.setattr(ea, "send_email", lambda subject, body, cfg, **kw: sent.update(subject=subject) or True)
    monkeypatch.setattr(ea, "resolve_recipients", lambda cfg: ["a@example.org"])
    ea.send_digest([], {"digest_new_pages": {"enabled": False}}, urgent_recap=[], comment_periods=[_ROP])
    assert sent["subject"] == "Arbor Hills N2688 digest: 1 open public comment period(s)"
