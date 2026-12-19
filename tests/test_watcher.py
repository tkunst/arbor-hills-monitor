"""_route_urgent_or_digest: the if/else that decides whether a newly processed
document becomes a same-day [URGENT] email (recapped the next Sunday) or a
routine pending_digest entry. See docs/overnight-coder-handoffs/archive/digest-urgent-recap.md.
"""
import pytest

import watcher as w
from egle_doc_parser import ParsedDoc


def _parsed(severity="routine"):
    return ParsedDoc(
        summary="s", key_data_point="k", doc_type="evidence", risks=["R8"],
        severity=severity, full_text="", ocr_applied=False, page_count=1,
        measurements=[],
    )


def _doc_meta():
    return {"date_filed": "2026-08-15", "document_name": "Some Filing"}


def _fresh_state():
    return {"pending_digest": [], "pending_urgent_recap": []}


def test_urgent_success_appends_to_recap_only(monkeypatch):
    monkeypatch.setattr(w.ea, "is_urgent", lambda parsed, cfg, title=None: True)
    monkeypatch.setattr(w.ea, "send_urgent_alert", lambda parsed, d, link, cfg: True)
    writes = []
    monkeypatch.setattr(w.sw, "write_meta", lambda sheets, sheet_id, state: writes.append(dict(state)))

    state = _fresh_state()
    w._route_urgent_or_digest(_parsed("urgent"), _doc_meta(), "http://x", {}, state, object(), "SID")

    assert len(state["pending_urgent_recap"]) == 1
    assert state["pending_digest"] == []
    rec = state["pending_urgent_recap"][0]
    assert rec["document_name"] == "Some Filing"
    assert rec["urgent_sent_at"]  # non-empty timestamp
    assert len(writes) == 1  # write_meta called exactly once, on the success path


def test_routine_doc_appends_to_digest_only(monkeypatch):
    monkeypatch.setattr(w.ea, "is_urgent", lambda parsed, cfg, title=None: False)
    writes = []
    monkeypatch.setattr(w.sw, "write_meta", lambda sheets, sheet_id, state: writes.append(dict(state)))

    state = _fresh_state()
    w._route_urgent_or_digest(_parsed("routine"), _doc_meta(), "http://x", {}, state, object(), "SID")

    assert len(state["pending_digest"]) == 1
    assert state["pending_urgent_recap"] == []
    assert len(writes) == 1


def test_failed_urgent_send_queues_neither(monkeypatch):
    # Matches today's existing behavior: an urgent send that never went out
    # doesn't get queued to pending_digest either — nothing to recap.
    monkeypatch.setattr(w.ea, "is_urgent", lambda parsed, cfg, title=None: True)

    def _boom(parsed, d, link, cfg):
        raise RuntimeError("SMTP down")
    monkeypatch.setattr(w.ea, "send_urgent_alert", _boom)
    writes = []
    monkeypatch.setattr(w.sw, "write_meta", lambda sheets, sheet_id, state: writes.append(dict(state)))

    state = _fresh_state()
    w._route_urgent_or_digest(_parsed("urgent"), _doc_meta(), "http://x", {}, state, object(), "SID")

    assert state["pending_digest"] == []
    assert state["pending_urgent_recap"] == []
    assert writes == []  # write_meta never reached on the failure path


def test_urgent_send_skipped_smtp_not_configured_queues_neither(monkeypatch):
    # send_urgent_alert can return False (no exception) when SMTP is
    # unconfigured or has no recipients -- send_email() silently no-ops rather
    # than raising. That must NOT be recorded as "sent": nothing actually went
    # out, so there is nothing to recap, same as the exception path above.
    monkeypatch.setattr(w.ea, "is_urgent", lambda parsed, cfg, title=None: True)
    monkeypatch.setattr(w.ea, "send_urgent_alert", lambda parsed, d, link, cfg: False)
    writes = []
    monkeypatch.setattr(w.sw, "write_meta", lambda sheets, sheet_id, state: writes.append(dict(state)))

    state = _fresh_state()
    w._route_urgent_or_digest(_parsed("urgent"), _doc_meta(), "http://x", {}, state, object(), "SID")

    assert state["pending_digest"] == []
    assert state["pending_urgent_recap"] == []
    assert writes == []  # write_meta never reached on the skipped-send path


# --- ADR 065: _digest_record's is_correspondence computation ---------------

def _parsed_with_text(full_text, severity="routine"):
    return ParsedDoc(
        summary="s", key_data_point="k", doc_type="evidence", risks=["R8"],
        severity=severity, full_text=full_text, ocr_applied=False, page_count=1,
        measurements=[],
    )


_EGLE_LETTER_TEXT = (
    "Michigan.gov/EGLE • 800-662-9278\nAugust 27, 2026\n"
    "We approve the requested 120-day extension."
)


def test_digest_record_is_correspondence_true_when_generic_and_letter():
    d = dict(_doc_meta(), title_was_generic=True)
    rec = w._digest_record(_parsed_with_text(_EGLE_LETTER_TEXT), d, "http://x")
    assert rec["is_correspondence"] is True


def test_digest_record_is_correspondence_false_when_not_generic():
    # The text reads as an EGLE letter, but the title wasn't flagged generic
    # -- real, specific titles don't need the rescue.
    d = dict(_doc_meta(), title_was_generic=False)
    rec = w._digest_record(_parsed_with_text(_EGLE_LETTER_TEXT), d, "http://x")
    assert rec["is_correspondence"] is False


# --- state-reads-raise: a transient read_state() failure must fail run() ----
# loudly, BEFORE write_meta() ever runs (the exact bug this fix closes: the
# old lenient reader would reduce a throttled/5xx response to the empty
# default state, every doc would look unprocessed, and the end-of-run
# write_meta() call would then persist that blown-away pending_digest /
# pending_urgent_recap / wds_seen over the real stored values).

def _min_cfg():
    return {"anthropic_model": "m", "large_doc_page_threshold": 50,
            "large_doc_max_keyword_pages": 10, "classification_max_tokens": 100,
            "backfill_batch_size": 50}


def test_run_propagates_a_read_state_failure_without_writing_meta(monkeypatch):
    monkeypatch.setattr(w, "load_config", lambda: _min_cfg())
    monkeypatch.setenv("GSHEET_ID", "SID")
    monkeypatch.setattr(w.dc, "sheets_service", lambda: object())
    monkeypatch.setattr(w.sw, "ensure_tabs", lambda svc, sid: None)

    def _boom(svc, sid):
        raise RuntimeError("HTTP 503")
    monkeypatch.setattr(w.sw, "read_state", _boom)

    writes = []
    monkeypatch.setattr(w.sw, "write_meta", lambda svc, sid, state: writes.append(state))

    with pytest.raises(RuntimeError):
        w.run()
    assert writes == []  # the destructive end-of-run write never happened


def test_digest_record_is_correspondence_false_when_generic_but_not_a_letter():
    d = dict(_doc_meta(), title_was_generic=True)
    rec = w._digest_record(_parsed_with_text("Just a routine stormwater table."), d, "http://x")
    assert rec["is_correspondence"] is False


def test_digest_record_missing_title_was_generic_key_defaults_false():
    rec = w._digest_record(_parsed_with_text(_EGLE_LETTER_TEXT), _doc_meta(), "http://x")
    assert rec["is_correspondence"] is False


def test_record_to_item_carries_is_correspondence_through():
    rec = {"doc_type": "evidence", "severity": "routine", "risks": [],
           "key_data_point": "k", "date_filed": "2026-08-27",
           "document_name": "EGLE letter", "link": "http://x",
           "is_correspondence": True}
    item = w._record_to_item(rec)
    assert item["parsed"].is_correspondence is True


# --- ADR 065: _processed_payload carries document_date/egle_title ----------

def test_processed_payload_carries_document_date_and_egle_title():
    d = {"document_name": "EGLE letter: HOV renewal",
         "egle_title": "Schedule - Air General Compliance Report",
         "document_date": "2026-08-27", "date_filed": "2026-08-26"}
    payload = w._processed_payload(_parsed(), d)
    assert payload["document_date"] == "2026-08-27"
    assert payload["egle_title"] == "Schedule - Air General Compliance Report"


def test_processed_payload_egle_title_falls_back_to_document_name():
    d = {"document_name": "Violation Notice", "date_filed": "2026-07-08"}
    payload = w._processed_payload(_parsed(), d)
    assert payload["document_date"] == ""
    assert payload["egle_title"] == "Violation Notice"


def test_write_meta_failure_after_successful_send_propagates_not_swallowed(monkeypatch):
    # A write_meta failure AFTER a successful send must NOT be caught by the
    # same except that guards send_urgent_alert — that would mislabel a real
    # send as "FAILED to send" and let the doc reach mark_processed with the
    # recap entry only ever having existed in memory. It must propagate to
    # the caller's outer per-doc try/except instead, same as the routine
    # branch's write_meta call already does today.
    monkeypatch.setattr(w.ea, "is_urgent", lambda parsed, cfg, title=None: True)
    monkeypatch.setattr(w.ea, "send_urgent_alert", lambda parsed, d, link, cfg: True)

    def _write_meta_boom(sheets, sheet_id, state):
        raise RuntimeError("Sheets API 500")
    monkeypatch.setattr(w.sw, "write_meta", _write_meta_boom)

    state = _fresh_state()
    try:
        w._route_urgent_or_digest(_parsed("urgent"), _doc_meta(), "http://x", {}, state, object(), "SID")
        raised = False
    except RuntimeError:
        raised = True

    assert raised, "write_meta failure after a successful send must propagate, not be swallowed"
    # The append already happened in memory before write_meta was called —
    # a later successful write_meta in the same run (e.g. the next doc, or
    # the unconditional end-of-run write) can still persist it.
    assert len(state["pending_urgent_recap"]) == 1


# --- the digest record carries the document's own date ----------------------

def test_digest_record_carries_document_date_through_to_item():
    d = dict(_doc_meta(), title_was_generic=False, document_date="2026-09-25")
    rec = w._digest_record(_parsed_with_text("plain text"), d, "http://x")
    assert rec["document_date"] == "2026-09-25"
    assert w._record_to_item(rec)["metadata"]["document_date"] == "2026-09-25"


def test_old_queued_record_without_document_date_still_loads():
    # Records queued before this field existed have no document_date key.
    rec = {"date_filed": "2026-11-20", "document_name": "x", "doc_type": "evidence",
           "severity": "routine", "risks": [], "key_data_point": "k", "link": "l"}
    assert w._record_to_item(rec)["metadata"]["document_date"] == ""


# --- urgent items are recapped in two consecutive Sunday digests ------------

def test_carry_over_keeps_first_exposure_and_drops_second():
    fresh = {"document_name": "new urgent", "urgent_sent_at": "2026-11-24T14:05:00"}
    shown_once = {"document_name": "last week's urgent", "digest_exposures": 1}
    kept = w._carry_over_urgent_recap([fresh, shown_once])
    assert kept == [dict(fresh, digest_exposures=1)]


def test_carry_over_item_appears_in_exactly_two_digests():
    queue = [{"document_name": "u"}]
    appearances = 0
    for _ in range(4):           # four Sundays
        if queue:
            appearances += 1
        queue = w._carry_over_urgent_recap(queue)
    assert appearances == w.URGENT_RECAP_DIGESTS == 2


def test_carry_over_does_not_mutate_input():
    rec = {"document_name": "u"}
    w._carry_over_urgent_recap([rec])
    assert "digest_exposures" not in rec


# --- "New at Arbor Hills Monitor" baseline moves only after a sent digest ----

def test_site_baseline_moves_only_when_digest_sent():
    old, new = {"m": ["a"]}, {"m": ["a", "b"]}
    assert w._next_site_baseline(old, new, True) == new
    assert w._next_site_baseline(old, new, False) == old      # not sent: keep, list again next week
    assert w._next_site_baseline(old, None, True) == old      # step failed: keep


# --- Comment-period-only digest (Trisha 2026-12-13) --------------------------

def test_digest_due_on_documents_recap_or_open_comment_period_once_a_day():
    import watcher
    empty = {"pending_digest": [], "pending_urgent_recap": []}
    period = [{"key": "notice:1", "closes": "2026-12-30"}]
    assert not watcher._digest_due(empty, [], "2026-12-13")
    assert watcher._digest_due(dict(empty, pending_digest=[{}]), [], "2026-12-13")
    assert watcher._digest_due(dict(empty, pending_urgent_recap=[{}]), [], "2026-12-13")
    assert watcher._digest_due(empty, period, "2026-12-13")
    # Already sent today: a second run that Sunday does not repeat it...
    assert not watcher._digest_due(dict(empty, last_digest_sent="2026-12-13"), period, "2026-12-13")
    # ...but next Sunday it goes again while the period is still open.
    assert watcher._digest_due(dict(empty, last_digest_sent="2026-12-13"), period, "2026-12-20")
