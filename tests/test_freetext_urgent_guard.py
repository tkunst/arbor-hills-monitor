"""coder:freetext-urgent-guard: the free-text temperature fallback must not make
a plan/procedure or "no measured exceedance" document URGENT; it flags it for
review instead. Hermetic. The config block is read from the real config.yml so
a pattern edit there is what gets tested."""
import yaml

import email_alerts as ea
import review_flags as rf
from egle_doc_parser import ParsedDoc

with open("config.yml") as fh:
    _REAL = yaml.safe_load(fh)
CFG = {"urgent": _REAL["urgent"],
       "temperature_thresholds": {"max_plausible_wellhead_f": 250, "mact_f": 145}}
OLD_CFG = {"urgent": {k: v for k, v in _REAL["urgent"].items()
                      if k != "freetext_fallback_exclude"},
           "temperature_thresholds": CFG["temperature_thresholds"]}

# The 11/30/2026 false alarm (Gmail 1a22ee726b79ab3c): its public Sheet row,
# verbatim, plus the kind of text that tripped it (a 250°F alarm set-point).
PLAN_TITLE = ("CM9 Folder: PLAN - Landfill Gas Treatment System Preventative "
              "Maintenance 2022 - Arbor Hills Landfill")
PLAN_KDP = ("Document states planned routing of landfill gas to a new Sulfur Removal "
            "System (STS) by 31 March 2023 or sooner; no specific measured exceedance "
            "is reported.")
PLAN_SUMMARY = ("This is Arbor Hills Energy LLC's Preventative Maintenance Plan for its "
                "landfill gas treatment system, describing equipment functions "
                "(compressors, heat exchangers, coalescing filter, sulfur removal "
                "system) and the site-specific monitoring plan required under 40 CFR 62 "
                "Subpart OOO / 40 CFR 63 Subpart AAAA. It lists normal operating ranges, "
                "alarm thresholds, and maintenance procedures rather than reporting any "
                "specific measured exceedance or incident.")
PLAN_TEXT = ("Compressor discharge temperature: normal 180-220 F. High temperature "
             "alarm and shutdown at 250 F. Inspect heat exchanger quarterly.")


def _doc(doc_type="evidence", kdp="k", summary="s", full_text="", severity="routine",
         measurements=None):
    return ParsedDoc(summary=summary, key_data_point=kdp, doc_type=doc_type, risks=["R10"],
                     severity=severity, full_text=full_text, ocr_applied=False,
                     page_count=1, measurements=measurements or [])


def _plan():
    return _doc(doc_type="procedural", kdp=PLAN_KDP, summary=PLAN_SUMMARY,
                full_text=PLAN_TEXT)


def test_the_1130_plan_is_no_longer_urgent():
    p = _plan()
    assert ea.is_urgent(p, OLD_CFG, PLAN_TITLE) is True     # what fired on 11/30
    assert ea.is_urgent(p, CFG, PLAN_TITLE) is False
    assert ea.urgency_reason(p, CFG, PLAN_TITLE) == ""


def test_the_1130_plan_is_flagged_for_review_instead():
    flags = rf.parsed_flags(_plan(), CFG, PLAN_TITLE)
    assert [(f["kind"], f["value_f"]) for f in flags] == [("text_temp_fallback_suppressed", 250)]
    assert "not a measured reading" in flags[0]["detail"]
    assert "procedural" in flags[0]["detail"]
    assert "no measured exceedance" in flags[0]["detail"]


NO_EXC = "No measured exceedance is reported."


def test_exclusion_needs_plan_and_no_exceedance_together():
    text = "alarm at 250 F"
    # a plan/procedure (by type or by title) that says no measured exceedance
    assert ea.is_urgent(_doc(doc_type="procedural", kdp=NO_EXC, full_text=text), CFG) is False
    assert ea.is_urgent(_doc(kdp=NO_EXC, full_text=text), CFG,
                        "Malfunction Abatement Plan 2024") is False
    assert ea.is_urgent(_doc(kdp=NO_EXC, full_text=text), CFG, "SSM Procedure") is False
    # either half alone still fires
    assert ea.is_urgent(_doc(doc_type="procedural", full_text=text), CFG) is True
    assert ea.is_urgent(_doc(full_text=text), CFG, "SSM Procedure") is True
    assert ea.is_urgent(_doc(kdp=NO_EXC, full_text=text), CFG, "Quarterly report") is True
    assert ea.is_urgent(_doc(kdp=NO_EXC, full_text=text), CFG) is True


def test_reading_driven_titles_are_never_excluded():
    # Review round 1: Plan-titled / procedural documents that exist BECAUSE of
    # hot wells must keep alerting on a text reading.
    p = _doc(doc_type="procedural", kdp=NO_EXC, full_text="AHW272R4 165 F")
    for title in ["Corrective Action Plan - NSPS 131F exceedance", "HOV Plan rev. Feb 2025",
                  "Request for Higher Operating Value", "Wellhead Monitoring Report",
                  "WOI Status Report Plan", "Subsurface Fire Response Plan"]:
        assert ea.is_urgent(p, CFG, title) is True, title


def test_procedural_hov_request_still_urgent():
    p = _doc(doc_type="procedural", kdp="GFL requests higher operating value for 12 wells.",
             full_text="AHW-1 165 F")
    assert ea.is_urgent(p, CFG, "Request for Higher Operating Value") is True


def test_hot_value_in_prose_blocks_exclusion_in_any_wording():
    for kdp in ["No measured exceedance is reported; AHW-1 at 165 degrees Fahrenheit.",
                "No measured exceedance is reported; AHW-1 at 165°.",
                "No measured exceedance is reported; AHW-1 at 165 deg."]:
        p = _doc(doc_type="procedural", kdp=kdp, full_text="AHW-1 165 F")
        assert ea.is_urgent(p, CFG, "Operations Plan") is True, kdp


def test_readings_recorded_phrase_does_not_exclude():
    p = _doc(kdp="No readings were recorded at 3 inaccessible wells.", full_text="AHW-9 170 F")
    assert ea.is_urgent(p, CFG, "Quarterly Wellhead Monitoring Report") is True


def test_invalid_regex_never_costs_an_alert():
    bad = {"urgent": {**CFG["urgent"], "freetext_fallback_exclude": {
        **CFG["urgent"]["freetext_fallback_exclude"], "title_patterns": ["(unclosed"]}},
        "temperature_thresholds": CFG["temperature_thresholds"]}
    assert ea.is_urgent(_plan(), bad, PLAN_TITLE) is True


def test_urgent_severity_doc_gets_no_suppressed_flag():
    p = _plan()
    p.severity = "urgent"
    assert rf.parsed_flags(p, CFG, PLAN_TITLE) == []


def test_real_free_text_reading_still_urgent():
    # Regression guard: a non-procedural doc, no structured temperature, a real
    # 160°F wellhead reading in its text -> still URGENT, reason unchanged.
    p = _doc(kdp="Well AHW272R4 read 160 F at the wellhead on 7/1/2026.",
             summary="Wellhead monitoring results.", full_text="AHW272R4 160 F")
    assert ea.is_urgent(p, CFG, "Wellhead Monitoring Report July 2026") is True
    reason = ea.urgency_reason(p, CFG, "Wellhead Monitoring Report July 2026")
    assert "a 160°F temperature in the document text" in reason
    assert "free-text fallback" in reason
    assert rf.parsed_flags(p, CFG, "Wellhead Monitoring Report July 2026") == []


def test_negation_trap_still_urgent():
    # "no exceedance ... except 160°F" names an at-threshold value in the
    # summary itself, so no exclusion applies, title included.
    p = _doc(doc_type="procedural",
             kdp="No exceedances were reported except AHW272R4 at 160 F.",
             full_text="AHW272R4 160 F")
    assert ea.is_urgent(p, CFG, "Corrective Action Plan") is True
    assert rf.parsed_flags(p, CFG, "Corrective Action Plan") == []


def test_structured_measured_reading_is_never_suppressed():
    m = [{"metric": "temperature", "value": 160, "unit": "F", "basis": "measured",
          "well_id": "AHW272R4"}]
    p = _doc(doc_type="procedural", kdp=PLAN_KDP, measurements=m)
    assert ea.is_urgent(p, CFG, PLAN_TITLE) is True


def test_below_threshold_text_is_not_flagged():
    p = _doc(doc_type="procedural", full_text="normal operating range 100-140 F")
    assert ea.is_urgent(p, CFG) is False
    assert rf.parsed_flags(p, CFG) == []


def test_missing_config_keeps_the_old_behavior():
    p = _plan()
    assert ea.is_urgent(p, OLD_CFG, PLAN_TITLE) is True
    assert rf.parsed_flags(p, OLD_CFG, PLAN_TITLE) == []


def test_is_urgent_and_reason_agree():
    for p, t in [(_plan(), PLAN_TITLE), (_plan(), None), (_doc(full_text="165 F"), "Plan"),
                 (_doc(full_text="165 F"), "Report")]:
        assert ea.is_urgent(p, CFG, t) is bool(ea.urgency_reason(p, CFG, t))


def test_urgent_body_uses_the_document_name():
    # format_urgent_body reads the title from metadata, so its reason matches
    # the is_urgent call the watcher made with d["document_name"].
    p = _doc(full_text="165 F")
    body = ea.format_urgent_body(p, {"document_name": "Report", "date_filed": "2026-12-01"},
                                 "https://x", CFG)
    assert "165°F temperature in the document text" in body


def test_hand_curated_route_passes_the_title(monkeypatch):
    seen = []
    monkeypatch.setattr(ea, "is_urgent", lambda p, c, title=None: seen.append(title) or False)
    state = {}
    ea.route_hand_curated_urgent_or_digest(
        document_name="Operations and Maintenance Plan", date_filed="2026-12-01",
        doc_type="evidence", severity="routine", risks=[],
        key_data_point="k", link="https://x", cfg=CFG, state=state, sent_at="t")
    assert seen == ["Operations and Maintenance Plan"]
    assert len(state["pending_digest"]) == 1


def test_non_string_pattern_never_costs_an_alert():
    bad = {"urgent": {**CFG["urgent"], "freetext_fallback_exclude": {
        **CFG["urgent"]["freetext_fallback_exclude"], "never_exclude_title_patterns": [None, 5]}},
        "temperature_thresholds": CFG["temperature_thresholds"]}
    assert ea.is_urgent(_plan(), bad, PLAN_TITLE) is True


def test_more_hot_value_wordings_block_exclusion():
    for w in ["165 ºF", "165℉", "165-F"]:
        p = _doc(doc_type="procedural", kdp=f"No measured exceedance is reported; AHW-1 {w}.",
                 full_text="AHW-1 165 F")
        assert ea.is_urgent(p, CFG, "Operations Plan") is True, w


def test_suppressed_flag_kept_when_severity_does_not_fire():
    cfg = {**CFG, "urgent": {**CFG["urgent"], "severity_is_urgent": False}}
    p = _plan()
    p.severity = "urgent"
    assert [f["kind"] for f in rf.parsed_flags(p, cfg, PLAN_TITLE)] == ["text_temp_fallback_suppressed"]
