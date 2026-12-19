"""
Hermetic tests for Stream E (GFL perimeter air). No network, no creds, no
committed data — the ArcGIS response is a SMALL synthetic fixture built in-process
(data-guard CI forbids committed *.json captures). Covers the pure client
(mapping / classify / select) and the full watcher run() flows (baseline /
incremental / skip-seen / over-cap / sentinel) driven through a fake Sheets service.
"""
import copy
import json
import re
from datetime import datetime, timedelta, timezone

import pytest

import gfl_air_client as gc
import gfl_air_watcher as gw
import sheet_writer as sw

# --- synthetic ArcGIS reading fixtures -----------------------------------------

STATIONS = ["MS-1", "MS-2", "MS-3", "MS-4", "MS-5", "MS-6"]
DAY0 = 1_783_900_800_000          # arbitrary fixed epoch-ms (a day boundary)
DAY1 = DAY0 + 86_400_000
THRESH = {"h2s_ppb": 72, "ch4_ppm": 12500}
SENT = {"h2s_ppb": 999, "ch4_ppm": 99999}
WATCH = {"ch4_ppm": 40}          # early-warning tier: 40 <= CH4 < 12500 (action) => 'watch'


def _reading(oid, station, h2s, ch4, date_ms=DAY0, *, temp=75.0, h2s_text="BDL",
             ch4_text=None, speed=1.0, direction=200):
    """One raw ArcGIS 'Monitoring Data' attribute row, the shape _features() yields."""
    return {
        "OBJECTID": oid, "LocName": station, "Date": date_ms,
        "H2S": h2s, "CH4": ch4, "H2S_Text": h2s_text, "CH4_Text": ch4_text,
        "Speed": speed, "Direction": direction, "Temp": temp,
    }


# --- pure client: mapping ------------------------------------------------------

def test_reading_maps_to_measured_h2s_and_ch4():
    ms = gc.reading_to_measurements(_reading(1, "MS-1", 4.0, 12.0), sentinels=SENT)
    by_metric = {m["metric"]: m for m in ms}
    assert set(by_metric) == {"hydrogen_sulfide", "methane"}
    h2s = by_metric["hydrogen_sulfide"]
    assert h2s["basis"] == "measured"          # never a permitted ceiling (ADR-004)
    assert h2s["value"] == 4.0 and h2s["unit"] == "ppb"
    assert h2s["well_id"] == "MS-1"
    assert by_metric["methane"]["unit"] == "ppm" and by_metric["methane"]["value"] == 12.0


def test_note_carries_self_reported_attribution_and_location_type():
    ms = gc.reading_to_measurements(_reading(1, "MS-2", 0.0, 5.0), sentinels=SENT)
    note = ms[0]["note"]
    assert "GFL self-reported" in note                 # mandated attribution, in the row
    assert "location_type=perimeter_station" in note   # schema has no column yet (roadmap)


def test_bdl_flagged_in_note():
    ms = gc.reading_to_measurements(_reading(1, "MS-1", 0.0, 5.0, h2s_text="BDL"), sentinels=SENT)
    h2s = next(m for m in ms if m["metric"] == "hydrogen_sulfide")
    assert "below detection limit" in h2s["note"].lower()


def test_sentinel_values_excluded_from_measured_series():
    # H2S=999 (sentinel) must not become a measured value; CH4=5 still maps.
    ms = gc.reading_to_measurements(_reading(1, "MS-1", 999.0, 5.0), sentinels=SENT)
    assert [m["metric"] for m in ms] == ["methane"]


def test_non_perimeter_station_yields_no_measurements():
    ms = gc.reading_to_measurements(_reading(1, "10-Meter MET Tower", 79.0, 29.0), sentinels=SENT)
    assert ms == []


# --- pure client: classify -----------------------------------------------------

def test_classify_exceedance_is_urgent():
    c = gc.classify_reading(_reading(1, "MS-6", 80.0, 5.0), THRESH, SENT)
    assert c["severity"] == "urgent"
    assert c["h2s"] == (80.0, "exceedance")
    assert c["ch4"][1] == "ok"


def test_classify_below_threshold_is_ok():
    c = gc.classify_reading(_reading(1, "MS-1", 3.0, 20.0), THRESH, SENT)
    assert c["severity"] == "ok"


def test_classify_sentinel_is_anomaly_not_dropped():
    c = gc.classify_reading(_reading(1, "MS-1", 999.0, 5.0), THRESH, SENT)
    assert c["severity"] == "anomaly"
    assert c["h2s"][1] == "sentinel"
    assert c["reasons"]                          # surfaced with a reason, never silent


def test_classify_missing_value():
    c = gc.classify_reading(_reading(1, "MS-1", None, 5.0), THRESH, SENT)
    assert c["h2s"] == (None, "missing")


# --- pure client: classify — WATCH tier (coder:gfl-air-thresholds) --------------

def test_classify_watch_below_action_is_watch():
    # CH4 100 is >= watch 40 but < action 12500 -> 'watch' (early-warning), not urgent.
    c = gc.classify_reading(_reading(1, "MS-1", 3.0, 100.0), THRESH, SENT, WATCH)
    assert c["severity"] == "watch"
    assert c["ch4"] == (100.0, "watch")
    assert c["h2s"][1] == "ok"
    assert any("watch level" in r for r in c["reasons"])


def test_classify_below_watch_is_ok():
    c = gc.classify_reading(_reading(1, "MS-1", 3.0, 20.0), THRESH, SENT, WATCH)
    assert c["severity"] == "ok"                 # CH4 20 < watch 40
    assert c["ch4"][1] == "ok"


def test_classify_exceedance_outranks_watch():
    # H2S exceedance (urgent) + CH4 watch on the same reading -> urgent wins.
    c = gc.classify_reading(_reading(1, "MS-1", 80.0, 100.0), THRESH, SENT, WATCH)
    assert c["severity"] == "urgent"
    assert c["h2s"][1] == "exceedance" and c["ch4"][1] == "watch"


def test_classify_watch_outranks_anomaly():
    # H2S sentinel (anomaly) + CH4 watch -> watch outranks anomaly.
    c = gc.classify_reading(_reading(1, "MS-1", 999.0, 100.0), THRESH, SENT, WATCH)
    assert c["severity"] == "watch"
    assert c["h2s"][1] == "sentinel" and c["ch4"][1] == "watch"


def test_classify_no_watch_thresholds_is_single_tier():
    # Omitting watch_thresholds preserves the original single-tier behavior (CH4 100 -> ok).
    c = gc.classify_reading(_reading(1, "MS-1", 3.0, 100.0), THRESH, SENT)
    assert c["severity"] == "ok"
    assert c["ch4"][1] == "ok"


def test_watch_config_warnings_flags_inverted_and_passes_sane():
    # watch >= action => the watch tier is dead; warn on both equal and greater.
    assert gc.watch_config_warnings({"ch4_ppm": 500}, {"ch4_ppm": 500})
    warns = gc.watch_config_warnings({"ch4_ppm": 500}, {"ch4_ppm": 600})
    assert warns and "can never fire" in warns[0]
    # sane (watch < action), missing action, and empty watch => no warnings.
    assert gc.watch_config_warnings({"ch4_ppm": 500}, {"ch4_ppm": 40}) == []
    assert gc.watch_config_warnings({}, {"ch4_ppm": 40}) == []
    assert gc.watch_config_warnings({"ch4_ppm": 500}, {}) == []


def test_watch_line_suppresses_sentinel_detail_when_sentinels_silent():
    # A watch reading with a co-located sentinel: alert_on_sentinel False must keep the
    # sentinel detail OUT of the watch line; True lets it ride along.
    r = _reading(1, "MS-1", 999.0, 100.0)          # H2S sentinel + CH4 watch
    lines, has_exc, has_watch = gw.alert_lines([r], THRESH, SENT, False, WATCH)
    assert has_watch and not has_exc and len(lines) == 1
    assert "watch level" in lines[0] and "sentinel" not in lines[0]
    lines_on, _, _ = gw.alert_lines([r], THRESH, SENT, True, WATCH)
    assert "sentinel" in lines_on[0]


# --- pure client: select_measurements (digest vs all) --------------------------

def test_select_all_returns_every_reading():
    readings = [_reading(i, "MS-1", float(i), 5.0) for i in range(1, 6)]
    ms = gc.select_measurements(readings, "all", THRESH, sentinels=SENT)
    assert len(ms) == 5 * 2                      # H2S + CH4 for each


def test_select_digest_keeps_daily_peak_plus_exceedances():
    # Five MS-1 readings same day; H2S peak 10, plus one exceedance at 80.
    readings = [_reading(i, "MS-1", float(i), 5.0) for i in range(1, 6)]        # H2S 1..5
    readings.append(_reading(6, "MS-1", 80.0, 5.0))                            # exceedance
    ms = gc.select_measurements(readings, "digest", THRESH, sentinels=SENT)
    h2s = [m for m in ms if m["metric"] == "hydrogen_sulfide"]
    vals = sorted(m["value"] for m in h2s)
    # digest keeps the day's peak (80, which is also the exceedance) — deduped to one
    assert vals == [80.0]
    ch4 = [m for m in ms if m["metric"] == "methane"]
    assert len(ch4) == 1                          # one per-station-per-day CH4 peak


def test_max_oid_ignores_unparseable():
    rows = [_reading(9, "MS-1", 0, 5), {"OBJECTID": "x"}, _reading(17614325, "MS-2", 0, 5)]
    assert gc.max_oid(rows) == 17614325           # numeric, not lexicographic


# --- fake Sheets service (adds clear() to the pfas-test idiom) ------------------

def _tab(rng):
    return re.match(r"'([^']+)'", rng).group(1)


def _start_row(rng):
    m = re.search(r"![A-Z]+(\d+)", rng)
    return int(m.group(1)) if m else 1


def _col_to_idx(letters):
    n = 0
    for ch in letters:
        n = n * 26 + (ord(ch) - ord("A") + 1)
    return n - 1


def _start_col(rng):
    """0-based start column of a range ('A2'->0, 'A2:L'->0, 'N1'->13). The mock
    must honor columns so a write/read outside the A:L station span (the liveness
    stale-marker in column N) neither clobbers nor is clobbered by the station
    snapshot — exactly the real Sheets behavior."""
    m = re.search(r"!([A-Z]+)\d+", rng)
    return _col_to_idx(m.group(1)) if m else 0


def _end_col(rng):
    """0-based end column when the range names one ('A2:L'->11), else None (open)."""
    m = re.search(r":([A-Z]+)", rng)
    return _col_to_idx(m.group(1)) if m else None


class _Req:
    def __init__(self, result):
        self._result = result

    def execute(self, num_retries=0):
        return self._result


class _Values:
    def __init__(self, tabs):
        self._tabs = tabs

    def get(self, spreadsheetId, range):
        rows = self._tabs.get(_tab(range))
        if rows is None:
            raise KeyError("no such tab")         # real API raises; gfl_air_cursor propagates
        sc, ec = _start_col(range), _end_col(range)
        out = []
        for r in rows[_start_row(range) - 1:]:
            r = list(r)
            if ec is not None:
                r = r[: ec + 1]                   # 'A2:L' returns only cols A..L (real API)
            out.append(r[sc:] if sc else r)       # 'N2' returns col N onward
        return _Req({"values": out})

    def append(self, spreadsheetId, range, valueInputOption, insertDataOption, body):
        self._tabs.setdefault(_tab(range), []).extend(list(r) for r in body["values"])
        return _Req({})

    def update(self, spreadsheetId, range, valueInputOption, body):
        # OVERLAY at [start_col:], preserving cells OUTSIDE the written span — the
        # real Sheets behavior (an A2:L station write leaves the column-N marker
        # intact, and vice versa). The old `rows[idx] = list(row)` wiped trailing
        # cells, which would have made the marker vanish on the next snapshot write.
        rows = self._tabs.setdefault(_tab(range), [])
        start_r, sc = _start_row(range) - 1, _start_col(range)
        for i, row in enumerate(body["values"]):
            idx = start_r + i
            while len(rows) <= idx:
                rows.append([])
            cur = list(rows[idx])
            while len(cur) < sc + len(row):
                cur.append("")
            for j, v in enumerate(row):
                cur[sc + j] = v
            rows[idx] = cur
        return _Req({})

    def clear(self, spreadsheetId, range, body):
        rows = self._tabs.get(_tab(range))
        if rows:                                  # keep the header (row 0), drop the body
            del rows[1:]
        return _Req({})


class FakeSheets:
    def __init__(self):
        self._values = _Values({})

    def spreadsheets(self):
        return self

    def get(self, spreadsheetId):
        return _Req({"sheets": [{"properties": {"title": t}} for t in self._values._tabs]})

    def batchUpdate(self, spreadsheetId, body):
        for req in body["requests"]:
            self._values._tabs.setdefault(req["addSheet"]["properties"]["title"], [])
        return _Req({})

    def values(self):
        return self._values


CFG = {"gfl_air": {
    "enabled": True,
    "service_url": "http://svc/FeatureServer",
    "dashboard_url": "http://dash",
    "readings_layer": 4,
    "station_prefix": "MS-",
    "measurements_mode": "digest",
    "thresholds": THRESH,
    "sentinels": SENT,
    "alert_on_sentinel": True,
    "max_new_readings_per_run": 1000,
}}


def _wire(monkeypatch, cfg=CFG):
    fake = FakeSheets()
    sent = []
    monkeypatch.delenv("GFL_AIR_WATCH_RECIPIENTS_EXTRA", raising=False)
    monkeypatch.setenv("GSHEET_ID", "SID")
    monkeypatch.setattr(gw, "load_config", lambda: copy.deepcopy(cfg))
    monkeypatch.setattr(gw.dc, "sheets_service", lambda: fake)
    monkeypatch.setattr(gw.ea, "send_email",
                        lambda subj, body, c, recipients=None, **kw: sent.append((subj, body)))
    # Default: the H2S 24-hr average query returns no stations (no average exceedance),
    # so an incremental poll stays hermetic (no real ArcGIS call). Tests that exercise
    # the average alert override this with their own {station: {avg, n}} mapping.
    monkeypatch.setattr(gw.gc, "fetch_h2s_window_avg", lambda *a, **k: {})
    # The consolidated action-level screening path (ADR 039) fetches best-effort
    # station coords + ±2h context; stub both so tests stay hermetic (they already
    # degrade gracefully on a live-network failure, but the timeout is slow + noisy).
    monkeypatch.setattr(gw.gc, "fetch_station_coords", lambda *a, **k: {})
    monkeypatch.setattr(gw.gc, "fetch_station_window", lambda *a, **k: [])
    return fake, sent


def _summary(fake):
    # non-blank station rows (the snapshot is written over a fixed padded span)
    return [r for r in fake._values._tabs.get(sw.TAB_GFL_AIR, [])[1:] if r and str(r[0]).strip()]


def _measurements(fake):
    return fake._values._tabs.get(sw.TAB_MEASUREMENTS, [])[1:]


# --- gate ----------------------------------------------------------------------

def test_should_run_false_when_disabled():
    ok, _ = gw._should_run({"gfl_air": {"enabled": False}})
    assert ok is False


def test_should_run_false_when_key_absent():
    ok, _ = gw._should_run({})
    assert ok is False


def test_should_run_true_when_enabled():
    ok, _ = gw._should_run({"gfl_air": {"enabled": True}})
    assert ok is True


def test_disabled_is_noop(monkeypatch):
    cfg = {"gfl_air": {"enabled": False}}
    fake, sent = _wire(monkeypatch, cfg)
    monkeypatch.setattr(gw.gc, "fetch_baseline", lambda *a, **k: (_ for _ in ()).throw(AssertionError))
    assert gw.run() == 0
    assert sw.TAB_GFL_AIR not in fake._values._tabs   # never created the tab
    assert sent == []


# --- run() flows ---------------------------------------------------------------

def test_first_run_baselines_no_alert_and_sets_cursor(monkeypatch):
    fake, sent = _wire(monkeypatch)
    base = [_reading(100 + i, s, 0.0, 5.0) for i, s in enumerate(STATIONS)]
    base[5]["H2S"] = 90.0                          # a current exceedance on activation day...
    monkeypatch.setattr(gw.gc, "fetch_baseline", lambda cfg, station_prefix="MS-": list(base))
    monkeypatch.setattr(gw.gc, "fetch_readings",
                        lambda *a, **k: (_ for _ in ()).throw(AssertionError("no fetch on baseline")))
    assert gw.run() == 0
    assert len(_summary(fake)) == 6
    assert _measurements(fake) == []               # baseline writes no measurement backlog
    assert sent == []                              # ...but never alerts on the baseline (WDS Rule B)
    assert sw.gfl_air_cursor(fake, "SID") == 105    # cursor = max OBJECTID


def test_incremental_writes_measurements_and_emails_on_ch4_exceedance(monkeypatch):
    # Under H2S averaging (the default), an instantaneous H2S=80 still LANDS in
    # Measurements (evidence unchanged) but no longer drives the email — the URGENT
    # here is a CH4 instantaneous exceedance. The average query is _wire's default {}.
    fake, sent = _wire(monkeypatch)
    base = [_reading(100 + i, s, 0.0, 5.0) for i, s in enumerate(STATIONS)]
    monkeypatch.setattr(gw.gc, "fetch_baseline", lambda cfg, station_prefix="MS-": list(base))
    monkeypatch.setattr(gw.gc, "fetch_readings", lambda cfg, since, limit=None: [])
    gw.run()                                        # baseline -> cursor 105
    assert sw.gfl_air_cursor(fake, "SID") == 105

    new = [_reading(106 + i, s, 0.0, 6.0, DAY1) for i, s in enumerate(STATIONS)]
    new[5]["H2S"] = 80.0                            # MS-6 instantaneous H2S >= 72 (recorded, NOT alerted)
    new[2]["CH4"] = 13000.0                         # MS-3 instantaneous CH4 >= 12500 action -> URGENT

    def fetch(cfg, since, limit=None):
        return [r for r in new if r["OBJECTID"] > since]   # honors the cursor (skip-seen)
    monkeypatch.setattr(gw.gc, "fetch_readings", fetch)

    assert gw.run() == 0
    meas = _measurements(fake)
    assert meas and any(row[2] == "hydrogen_sulfide" and row[3] == 80.0 and row[5] == "measured"
                        for row in meas)            # the hot H2S hour still archived as evidence
    assert any(row[10] == "Arbor Hills Landfill" for row in meas)    # facility attribution in row
    assert len(sent) == 1 and "URGENT" in sent[0][0]
    _, body = sent[0]
    assert "13000" in body                          # CH4 instantaneous exceedance drove the alert
    assert "H2S=80" not in body                     # instantaneous H2S no longer alerts (averaged)
    assert sw.gfl_air_cursor(fake, "SID") == 111    # advanced past the batch


def test_watch_below_exceedance_is_display_only_without_recipients(monkeypatch):
    # watch_thresholds set but NO watch_alert_recipients => DISPLAY-ONLY (ADR 039):
    # a CH4 reading in [watch, exceedance) sends NO email (the episode engine is
    # skipped AND the watch tier is never folded into the full-list exceedance email),
    # but the snapshot tab still shows 'watch' status.
    cfg = copy.deepcopy(CFG)
    cfg["gfl_air"]["watch_thresholds"] = {"h2s_ppb": 30, "ch4_ppm": 40}
    fake, sent = _wire(monkeypatch, cfg)
    base = [_reading(100 + i, s, 0.0, 5.0) for i, s in enumerate(STATIONS)]
    monkeypatch.setattr(gw.gc, "fetch_baseline", lambda c, station_prefix="MS-": list(base))
    monkeypatch.setattr(gw.gc, "fetch_readings", lambda c, since, limit=None: [])
    gw.run()                                        # baseline -> cursor 105

    new = [_reading(106 + i, s, 0.0, 5.0, DAY1) for i, s in enumerate(STATIONS)]
    new[2]["CH4"] = 100.0                           # MS-3 CH4 100: >= watch 40, < action 12500

    def fetch(c, since, limit=None):
        return [r for r in new if r["OBJECTID"] > since]
    monkeypatch.setattr(gw.gc, "fetch_readings", fetch)

    assert gw.run() == 0
    assert sent == []                               # display-only: no email anywhere
    ms3 = next(r for r in _summary(fake) if r[0] == "MS-3")
    assert ms3[5] == "watch"                        # CH4 Status column still shows 'watch'


def test_second_incremental_with_no_new_readings_is_noop(monkeypatch):
    # Baseline dated near real "now" (not the fixed DAY0) — this test's only new
    # reading is the baseline itself, so the newest-on-record timestamp never
    # advances; anchoring it to DAY0 would eventually cross max_stale_days as real
    # calendar time passes and spuriously trip the liveness guard (ADR 014),
    # which is a DIFFERENT behavior than what this test is pinning. See
    # test_liveness_silent_when_newest_reading_is_fresh for the same idiom.
    fake, sent = _wire(monkeypatch)
    base = [_reading(100 + i, s, 0.0, 5.0, _ms_ago(hours=1)) for i, s in enumerate(STATIONS)]
    monkeypatch.setattr(gw.gc, "fetch_baseline", lambda cfg, station_prefix="MS-": list(base))
    monkeypatch.setattr(gw.gc, "fetch_readings", lambda cfg, since, limit=None: [])
    gw.run()                                        # baseline
    before = len(_measurements(fake))
    assert gw.run() == 0                            # nothing new
    assert len(_measurements(fake)) == before
    assert sent == []


def test_over_cap_rebaselines_without_blasting(monkeypatch):
    cfg = copy.deepcopy(CFG)
    cfg["gfl_air"]["max_new_readings_per_run"] = 3
    fake, sent = _wire(monkeypatch, cfg)
    base = [_reading(100 + i, s, 0.0, 5.0) for i, s in enumerate(STATIONS)]
    monkeypatch.setattr(gw.gc, "fetch_baseline", lambda c, station_prefix="MS-": list(base))
    monkeypatch.setattr(gw.gc, "fetch_readings", lambda c, since, limit=None: [])
    gw.run()                                        # baseline -> 105
    before = len(_measurements(fake))

    # Simulate a source full-table reinsert: far more rows than the cap.
    reinsert = [_reading(500 + i, STATIONS[i % 6], 0.0, 5.0, DAY1) for i in range(10)]
    newbase = [_reading(600 + i, s, 0.0, 5.0, DAY1) for i, s in enumerate(STATIONS)]
    monkeypatch.setattr(gw.gc, "fetch_readings",
                        lambda c, since, limit=None: list(reinsert)[: (limit or 0) + 1])
    monkeypatch.setattr(gw.gc, "fetch_baseline", lambda c, station_prefix="MS-": list(newbase))

    assert gw.run() == 0
    assert len(_measurements(fake)) == before       # no blast into the case file
    assert sent == []                               # re-baseline alerts on none
    assert sw.gfl_air_cursor(fake, "SID") == 605     # cursor jumped to the new baseline max


def test_sentinel_reading_surfaced_not_measured(monkeypatch):
    monkeypatch.setenv("MONITOR_OWNER_EMAILS", "owner@example.org")   # anomaly-only -> owner (12/2)
    fake, sent = _wire(monkeypatch)
    base = [_reading(100 + i, s, 0.0, 5.0) for i, s in enumerate(STATIONS)]
    monkeypatch.setattr(gw.gc, "fetch_baseline", lambda c, station_prefix="MS-": list(base))
    monkeypatch.setattr(gw.gc, "fetch_readings", lambda c, since, limit=None: [])
    gw.run()
    new = [_reading(106, "MS-1", 999.0, 5.0, DAY1)]  # H2S sentinel
    monkeypatch.setattr(gw.gc, "fetch_readings",
                        lambda c, since, limit=None: [r for r in new if r["OBJECTID"] > since])
    assert gw.run() == 0
    meas = _measurements(fake)
    # the sentinel H2S is NOT a measured value; the CH4=5 still lands
    assert all("hydrogen_sulfide" not in row[2] or row[3] != 999.0 for row in meas)
    assert len(sent) == 1 and "anomaly" in sent[0][0].lower()   # surfaced as an anomaly


def test_read_error_skips_run_without_rebaselining(monkeypatch):
    fake, sent = _wire(monkeypatch)
    base = [_reading(100 + i, s, 0.0, 5.0) for i, s in enumerate(STATIONS)]
    monkeypatch.setattr(gw.gc, "fetch_baseline", lambda c, station_prefix="MS-": list(base))
    monkeypatch.setattr(gw.gc, "fetch_readings", lambda c, since, limit=None: [])
    gw.run()                                        # establish a cursor
    # Now make the cursor read raise (a transient API blip, not "first run").
    def boom(service, sheet_id):
        raise RuntimeError("transient read error")
    monkeypatch.setattr(gw.sw, "gfl_air_cursor", boom)
    called = []
    monkeypatch.setattr(gw.gc, "fetch_baseline",
                        lambda *a, **k: called.append(1) or list(base))
    assert gw.run() == 0
    assert called == []                             # did NOT re-baseline on a read blip


def test_summary_is_single_update_and_blanks_a_shrunk_station_set(monkeypatch):
    # Written as one padded update (no clear+update crash window); a station going
    # dark must not leave an orphan row, and the cursor must stay correct.
    fake = FakeSheets()
    sw.ensure_gfl_air_tabs(fake, "SID")
    six = [{"station": s, "as_of": "t", "h2s": 0, "h2s_status": "ok", "ch4": 5,
            "ch4_status": "ok", "wind": 1, "direction": 200, "temp": 75,
            "oid": 100 + i, "note": "n"} for i, s in enumerate(STATIONS)]
    calls = []
    orig_clear = fake._values.clear
    fake._values.clear = lambda *a, **k: (calls.append("clear"), orig_clear(*a, **k))[1]
    sw.write_gfl_air_summary(fake, "SID", six, "link")
    assert calls == []                              # never calls clear()
    assert len(_summary(fake)) == 6
    assert sw.gfl_air_cursor(fake, "SID") == 105
    # A later poll sees only 5 stations (MS-6 dark): the 6th row must be blanked.
    sw.write_gfl_air_summary(fake, "SID", six[:5], "link")
    assert len(_summary(fake)) == 5
    assert sw.gfl_air_cursor(fake, "SID") == 104    # no stale 105 orphan


# --- H2S 24-hr rolling average (coder:gfl-air-24h-average) ---------------------
#
# The 72 ppb H2S action level is a 24-HOUR-AVERAGE level, so the H2S exceedance
# alert fires on a rolling per-station AVERAGE (server-side), not one hot hour. CH4
# stays instantaneous. Individual readings still land in Measurements unchanged.

# pure client: the window-cutoff literal + the grouped-stats query/parse -----------

def _ms(y, mo, d, h, mi=0):
    return int(datetime(y, mo, d, h, mi, tzinfo=timezone.utc).timestamp() * 1000)


def test_layer_timestamp_literal_is_fixed_est_all_year():
    # The layer's date fields are fixed EST (Etc/GMT+5, no DST): a UTC instant is written
    # 5 hours earlier in winter AND summer (ADR 014 addendum 2026-11-26).
    assert gc._layer_timestamp_literal(datetime(2026, 7, 18, 5, 0, tzinfo=timezone.utc)) == "2026-07-18 00:00:00"
    assert gc._layer_timestamp_literal(datetime(2026, 11, 22, 17, 0, tzinfo=timezone.utc)) == "2026-11-22 12:00:00"


def test_fetch_h2s_window_avg_uses_timestamp_and_exact_client_window(monkeypatch):
    # The old `date '...'` literal was truncated to midnight EST by the server (live:
    # '00:00', '12:00' and '23:00' returned the same rows), so "24 hours" was 19-43 h.
    # Now: a padded TIMESTAMP filter in fixed EST, then an EXACT epoch filter here.
    captured = {}
    now = datetime(2026, 7, 18, 5, 0, tzinfo=timezone.utc)
    rows = [
        {"LocName": "MS-1", "Date": _ms(2026, 7, 17, 4), "H2S": 90.0, "H2S_Text": "90"},   # 25 h old: OUT
        {"LocName": "MS-1", "Date": _ms(2026, 7, 17, 5), "H2S": 80.0, "H2S_Text": "80"},   # exactly 24 h: OUT (strict >)
        {"LocName": "MS-1", "Date": _ms(2026, 7, 17, 6), "H2S": 3.0, "H2S_Text": "BDL"},
        {"LocName": "MS-1", "Date": _ms(2026, 7, 18, 4), "H2S": 4.0, "H2S_Text": "BDL"},
        {"LocName": "MS-2", "Date": _ms(2026, 7, 18, 4), "H2S": 999.0, "H2S_Text": "TEST"},  # no-data: excluded
        {"LocName": "MS-2", "Date": _ms(2026, 7, 18, 3), "H2S": None, "H2S_Text": "NaN"},    # missing: excluded
        {"LocName": "10-Meter MET Tower", "Date": _ms(2026, 7, 18, 4), "H2S": 5.0, "H2S_Text": "5"},
    ]

    def fake_query(service_url, layer, params, *, timeout=60):
        captured.update(layer=layer, params=params)
        return {"features": [{"attributes": r} for r in rows]}
    monkeypatch.setattr(gc, "_query", fake_query)
    out = gc.fetch_h2s_window_avg({"service_url": "http://svc/FeatureServer", "readings_layer": 4,
                                   "sentinels": {"h2s_ppb": 999}}, 24, now=now)
    where = captured["params"]["where"]
    # cutoff 2026-07-17 05:00Z, padded back 1 h -> 04:00Z -> fixed EST 2026-07-16 23:00.
    assert "TIMESTAMP '2026-07-16 23:00:00'" in where and "date '" not in where
    assert captured["layer"] == 4
    assert out == {"MS-1": {"avg": 3.5, "n": 2}, "MS-2": {"avg": None, "n": 0}}


def test_fetch_h2s_window_avg_raises_on_fetch_error_never_zero(monkeypatch):
    # A failed average query must PROPAGATE (GflAirFetchError), never be read as 0 ppb.
    monkeypatch.setattr(gc, "_query",
                        lambda *a, **k: (_ for _ in ()).throw(gc.GflAirFetchError("down")))
    with pytest.raises(gc.GflAirFetchError):
        gc.fetch_h2s_window_avg({"service_url": "http://svc", "readings_layer": 4}, 24,
                                now=datetime(2026, 7, 18, tzinfo=timezone.utc))


def test_fetch_h2s_window_avg_raises_on_truncated_result(monkeypatch):
    # A partial window must never be averaged as if complete.
    monkeypatch.setattr(gc, "_query", lambda *a, **k: {"features": [], "exceededTransferLimit": True})
    with pytest.raises(gc.GflAirFetchError):
        gc.fetch_h2s_window_avg({"service_url": "http://svc", "readings_layer": 4}, 24,
                                now=datetime(2026, 7, 18, tzinfo=timezone.utc))


def test_fetch_h2s_window_avg_keeps_999_when_sentinel_unconfigured(monkeypatch):
    rows = [{"LocName": "MS-1", "Date": _ms(2026, 7, 18, 4), "H2S": 999.0, "H2S_Text": "999"}]
    monkeypatch.setattr(gc, "_query", lambda *a, **k: {"features": [{"attributes": r} for r in rows]})
    out = gc.fetch_h2s_window_avg({"service_url": "http://svc", "readings_layer": 4,
                                   "sentinels": {"h2s_ppb": None}}, 24,
                                  now=datetime(2026, 7, 18, 5, tzinfo=timezone.utc))
    assert out == {"MS-1": {"avg": 999.0, "n": 1}}          # explicit None -> no sentinel exclusion


def test_fetch_station_window_is_exact_plus_minus_hours(monkeypatch):
    # Context rows are exactly [centre - 2 h, centre + 2 h], whatever the server returns.
    centre = _ms(2026, 11, 22, 3)
    rows = [{"LocName": "MS-4", "Date": _ms(2026, 11, 22, h), "H2S": 0.0, "CH4": float(h)}
            for h in range(0, 7)]
    captured = {}

    def fake_query(service_url, layer, params, *, timeout=60):
        captured.update(params=params)
        return {"features": [{"attributes": r} for r in rows]}
    monkeypatch.setattr(gc, "_query", fake_query)
    got = gc.fetch_station_window({"service_url": "http://svc", "readings_layer": 4}, "MS-4", centre, 2)
    assert [r["CH4"] for r in got] == [1.0, 2.0, 3.0, 4.0, 5.0]
    assert "LocName = 'MS-4'" in captured["params"]["where"]
    assert "TIMESTAMP '2026-11-21 18:59:59'" in captured["params"]["where"]   # 01:00Z - 1 ms - 1 h pad = 23:59:59Z -> EST


# pure watcher: the average -> alert-line decision --------------------------------

def test_h2s_average_alert_lines_fires_when_avg_ge_thr_and_enough_n():
    avgs = {"MS-2": {"avg": 78.0, "n": 20}, "MS-1": {"avg": 3.0, "n": 22}}
    lines, has_exc, notes = gw.h2s_average_alert_lines(avgs, 72, 12, 24)
    assert has_exc and len(lines) == 1 and notes == []
    assert "MS-2" in lines[0] and "24-hr avg" in lines[0] and "78" in lines[0]


def test_h2s_average_alert_lines_suppresses_sparse_window():
    avgs = {"MS-2": {"avg": 78.0, "n": 5}}          # >= 72 but only 5 readings in the window
    lines, has_exc, notes = gw.h2s_average_alert_lines(avgs, 72, 12, 24)
    assert lines == [] and has_exc is False
    assert len(notes) == 1 and "SUPPRESSED" in notes[0] and "MS-2" in notes[0]


def test_h2s_average_alert_lines_silent_below_threshold_or_no_data():
    avgs = {"MS-2": {"avg": 10.0, "n": 24}, "MS-1": {"avg": None, "n": 0}}
    lines, has_exc, notes = gw.h2s_average_alert_lines(avgs, 72, 12, 24)
    assert lines == [] and has_exc is False and notes == []


def test_h2s_average_alert_lines_no_threshold_is_noop():
    avgs = {"MS-2": {"avg": 999.0, "n": 24}}
    lines, has_exc, notes = gw.h2s_average_alert_lines(avgs, None, 12, 24)
    assert lines == [] and has_exc is False and notes == []


# run() flow ----------------------------------------------------------------------

def test_h2s_instantaneous_no_longer_alerts_under_averaging(monkeypatch):
    # A single hot H2S hour (>= 72) with a benign 24-hr average must NOT email — the
    # whole point of the change — but the reading is still archived to Measurements.
    fake, sent = _wire(monkeypatch)
    base = [_reading(100 + i, s, 0.0, 5.0) for i, s in enumerate(STATIONS)]
    monkeypatch.setattr(gw.gc, "fetch_baseline", lambda c, station_prefix="MS-": list(base))
    monkeypatch.setattr(gw.gc, "fetch_readings", lambda c, since, limit=None: [])
    gw.run()                                         # baseline
    new = [_reading(106, "MS-6", 80.0, 5.0, DAY1)]   # one hot H2S hour, CH4 benign
    monkeypatch.setattr(gw.gc, "fetch_readings",
                        lambda c, since, limit=None: [r for r in new if r["OBJECTID"] > since])
    assert gw.run() == 0                             # _wire's default avg {} => benign average
    assert sent == []                                # instantaneous H2S suppressed
    meas = _measurements(fake)
    assert any(row[2] == "hydrogen_sulfide" and row[3] == 80.0 for row in meas)   # still archived


def test_h2s_average_exceedance_alerts_on_zero_instantaneous(monkeypatch):
    # Every instantaneous reading benign (< 72), but the rolling 24-hr per-station
    # average is >= 72 -> ONE URGENT email that names the AVERAGE, not a single reading.
    fake, sent = _wire(monkeypatch)
    base = [_reading(100 + i, s, 0.0, 5.0) for i, s in enumerate(STATIONS)]
    monkeypatch.setattr(gw.gc, "fetch_baseline", lambda c, station_prefix="MS-": list(base))
    monkeypatch.setattr(gw.gc, "fetch_readings", lambda c, since, limit=None: [])
    gw.run()
    new = [_reading(106 + i, s, 3.0, 5.0, DAY1) for i, s in enumerate(STATIONS)]   # all < 72
    monkeypatch.setattr(gw.gc, "fetch_readings",
                        lambda c, since, limit=None: [r for r in new if r["OBJECTID"] > since])
    monkeypatch.setattr(gw.gc, "fetch_h2s_window_avg",
                        lambda *a, **k: {"MS-4": {"avg": 78.0, "n": 20}})
    assert gw.run() == 0
    assert len(sent) == 1
    subj, body = sent[0]
    assert "URGENT" in subj
    assert "MS-4" in body and "78" in body and "24-hr avg" in body


def test_h2s_average_sparse_window_does_not_alert(monkeypatch):
    fake, sent = _wire(monkeypatch)
    base = [_reading(100 + i, s, 0.0, 5.0) for i, s in enumerate(STATIONS)]
    monkeypatch.setattr(gw.gc, "fetch_baseline", lambda c, station_prefix="MS-": list(base))
    monkeypatch.setattr(gw.gc, "fetch_readings", lambda c, since, limit=None: [])
    gw.run()
    new = [_reading(106 + i, s, 3.0, 5.0, DAY1) for i, s in enumerate(STATIONS)]
    monkeypatch.setattr(gw.gc, "fetch_readings",
                        lambda c, since, limit=None: [r for r in new if r["OBJECTID"] > since])
    # avg >= 72 but n below min_readings (12) -> suppressed, no email.
    monkeypatch.setattr(gw.gc, "fetch_h2s_window_avg",
                        lambda *a, **k: {"MS-4": {"avg": 78.0, "n": 4}})
    assert gw.run() == 0
    assert sent == []


def test_h2s_average_query_failure_is_skip_and_warn_not_zero(monkeypatch):
    # A failed average query must not break the poll and must not be read as 0 ppb:
    # the run still completes (measurements recorded), just without an average alert.
    fake, sent = _wire(monkeypatch)
    base = [_reading(100 + i, s, 0.0, 5.0) for i, s in enumerate(STATIONS)]
    monkeypatch.setattr(gw.gc, "fetch_baseline", lambda c, station_prefix="MS-": list(base))
    monkeypatch.setattr(gw.gc, "fetch_readings", lambda c, since, limit=None: [])
    gw.run()
    new = [_reading(106 + i, s, 3.0, 5.0, DAY1) for i, s in enumerate(STATIONS)]
    monkeypatch.setattr(gw.gc, "fetch_readings",
                        lambda c, since, limit=None: [r for r in new if r["OBJECTID"] > since])
    monkeypatch.setattr(gw.gc, "fetch_h2s_window_avg",
                        lambda *a, **k: (_ for _ in ()).throw(gc.GflAirFetchError("down")))
    assert gw.run() == 0                             # poll completes despite the failed avg query
    assert sent == []                                # no average alert, and NOT a false 0-ppb alert
    assert len(_measurements(fake)) > 0              # readings still recorded


def test_h2s_avg_window_zero_restores_instantaneous_and_skips_avg_query(monkeypatch):
    # Rollback lever: h2s_avg_window_hours=0 => instantaneous H2S alerts again AND the
    # average query is never issued.
    cfg = copy.deepcopy(CFG)
    cfg["gfl_air"]["h2s_avg_window_hours"] = 0
    fake, sent = _wire(monkeypatch, cfg)
    called = []
    monkeypatch.setattr(gw.gc, "fetch_h2s_window_avg",
                        lambda *a, **k: called.append(1) or {})
    base = [_reading(100 + i, s, 0.0, 5.0) for i, s in enumerate(STATIONS)]
    monkeypatch.setattr(gw.gc, "fetch_baseline", lambda c, station_prefix="MS-": list(base))
    monkeypatch.setattr(gw.gc, "fetch_readings", lambda c, since, limit=None: [])
    gw.run()
    new = [_reading(106, "MS-6", 80.0, 5.0, DAY1)]   # instantaneous H2S >= 72
    monkeypatch.setattr(gw.gc, "fetch_readings",
                        lambda c, since, limit=None: [r for r in new if r["OBJECTID"] > since])
    assert gw.run() == 0
    assert len(sent) == 1 and "URGENT" in sent[0][0]
    _, body = sent[0]
    assert "H2S=80" in body                          # instantaneous H2S exceedance line restored
    assert called == []                              # average query never issued when window=0


# --- cursor int-parse (the string-max trap) ------------------------------------

def test_cursor_parses_int_not_string_max():
    fake = FakeSheets()
    sw.ensure_gfl_air_tabs(fake, "SID")
    hdr = sw.GFL_AIR_SUMMARY_HEADERS
    j = hdr.index("OBJECTID")
    def row(oid):
        r = ["MS-x", "t", 0, "ok", 5, "ok", 1, 200, 75, oid, "note", "link"]
        return r
    # OBJECTID stored as TEXT ("9" vs "100"): lexicographic max is "9", numeric is 100.
    fake._values._tabs[sw.TAB_GFL_AIR] = [hdr, row("9"), row("100")]
    assert fake._values._tabs[sw.TAB_GFL_AIR][1][j] == "9"
    assert sw.gfl_air_cursor(fake, "SID") == 100


# --- liveness / silent-stall guard (ADR 014 residual) --------------------------
#
# The OBJECTID-reset stall makes `OBJECTID > cursor` return [] FOREVER, which is
# indistinguishable from a healthy quiet. These pin the guard that turns that
# silent zero into ONE same-day "feed appears stale" alert (its own message, not
# an exceedance), fired at most once per stale episode, and always a no-op while
# disabled and on the non-incremental paths.

def _dt(s):
    return datetime.strptime(s, "%Y-%m-%dT%H:%MZ").replace(tzinfo=timezone.utc)


def _ms_ago(**kw):
    """Epoch-ms for a real-now-relative time — the liveness check compares the
    stored As-Of against the real clock, so run()-level tests anchor to now."""
    when = datetime.now(timezone.utc) - timedelta(**kw)
    return int(when.timestamp() * 1000)


# pure decision (now injected — fully deterministic) ----------------------------

def test_liveness_decision_fires_when_stale_and_unwarned():
    warn, days = gw.liveness_decision("2026-07-10T12:00Z", _dt("2026-07-15T12:00Z"), 3, None)
    assert warn is True and days == 5


def test_liveness_decision_silent_when_fresh():
    warn, days = gw.liveness_decision("2026-07-14T13:00Z", _dt("2026-07-15T12:00Z"), 3, None)
    assert warn is False and days == 0


def test_liveness_decision_silent_when_already_warned_same_episode():
    # same As-Of we already alerted on -> once-per-episode gate holds
    warn, _ = gw.liveness_decision("2026-07-10T12:00Z", _dt("2026-07-15T12:00Z"), 3,
                                   "2026-07-10T12:00Z")
    assert warn is False


def test_liveness_decision_rearms_on_a_newer_as_of():
    # feed recovered to a newer reading then stalled again -> different As-Of -> re-warn
    warn, _ = gw.liveness_decision("2026-07-16T00:00Z", _dt("2026-07-20T12:00Z"), 3,
                                   "2026-07-10T12:00Z")
    assert warn is True


def test_liveness_decision_unparseable_as_of_does_not_fire():
    warn, days = gw.liveness_decision("not-a-timestamp", _dt("2026-07-15T12:00Z"), 3, None)
    assert warn is False and days is None


# run() flow --------------------------------------------------------------------

def _baseline_then_zero(monkeypatch, cfg, date_ms):
    """Baseline the tab with readings dated `date_ms`, then wire an empty
    incremental poll. Returns (fake, sent) positioned just before the stale poll."""
    fake, sent = _wire(monkeypatch, cfg)
    base = [_reading(100 + i, s, 0.0, 5.0, date_ms) for i, s in enumerate(STATIONS)]
    monkeypatch.setattr(gw.gc, "fetch_baseline", lambda c, station_prefix="MS-": list(base))
    monkeypatch.setattr(gw.gc, "fetch_readings", lambda c, since, limit=None: [])
    assert gw.run() == 0                       # baseline: no alert, incl. no liveness
    assert sent == []
    return fake, sent


def test_liveness_fires_one_stale_alert_on_zero_readings(monkeypatch):
    fake, sent = _baseline_then_zero(monkeypatch, CFG, _ms_ago(days=10))
    assert gw.run() == 0                        # zero new readings + stale -> fire
    assert len(sent) == 1
    subj, body = sent[0]
    assert "liveness" in subj.lower() and "STALE" in subj
    assert "URGENT" not in subj                 # NOT an exceedance
    assert "not an exceedance" in body.lower()
    assert sw.gfl_air_stale_marker(fake, "SID") is not None   # episode marker recorded


def test_liveness_silent_when_newest_reading_is_fresh(monkeypatch):
    fake, sent = _baseline_then_zero(monkeypatch, CFG, _ms_ago(hours=1))
    assert gw.run() == 0                        # zero new readings but fresh -> silent
    assert sent == []
    assert sw.gfl_air_stale_marker(fake, "SID") is None


def test_liveness_alerts_at_most_once_per_episode(monkeypatch):
    fake, sent = _baseline_then_zero(monkeypatch, CFG, _ms_ago(days=10))
    gw.run()                                    # stale -> 1 alert
    gw.run()                                    # still stale, same As-Of -> no re-alert
    gw.run()
    assert len(sent) == 1


def test_liveness_is_noop_when_disabled(monkeypatch):
    cfg = copy.deepcopy(CFG)
    cfg["gfl_air"]["enabled"] = False
    fake, sent = _wire(monkeypatch, cfg)
    # disabled short-circuits before any poll — never even reaches the liveness path
    monkeypatch.setattr(gw.gc, "fetch_baseline",
                        lambda *a, **k: (_ for _ in ()).throw(AssertionError("no work when disabled")))
    monkeypatch.setattr(gw.gc, "fetch_readings",
                        lambda *a, **k: (_ for _ in ()).throw(AssertionError("no work when disabled")))
    assert gw.run() == 0
    assert sent == []


def test_liveness_not_consulted_on_baseline_path(monkeypatch):
    # First-ever run baselines even from a stale-dated feed and must NOT liveness-alert
    # (the baseline path returns before the zero-readings branch).
    fake, sent = _wire(monkeypatch, CFG)
    base = [_reading(100 + i, s, 0.0, 5.0, _ms_ago(days=30)) for i, s in enumerate(STATIONS)]
    monkeypatch.setattr(gw.gc, "fetch_baseline", lambda c, station_prefix="MS-": list(base))
    monkeypatch.setattr(gw.gc, "fetch_readings",
                        lambda *a, **k: (_ for _ in ()).throw(AssertionError("no fetch on baseline")))
    assert gw.run() == 0
    assert sent == []


def test_liveness_not_consulted_on_over_cap_rebaseline(monkeypatch):
    cfg = copy.deepcopy(CFG)
    cfg["gfl_air"]["max_new_readings_per_run"] = 3
    fake, sent = _baseline_then_zero(monkeypatch, cfg, _ms_ago(days=10))   # stale tab
    # A full-table reinsert takes the OVER-CAP branch, not the zero-readings branch,
    # so liveness must NOT fire even though the tab was stale beforehand.
    reinsert = [_reading(500 + i, STATIONS[i % 6], 0.0, 5.0, _ms_ago(days=10)) for i in range(10)]
    newbase = [_reading(600 + i, s, 0.0, 5.0, _ms_ago(hours=1)) for i, s in enumerate(STATIONS)]
    monkeypatch.setattr(gw.gc, "fetch_readings",
                        lambda c, since, limit=None: list(reinsert)[: (limit or 0) + 1])
    monkeypatch.setattr(gw.gc, "fetch_baseline", lambda c, station_prefix="MS-": list(newbase))
    assert gw.run() == 0
    assert sent == []


def test_liveness_exception_never_breaks_the_poll(monkeypatch):
    fake, sent = _baseline_then_zero(monkeypatch, CFG, _ms_ago(days=10))
    monkeypatch.setattr(gw.sw, "gfl_air_latest_as_of",
                        lambda *a, **k: (_ for _ in ()).throw(RuntimeError("boom")))
    assert gw.run() == 0                        # poll completes cleanly despite the error
    assert sent == []                           # error swallowed, no alert


def test_liveness_unparseable_as_of_no_false_alert(monkeypatch):
    fake, sent = _baseline_then_zero(monkeypatch, CFG, _ms_ago(days=10))
    # Blank out every stored As-Of: freshness can't be computed -> no misleading alert.
    asof = sw.GFL_AIR_SUMMARY_HEADERS.index("As-Of (UTC)")
    for r in fake._values._tabs[sw.TAB_GFL_AIR][1:]:
        if len(r) > asof:
            r[asof] = ""
    assert gw.run() == 0
    assert sent == []


# marker isolation (column N must not disturb the station snapshot) --------------

def test_gfl_air_stale_marker_roundtrips_and_survives_a_snapshot_write():
    fake = FakeSheets()
    sw.ensure_gfl_air_tabs(fake, "SID")
    six = [{"station": s, "as_of": "2026-07-10T12:00Z", "h2s": 0, "h2s_status": "ok",
            "ch4": 5, "ch4_status": "ok", "wind": 1, "direction": 200, "temp": 75,
            "oid": 100 + i, "note": "n"} for i, s in enumerate(STATIONS)]
    sw.write_gfl_air_summary(fake, "SID", six, "link")
    assert sw.gfl_air_stale_marker(fake, "SID") is None
    sw.set_gfl_air_stale_marker(fake, "SID", "2026-07-10T12:00Z")
    assert sw.gfl_air_stale_marker(fake, "SID") == "2026-07-10T12:00Z"
    # column-N marker leaves the snapshot / cursor / latest-As-Of untouched
    assert len(_summary(fake)) == 6
    assert sw.gfl_air_cursor(fake, "SID") == 105
    assert sw.gfl_air_latest_as_of(fake, "SID") == "2026-07-10T12:00Z"
    # and a fresh REPLACE snapshot write (over A:L) does NOT wipe the marker
    sw.write_gfl_air_summary(fake, "SID", six, "link")
    assert sw.gfl_air_stale_marker(fake, "SID") == "2026-07-10T12:00Z"


def test_gfl_air_latest_as_of_takes_the_newest_and_ignores_non_reading_rows():
    fake = FakeSheets()
    sw.ensure_gfl_air_tabs(fake, "SID")
    six = [{"station": s, "as_of": f"2026-07-1{i}T00:00Z", "h2s": 0, "h2s_status": "ok",
            "ch4": 5, "ch4_status": "ok", "wind": 1, "direction": 200, "temp": 75,
            "oid": 100 + i, "note": "n"} for i, s in enumerate(STATIONS)]
    sw.write_gfl_air_summary(fake, "SID", six, "link")
    assert sw.gfl_air_latest_as_of(fake, "SID") == "2026-07-15T00:00Z"   # max across stations
    assert sw.gfl_air_latest_as_of(fake, "SID") is not None


# --- Consolidated ACTION-LEVEL SCREENING system (ADR 039) ----------------------
# Replaces the per-station CH4-40 watch. Per-(station,gas) open/close episodes on
# the CJ action levels (H2S 30 ppb / ¶def T, CH4 40 ppm / ¶def U), ONE consolidated
# SCREENING (open) + ONE CLOSEOUT (close) email per run, a durable episode log, and
# the mandatory screening legal framing. Pure engine + formatters + sheet-state +
# run() integration; the documented backtest anchors are encoded as hermetic fixtures.

WT = {"h2s_ppb": 30, "ch4_ppm": 40}          # the CJ action-level watch tier (ADR 039)


def _r(oid, station, h2s, ch4, ms, *, h2s_text="", ch4_text=""):
    return _reading(oid, station, h2s, ch4, ms, h2s_text=h2s_text, ch4_text=ch4_text)


def _elev(oid, station, h2s, ch4, ms):
    """A reading with realistic _Text (numeric string, or 'BDL' only for a true 0) —
    so an elevated value is never mislabeled BDL/no-data in the monitor table."""
    return _reading(oid, station, h2s, ch4, ms,
                    h2s_text=("BDL" if h2s == 0 else str(h2s)), ch4_text=str(ch4))


# ----- pure episode engine (process_episodes) --------------------------------

def test_episode_opens_on_strict_above_and_closes_on_return_below():
    rs = [_r(1, "MS-2", 10, 5, DAY0),
          _r(2, "MS-2", 45, 5, DAY0 + 3600_000),      # opens (H2S 45 > 30)
          _r(3, "MS-2", 154.8, 5, DAY0 + 7200_000),   # peak
          _r(4, "MS-2", 12, 5, DAY0 + 10800_000)]     # closes (12 <= 30)
    res = gw.process_episodes(rs, WT, SENT, {})
    assert len(res.opened) == 1
    assert res.opened[0]["station"] == "MS-2" and res.opened[0]["gas"] == "h2s"
    assert len(res.closed) == 1
    c = res.closed[0]
    assert c["peak_value"] == 154.8 and c["opened_value"] == 45 and c["cleared_value"] == 12
    assert c["n_over"] == 2 and c["duration_hours"] == 2.0 and c["source"] == "CJ ¶def T"
    assert res.state == {}                             # re-armed


def test_episode_strictly_above_not_at_the_benchmark():
    # EXACTLY at the benchmark is NOT flagged (¶5.5 "above"); just-above IS.
    assert gw.process_episodes([_r(1, "MS-1", 30.0, 5, DAY0)], WT, SENT, {}).opened == []
    assert gw.process_episodes([_r(1, "MS-1", 30.1, 5, DAY0)], WT, SENT, {}).opened != []
    assert gw.process_episodes([_r(1, "MS-1", 1, 40.0, DAY0)], WT, SENT, {}).opened == []
    assert gw.process_episodes([_r(1, "MS-1", 1, 40.1, DAY0)], WT, SENT, {}).opened != []


def test_episode_per_station_gas_independence():
    # MS-2 H2S and MS-2 CH4 open as two independent episodes (the (station,gas) key).
    res = gw.process_episodes([_r(1, "MS-2", 45, 100, DAY0)], WT, SENT, {})
    assert {(o["station"], o["gas"]) for o in res.opened} == {("MS-2", "h2s"), ("MS-2", "ch4")}
    # A PRIOR open CH4 episode must not stop a fresh H2S open for the same station.
    prev = {"MS-2|ch4": {"event_id": "X", "threshold": 40.0,
                         "opened_at": gc.reading_iso({"Date": DAY0}), "opened_value": 100,
                         "peak_value": 100, "peak_at": gc.reading_iso({"Date": DAY0}), "n_over": 1}}
    res2 = gw.process_episodes([_r(2, "MS-2", 45, 100, DAY0 + 3600_000)], WT, SENT, prev)
    assert [(o["station"], o["gas"]) for o in res2.opened] == [("MS-2", "h2s")]  # only H2S is new


def test_episode_no_data_never_opens_or_closes():
    # sentinel (999 H2S / 99999 CH4) and TEST-texted readings are no-data.
    assert gw.process_episodes([_r(1, "MS-1", 999.0, 5, DAY0)], WT, SENT, {}).opened == []
    assert gw.process_episodes([_r(1, "MS-1", 5, 99999.0, DAY0)], WT, SENT, {}).opened == []
    assert gw.process_episodes(
        [_r(1, "MS-1", 5, 999.0, DAY0, ch4_text="TEST")], WT, SENT, {}).opened == []
    # A no-data reading while OPEN does not close (recovery must be a real reading).
    prev = {"MS-1|h2s": {"event_id": "X", "threshold": 30.0,
                         "opened_at": gc.reading_iso({"Date": DAY0}), "opened_value": 45,
                         "peak_value": 45, "peak_at": gc.reading_iso({"Date": DAY0}), "n_over": 1}}
    res = gw.process_episodes([_r(2, "MS-1", 999.0, 5, DAY0 + 3600_000)], WT, SENT, prev)
    assert res.closed == [] and "MS-1|h2s" in res.state


def test_episode_spans_multiple_runs_tracks_cross_run_peak_closes_once():
    res1 = gw.process_episodes([_r(1, "MS-2", 45, 5, DAY0)], WT, SENT, {})
    assert len(res1.opened) == 1 and res1.closed == []
    res2 = gw.process_episodes([_r(2, "MS-2", 154.8, 5, DAY0 + 3600_000)], WT, SENT, res1.state)
    assert res2.opened == [] and res2.closed == []            # continuing: no re-alert
    assert res2.state["MS-2|h2s"]["peak_value"] == 154.8      # cross-run peak tracked
    res3 = gw.process_episodes([_r(3, "MS-2", 10, 5, DAY0 + 7200_000)], WT, SENT, res2.state)
    assert res3.opened == [] and len(res3.closed) == 1
    c = res3.closed[0]
    assert c["peak_value"] == 154.8 and c["duration_hours"] == 2.0 and c["n_over"] == 2


def test_episode_open_and_close_within_one_run_appears_in_both():
    rs = [_r(1, "MS-3", 326.9, 5, DAY0), _r(2, "MS-3", 1.0, 5, DAY0 + 3600_000)]
    res = gw.process_episodes(rs, WT, SENT, {})
    assert len(res.opened) == 1 and len(res.closed) == 1 and res.state == {}
    assert res.closed[0]["peak_value"] == 326.9 and res.closed[0]["duration_hours"] == 1.0


def test_episode_event_id_is_et_dated_and_seq_disambiguates_dual_gas():
    # The 2025-06-19T01:00Z MS-3 spike is 2025-06-18 in ET; the Event ID uses ET.
    ms = int(datetime(2025, 6, 19, 1, 0, tzinfo=timezone.utc).timestamp() * 1000)
    res = gw.process_episodes([_r(1, "MS-3", 326.9, 45, ms)], WT, SENT, {})
    assert sorted(o["event_id"] for o in res.opened) == [
        "AHL-2025-06-18-MS3-001", "AHL-2025-06-18-MS3-002"]


def test_episode_event_id_seq_is_monotonic_within_a_run_on_reopen():
    # open, close, reopen, close, reopen (same station + ET-day) -> 001, 002, 003 — a
    # freed number is never reused, so the Event IDs in one run's emails/log are all
    # distinct (a same-day reopen does not collide with the earlier episode's ID).
    ms = int(datetime(2024, 2, 22, 8, 0, tzinfo=timezone.utc).timestamp() * 1000)
    rs = [_r(1, "MS-2", 35, 5, ms), _r(2, "MS-2", 20, 5, ms + 3600_000),
          _r(3, "MS-2", 40, 5, ms + 7200_000), _r(4, "MS-2", 10, 5, ms + 10800_000),
          _r(5, "MS-2", 50, 5, ms + 14400_000)]
    res = gw.process_episodes(rs, WT, SENT, {})
    assert [o["event_id"] for o in res.opened] == [
        "AHL-2024-02-22-MS2-001", "AHL-2024-02-22-MS2-002", "AHL-2024-02-22-MS2-003"]


# ----- pure email formatters -------------------------------------------------

def _opened(station, gas, val, ms, *, peak=None, peak_ms=None):
    iso = gc.reading_iso({"Date": ms})
    return {"station": station, "gas": gas, "event_id": gw._event_id(station, iso, 1),
            "threshold": float(WT[gc.gas_cfgkey(gas)]), "opened_at": iso, "opened_value": val,
            "peak_value": peak if peak is not None else val,
            "peak_at": gc.reading_iso({"Date": peak_ms or ms}), "n_over": 1}


def test_is_historical_pure():
    now = datetime(2026, 7, 14, 18, 0, tzinfo=timezone.utc)    # 2 PM ET, 2026-07-14
    assert gw.is_historical(["2026-06-19T01:00Z"], now) is True         # weeks old -> historical
    assert gw.is_historical(["2026-07-14T17:00Z"], now) is False        # 1 PM ET today -> live
    # A yesterday-evening excursion detected by the next morning's daily run is the
    # COMMON case and must read LIVE, not "NOT A LIVE INCIDENT" (the fix for the daily
    # cadence): 2026-07-13T23:00Z = 7 PM ET 07-13, one ET day before today.
    assert gw.is_historical(["2026-07-13T23:00Z"], now) is False        # yesterday -> live
    assert gw.is_historical(["2026-07-12T12:00Z"], now) is True         # 2 ET days old -> historical
    assert gw.is_historical([], now) is False                          # unknown -> not historical


# ----- sheet_writer: episode-state store (column O) + episode log tab ---------

def test_gfl_air_episode_state_roundtrips_and_survives_a_snapshot_write():
    fake = FakeSheets()
    sw.ensure_gfl_air_tabs(fake, "SID")
    six = [{"station": s, "as_of": "2026-07-10T12:00Z", "h2s": 0, "h2s_status": "ok",
            "ch4": 5, "ch4_status": "ok", "wind": 1, "direction": 200, "temp": 75,
            "oid": 100 + i, "note": "n"} for i, s in enumerate(STATIONS)]
    sw.write_gfl_air_summary(fake, "SID", six, "link")
    assert sw.gfl_air_episode_state(fake, "SID") == {}
    state = {"MS-2|h2s": {"event_id": "AHL-2026-07-13-MS2-001", "threshold": 30.0,
                          "opened_at": "2026-07-13T05:00Z", "opened_value": 45.0,
                          "peak_value": 154.8, "peak_at": "2026-07-13T09:00Z", "n_over": 5}}
    sw.set_gfl_air_episode_state(fake, "SID", state)
    assert sw.gfl_air_episode_state(fake, "SID") == state
    # survives a REPLACE snapshot write and coexists with the column-N stale marker
    sw.set_gfl_air_stale_marker(fake, "SID", "2026-07-10T12:00Z")
    sw.write_gfl_air_summary(fake, "SID", six, "link")
    assert sw.gfl_air_episode_state(fake, "SID") == state
    assert sw.gfl_air_stale_marker(fake, "SID") == "2026-07-10T12:00Z"
    assert len(_summary(fake)) == 6


def test_gfl_air_episode_state_empty_on_blank_garbage_or_legacy_array():
    fake = FakeSheets()
    sw.ensure_gfl_air_tabs(fake, "SID")
    assert sw.gfl_air_episode_state(fake, "SID") == {}          # blank cell
    for junk in ("not json", '["MS-2"]'):                       # garbage + the LEGACY array
        fake.values().update(spreadsheetId="SID", range=f"'{sw.TAB_GFL_AIR}'!O2",
                             valueInputOption="RAW", body={"values": [[junk]]}).execute()
        assert sw.gfl_air_episode_state(fake, "SID") == {}      # fail-safe: re-derive


def test_perimeter_episode_rows_content():
    ep = gw._close_record(
        "MS-2", "h2s",
        {"event_id": "AHL-2026-07-13-MS2-001", "threshold": 30.0,
         "opened_at": "2026-07-13T09:00Z", "opened_value": 45.0,
         "peak_value": 154.8, "peak_at": "2026-07-13T13:00Z", "n_over": 3},
        "2026-07-13T15:00Z", 12.0)
    rows = gw.perimeter_episode_rows([ep], "2026-09-10T13:00:00Z")
    assert len(rows) == 1 and len(rows[0]) == len(sw.PERIMETER_EPISODE_HEADERS)
    r = rows[0]
    assert r[0] == "MS-2" and r[1] == "H2S" and r[2] == "30"
    assert r[9] == "6" and r[10] == 3 and r[11] == "CJ ¶def T"   # duration, n_over, source
    assert "ET" in r[3] and r[12] == "AHL-2026-07-13-MS2-001"


def test_ensure_perimeter_episodes_tab_and_append():
    fake = FakeSheets()
    sw.ensure_perimeter_episodes_tab(fake, "SID")
    assert sw.TAB_PERIMETER_EPISODES in fake._values._tabs
    sw.append_rows(fake, "SID", sw.TAB_PERIMETER_EPISODES,
                   [["MS-1", "H2S"] + [""] * (len(sw.PERIMETER_EPISODE_HEADERS) - 2)])
    assert len(fake._values._tabs[sw.TAB_PERIMETER_EPISODES]) == 2   # header + 1


# ----- run() integration -----------------------------------------------------

_WATCH_RECIPIENTS = ["arbor-hills@trishakunst.com"]


def _watch_cfg():
    cfg = copy.deepcopy(CFG)
    cfg["gfl_air"]["watch_thresholds"] = {"h2s_ppb": 30, "ch4_ppm": 40}
    cfg["gfl_air"]["watch_alert_recipients"] = list(_WATCH_RECIPIENTS)
    cfg["gfl_air"]["expected_stations"] = list(STATIONS)   # the roster (coder:h2s-roster-count)
    return cfg


def _wire_with_recipients(monkeypatch, cfg):
    fake = FakeSheets()
    sent = []                     # (subj, body, recipients)
    monkeypatch.delenv("GFL_AIR_WATCH_RECIPIENTS_EXTRA", raising=False)
    monkeypatch.setenv("GSHEET_ID", "SID")
    monkeypatch.setattr(gw, "load_config", lambda: copy.deepcopy(cfg))
    monkeypatch.setattr(gw.dc, "sheets_service", lambda: fake)
    monkeypatch.setattr(gw.ea, "send_email",
                        lambda subj, body, c, recipients=None, **kw: sent.append((subj, body, recipients)))
    monkeypatch.setattr(gw.gc, "fetch_h2s_window_avg", lambda *a, **k: {})
    monkeypatch.setattr(gw.gc, "fetch_station_coords", lambda *a, **k: {})
    monkeypatch.setattr(gw.gc, "fetch_station_window", lambda *a, **k: [])
    return fake, sent


def _baseline_then(monkeypatch):
    base = [_reading(100 + i, s, 0.0, 5.0) for i, s in enumerate(STATIONS)]
    monkeypatch.setattr(gw.gc, "fetch_baseline", lambda c, station_prefix="MS-": list(base))
    monkeypatch.setattr(gw.gc, "fetch_readings", lambda c, since, limit=None: [])
    gw.run()                                                    # baseline -> cursor 105


def test_run_empty_watch_recipients_is_display_only(monkeypatch):
    cfg = copy.deepcopy(CFG)
    cfg["gfl_air"]["watch_thresholds"] = {"h2s_ppb": 30, "ch4_ppm": 40}   # no recipients
    fake, sent = _wire(monkeypatch, cfg)
    _baseline_then(monkeypatch)
    new = [_elev(106 + i, s, 0.0, 5.0, DAY1) for i, s in enumerate(STATIONS)]
    new[2] = _elev(108, "MS-3", 45.0, 5.0, DAY1)                 # MS-3 H2S 45 (>30 watch)
    monkeypatch.setattr(gw.gc, "fetch_readings",
                        lambda c, since, limit=None: [r for r in new if r["OBJECTID"] > since])
    assert gw.run() == 0
    assert sent == []                                           # display-only: no email
    assert sw.gfl_air_episode_state(fake, "SID") == {}          # engine skipped entirely
    ms3 = next(r for r in _summary(fake) if r[0] == "MS-3")
    assert ms3[3] == "watch"                                    # H2S Status column shows 'watch'


def test_run_configured_sends_one_consolidated_screening_email(monkeypatch):
    fake, sent = _wire_with_recipients(monkeypatch, _watch_cfg())
    _baseline_then(monkeypatch)
    new = [_elev(106 + i, s, 0.0, 5.0, DAY1) for i, s in enumerate(STATIONS)]
    new[2] = _elev(108, "MS-3", 0.0, 45.0, DAY1)                # MS-3 CH4 opens (>40)
    monkeypatch.setattr(gw.gc, "fetch_readings",
                        lambda c, since, limit=None: [r for r in new if r["OBJECTID"] > since])
    assert gw.run() == 0
    assert len(sent) == 1
    subj, body, recipients = sent[0]
    assert "SCREENING ALERT" in subj and "URGENT" not in subj
    assert recipients == _WATCH_RECIPIENTS
    assert "MS-3" in body and "Arbor Hills Landfill, Inc. (AHL)" in body
    assert "MS-3|ch4" in sw.gfl_air_episode_state(fake, "SID")


def test_run_five_stations_same_hour_open_is_one_email(monkeypatch):
    fake, sent = _wire_with_recipients(monkeypatch, _watch_cfg())
    _baseline_then(monkeypatch)
    new = [_elev(106 + i, s, 0.0, 5.0, DAY1) for i, s in enumerate(STATIONS)]
    for i, v in [(0, 77.1), (1, 78.0), (2, 73.8), (3, 73.5), (5, 74.5)]:   # MS-1,2,3,4,6
        new[i] = _elev(106 + i, STATIONS[i], v, 5.0, DAY1)
    monkeypatch.setattr(gw.gc, "fetch_readings",
                        lambda c, since, limit=None: [r for r in new if r["OBJECTID"] > since])
    assert gw.run() == 0
    assert len(sent) == 1                                       # ONE consolidated email
    subj, body, _ = sent[0]
    for st in ("MS-1", "MS-2", "MS-3", "MS-4", "MS-6"):
        assert st in subj
    assert "MS-5" not in subj                                   # MS-5 (5/0) not flagged
    st_state = sw.gfl_air_episode_state(fake, "SID")
    assert sum(1 for k in st_state if k.endswith("|h2s")) == 5


def test_run_extra_env_merges_and_dedupes_recipients(monkeypatch):
    fake, sent = _wire_with_recipients(monkeypatch, _watch_cfg())
    monkeypatch.setenv("GFL_AIR_WATCH_RECIPIENTS_EXTRA",
                       "extra@example.com, arbor-hills@trishakunst.com")   # 2nd dups config
    _baseline_then(monkeypatch)
    new = [_elev(106 + i, s, 0.0, 5.0, DAY1) for i, s in enumerate(STATIONS)]
    new[2] = _elev(108, "MS-3", 0.0, 45.0, DAY1)
    monkeypatch.setattr(gw.gc, "fetch_readings",
                        lambda c, since, limit=None: [r for r in new if r["OBJECTID"] > since])
    assert gw.run() == 0
    assert len(sent) == 1
    assert sent[0][2] == ["arbor-hills@trishakunst.com", "extra@example.com"]


def test_run_continuing_then_recovery_then_reenter(monkeypatch):
    fake, sent = _wire_with_recipients(monkeypatch, _watch_cfg())
    _baseline_then(monkeypatch)

    def poll(oid, ch4, ms):
        rows = [_elev(oid, "MS-3", 0.0, ch4, ms)]
        monkeypatch.setattr(gw.gc, "fetch_readings",
                            lambda c, since, limit=None: [r for r in rows if r["OBJECTID"] > since])
        return gw.run()

    assert poll(106, 45.0, DAY1) == 0                           # opens -> SCREENING (1)
    assert len(sent) == 1 and "SCREENING ALERT" in sent[0][0]
    assert "MS-3|ch4" in sw.gfl_air_episode_state(fake, "SID")

    assert poll(107, 46.0, DAY1 + 3600_000) == 0                # continues -> NO email
    assert len(sent) == 1

    assert poll(108, 10.0, DAY1 + 7200_000) == 0                # recovers -> CLOSEOUT (2)
    assert len(sent) == 2 and "returned below" in sent[1][0]
    assert sw.gfl_air_episode_state(fake, "SID") == {}
    assert len(fake._values._tabs.get(sw.TAB_PERIMETER_EPISODES, [])) == 2   # header + 1 closed row

    assert poll(109, 47.0, DAY1 + 10800_000) == 0               # re-enters -> fresh SCREENING (3)
    assert len(sent) == 3
    assert "MS-3|ch4" in sw.gfl_air_episode_state(fake, "SID")


def test_run_screening_email_best_effort_state_committed_on_send_failure(monkeypatch):
    # A failed SCREENING send must not crash and must not lose the episode STATE
    # (committed like the cursor; the email is best-effort, matching the exceedance
    # email). Because state is committed, a continuing reading does NOT re-alert (the
    # OPEN email is not retried — documented ADR-039 posture); the CLOSEOUT still fires.
    cfg = _watch_cfg()
    fake = FakeSheets()
    monkeypatch.delenv("GFL_AIR_WATCH_RECIPIENTS_EXTRA", raising=False)
    monkeypatch.setenv("GSHEET_ID", "SID")
    monkeypatch.setattr(gw, "load_config", lambda: copy.deepcopy(cfg))
    monkeypatch.setattr(gw.dc, "sheets_service", lambda: fake)
    monkeypatch.setattr(gw.gc, "fetch_h2s_window_avg", lambda *a, **k: {})
    monkeypatch.setattr(gw.gc, "fetch_station_coords", lambda *a, **k: {})
    monkeypatch.setattr(gw.gc, "fetch_station_window", lambda *a, **k: [])
    base = [_reading(100 + i, s, 0.0, 5.0) for i, s in enumerate(STATIONS)]
    monkeypatch.setattr(gw.gc, "fetch_baseline", lambda c, station_prefix="MS-": list(base))
    monkeypatch.setattr(gw.gc, "fetch_readings", lambda c, since, limit=None: [])

    def boom(*a, **k):
        raise RuntimeError("SMTP down")
    monkeypatch.setattr(gw.ea, "send_email", boom)
    gw.run()                                                    # baseline

    r1 = [_elev(106, "MS-3", 0.0, 45.0, DAY1)]
    monkeypatch.setattr(gw.gc, "fetch_readings",
                        lambda c, since, limit=None: [r for r in r1 if r["OBJECTID"] > since])
    assert gw.run() == 0                                        # best-effort: never crashes
    assert "MS-3|ch4" in sw.gfl_air_episode_state(fake, "SID")  # STATE committed despite send fail

    sent = []
    monkeypatch.setattr(gw.ea, "send_email",
                        lambda subj, body, c, recipients=None, **kw: sent.append((subj, body, recipients)))
    r2 = [_elev(107, "MS-3", 0.0, 46.0, DAY1 + 3600_000)]        # continuing
    monkeypatch.setattr(gw.gc, "fetch_readings",
                        lambda c, since, limit=None: [r for r in r2 if r["OBJECTID"] > since])
    assert gw.run() == 0
    assert sent == []                                           # OPEN not retried (episode open)

    r3 = [_elev(108, "MS-3", 0.0, 10.0, DAY1 + 7200_000)]        # closes
    monkeypatch.setattr(gw.gc, "fetch_readings",
                        lambda c, since, limit=None: [r for r in r3 if r["OBJECTID"] > since])
    assert gw.run() == 0
    assert len(sent) == 1 and "returned below" in sent[0][0]    # CLOSEOUT still fires


def test_run_exceedance_tier_unchanged_and_independent_of_episode_engine(monkeypatch):
    # A CH4 exceedance (>= 12500 in the fixture) still emails [URGENT] to the DEFAULT
    # full list (recipients None), untouched. An H2S action-level crossing on another
    # station opens an episode -> a SEPARATE consolidated SCREENING email to the watch
    # list. The two tiers fire independently, to different audiences.
    fake, sent = _wire_with_recipients(monkeypatch, _watch_cfg())
    _baseline_then(monkeypatch)
    new = [_elev(106 + i, s, 0.0, 5.0, DAY1) for i, s in enumerate(STATIONS)]
    new[2] = _elev(108, "MS-3", 45.0, 5.0, DAY1)                # MS-3 H2S 45 (action-level watch)
    new[4] = _elev(110, "MS-5", 0.0, 20000.0, DAY1)            # MS-5 CH4 >= 12500 exceedance
    monkeypatch.setattr(gw.gc, "fetch_readings",
                        lambda c, since, limit=None: [r for r in new if r["OBJECTID"] > since])
    assert gw.run() == 0
    urgent = [s for s in sent if "URGENT" in s[0]]
    screening = [s for s in sent if "SCREENING ALERT" in s[0]]
    assert len(urgent) == 1 and urgent[0][2] is None            # exceedance -> full list, unchanged
    assert "20000" in urgent[0][1]
    assert len(screening) == 1 and screening[0][2] == _WATCH_RECIPIENTS
    assert "MS-3" in screening[0][1]                            # H2S action-level episode present


# --- durable air-readings exhibit (ADR 026): select_capture_rows + gating -------

def test_select_capture_keeps_every_elevated_reading():
    # A watch (CH4>=40) and an H2S exceedance are BOTH kept, even inside one
    # baseline window — the full elevated series is captured.
    rows = [
        _reading(1, "MS-1", 3.0, 20.0, DAY0),                 # ok  -> baseline (first, kept)
        _reading(2, "MS-1", 3.0, 100.0, DAY0 + 60_000),       # CH4 100 -> watch -> kept
        _reading(3, "MS-1", 80.0, 5.0, DAY0 + 120_000),       # H2S 80 -> exceedance -> kept
    ]
    kept = gw.select_capture_rows(rows, THRESH, SENT, WATCH, 8, "MS-")
    assert [k["oid"] for k in kept] == [1, 2, 3]
    assert kept[1]["ch4_ppm"] == 100.0 and kept[2]["h2s_ppb"] == 80.0


def test_select_capture_baseline_downsamples_calm_readings():
    # Three calm readings 1h apart -> only the first survives the 8h baseline window.
    rows = [_reading(i, "MS-1", 3.0, 20.0, DAY0 + i * 3_600_000) for i in range(3)]
    kept = gw.select_capture_rows(rows, THRESH, SENT, WATCH, 8, "MS-")
    assert len(kept) == 1 and kept[0]["oid"] == 0


def test_select_capture_baseline_keeps_after_window_elapses():
    rows = [_reading(1, "MS-1", 3.0, 20.0, DAY0),
            _reading(2, "MS-1", 3.0, 20.0, DAY0 + 9 * 3_600_000)]  # >8h later
    kept = gw.select_capture_rows(rows, THRESH, SENT, WATCH, 8, "MS-")
    assert len(kept) == 2


def test_select_capture_filters_non_perimeter_and_maps_fields():
    rows = [_reading(1, "10-Meter MET Tower", 3.0, 20.0, DAY0),   # non-MS- -> dropped
            _reading(2, "MS-2", 5.0, 30.0, DAY0, temp=61.0, speed=2.5, direction=310)]
    kept = gw.select_capture_rows(rows, THRESH, SENT, WATCH, 8, "MS-")
    assert len(kept) == 1
    row = kept[0]
    assert set(row) >= {"monitor_id", "timestamp", "h2s_ppb", "ch4_ppm",
                        "wind_direction", "wind_speed", "temp", "oid"}
    assert row["monitor_id"] == "MS-2" and row["temp"] == 61.0
    assert row["wind_speed"] == 2.5 and row["wind_direction"] == 310


def test_select_capture_mode_all_keeps_every_perimeter_reading():
    # Calm readings 1h apart that "sample" mode would downsample to one.
    rows = [_reading(i, "MS-1", 0.0, 2.0, DAY0 + i * 3_600_000) for i in range(5)]
    rows.append(_reading(9, "10-Meter MET Tower", 0.0, 2.0, DAY0))   # still dropped
    kept = gw.select_capture_rows(rows, THRESH, SENT, WATCH, 8, "MS-", mode="all")
    assert [k["oid"] for k in kept] == [0, 1, 2, 3, 4]
    assert len(gw.select_capture_rows(rows, THRESH, SENT, WATCH, 8, "MS-")) == 1   # default


def test_capture_row_keeps_labels_and_every_raw_field():
    r = _reading(7, "MS-3", 3.1, 12.0, DAY0, h2s_text="BDL", ch4_text="12")
    r.update(Relative_Humidity=81.0, Barometric_Pressure=29.1, Direction_Text="NW")
    row = gw._capture_row(r)
    assert row["h2s_ppb"] == 3.1 and row["h2s_text"] == "BDL"     # number AND label
    assert row["ch4_ppm"] == 12.0 and row["ch4_text"] == "12"
    assert row["raw"] == r and row["raw"] is not r                # verbatim copy
    r["H2S"] = 99.0
    assert row["raw"]["H2S"] == 3.1                               # not aliased


def test_reading_fields_request_every_measurement_field():
    for f in ("H2S", "CH4", "H2S_Text", "CH4_Text", "Speed", "Direction", "Temp",
              "Relative_Humidity", "Barometric_Pressure", "Direction_Text", "Date_Text"):
        assert f in gc._READING_FIELDS.split(",")


def test_live_config_captures_every_reading():
    import config_loader
    cap = config_loader.load_config()["gfl_air"]["capture"]
    assert cap["enabled"] is True and cap["mode"] == "all"


def test_capture_mode_normalizes_and_fails_safe_to_all():
    assert gw.capture_mode({"capture": {"mode": " ALL "}}) == "all"
    assert gw.capture_mode({"capture": {"mode": "sample"}}) == "sample"
    assert gw.capture_mode({"capture": {"mode": "full"}}) == "all"      # typo -> keep MORE
    assert gw.capture_mode({}) == "sample"                              # legacy default
    assert gw.capture_mode({"capture": {"mode": None}}) == "all"        # empty -> keep MORE


def test_capture_payload_with_raw_round_trips_as_json():
    r = _reading(7, "MS-3", 3.1, 12.0, DAY0, h2s_text="BDL", ch4_text="12")
    r.update(Relative_Humidity=81.0, Barometric_Pressure=None, Date_Text="10/05/2026, 01:00 PM")
    rows = [gw._capture_row(r)]
    back = json.loads(json.dumps({"readings": rows}, sort_keys=True))["readings"][0]
    assert back["raw"] == r and back["h2s_text"] == "BDL"


def test_query_readings_falls_back_to_core_fields_on_arcgis_error(monkeypatch):
    calls = []

    def fake(url, layer, params, **k):
        calls.append(params["outFields"])
        if params["outFields"] == gc._READING_FIELDS:
            raise gc.GflAirFetchError("ArcGIS error from U: Invalid field Relative_Humidity")
        return {"features": []}
    monkeypatch.setattr(gc, "_query", fake)
    gc.fetch_readings({"service_url": "U"}, 5)
    assert calls == [gc._READING_FIELDS, gc._CORE_READING_FIELDS]


def test_query_readings_does_not_retry_network_errors(monkeypatch):
    calls = []

    def down(url, layer, params, **k):
        calls.append(1)
        raise gc.GflAirFetchError("GET U failed: timed out")
    monkeypatch.setattr(gc, "_query", down)
    with pytest.raises(gc.GflAirFetchError):
        gc.fetch_readings({"service_url": "U"}, 5)
    assert calls == [1]


# 2026-10-31 and 2026-12-02: the live server answered the extended field list with an
# ArcGIS error body `code 503, "User couldn't access this resource ... mapserver"` — a
# server hiccup, not a renamed field (a real field rejection answers code 400, verified
# live 2026-12-02). The client misread it as a schema change, captured the day's readings
# with the core fields only, and the run exited 1. A 5xx now retries the SAME query first.

def _arcgis_err(code):
    return gc.GflAirFetchError(
        f"ArcGIS error from U: {{'code': {code}, 'message': 'x', 'details': []}}",
        arcgis_code=code)


def test_query_readings_retries_same_fields_after_transient_503(monkeypatch):
    calls, slept = [], []
    monkeypatch.setattr(gc, "_sleep", slept.append)

    def flaky(url, layer, params, **k):
        calls.append(params["outFields"])
        if len(calls) == 1:
            raise _arcgis_err(503)
        return {"features": []}
    monkeypatch.setattr(gc, "_query", flaky)
    gc.FIELDS_FALLBACK_USED = False
    gc.fetch_readings({"service_url": "U"}, 5)
    assert calls == [gc._READING_FIELDS, gc._READING_FIELDS]   # same projection, no fallback
    assert gc.FIELDS_FALLBACK_USED is False
    assert slept == [gc.TRANSIENT_BACKOFF_S]


def test_query_readings_falls_back_only_after_the_503_persists(monkeypatch):
    calls = []
    monkeypatch.setattr(gc, "_sleep", lambda s: None)

    def down(url, layer, params, **k):
        calls.append(params["outFields"])
        if params["outFields"] == gc._READING_FIELDS:
            raise _arcgis_err(503)
        return {"features": []}
    monkeypatch.setattr(gc, "_query", down)
    gc.FIELDS_FALLBACK_USED = False
    gc.FIELDS_FALLBACK_REASON = ""
    gc.fetch_readings({"service_url": "U"}, 5)
    assert calls == [gc._READING_FIELDS] * (1 + gc.TRANSIENT_RETRIES) + [gc._CORE_READING_FIELDS]
    assert gc.FIELDS_FALLBACK_USED is True
    assert "503" in gc.FIELDS_FALLBACK_REASON and "schema" not in gc.FIELDS_FALLBACK_REASON


def test_query_readings_400_is_a_field_rejection_no_retry(monkeypatch):
    calls = []
    monkeypatch.setattr(gc, "_sleep", lambda s: pytest.fail("a 400 must not wait and retry"))

    def rejects(url, layer, params, **k):
        calls.append(params["outFields"])
        if params["outFields"] == gc._READING_FIELDS:
            raise _arcgis_err(400)
        return {"features": []}
    monkeypatch.setattr(gc, "_query", rejects)
    gc.FIELDS_FALLBACK_USED = False
    gc.FIELDS_FALLBACK_REASON = ""
    gc.fetch_readings({"service_url": "U"}, 5)
    assert calls == [gc._READING_FIELDS, gc._CORE_READING_FIELDS]
    assert gc.FIELDS_FALLBACK_USED is True
    assert "rejected" in gc.FIELDS_FALLBACK_REASON


def test_query_readings_network_error_during_retry_propagates(monkeypatch):
    calls = []
    monkeypatch.setattr(gc, "_sleep", lambda s: None)

    def flaky(url, layer, params, **k):
        calls.append(params["outFields"])
        if len(calls) == 1:
            raise _arcgis_err(503)
        raise gc.GflAirFetchError("GET U failed: timed out")
    monkeypatch.setattr(gc, "_query", flaky)
    gc.FIELDS_FALLBACK_USED = False
    with pytest.raises(gc.GflAirFetchError, match="timed out"):
        gc.fetch_readings({"service_url": "U"}, 5)
    assert calls == [gc._READING_FIELDS, gc._READING_FIELDS]   # transient fetch error: no thin capture
    assert gc.FIELDS_FALLBACK_USED is False


def test_query_carries_the_arcgis_error_code(monkeypatch):
    class _Resp:
        def __init__(self, body): self._b = body
        def read(self): return self._b
        def __enter__(self): return self
        def __exit__(self, *a): return False
    body = json.dumps({"error": {"code": 503, "message": "User couldn't access this resource",
                                 "details": []}}).encode()
    monkeypatch.setattr(gc.urllib.request, "urlopen", lambda req, timeout=0: _Resp(body))
    with pytest.raises(gc.GflAirFetchError) as ei:
        gc._query("https://x/FeatureServer", 4, {"where": "1=1"})
    assert ei.value.arcgis_code == 503
    assert gc.is_transient_arcgis_error(ei.value)
    assert not gc.is_transient_arcgis_error(gc.GflAirFetchError("ArcGIS error from U: bad field"))


def test_main_fallback_message_reports_the_actual_reason(monkeypatch, capsys):
    def fallback_run():
        gw.gc.FIELDS_FALLBACK_USED = True
        gw.gc.FIELDS_FALLBACK_REASON = "the source could not serve the extended field list (ArcGIS server error 503)"
        return 0
    monkeypatch.setattr(gw, "run", fallback_run)
    monkeypatch.setattr(gw, "load_config", lambda: {"gfl_air": {"capture": {"enabled": True}}})
    assert gw.main() == 1
    out = capsys.readouterr().out
    assert "ArcGIS server error 503" in out and "schema changed" not in out
    # main() resets the reason too, so a stale one can never leak into the next run.
    monkeypatch.setattr(gw, "run", lambda: 0)
    assert gw.main() == 0 and gw.gc.FIELDS_FALLBACK_REASON == ""


def test_capture_batch_failure_is_loud(monkeypatch):
    monkeypatch.setattr(gw, "_CAPTURE_FAILED", False)
    monkeypatch.setattr(gw.ac, "is_configured", lambda *a, **k: True)

    def boom(*a, **k):
        raise RuntimeError("Drive 503")
    monkeypatch.setattr(gw, "_write_capture", boom)
    n = gw._capture_batch({"capture": {"enabled": True, "mode": "all"}},
                          [_reading(1, "MS-1", 0.0, 2.0, DAY0)], THRESH, SENT, WATCH, "MS-")
    assert n == 0 and gw._CAPTURE_FAILED is True


def test_capture_batch_enabled_but_unconfigured_is_loud(monkeypatch):
    monkeypatch.setattr(gw, "_CAPTURE_FAILED", False)
    monkeypatch.setattr(gw.ac, "is_configured", lambda *a, **k: False)
    gw._capture_batch({"capture": {"enabled": True, "mode": "all"}},
                      [_reading(1, "MS-1", 0.0, 2.0, DAY0)], THRESH, SENT, WATCH, "MS-")
    assert gw._CAPTURE_FAILED is True


def test_run_passes_config_mode_and_captures_over_cap_batch(monkeypatch):
    cfg = copy.deepcopy(CFG)
    cfg["gfl_air"]["capture"] = {"enabled": True, "mode": "all", "baseline_hours": 8}
    cfg["gfl_air"]["max_new_readings_per_run"] = 3
    fake, sent = _wire(monkeypatch, cfg)
    _baseline_then(monkeypatch)
    seen = []
    monkeypatch.setattr(gw, "_write_capture", lambda c, rows, when: seen.append(rows) or len(rows))
    calm = [_reading(106 + i, "MS-1", 0.0, 2.0, DAY1 + i * 3_600_000) for i in range(3)]
    monkeypatch.setattr(gw.gc, "fetch_readings",
                        lambda c, since, limit=None: [r for r in calm if r["OBJECTID"] > since])
    assert gw.run() == 0
    assert [len(b) for b in seen] == [3]                   # mode "all": no 8h downsample
    over = [_reading(200 + i, "MS-2", 0.0, 2.0, DAY1 + i * 3_600_000) for i in range(5)]
    monkeypatch.setattr(gw.gc, "fetch_readings", lambda c, since, limit=None: list(over))
    monkeypatch.setattr(gw.gc, "fetch_baseline", lambda c, station_prefix="MS-": over[-1:])
    assert gw.main() == 1                                   # over-cap = flagged capture gap
    assert len(seen) == 2 and len(seen[1]) == 5             # over-cap batch captured first


def test_main_exit_code_reflects_capture_gaps(monkeypatch):
    monkeypatch.setattr(gw, "run", lambda: 0)
    assert gw.main() == 0                                   # clean run

    def failing_run():
        gw._CAPTURE_FAILED = True
        return 0
    monkeypatch.setattr(gw, "run", failing_run)
    assert gw.main() == 1                                   # capture gap -> exit 1

    def fallback_run():
        gw.gc.FIELDS_FALLBACK_USED = True
        return 0
    monkeypatch.setattr(gw, "run", fallback_run)
    monkeypatch.setattr(gw, "load_config", lambda: {"gfl_air": {"capture": {"enabled": True}}})
    assert gw.main() == 1                                   # thinner capture -> exit 1
    monkeypatch.setattr(gw, "load_config", lambda: {"gfl_air": {"capture": {"enabled": False}}})
    assert gw.main() == 0                                   # capture off: log only
    monkeypatch.setattr(gw, "run", lambda: 0)
    assert gw.main() == 0                                   # flags reset per run


def test_write_capture_is_a_safe_noop_when_disabled_or_unconfigured(monkeypatch):
    # Disabled -> no-op regardless of creds (the shipped default).
    assert gw._write_capture({"capture": {"enabled": False}}, [{"oid": 1}], "2026-07-26T00:00:00Z") == 0
    # Enabled but Drive not configured -> still a safe no-op (ships-safe guarantee).
    monkeypatch.setattr(gw.ac, "is_configured", lambda env: False)
    assert gw._write_capture({"capture": {"enabled": True}}, [{"oid": 1}], "2026-07-26T00:00:00Z") == 0


# ----- silent stations stay in the monitor table (ADR 039 addendum 2026-10-06) --
# A station that sends nothing new must be LISTED as "no data since ...", never
# silently dropped (MS-1 went silent 2026-09-17 and vanished from the emails).

MS1_LAST_MS = 1_789_660_800_000                 # 2026-09-17 16:00 UTC = 12:00 PM EDT
BATCH_MS = MS1_LAST_MS + 18 * 86_400_000       # 2026-10-05: this run's batch, after it


def _registry(silent_last_ms=MS1_LAST_MS):
    reg = {s: {"lat": 42.4, "lon": -83.5, "last_read_iso": gc.reading_iso({"Date": DAY0})}
           for s in STATIONS}
    reg["MS-1"] = {"lat": 42.4, "lon": -83.5,
                   "last_read_iso": gc.reading_iso({"Date": silent_last_ms})}
    return reg


def test_fetch_station_coords_is_a_registry_with_last_read(monkeypatch):
    feats = [
        {"attributes": {"Name": "MS-1", "Current_ReadDate": MS1_LAST_MS},
         "geometry": {"x": -83.5, "y": 42.4}},
        {"attributes": {"Name": "MS-2", "Current_ReadDate": DAY0}},          # no geometry
        {"attributes": {"Name": "MS-3", "Current_ReadDate": None},
         "geometry": {"x": -83.4, "y": 42.5}},
        {"attributes": {"Name": "10-Meter MET Tower", "Current_ReadDate": DAY0},
         "geometry": {"x": -83.0, "y": 42.0}},
    ]
    monkeypatch.setattr(gc, "_query", lambda *a, **k: {"features": feats})
    reg = gc.fetch_station_coords({"service_url": "U"})
    assert set(reg) == {"MS-1", "MS-2", "MS-3"}          # MET tower excluded by prefix
    assert reg["MS-1"] == {"lat": 42.4, "lon": -83.5, "last_read_iso": "2026-09-17T16:00Z"}
    assert "lat" not in reg["MS-2"]                      # kept even without geometry
    assert reg["MS-2"]["last_read_iso"] == gc.reading_iso({"Date": DAY0})
    assert reg["MS-3"]["last_read_iso"] == ""            # missing date -> blank, no raise


def test_reporting_station_missing_from_registry_is_still_listed():
    reg = _registry()
    del reg["MS-4"]
    latest = {s: _elev(i, s, 0.0, 5.0, BATCH_MS) for i, s in enumerate(STATIONS) if s != "MS-1"}
    rows = gw._monitor_rows(latest, WT, SENT, registry=reg)
    assert [r["station"] for r in rows] == STATIONS     # union, not registry-only
    assert not next(r for r in rows if r["station"] == "MS-4").get("silent")


def test_fetch_station_coords_retries_name_only_when_date_field_errors(monkeypatch):
    calls = []

    def fake_query(url, layer, params, **k):
        calls.append(params["outFields"])
        if "Current_ReadDate" in params["outFields"]:
            raise gc.GflAirFetchError("ArcGIS error from U: Invalid field: Current_ReadDate")
        return {"features": [{"attributes": {"Name": "MS-1"},
                              "geometry": {"x": -83.5, "y": 42.4}}]}
    monkeypatch.setattr(gc, "_query", fake_query)
    reg = gc.fetch_station_coords({"service_url": "U"})
    assert calls == ["Name,Current_ReadDate", "Name"]
    assert reg == {"MS-1": {"lat": 42.4, "lon": -83.5, "last_read_iso": ""}}


def test_fetch_station_coords_retries_same_query_after_transient_503(monkeypatch):
    calls = []
    monkeypatch.setattr(gc, "_sleep", lambda s: None)

    def flaky(url, layer, params, **k):
        calls.append(params["outFields"])
        if len(calls) == 1:
            raise _arcgis_err(503)
        return {"features": [{"attributes": {"Name": "MS-1", "Current_ReadDate": 1_783_900_800_000},
                              "geometry": {"x": -83.5, "y": 42.4}}]}
    monkeypatch.setattr(gc, "_query", flaky)
    reg = gc.fetch_station_coords({"service_url": "U"})
    assert calls == ["Name,Current_ReadDate", "Name,Current_ReadDate"]   # not degraded to Name-only
    assert reg["MS-1"]["last_read_iso"] != ""


def test_fetch_station_coords_garbage_date_is_blank(monkeypatch):
    monkeypatch.setattr(gc, "_query", lambda *a, **k: {"features": [
        {"attributes": {"Name": "MS-1", "Current_ReadDate": "not-a-date"}}]})
    assert gc.fetch_station_coords({"service_url": "U"})["MS-1"]["last_read_iso"] == ""


def test_fetch_station_coords_double_failure_raises(monkeypatch):
    def down(*a, **k):
        raise gc.GflAirFetchError("timed out")
    monkeypatch.setattr(gc, "_query", down)
    with pytest.raises(gc.GflAirFetchError):
        gc.fetch_station_coords({"service_url": "U"})   # caller -> registry_available=False


def test_fetch_station_coords_network_error_does_not_retry(monkeypatch):
    calls = []

    def down(url, layer, params, **k):
        calls.append(params["outFields"])
        raise gc.GflAirFetchError("GET U failed: timed out")
    monkeypatch.setattr(gc, "_query", down)
    with pytest.raises(gc.GflAirFetchError):
        gc.fetch_station_coords({"service_url": "U"})
    assert calls == ["Name,Current_ReadDate"]          # one timeout, not two


# ----- station roster vs. live registry (coder:h2s-roster-count) ---------------
# The configured ROSTER (gfl_air.expected_stations: what should exist) is the count's
# source of truth; the layer-0 REGISTRY (fetch_station_coords: what the source lists
# now) and this run's readings are reconciled against it, never trusted blindly.

ROSTER_CFG = {"expected_stations": list(STATIONS), "station_prefix": "MS-"}


def _five_reporting(exclude="MS-1"):
    return {s: _elev(i, s, 0.0, 5.0, BATCH_MS) for i, s in enumerate(STATIONS) if s != exclude}


def test_station_roster_reads_config_in_order_without_warnings():
    roster, warns = gw.station_roster(ROSTER_CFG, "MS-")
    assert roster == STATIONS and warns == []


def test_station_roster_missing_key_is_none_and_warned():
    for cfg in ({}, {"expected_stations": []}, {"expected_stations": None},
                {"expected_stations": "MS-1"}):
        roster, warns = gw.station_roster(cfg, "MS-")
        assert roster is None
        assert len(warns) == 1
        assert "expected_stations is missing, empty, or not a list" in warns[0]
        assert str(gw.FALLBACK_N_STATIONS_EXPECTED) in warns[0]   # the fallback is named


def test_station_roster_drops_bad_entries_with_a_warning_each():
    roster, warns = gw.station_roster(
        {"expected_stations": ["MS-1", "MS-1", "", "MS1", " MS-2 ", {"name": "MS-7"}, 3]},
        "MS-")
    assert roster == ["MS-1", "MS-2"]                        # deduped, stripped, in order
    assert any("more than once" in w for w in warns)
    assert any("blank entry" in w for w in warns)
    # a prefix-less typo is DROPPED (never rendered as "MS1: not in the source's list")
    assert any("'MS1' does not start with station_prefix 'MS-'" in w and "ignored" in w
               for w in warns)
    assert sum("is not a string" in w for w in warns) == 2   # the dict and the int
    # one warning per cause: a repeated typo is a prefix warning, then a duplicate
    _, warns2 = gw.station_roster({"expected_stations": ["MS1", "MS1", "MS-1"]}, "MS-")
    assert sum("does not start with" in w for w in warns2) == 1
    assert sum("more than once" in w for w in warns2) == 1
    latest = _five_reporting()
    rows = gw._monitor_rows(latest, WT, SENT, registry=_registry())
    _, body, _ = _email([_opened("MS-3", "h2s", 45.0, BATCH_MS)], rows, latest, roster=roster)
    assert "MS1" not in body and "1 of 2 stations reporting" in body   # MS-1 silent, MS-2 reporting


def test_station_roster_all_unusable_is_none():
    roster, warns = gw.station_roster({"expected_stations": ["", None, "MS1"]}, "MS-")
    assert roster is None and any("no usable entries" in w for w in warns)


def test_quiet_poll_still_reconciles_readings_against_roster(monkeypatch, capsys):
    # No episode opens (every value below the watch tier), so no screening email and
    # no registry fetch — the readings side is still reconciled and logged every poll.
    fake, sent = _wire_with_recipients(monkeypatch, _watch_cfg())
    _baseline_then(monkeypatch)
    capsys.readouterr()
    monkeypatch.setattr(gw.gc, "fetch_station_coords",
                        lambda *a, **k: pytest.fail("registry fetched on a quiet poll"))
    new = [_elev(106 + i, s, 0.0, 5.0, BATCH_MS) for i, s in enumerate(STATIONS) if s != "MS-1"]
    new.append(_elev(120, "MS-7", 1.0, 5.0, BATCH_MS))       # a new monitor, quietly online
    monkeypatch.setattr(gw.gc, "fetch_readings",
                        lambda c, since, limit=None: [r for r in new if r["OBJECTID"] > since])
    assert gw.run() == 0
    out = capsys.readouterr().out
    assert sent == []
    assert ("ROSTER MISMATCH: reading(s) this poll from station(s) not in "
            "gfl_air.expected_stations: MS-7") in out
    assert "roster station(s) with no reading this poll: MS-1" in out


def test_roster_mismatch_pure():
    assert gw.roster_mismatch(STATIONS, STATIONS) == ([], [])
    assert gw.roster_mismatch(STATIONS, ["MS-2", "MS-7", "MS-01", "MS-3"]) == (
        ["MS-01", "MS-7"], ["MS-1", "MS-4", "MS-5", "MS-6"])   # missing keeps roster order
    assert gw.roster_mismatch(None, ["MS-7"]) == ([], [])    # no roster: nothing to reconcile
    assert gw.roster_mismatch([], ["MS-7"]) == ([], [])


def test_close_only_run_reconciles_registry_side_too(monkeypatch, capsys):
    # A run that only CLOSES an episode still fetches layer 0 (closeout coords), so
    # the registry-side reconciliation is logged there too, not just when one opens.
    fake, sent = _wire_with_recipients(monkeypatch, _watch_cfg())
    _baseline_then(monkeypatch)
    reg = _registry()
    reg["MS-7"] = {"last_read_iso": gc.reading_iso({"Date": DAY0})}
    monkeypatch.setattr(gw.gc, "fetch_station_coords", lambda *a, **k: reg)

    def poll(oid, ch4, ms):
        rows = [_elev(oid, "MS-3", 0.0, ch4, ms)]
        monkeypatch.setattr(gw.gc, "fetch_readings",
                            lambda c, since, limit=None: [r for r in rows if r["OBJECTID"] > since])
        return gw.run()

    assert poll(106, 45.0, DAY1) == 0                           # opens
    capsys.readouterr()
    assert poll(107, 10.0, DAY1 + 3600_000) == 0                # closes, nothing opens
    assert len(sent) == 2 and "returned below" in sent[1][0]
    out = capsys.readouterr().out
    assert ("ROSTER MISMATCH: station(s) seen in the source but not in "
            "gfl_air.expected_stations: MS-7") in out


def test_config_yml_roster_is_well_formed():
    """The committed roster: non-empty, unique, every name carries station_prefix (a
    pin on SHAPE only — the names themselves are Trisha's one-line config edit)."""
    import config_loader
    g = config_loader.load_config()["gfl_air"]
    roster, warns = gw.station_roster(g, g.get("station_prefix", gc.DEFAULT_STATION_PREFIX))
    assert roster and warns == []
    assert len(roster) == len(set(roster))


# ----- accuracy fixes 2026-11-26 (ADR 014 + ADR 039 addenda) -------------------

def test_test_marker_is_anomaly_not_exceedance_in_urgent_tier():
    # ADR 039 residual 2: a CH4=999 TEST maintenance row used to classify as >= 500 ppm
    # and send a full-list [URGENT]. It is now a sentinel/anomaly, never an exceedance.
    r = _reading(1, "MS-5", 999.0, 999.0, DAY0, h2s_text="TEST", ch4_text="TEST")
    c = gc.classify_reading(r, {"h2s_ppb": 72, "ch4_ppm": 500}, SENT)
    assert c["severity"] == "anomaly"
    assert c["ch4"][1] == "sentinel" and c["h2s"][1] == "sentinel"
    lines, has_exc, _ = gw.alert_lines([r], {"h2s_ppb": 72, "ch4_ppm": 500}, SENT, True)
    assert not has_exc and lines and lines[0].startswith("anomaly")
    # With alert_on_sentinel off, the TEST row produces no line at all.
    lines, has_exc, _ = gw.alert_lines([r], {"h2s_ppb": 72, "ch4_ppm": 500}, SENT, False)
    assert lines == [] and not has_exc


def test_test_marker_never_becomes_a_measured_value():
    r = _reading(1, "MS-5", 999.0, 999.0, DAY0, h2s_text="TEST", ch4_text="TEST")
    assert gc.reading_to_measurements(r, sentinels=SENT) == []


def test_exceedance_line_shows_the_source_label_verbatim():
    # Real feed rows (MS-2, 2023-10-16) carry CH4_Text 'ERR' on values up to 89,090 ppm.
    # The alert still fires (fail-safe), and the line now says what the source printed.
    r = _reading(1, "MS-2", 0.0, 89090.0, DAY0, h2s_text="BDL", ch4_text="ERR")
    lines, has_exc, _ = gw.alert_lines([r], {"h2s_ppb": 72, "ch4_ppm": 500}, SENT, True)
    assert has_exc and "CH4=89090 >= action level 500 (source label: ERR)" in lines[0]
    assert "suspect sensor" not in lines[0]
    # A numeric label (the feed's rounded copy of the value) adds nothing.
    r2 = _reading(2, "MS-2", 0.0, 511.4, DAY0, h2s_text="BDL", ch4_text="511")
    lines2, _, _ = gw.alert_lines([r2], {"h2s_ppb": 72, "ch4_ppm": 500}, SENT, True)
    assert "source label" not in lines2[0]




# ----- layout C: one daily-run SCREENING email (ADR 075) ------------------------

import gfl_air_render as gr  # noqa: E402

PERIODS = [{"station": "MS-2", "gas": "h2s", "start": "2025-06-30", "end": "2026-12-01",
            "note": "constant 0.0 ppb from June 30, 2025 to September 24, 2026"}]


def _email(opened, rows, readings, *, closed=(), state=None, roster=STATIONS, registry_available=True,
           historical=False, periods=None):
    """(subject, text, html) through the real layout-C renderer."""
    readings = list(readings.values()) if isinstance(readings, dict) else list(readings)
    if state is None:
        closed_ids = {c.get("event_id") for c in closed}
        state = {gw._episode_key(o["station"], o["gas"]): {k: v for k, v in o.items() if k not in ("station", "gas")}
                 for o in opened if o.get("event_id") not in closed_ids}
    return gr.render_run_email(
        opened=list(opened), closed=list(closed), state_after=state, readings=readings, monitor_rows=rows,
        watch_thresholds=WT, sentinels=SENT, retrieved_iso="2026-10-06T13:00:00Z", coords=_registry(),
        roster=roster, registry_available=registry_available, historical=historical,
        periods=periods if periods is not None else [], link="https://dash.example/")


def _closed_rec(station, gas, open_ms, peak, peak_ms, clear_ms, clear_val, n_over=3, seq=1):
    ep = {"event_id": gw._event_id(station, gc.reading_iso({"Date": open_ms}), seq),
          "threshold": float(WT[gc.gas_cfgkey(gas)]), "opened_at": gc.reading_iso({"Date": open_ms}),
          "opened_value": peak, "peak_value": peak, "peak_at": gc.reading_iso({"Date": peak_ms}), "n_over": n_over}
    return gw._close_record(station, gas, ep, gc.reading_iso({"Date": clear_ms}), clear_val)


def _quiet(ms=BATCH_MS, exclude=()):
    return {s: _elev(i, s, 0.0, 5.0, ms) for i, s in enumerate(STATIONS) if s not in exclude}


def test_run_email_carries_the_required_wording_in_both_parts():
    latest = _quiet()
    latest["MS-3"] = _elev(9, "MS-3", 45.0, 5.0, BATCH_MS)
    rows = gw._monitor_rows(latest, WT, SENT, registry=_registry())
    subj, text, html = _email([_opened("MS-3", "h2s", 45.0, BATCH_MS)], rows, latest)
    assert subj.startswith("[H2S SCREENING ALERT] Arbor Hills perimeter")
    for part in (text, html.replace("<b>", "").replace("</b>", "")):
        for phrase in ("NOT a formal determination that a Consent Judgment action level was exceeded",
                       "does NOT establish that AHL exceeded, or failed to correct, anything",
                       "Arbor Hills Landfill, Inc. (AHL), defendant under the Consent Judgment. Not the operator, GFL.",
                       "strictly above the benchmark", "15-minute rolling averages", "gives hourly values only",
                       "¶6.3 Perimeter Action Level Log", "says nothing about compliance or correction",
                       "Consent Judgment, definition T", "Consent Judgment, definition U",
                       "once a day", "Detection limits",
                       "Methane has no health screening level from EGLE, US EPA (IRIS), ATSDR or California (OEHHA/CARB)."):
            assert phrase in part.replace("&#x27;", "'"), phrase
    assert gr.FOOTER_SLOT in html                     # per-recipient unsubscribe footer goes here
    low = (text + html).lower()
    # Trisha 2026-11-26: no "own", no surface standards, no CJ-implications section.
    assert " own " not in low and "'s own" not in low
    for gone in ("method 21", "122 ppb", "surface h2s", "5.5(d)", "ag status", "48 hours",
                 "lead for egle", "official cj exceedance count"):
        assert gone not in low, gone


def test_run_email_health_benchmarks_and_odor_standard():
    latest = _quiet()
    latest["MS-3"] = _elev(9, "MS-3", 45.0, 5.0, BATCH_MS)
    rows = gw._monitor_rows(latest, WT, SENT, registry=_registry())
    _, text, _ = _email([_opened("MS-3", "h2s", 45.0, BATCH_MS)], rows, latest)
    for item in ("EGLE screening level (ITSL): 72 ppb, 24-hour average",
                 "EGLE acute screening level (ITSL): 750 ppb, 15-minute average",
                 "California OEHHA acute Reference Exposure Level: 42 µg/m³ (about 30 ppb), 1-hour average",
                 "ATSDR acute Minimal Risk Level: 70 ppb", "ATSDR intermediate Minimal Risk Level: 20 ppb",
                 "U.S. EPA IRIS reference concentration: 2 µg/m³ (about 1.4 ppb)",
                 "H2S odor standard: California Air Resources Board ambient air quality standard, 30 ppb"):
        assert item in text, item
    assert text.index("Benchmarks") < text.index("What this alert is, and is not")   # benchmarks first


def test_run_email_flammable_sentence_only_when_in_range():
    latest = _quiet()
    rows = gw._monitor_rows(latest, WT, SENT, registry=_registry())
    _, lo, _ = _email([_opened("MS-2", "ch4", 500.0, BATCH_MS)], rows, latest)
    assert "warrants immediate safety assessment" not in lo
    _, hi, _ = _email([_opened("MS-2", "ch4", 89090.0, BATCH_MS)], rows, latest)
    assert ("8.909% methane falls within methane's ~5-15% flammable range and warrants immediate "
            "safety assessment") in hi
    assert "near-explosive" not in hi.lower()


def test_run_email_subject_substance_first_live_historical_dual():
    latest = _quiet()
    rows = gw._monitor_rows(latest, WT, SENT, registry=_registry())
    opened = [_opened("MS-2", "h2s", 45.0, BATCH_MS), _opened("MS-2", "ch4", 45.0, BATCH_MS)]
    opened[1]["event_id"] = gw._event_id("MS-2", opened[1]["opened_at"], 2)
    live, _, _ = _email(opened, rows, latest)
    hist, _, _ = _email(opened, rows, latest, historical=True)
    assert live.startswith("[H2S + Methane SCREENING ALERT]")
    assert hist.startswith("[HISTORICAL H2S + Methane SCREENING ALERT — NOT A LIVE INCIDENT]")
    m, _, _ = _email([_opened("MS-2", "ch4", 45.0, BATCH_MS)], rows, latest)
    assert m.startswith("[Methane SCREENING ALERT]")


def test_run_email_reports_all_four_episode_cases():
    # opened+closed this run, opened and still open, closed after opening on an earlier run,
    # and carried over still open: all listed, and the lede counts include carry-overs.
    h = 3600_000
    latest = _quiet(BATCH_MS + 5 * h)
    readings = list(latest.values())
    rows = gw._monitor_rows(latest, WT, SENT, registry=_registry())
    a_open = _opened("MS-3", "ch4", 50.0, BATCH_MS)
    a_close = _closed_rec("MS-3", "ch4", BATCH_MS, 50.0, BATCH_MS, BATCH_MS + h, 10.0, n_over=1)
    b_open = _opened("MS-4", "ch4", 60.0, BATCH_MS + 2 * h)
    c_close = _closed_rec("MS-5", "ch4", BATCH_MS - 30 * h, 70.0, BATCH_MS - 29 * h, BATCH_MS + 3 * h, 20.0, n_over=31)
    carry = {"event_id": "AHL-X-MS6-001", "threshold": 40.0, "opened_at": gc.reading_iso({"Date": BATCH_MS - 50 * h}),
             "opened_value": 41.0, "peak_value": 44.0, "peak_at": gc.reading_iso({"Date": BATCH_MS - 49 * h}), "n_over": 50}
    state = {"MS-4|ch4": {k: v for k, v in b_open.items() if k not in ("station", "gas")}, "MS-6|ch4": carry}
    subj, text, html = _email([a_open, b_open], rows, readings, closed=[a_close, c_close], state=state)
    assert "2 episode(s) opened, 2 returned below, 2 still above at the end of the run." in text
    assert "EPISODES (4)" in text
    for st in ("MS-3", "MS-4", "MS-5", "MS-6"):
        assert f"  {st} · methane" in text
    assert text.count("[still above]") == 2 and text.count("[returned below]") == 2
    assert "[duration 1 hr]" in text and "[duration 33 hr]" in text
    assert "then returned below" in subj and "MS-6" not in subj   # subject: this run's opens/closes


def test_run_email_close_only_subject():
    latest = _quiet()
    rows = gw._monitor_rows(latest, WT, SENT, registry=_registry())
    c = _closed_rec("MS-2", "h2s", BATCH_MS - 7200_000, 154.8, BATCH_MS - 3600_000, BATCH_MS, 12.0)
    subj, text, _ = _email([], rows, latest, closed=[c], state={})
    assert subj.startswith("[H2S SCREENING ALERT]") and "returned below CJ benchmark" in subj
    assert "Peak 154.8 ppb at" in text and "Back at or below at" in text and "(12 ppb)" in text


def test_run_email_bdl_hidden_suspect_flagged_and_max_rules():
    latest = _quiet()
    latest["MS-1"] = _r(1, "MS-1", 2.3, 5.0, BATCH_MS, h2s_text="BDL", ch4_text="5")
    latest["MS-2"] = _r(2, "MS-2", 0.0, 5.0, BATCH_MS, h2s_text="BDL", ch4_text="5")      # suspect period
    latest["MS-4"] = _r(4, "MS-4", 9.0, 5.0, BATCH_MS, h2s_text="ERR", ch4_text="5")      # ERR -> label box
    latest["MS-5"] = _r(5, "MS-5", 8.0, 5.0, BATCH_MS, h2s_text="8", ch4_text="5")        # real H2S max
    latest["MS-3"] = _elev(3, "MS-3", 0.0, 45.0, BATCH_MS)
    rows = gw._monitor_rows(latest, WT, SENT, registry=_registry())
    _, text, html = _email([_opened("MS-3", "ch4", 45.0, BATCH_MS)], rows, latest, periods=PERIODS)
    line = {ln.split(":")[0].strip(): ln for ln in text.splitlines() if ln.startswith("  MS-")}
    assert "2.3" not in line["MS-1"] and "source: BDL" in line["MS-1"]
    assert "suspect sensor" in line["MS-2"]
    assert "source: ERR" in line["MS-4"] and "9" not in line["MS-4"].split("|")[0] and "suspect" not in line["MS-4"]
    # H2S max: MS-5's 8 ppb (not the ERR 9, not BDL 2.3); not an episode peak -> station + time
    assert "Hourly H2S by station: not above benchmark · Max 8 ppb (MS-5," in text
    assert "Stuck sensor noted: MS-2 H2S; details" in text and "ERR" not in text.split("Suspect sensors:")[1]
    assert "Suspect sensors: MS-2 H2S: constant 0.0 ppb from June 30, 2025 to September 24, 2026" in text
    assert gr.CELL_SUSPECT not in html.split("Hourly methane by station")[0]   # no H2S grid drawn
    assert "suspect sensor" in html


def test_run_email_suspect_period_is_et_dated():
    p = [{"station": "MS-6", "gas": "h2s", "start": "2025-05-28", "end": "2026-09-29T11:00", "note": "x"}]
    assert gr.in_period(p, "MS-6", "h2s", "2026-09-29T14:00Z")        # 10:00 AM EDT: inside
    assert not gr.in_period(p, "MS-6", "h2s", "2026-09-29T15:00Z")    # 11:00 AM EDT: outside
    assert not gr.in_period(p, "MS-5", "h2s", "2026-09-29T14:00Z")


def test_run_email_seven_day_batch_buckets_and_stays_under_budget():
    readings = []
    oid = 1
    for hh in range(7 * 24):
        for i, st in enumerate(STATIONS):
            ch4 = 45.0 if (st == "MS-4" and hh % 10 == 0) else 5.0
            readings.append(_elev(oid, st, 0.0, ch4, BATCH_MS + hh * 3600_000))
            oid += 1
    latest = gw.latest_per_station(readings)
    rows = gw._monitor_rows(latest, WT, SENT, registry=_registry())
    res = gw.process_episodes(readings, WT, SENT, {})
    _, text, html = gr.render_run_email(
        opened=res.opened, closed=res.closed, state_after=res.state, readings=readings, monitor_rows=rows,
        watch_thresholds=WT, sentinels=SENT, retrieved_iso="2026-10-13T13:00:00Z", coords=_registry(),
        roster=STATIONS, link="L")
    assert "covered 168 hourly readings" in text and "(167 hours)" in text
    assert "one cell per 5 hours" in html                          # 168 h -> 34 columns
    assert len(html.encode()) < gr.HTML_BUDGET_BYTES


def test_silent_station_row_names_last_reading_only_when_before_batch():
    latest = _quiet(exclude=("MS-1",))
    latest["MS-3"] = _elev(9, "MS-3", 45.0, 5.0, BATCH_MS)
    rows = gw._monitor_rows(latest, WT, SENT, registry=_registry())
    assert [r["station"] for r in rows] == STATIONS and rows[0]["silent"] is True
    _, text, _ = _email([_opened("MS-3", "h2s", 45.0, BATCH_MS)], rows, latest)
    assert ("MS-1: no data at all this run (no H2S, methane or wind); last reading Sep 17, 2026, "
            "12:00 PM ET") in text
    assert "5 of 6 stations reporting." in text and "legacy default" not in text
    for silent_last in (BATCH_MS, BATCH_MS + 3_600_000, None):      # equal, newer, blank
        reg = _registry(silent_last_ms=silent_last or MS1_LAST_MS)
        if silent_last is None:
            reg["MS-1"]["last_read_iso"] = ""
        rows = gw._monitor_rows(latest, WT, SENT, registry=reg)
        _, text, _ = _email([_opened("MS-3", "h2s", 45.0, BATCH_MS)], rows, latest)
        assert "MS-1: no data at all this run (no H2S, methane or wind)\n" in text


def test_roster_reconciliation_in_data_quality_line():
    latest = _five_reporting()
    reg = _registry()
    del reg["MS-1"]
    rows = gw._monitor_rows(latest, WT, SENT, registry=reg)
    _, text, _ = _email([_opened("MS-3", "h2s", 45.0, BATCH_MS)], rows, latest)
    assert "5 of 6 stations reporting. Not listed: MS-1 (not in the source's station list)." in text
    rows = gw._monitor_rows(latest, WT, SENT)                        # registry fetch failed
    _, text, _ = _email([_opened("MS-3", "h2s", 45.0, BATCH_MS)], rows, latest, registry_available=False)
    assert "Not listed: MS-1 (the station list could not be retrieved this run)." in text
    # an unexpected MS-7 is listed but never counted toward the expected six
    latest2 = _five_reporting()
    latest2["MS-7"] = _elev(9, "MS-7", 1.0, 5.0, BATCH_MS)
    reg2 = _registry()
    reg2["MS-7"] = {"last_read_iso": gc.reading_iso({"Date": DAY0})}
    rows = gw._monitor_rows(latest2, WT, SENT, registry=reg2)
    _, text, _ = _email([_opened("MS-3", "h2s", 45.0, BATCH_MS)], rows, latest2)
    assert "5 of 6 stations reporting." in text and "  MS-7:" in text
    assert "Listed but not in this monitor's configured roster: MS-7 (not counted toward the 6 expected)." in text
    # a duplicated roster can't inflate the denominator; a retired MS-6 makes it /5
    _, text, _ = _email([_opened("MS-3", "h2s", 45.0, BATCH_MS)], rows, latest2, roster=STATIONS + ["MS-1"])
    assert "5 of 6 stations reporting." in text
    roster5 = STATIONS[:5]
    latest5 = {s: v for s, v in _five_reporting().items() if s in roster5}
    rows = gw._monitor_rows(latest5, WT, SENT, registry={s: _registry()[s] for s in roster5})
    _, text, _ = _email([_opened("MS-3", "h2s", 45.0, BATCH_MS)], rows, latest5, roster=roster5)
    assert "4 of 5 stations reporting." in text and "of 6" not in text


def test_no_roster_falls_back_to_legacy_count_and_says_so():
    latest = _five_reporting()
    rows = gw._monitor_rows(latest, WT, SENT, registry=_registry())
    _, text, _ = _email([_opened("MS-3", "h2s", 45.0, BATCH_MS)], rows, latest, roster=None)
    assert gw.FALLBACK_N_STATIONS_EXPECTED == 6
    assert ("5 of 6 stations reporting (expected count is the legacy default; "
            "gfl_air.expected_stations not configured).") in text


def _capture_html(monkeypatch):
    got = []
    monkeypatch.setattr(gw.ea, "send_email",
                        lambda subj, body, c, recipients=None, html=None, **kw: got.append((subj, body, recipients, html)))
    return got


def test_run_sends_one_email_with_html_and_no_context_fetch(monkeypatch):
    fake, _ = _wire_with_recipients(monkeypatch, _watch_cfg())
    got = _capture_html(monkeypatch)
    _baseline_then(monkeypatch)
    monkeypatch.setattr(gw.gc, "fetch_station_window",
                        lambda *a, **k: pytest.fail("layout C shows no ±2h context; nothing to fetch"))
    new = [_elev(106 + i, s, 0.0, 5.0, DAY1) for i, s in enumerate(STATIONS)]
    new += [_elev(120, "MS-3", 0.0, 45.0, DAY1 + 3600_000),      # opens
            _elev(121, "MS-3", 0.0, 5.0, DAY1 + 7200_000)]       # closes, same run
    monkeypatch.setattr(gw.gc, "fetch_readings",
                        lambda c, since, limit=None: [r for r in new if r["OBJECTID"] > since])
    assert gw.run() == 0
    assert len(got) == 1                                          # ONE email, not open + close
    subj, text, recipients, html = got[0]
    assert "Methane SCREENING ALERT" in subj and "then returned below" in subj   # fixed test date -> HISTORICAL
    assert recipients == _WATCH_RECIPIENTS and html and gr.FOOTER_SLOT in html
    assert "1 episode(s) opened, 1 returned below, 0 still above" in text


def test_run_registry_failure_and_empty_list_note_unlisted_station(monkeypatch):
    for coords in ("boom", {}):
        fake, sent = _wire_with_recipients(monkeypatch, _watch_cfg())
        _baseline_then(monkeypatch)
        if coords == "boom":
            def boom(*a, **k):
                raise gc.GflAirFetchError("layer 0 down")
            monkeypatch.setattr(gw.gc, "fetch_station_coords", boom)
        else:
            monkeypatch.setattr(gw.gc, "fetch_station_coords", lambda *a, **k: {})
        new = [_elev(106 + i, s, 0.0, 5.0, BATCH_MS) for i, s in enumerate(STATIONS) if s != "MS-1"]
        new[1] = _elev(108, "MS-3", 0.0, 45.0, BATCH_MS)
        monkeypatch.setattr(gw.gc, "fetch_readings",
                            lambda c, since, limit=None: [r for r in new if r["OBJECTID"] > since])
        assert gw.run() == 0
        assert "Not listed: MS-1 (the station list could not be retrieved this run)." in sent[-1][1]


def test_run_email_lists_silent_station_and_roster_mismatch(monkeypatch, capsys):
    fake, sent = _wire_with_recipients(monkeypatch, _watch_cfg())
    _baseline_then(monkeypatch)
    reg = _registry()
    reg["MS-7"] = {"last_read_iso": gc.reading_iso({"Date": DAY0})}
    monkeypatch.setattr(gw.gc, "fetch_station_coords", lambda *a, **k: reg)
    new = [_elev(106 + i, s, 0.0, 5.0, BATCH_MS) for i, s in enumerate(STATIONS) if s != "MS-1"]
    new[1] = _elev(108, "MS-3", 0.0, 45.0, BATCH_MS)
    new.append(_elev(120, "MS-7", 1.0, 5.0, BATCH_MS))
    monkeypatch.setattr(gw.gc, "fetch_readings",
                        lambda c, since, limit=None: [r for r in new if r["OBJECTID"] > since])
    assert gw.run() == 0
    out = capsys.readouterr().out
    assert "ROSTER MISMATCH: station(s) seen in the source but not in gfl_air.expected_stations: MS-7" in out
    _, body, _ = sent[0]
    assert "MS-1: no data at all this run (no H2S, methane or wind); last reading Sep 17, 2026" in body
    assert "5 of 6 stations reporting." in body and "not in this monitor's configured roster: MS-7" in body


def test_run_without_roster_warns_every_run_and_uses_fallback(monkeypatch, capsys):
    cfg = _watch_cfg()
    del cfg["gfl_air"]["expected_stations"]
    fake, sent = _wire_with_recipients(monkeypatch, cfg)
    _baseline_then(monkeypatch)
    assert "CONFIG WARNING: gfl_air.expected_stations is missing, empty, or not a list" in capsys.readouterr().out
    monkeypatch.setattr(gw.gc, "fetch_station_coords", lambda *a, **k: _registry())
    new = [_elev(106 + i, s, 0.0, 5.0, BATCH_MS) for i, s in enumerate(STATIONS) if s != "MS-1"]
    new[1] = _elev(108, "MS-3", 0.0, 45.0, BATCH_MS)
    monkeypatch.setattr(gw.gc, "fetch_readings",
                        lambda c, since, limit=None: [r for r in new if r["OBJECTID"] > since])
    assert gw.run() == 0
    assert "CONFIG WARNING: gfl_air.expected_stations is missing" in capsys.readouterr().out
    assert "5 of 6 stations reporting (expected count is the legacy default" in sent[0][1]


def test_urgent_and_liveness_emails_carry_html(monkeypatch):
    rows = gr.urgent_rows([_reading(1, "MS-2", 0.0, 89090.0, DAY0, h2s_text="BDL", ch4_text="ERR"),
                           _reading(2, "MS-5", 999.0, 999.0, DAY0, h2s_text="TEST", ch4_text="TEST")],
                          {"h2s_ppb": 72, "ch4_ppm": 500}, SENT, True, h2s_averaged=True)
    assert [r["flag"] for r in rows] == ["EXCEEDANCE", "anomaly"]
    html = gr.render_urgent_html(rows, [], thresholds={"h2s_ppb": 72, "ch4_ppm": 500}, link="https://d.example/")
    assert "source: ERR" in html and "suspect sensor" not in html
    assert "89,090 ppm" in html and gr.FOOTER_SLOT in html
    assert "The feed labels that value ERR." in html
    live = gr.render_liveness_html("2026-07-02T13:00Z", 3, 3, "https://d.example/")
    assert "No new perimeter readings for 3 day(s)." in live and "NOT an exceedance" in live
    assert "Jul 2, 2026, 9:00 AM ET (13:00 UTC)" in live
    assert "OWN" not in gw.format_alert_body(["EXCEEDANCE x"], True, False, "L", {"ch4_ppm": 500})


def test_episode_back_value_marked_bdl_shows_no_number():
    rs = [_r(1, "MS-4", 67.9, 5, DAY0, h2s_text="68"),
          _r(2, "MS-4", 0.0, 5, DAY0 + 3600_000, h2s_text="BDL")]
    res = gw.process_episodes(rs, WT, SENT, {})
    assert res.closed[0]["cleared_text"] == "BDL"
    latest = _quiet(DAY0 + 3600_000)
    rows = gw._monitor_rows(latest, WT, SENT, registry=_registry())
    _, text, _ = _email(res.opened, rows, list(latest.values()) + rs, closed=res.closed, state=res.state)
    assert "Back at or below at" in text and "(below detection limit)." in text and "(0 ppb)" not in text


def test_scoped_test_gfl_air_preview_is_read_only_and_finds_last_episode(monkeypatch):
    import importlib.util
    import pathlib
    spec = importlib.util.spec_from_file_location(
        "send_scoped_test", pathlib.Path(__file__).resolve().parents[1] / "scripts" / "send_scoped_test.py")
    sst = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(sst)
    now = datetime.fromtimestamp((DAY1 + 30 * 3600_000) / 1000, tz=timezone.utc)
    rows_by_call = [[_elev(1, "MS-2", 0.0, 5.0, DAY1 + 20 * 3600_000)],          # quiet day
                    [_elev(2, "MS-3", 0.0, 45.0, DAY1), _elev(3, "MS-3", 0.0, 5.0, DAY1 + 3600_000)]]
    calls = []
    monkeypatch.setattr(gc, "_window_rows", lambda *a, **k: calls.append(a) or rows_by_call[len(calls) - 1])
    monkeypatch.setattr(gc, "fetch_station_coords", lambda *a, **k: _registry())
    monkeypatch.setattr(gw.sw, "append_rows", lambda *a, **k: pytest.fail("preview must not write"))
    cfg = {"gfl_air": {"watch_thresholds": WT, "sentinels": SENT, "station_prefix": "MS-",
                       "expected_stations": STATIONS, "dashboard_url": "https://d.example/"},
           "unsubscribe": {}}
    subj, text, html = sst.build_gfl_air_preview(cfg, "owner@example.com", now=now)
    assert len(calls) == 2 and subj.startswith("[TEST] ") and "Methane SCREENING ALERT" in subj
    assert text.startswith("[TEST - replay") and gr.FOOTER_SLOT in html


def test_run_summary_says_max_and_err_never_sets_it():
    latest = _quiet()
    latest["MS-4"] = _r(4, "MS-4", 0.0, 900.0, BATCH_MS, h2s_text="BDL", ch4_text="ERR")   # ERR: no max
    latest["MS-3"] = _elev(3, "MS-3", 0.0, 45.0, BATCH_MS)
    rows = gw._monitor_rows(latest, WT, SENT, registry=_registry())
    _, text, html = _email([_opened("MS-3", "ch4", 45.0, BATCH_MS)], rows, latest)
    assert "Max: H2S below detection limit, 45 ppm methane." in text and "Highest" not in text + html
    assert "900" not in text.split("EPISODES")[0]


# --- Wind cell in the latest-reading table (2026-12-02) ----------------------------
# The 12/2 screening email printed "51 1.1 mph": a transient 503 on the extended field
# list made the client fall back to core fields (no Direction_Text), and the cell then
# showed bare degrees with no label. The cell now always says direction (from, degrees +
# compass word) and speed (mph), whether or not Direction_Text came back.

@pytest.mark.parametrize("deg,word", [
    (0, "N"), (22, "N"), (23, "NE"), (51, "NE"), (103, "E"), (155, "SE"), (158, "S"),
    (181, "S"), (203, "SW"), (212, "SW"), (258, "W"), (293, "NW"), (338, "N"), (359, "N"),
])
def test_compass8_matches_source_bins(deg, word):
    # Bins checked against the feed's own Direction_Text on 12/1-12/2/2026 readings
    # (e.g. 155 -> SE, 158 -> S, 198 -> S, 203 -> SW, 258 -> W, 293 -> NW).
    assert gr.compass8(deg) == word


def test_compass8_missing():
    assert gr.compass8(None) == "" and gr.compass8("x") == ""


def test_wind_text_uses_source_label_when_present():
    assert gr.wind_text({"dir": 51, "dir_text": "NE", "wind": 1.1}) == "1.1 mph, from 51° NE"


def test_wind_text_derives_label_on_core_field_fallback():
    # No Direction_Text (the 12/2 fallback): still labeled, never a bare number.
    assert gr.wind_text({"dir": 186, "dir_text": "", "wind": 0}) == "0 mph, from 186° S"


def test_wind_text_missing_pieces():
    assert gr.wind_text({"dir": None, "dir_text": "", "wind": 1.1}) == "1.1 mph, direction n/a"
    assert gr.wind_text({"dir": 51, "dir_text": "", "wind": None}) == "speed n/a, from 51° NE"


def test_benchmarks_drop_the_lel_percentage():
    # Trisha 2026-12-02: the "about 0.08% of methane's lower explosive limit" line is out
    # of the email copy.
    assert not any("explosive" in x.lower() or "0.08%" in x for x in gr.BENCH_ITEMS)


def test_health_intro_wording():
    # Trisha 2026-12-02: "...is not, by itself, an exceedance of a health benchmark."
    assert gr.HEALTH_INTRO.endswith("is not, by itself, an exceedance of a health benchmark.")


# --- Run span + Episodes line (Trisha 2026-12-02) ----------------------------------
# The 12/2 email said "33-hour run" (33 readings = 32 hours) and "Period Dec 1, 5:00 AM
# ET to Dec 2, 6:00 AM ET (10:00 UTC to 11:00 UTC)" for five 1-hour episodes.

def test_run_span_counts_readings_and_elapsed_hours():
    h = [f"2026-12-01T{x:02d}:00:00Z" for x in range(3, 24)] + \
        [f"2026-12-02T{x:02d}:00:00Z" for x in range(0, 12)]
    assert len(h) == 33
    assert gr._run_span_text(h) == ("This run covered 33 hourly readings, Nov 30, 2026, 10:00 PM ET "
                                    "to Dec 2, 2026, 6:00 AM ET (32 hours).")
    assert gr._run_span_text(h[:1]) == "This run covered 1 hourly reading, Nov 30, 2026, 10:00 PM ET."


def test_utc_span_adds_dates_across_midnight():
    assert gr.utc_span("2026-12-01T10:00:00Z", "2026-12-01T14:00:00Z") == "10:00 to 14:00 UTC"
    assert gr.utc_span("2026-12-01T10:00:00Z", "2026-12-02T11:00:00Z") == "Dec 1 10:00 to Dec 2 11:00 UTC"


def _ep(st, opened, cleared):
    return {"station": st, "opened_at": opened,
            "closed": ({"cleared_at": cleared} if cleared else None)}


def _episodes_line(eps, hours):
    m = {"episodes": eps, "hours": hours, "monitor_rows": [], "n_opened": len(eps),
         "n_closed": sum(1 for x in eps if x["closed"]), "n_still": sum(1 for x in eps if not x["closed"]),
         "gases": ["ch4"], "legacy": False, "missing": [], "unexpected": [], "n_expected": 6, "n_rows": 6,
         "reporting": 6, "registry_available": True, "stuck": {}, "retrieved": "2026-12-02T11:22:00Z"}
    return dict(gr.event_pairs(m))


def test_episodes_line_spans_first_open_to_last_clear():
    eps = [_ep("MS-2", "2026-12-01T10:00:00Z", "2026-12-01T11:00:00Z"),
           _ep("MS-5", "2026-12-01T13:00:00Z", "2026-12-01T14:00:00Z")]
    pairs = _episodes_line(eps, ["2026-11-30T03:00:00Z", "2026-12-02T11:00:00Z"])
    assert "Period" not in pairs
    assert pairs["Episodes"] == "Dec 1, 2026, 5:00 AM to 9:00 AM ET (10:00 to 14:00 UTC)"


def test_episodes_line_still_above_runs_to_end_of_batch():
    eps = [_ep("MS-4", "2026-12-01T10:00:00Z", None)]
    pairs = _episodes_line(eps, ["2026-11-30T03:00:00Z", "2026-12-02T11:00:00Z"])
    assert pairs["Episodes"] == ("Dec 1, 2026, 5:00 AM to Dec 2, 6:00 AM ET "
                                 "(Dec 1 10:00 to Dec 2 11:00 UTC); still above at the end of the run")


# --- Silent sensor channel + small "How to read" type (Trisha 2026-12-02) -----------

def _silent_model():
    def row(h2s_text, ch4):
        return {"H2S": None, "H2S_Text": h2s_text, "CH4": ch4, "CH4_Text": str(ch4)}
    series = {
        "MS-1": {"t1": row("NaN", 14.0), "t2": row("NaN", 7.0)},
        "MS-2": {"t1": {"H2S": 0.0, "H2S_Text": "BDL", "CH4": 4.0, "CH4_Text": "4"}},
        "MS-6": {"t1": row("NaN", 5.0)},
    }
    return {"series": series, "stations": ["MS-1", "MS-2", "MS-6"], "sentinels": SENT}


def test_silent_channels_finds_empty_h2s_with_live_methane():
    assert gr.silent_channels(_silent_model()) == {"h2s": ["MS-1", "MS-6"]}


def test_data_quality_never_says_no_stuck_sensor_when_a_channel_is_silent():
    m = _silent_model()
    m.update({"episodes": [], "hours": [], "monitor_rows": [], "n_opened": 0, "n_closed": 0, "n_still": 0,
              "gases": ["h2s", "ch4"], "legacy": False, "missing": [], "unexpected": [], "n_expected": 6,
              "n_rows": 6, "reporting": 6, "registry_available": True, "stuck": [],
              "retrieved": "2026-12-02T11:22:00Z"})
    dq = dict(gr.event_pairs(m))["Data quality"]
    assert "No stuck sensor noted" not in dq and "No stuck or silent sensor" not in dq
    assert "H2S sensor silent: no H2S value from MS-1 or MS-6 in any hour of this run" in dq
    assert "Treat that H2S as missing, not as clean air." in dq


def test_small_type_is_8pt_minimum_and_proportional():
    assert gr._fs(12, True) == "8pt" and gr._fs(18, True) == "12pt" and gr._fs(14, True) == "9.3pt"
    assert gr._fs(14) == "14px"


def test_detection_limit_wording():
    assert any("The H2S detectable limit is above some of the health benchmarks" in x for x in gr.RECORD_ITEMS)


def test_data_quality_marker_wording():
    # Trisha 2026-12-02: reworded to avoid the "no-data ... never" double negative.
    src = open(gr.__file__).read()
    assert "Test markers and no-data status (999, 99999, TEST) are never flagged." in src


def test_how_to_read_section_order():
    # Trisha 2026-12-02: Event details come after the H2S health block (odor standard +
    # methane line) and before "What this alert is, and is not", in both parts.
    rows = gw._monitor_rows({}, WT, SENT, registry=_registry())
    _, text, html = _email([_opened("MS-3", "h2s", 45.0, BATCH_MS)], rows, {})
    for part, keys in ((text, ("H2S odor standard", "Event details", "What this alert is, and is not",
                               "Where each level is measured")),
                       (html, ("H2S odor standard", "Event details", "What this alert is, and is not",
                               "Where each level is measured"))):
        idx = [part.index(k) for k in keys]
        assert idx == sorted(idx), keys


# --- Anomaly-only alerts go to Trisha only (Trisha 2026-12-02) ----------------------

def _wire_capture(monkeypatch):
    fake, _ = _wire(monkeypatch)
    calls = []
    monkeypatch.setattr(gw.ea, "send_email",
                        lambda subj, body, c, recipients=None, **kw: calls.append((subj, recipients)))
    base = [_reading(100 + i, s, 0.0, 5.0) for i, s in enumerate(STATIONS)]
    monkeypatch.setattr(gw.gc, "fetch_baseline", lambda c, station_prefix="MS-": list(base))
    monkeypatch.setattr(gw.gc, "fetch_readings", lambda c, since, limit=None: [])
    gw.run()
    return calls


def test_anomaly_only_email_goes_to_owner_addresses(monkeypatch):
    monkeypatch.setenv("MONITOR_OWNER_EMAILS", "owner1@example.org,owner2@example.org")
    monkeypatch.setenv("ALERT_RECIPIENTS_EXTRA", "someone.else@example.org")
    calls = _wire_capture(monkeypatch)
    new = [_reading(106, "MS-1", 999.0, 5.0, DAY1)]           # H2S sentinel only
    monkeypatch.setattr(gw.gc, "fetch_readings",
                        lambda c, since, limit=None: [r for r in new if r["OBJECTID"] > since])
    assert gw.run() == 0
    anom = [c for c in calls if "anomaly" in c[0].lower()]
    assert len(anom) == 1
    assert anom[0][1] and "someone.else@example.org" not in anom[0][1]
    assert {"owner1@example.org", "owner2@example.org"} <= set(anom[0][1])


def test_anomaly_only_falls_back_to_committed_list_not_extra(monkeypatch):
    monkeypatch.delenv("MONITOR_OWNER_EMAILS", raising=False)
    monkeypatch.setenv("ALERT_RECIPIENTS_EXTRA", "someone.else@example.org")
    cfg = copy.deepcopy(CFG); cfg["alert_recipients"] = ["catchall@example.org"]
    monkeypatch.setattr(gw, "load_config", lambda: copy.deepcopy(cfg))
    calls = _wire_capture(monkeypatch)
    monkeypatch.setattr(gw, "load_config", lambda: copy.deepcopy(cfg))
    new = [_reading(106, "MS-1", 999.0, 5.0, DAY1)]
    monkeypatch.setattr(gw.gc, "fetch_readings",
                        lambda c, since, limit=None: [r for r in new if r["OBJECTID"] > since])
    assert gw.run() == 0
    anom = [c for c in calls if "anomaly" in c[0].lower()]
    assert len(anom) == 1 and anom[0][1] == ["catchall@example.org"]


def test_anomaly_only_with_no_owner_address_is_not_sent_to_the_full_list(monkeypatch):
    # An empty recipients list would make send_email use the WHOLE list; it must skip instead.
    monkeypatch.delenv("MONITOR_OWNER_EMAILS", raising=False)
    monkeypatch.setenv("ALERT_RECIPIENTS_EXTRA", "someone.else@example.org")
    calls = _wire_capture(monkeypatch)
    new = [_reading(106, "MS-1", 999.0, 5.0, DAY1)]
    monkeypatch.setattr(gw.gc, "fetch_readings",
                        lambda c, since, limit=None: [r for r in new if r["OBJECTID"] > since])
    assert gw.run() == 0
    assert not [c for c in calls if "anomaly" in c[0].lower()]


def test_grid_cells_have_width_and_content_for_gmail_ios():
    """Gmail on iPhone ignores table-layout:fixed and collapsed EMPTY hour cells to zero
    width, hiding the orange 'above' cell (Trisha 2026-12-19). Every cell carries a width,
    an inline background and a &nbsp;."""
    latest = _quiet()
    latest["MS-3"] = _elev(3, "MS-3", 0.0, 45.0, BATCH_MS)
    rows = gw._monitor_rows(latest, WT, SENT, registry=_registry())
    _, _, html = _email([_opened("MS-3", "ch4", 45.0, BATCH_MS)], rows, latest)
    assert re.search(r'<td bgcolor="#[0-9a-f]{6}" height="16"></td>', html) is None
    above = re.findall(r'<td width="[\d.]+%" height="16" bgcolor="#d98a00" style="[^"]*'
                       r'background-color:#d98a00;[^"]*">&nbsp;</td>', html)
    assert len(above) == 1


def test_data_quality_sentences_do_not_run_together():
    latest = _quiet()
    latest["MS-3"] = _elev(3, "MS-3", 0.0, 45.0, BATCH_MS)
    rows = gw._monitor_rows(latest, WT, SENT, registry=_registry())
    _, text, _ = _email([_opened("MS-3", "ch4", 45.0, BATCH_MS)], rows, latest)
    assert not re.search(r"at the end\.[A-Z]", text)


def test_h2s_under_7_ppb_never_shows_a_number_even_unlabelled():
    """Trisha 2026-12-19: the email never shows an H2S number under 7 ppb; it says BDL."""
    latest = _quiet()
    latest["MS-2"] = _r(2, "MS-2", 3.1, 5.0, BATCH_MS, h2s_text="3.1", ch4_text="5")   # unlabelled sub-7
    latest["MS-3"] = _elev(3, "MS-3", 0.0, 45.0, BATCH_MS)
    rows = gw._monitor_rows(latest, WT, SENT, registry=_registry())
    _, text, html = _email([_opened("MS-3", "ch4", 45.0, BATCH_MS)], rows, latest)
    assert "Max: H2S below detection limit" in text
    ms2 = [l for l in text.split("LATEST READING")[1].splitlines() if l.strip().startswith("MS-2:")][0]
    assert "3.1" not in ms2 and "BDL" in ms2
    assert "3.1" not in html.split("All perimeter monitors")[1].split("As of")[0]
