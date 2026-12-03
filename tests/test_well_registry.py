"""ADR 068 addendum 2026-10-22: the well registry (data/well_registry.json) is
the single source of truth for well-id rulings (aliases, ruled new wells,
GFL-labeled probes). Loader + validation, the generated alias map, and the
monitor's use of it (rename check, per-well summary, headline, well_watch).
Hermetic: synthetic maps and PDFs."""
import json
import os

import pytest

import well_aliases as wa
import woi_router
import woi_table_parser as w
from tests.test_woi_router import CFG, META, _build_pdf, _many, _parsed

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


@pytest.fixture(autouse=True)
def _fresh():
    wa.clear_cache()
    wa.reset_review_log()
    yield
    wa.clear_cache()
    wa.reset_review_log()


def _committed():
    with open(wa.REGISTRY_JSON, encoding="utf-8") as fh:
        return json.load(fh)


def _write(tmp_path, doc):
    path = tmp_path / "well_registry.json"
    path.write_text(json.dumps(doc) if not isinstance(doc, str) else doc)
    return str(path)


def _mini():
    return {
        "schema_version": 1,
        "counts": {"aliases": 1, "new_wells": 1, "probes": 1},
        "aliases": [{"alias": "AHWW0CS9", "canonical": "AHWWCS09", "source": "p309", "ruled": "2026-10-22"}],
        "new_wells": [{"id": "AHWWCS09", "source": "Well ID column", "ruled": "2026-10-22"}],
        "probes": [{"id": "AHMP0002", "source": "Probe ID column", "ruled": "2026-10-22"}],
    }


# --- the committed registry --------------------------------------------------

def test_committed_registry_loads_with_its_counts():
    reg = wa.load_registry()
    doc = _committed()
    assert doc["counts"] == {"aliases": len(reg.aliases), "new_wells": len(reg.new_wells),
                             "probes": len(reg.probes), "points": len(reg.points),
                             "replacements": len(reg.replacements)}
    assert len(reg.aliases) >= 60 and len(reg.probes) == 31
    assert reg.aliases["AHWW0CS9"] == "AHWWCS09"          # GFL's own pair (2026-10-22)
    assert {"AHWWCO01", "AHWWCS1A"} <= reg.new_wells
    assert {"AHETGP20", "AHMP012R", "AHTGP18D"} <= reg.probes


def test_every_entry_cites_a_source_and_probes_cite_gfls_heading():
    doc = _committed()
    for key in ("aliases", "new_wells", "probes"):
        assert all(e["source"].strip() for e in doc[key])
    assert all('"Probe ID"' in e["source"] for e in doc["probes"])


def test_generated_alias_map_equals_the_registry():
    # data/well_aliases.json is generated (`python3 well_aliases.py --export`);
    # the two can never disagree.
    with open(wa.ALIAS_JSON, encoding="utf-8") as fh:
        assert fh.read() == wa.alias_json_payload(wa.load_registry())
    assert wa.load_alias_map() == wa.load_registry().aliases


def test_check_and_export_cli(tmp_path, monkeypatch, capsys):
    assert wa._main(["--check"]) == 0
    monkeypatch.setattr(wa, "ALIAS_JSON", str(tmp_path / "well_aliases.json"))
    assert wa._main(["--check"]) == 1
    assert wa._main(["--export"]) == 0
    assert wa._main(["--check"]) == 0
    assert wa._main([]) == 2


def test_gitignore_and_data_guard_allowlist_the_registry():
    lines = open(os.path.join(ROOT, ".gitignore")).read().splitlines()
    assert "!data/well_registry.json" in lines and "!data/well_aliases.json" in lines
    guard = open(os.path.join(ROOT, ".github/workflows/data-guard.yml")).read()
    assert "data/well_registry.json|data/well_aliases.json)" in guard


# --- validation fails loudly -------------------------------------------------

def test_mini_registry_is_valid(tmp_path):
    reg = wa.load_registry(_write(tmp_path, _mini()))
    assert reg.point_type("AHMP0002") == "probe" and reg.point_type("AHMP0002*") == "probe"
    assert reg.point_type("AHWWCS09") == "well"
    assert {"AHWWCS09", "AHMP0002"} <= reg.ruled_ids


def _bad(fn):
    doc = _mini()
    fn(doc)
    return doc


@pytest.mark.parametrize("doc, match", [
    ("{not json", "unreadable"),
    (_bad(lambda d: d.update(schema_version=2)), "schema_version"),
    (_bad(lambda d: d["counts"].update(probes=2)), "counts"),
    (_bad(lambda d: d.pop("probes")), "no 'probes'"),
    (_bad(lambda d: d["probes"][0].update(source="")), "exactly"),
    (_bad(lambda d: d["probes"][0].update(ruled=None)), "exactly"),
    (_bad(lambda d: d["probes"][0].update(ruled="10/22/2026")), "exactly"),
    (_bad(lambda d: d["probes"][0].update(ruled="2026-99-99")), "exactly"),
    (_bad(lambda d: d["probes"][0].update(source="x" * 1001)), "exactly"),
    (_bad(lambda d: d["probes"][0].update(note="extra")), "exactly"),
    (_bad(lambda d: d.update(blob=[1, 2, 3])), "unknown top-level"),
    (_bad(lambda d: d.update(_note=["row"] * 10)), "_note"),
    (_bad(lambda d: d.update(_note="x" * 1001)), "_note"),
    (_bad(lambda d: d["aliases"].__setitem__(0, {"alias": "AHWW0312R2", "canonical": "AHWW312R3",
                                                  "source": "x", "ruled": "2026-10-22"})),
     "redrill generation"),
    (_bad(lambda d: (d["probes"].append({"id": "AHWWCS09", "source": "x", "ruled": "2026-10-22"}),
                     d["counts"].update(probes=2))), "twice"),
    (_bad(lambda d: (d["new_wells"].append({"id": "AHWW0CS9", "source": "x", "ruled": "2026-10-22"}),
                     d["counts"].update(new_wells=2))), "twice"),
    (_bad(lambda d: d["new_wells"].__setitem__(0, {"id": "AHWW0CS9X", "source": "x", "ruled": "2026-10-22"})
          or d["aliases"].__setitem__(0, {"alias": "AHWW0CS9X", "canonical": "AHWWCS09",
                                           "source": "x", "ruled": "2026-10-22"})), "twice"),
    (_bad(lambda d: d["aliases"].__setitem__(0, {"alias": "AHMP0002", "canonical": "AHWWCS09",
                                                  "source": "x", "ruled": "2026-10-22"})), "twice"),
    (_bad(lambda d: d["aliases"].__setitem__(0, {"alias": "AHWW0CS9", "canonical": "AHMP0002",
                                                  "source": "x", "ruled": "2026-10-22"})), "probes used"),
    (_bad(lambda d: d["probes"].__setitem__(0, {"id": "MP-2", "source": "x", "ruled": "2026-10-22"})), "non-AH"),
    (_bad(lambda d: d["aliases"].__setitem__(0, {"alias": "AHWTS01R", "canonical": "AHWWTS01",
                                                  "source": "x", "ruled": "2026-10-22"})), "excluded"),
])
def test_malformed_registry_raises(tmp_path, doc, match):
    with pytest.raises(wa.WellAliasError, match=match):
        wa.load_registry(_write(tmp_path, doc))


def test_ruled_new_well_as_alias_key_raises(tmp_path):
    doc = _mini()
    doc["aliases"] = [{"alias": "AHWWCS09", "canonical": "AHWWCS9X", "source": "x", "ruled": "2026-10-22"}]
    with pytest.raises(wa.WellAliasError, match="twice"):
        wa.load_registry(_write(tmp_path, doc))


def test_missing_registry_raises(tmp_path):
    with pytest.raises(wa.WellAliasError, match="not found"):
        wa.load_registry(str(tmp_path / "nope.json"))


@pytest.mark.parametrize("modname", ["watcher", "backfill"])
def test_run_fails_loudly_before_any_doc_when_registry_is_bad(monkeypatch, modname):
    import importlib
    mod = importlib.import_module(modname)
    monkeypatch.setenv("GSHEET_ID", "sid")
    monkeypatch.setattr(mod, "load_config", lambda: {
        "anthropic_model": "m", "backfill_batch_size": 1,
        "large_doc_page_threshold": 30, "large_doc_max_keyword_pages": 10})

    def boom(*a, **k):
        raise wa.WellAliasError("well registry not found: x")
    monkeypatch.setattr(mod.well_aliases, "load_registry", boom)
    monkeypatch.setattr(mod.dc, "sheets_service",
                        lambda: pytest.fail("touched the Sheet before loading the registry"))
    with pytest.raises(wa.WellAliasError):
        mod.run()


# --- the monitor uses it ------------------------------------------------------

def test_rename_check_skips_ruled_ids():
    ids = ["AHMP012R", "AHMP0012"]                 # same stem: both flagged by the old check
    assert wa.review_candidates(ids, {}) == ["AHMP0012", "AHMP012R"]
    assert wa.review_candidates(ids, {}, ruled={"AHMP012R"}) == ["AHMP0012"]


def test_log_review_candidates_reads_the_committed_registry(capsys):
    new = wa.log_review_candidates(["AHMP012R", "AHMP0012"], {})
    assert new == ["AHMP0012"]                     # AHMP012R is a ruled probe
    assert "data/well_registry.json" in capsys.readouterr().out


def test_per_well_summary_marks_probes():
    rs = [w.WOIReading("AHW1", "AHW1", "1/2/2025 10:00", False, 1, 50, 40, 0, 10, 0.5, 120,
                       5, -1, -2),
          w.WOIReading("AHMP0002", "AHMP0002", "1/2/2025 10:00", False, 1, 0, 0, 21, 79)]
    rows = w.per_well_summary(rs, probe_ids={"AHMP0002"})
    assert {d["well"]: d["point_type"] for d in rows} == {"AHW1": "well", "AHMP0002": "probe"}
    assert all(d["point_type"] is None for d in w.per_well_summary(rs))   # no registry: unknown


def test_headline_never_names_a_probe():
    routed = {"summary": [
        {"well": "AHMP15R2", "max_temp_f": 160.0, "max_temp_date": "1/2/2025 10:00",
         "point_type": "probe"},
        {"well": "AHW1", "max_temp_f": 120.0, "max_temp_date": "1/2/2025 10:00",
         "point_type": "well"}]}
    assert woi_router.build_key_data_point(routed).startswith("AHW1: max measured 120°F")


def test_route_measurements_counts_probes_apart_and_keeps_them_out_of_well_watch(tmp_path):
    reg = wa.validate_registry(_mini())
    rows = _many(60) + [("AHMP0002", 150.0)]       # a probe that (unusually) prints a temp
    pdf = _build_pdf(tmp_path / "woi.pdf", rows)
    parsed = _parsed()
    routed = woi_router.route_measurements(parsed, pdf, META, CFG, registry=reg)
    assert routed["n_probes"] == 1
    assert {d["well"] for d in routed["summary"] if d["point_type"] == "probe"} == {"AHMP0002"}
    assert "AHMP0002" in {r.well_id for r in routed["readings"]}
    assert "AHMP0002" not in {r.well_id for r in routed["well_readings"]}
    assert woi_router.build_key_data_point(routed).startswith("AHW")


def test_route_measurements_without_a_registry_is_unchanged(tmp_path):
    pdf = _build_pdf(tmp_path / "woi.pdf", _many(60))
    a = woi_router.route_measurements(_parsed(), pdf, META, CFG)
    b = woi_router.route_measurements(_parsed(), pdf, META, CFG, registry=wa.EMPTY_REGISTRY)
    strip = [{k: v for k, v in d.items() if k != "point_type"} for d in a["summary"]]
    assert strip == [{k: v for k, v in d.items() if k != "point_type"} for d in b["summary"]]
    assert a["n_probes"] == b["n_probes"] == 0
    # no registry: the point type is unknown (blank in the Sheet), never "well"
    assert {d["point_type"] for d in a["summary"]} == {None}
    assert {d["point_type"] for d in b["summary"]} == {"well"}


def test_registry_is_read_only():
    reg = wa.load_registry()
    with pytest.raises(TypeError):
        reg.aliases["AHWW9999"] = "AHWW999R"


def test_alias_map_must_match_the_registry():
    reg = wa.load_registry()
    wa.check_alias_map_matches(wa.load_alias_map(), reg)
    stale = dict(reg.aliases)
    stale.pop("AHWW0CS9")
    with pytest.raises(wa.WellAliasError, match="--export"):
        wa.check_alias_map_matches(stale, reg)


@pytest.mark.parametrize("modname", ["watcher", "backfill"])
def test_run_fails_loudly_when_the_alias_map_drifts_from_the_registry(monkeypatch, modname):
    import importlib
    mod = importlib.import_module(modname)
    monkeypatch.setenv("GSHEET_ID", "sid")
    monkeypatch.setattr(mod, "load_config", lambda: {
        "anthropic_model": "m", "backfill_batch_size": 1,
        "large_doc_page_threshold": 30, "large_doc_max_keyword_pages": 10})
    monkeypatch.setattr(mod.well_aliases, "load_alias_map", lambda *a, **k: {"AHWW0177": "AHWW177R"})
    monkeypatch.setattr(mod.dc, "sheets_service",
                        lambda: pytest.fail("touched the Sheet with a drifted alias map"))
    with pytest.raises(wa.WellAliasError, match="differs"):
        mod.run()


def test_registry_never_changes_measurements_even_when_a_probe_is_hottest(tmp_path):
    # review round 2: the peak anchor stays the hottest point of any type
    reg = wa.validate_registry(_mini())
    for probe_temp in (120.0, 150.0):
        pdf = _build_pdf(tmp_path / f"woi{probe_temp}.pdf",
                         _many(60, temp=90) + [("AHMP0002", probe_temp)])
        a, b = _parsed(), _parsed()
        woi_router.route_measurements(a, pdf, META, CFG)
        routed = woi_router.route_measurements(b, pdf, META, CFG, registry=reg)
        assert a.measurements == b.measurements
        assert woi_router.build_key_data_point(routed).startswith("AHW2")   # a well, not the probe


def test_point_type_reaches_the_sheet_row():
    import sheet_writer as sw
    rows = sw.woi_summary_rows([{"well": "AHMP0002", "point_type": "probe"},
                                {"well": "AHW1", "point_type": "well"},
                                {"well": "AHW2", "point_type": None}], {"date_filed": "d"}, "L")
    assert [r[-1] for r in rows] == ["probe", "well", ""]
    assert sw.WOI_SUMMARY_HEADERS[-1] == "Point Type"


def test_review_log_uses_the_runs_registry_when_given():
    new = wa.log_review_candidates(["AHMP012R", "AHMP0012"], {}, ruled={"AHMP0012"})
    assert new == ["AHMP012R"]


def test_ruled_ids_include_canonical_spellings():
    # a canonical id beside a new unmapped spelling: only the new one is flagged.
    # The canonical is NOT also a ruled new well here, so only aliases.values()
    # can suppress it.
    doc = _mini()
    doc["new_wells"] = []
    doc["counts"]["new_wells"] = 0
    reg = wa.validate_registry(doc)
    assert "AHWWCS09" in reg.ruled_ids
    ids = ["AHWWCS09", "AHWWCS9"]              # same stem
    assert wa.review_candidates(ids, dict(reg.aliases), reg.ruled_ids) == ["AHWWCS9"]


def test_router_passes_the_runs_ruled_ids_to_the_review_log(tmp_path, monkeypatch):
    seen = []
    real = wa.log_review_candidates
    monkeypatch.setattr(woi_router.well_aliases, "log_review_candidates",
                        lambda ids, amap, context="", ruled=None: seen.append(ruled)
                        or real(ids, amap, context, ruled))
    pdf = _build_pdf(tmp_path / "woi.pdf", _many(60))
    reg = wa.validate_registry(_mini())
    woi_router.route_measurements(_parsed(), pdf, META, CFG, registry=reg)
    woi_router.route_measurements(_parsed(), pdf, META, CFG)
    assert seen == [reg.ruled_ids, None] and reg.ruled_ids


def test_oversized_registry_file_raises(tmp_path):
    path = tmp_path / "well_registry.json"
    path.write_text(json.dumps(_mini()) + " " * (2_600_000))
    with pytest.raises(wa.WellAliasError, match="bytes"):
        wa.load_registry(str(path))


def test_entry_cap(tmp_path):
    doc = _mini()
    doc["probes"] = [{"id": f"AHMP{k:05d}", "source": "x", "ruled": "2026-10-22"} for k in range(2000)]
    doc["counts"]["probes"] = 2000
    with pytest.raises(wa.WellAliasError, match="more than 2000"):
        wa.validate_registry(doc)


def test_a_non_list_section_is_a_registry_error_not_a_type_error():
    doc = _mini()
    doc["aliases"] = 5
    with pytest.raises(wa.WellAliasError, match="no 'aliases' list"):
        wa.validate_registry(doc)


def test_committed_registry_has_room_under_the_caps():
    size = os.path.getsize(wa.REGISTRY_JSON)
    doc = _committed()
    assert size < wa._MAX_REGISTRY_BYTES * 0.25
    assert sum(len(doc[k]) for k in ("aliases", "new_wells", "probes")) < wa._MAX_ENTRIES * 0.25


# --- replacements (2026-11-28) ----------------------------------------------

def _with_replacement(old="AHWW207R", new="AHW207R2"):
    doc = _mini()
    doc["replacements"] = [{"id": old, "replaced_by": new, "source": "redrill", "ruled": "2026-11-28"}]
    doc["counts"]["replacements"] = 1
    return doc


def test_committed_registry_records_the_207_redrill():
    reg = wa.load_registry()
    assert reg.replacements["AHWW207R"] == "AHW207R2"
    assert "AHWW207R" not in reg.aliases            # a redrill is never an alias
    assert {"AHWW207R", "AHW207R2"} <= reg.ruled_ids


def test_replacement_is_optional_and_valid(tmp_path):
    assert dict(wa.load_registry(_write(tmp_path, _mini())).replacements) == {}
    wa.clear_cache()                                 # same path, new content
    reg = wa.load_registry(_write(tmp_path, _with_replacement()))
    assert dict(reg.replacements) == {"AHWW207R": "AHW207R2"}
    assert reg.sources["AHWW207R"] == "redrill"


@pytest.mark.parametrize("old, new, match", [
    ("AHWW207R", "AHWW207R", "later redrill generation"),     # same id
    ("AHW207R2", "AHWW207R", "later redrill generation"),     # generation goes backwards
    ("AHWW207R", "AHW208R2", "later redrill generation"),     # different well number
    ("AHWW0CS9", "AHWWCS09", "alias key"),                    # an alias key
    ("AHMP0002", "AHMP002R", "alias key, probe"),             # a probe
    ("MP-207", "AHW207R2", "non-AH"),
])
def test_bad_replacement_raises(tmp_path, old, new, match):
    with pytest.raises(wa.WellAliasError, match=match):
        wa.load_registry(_write(tmp_path, _with_replacement(old, new)))


def test_replacement_counts_must_match(tmp_path):
    doc = _with_replacement()
    doc["counts"]["replacements"] = 2
    with pytest.raises(wa.WellAliasError, match="counts"):
        wa.load_registry(_write(tmp_path, doc))


def test_replacement_listed_twice_raises(tmp_path):
    doc = _with_replacement()
    doc["replacements"].append(dict(doc["replacements"][0], replaced_by="AHW207R3"))
    doc["counts"]["replacements"] = 2
    with pytest.raises(wa.WellAliasError, match="twice"):
        wa.load_registry(_write(tmp_path, doc))
