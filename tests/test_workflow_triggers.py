"""Pins the hourly capture's `workflow_run` piggyback (2026-12-02).

GitHub delivers this repo's `schedule` events hours late and drops most of them
(platform-wide since 2026-08-26; github.com/orgs/community/discussions/207346).
Measured here: gfl-air-hourly-capture (cron hourly) ran 3-5 times a day in October
2026 and 1-3 in late November; egle-newsroom-watch (cron 8x/day) 2-5; the daily
gfl-air (cron 13:00 UTC) fired 4-10 hours late every day. `workflow_run` events are
delivered promptly, so gfl-air-hourly-capture.yml also triggers on the completion of
every OTHER scheduled workflow in the repo. These tests keep that list exact:

- every workflow with a `schedule` trigger (except the capture itself) is listed, so
  a new scheduled watcher cannot be added without also feeding the capture;
- nothing listed lacks a `schedule` trigger, and nothing listed is itself
  `workflow_run`-triggered (the three-level chain limit: schedule -> capture is 2).
"""
import pathlib

import pytest
import yaml

_ROOT = pathlib.Path(__file__).resolve().parent.parent
_WF = _ROOT / ".github" / "workflows"
HOURLY = _WF / "gfl-air-hourly-capture.yml"


def _on(path):
    wf = yaml.safe_load(path.read_text())
    on = wf.get("on")
    if on is None:
        on = wf.get(True) or {}       # PyYAML reads a bare `on:` key as boolean True
    return wf, on


def _scheduled_names():
    names = {}
    for p in sorted(_WF.glob("*.yml")):
        if p == HOURLY:
            continue
        wf, on = _on(p)
        if isinstance(on, dict) and "schedule" in on:
            names[wf["name"]] = p.name
    return names


def _chained_names():
    out = set()
    for p in sorted(_WF.glob("*.yml")):
        wf, on = _on(p)
        if isinstance(on, dict) and "workflow_run" in on:
            out.add(wf["name"])
    return out


def _hourly_workflow_run():
    _, on = _on(HOURLY)
    wr = on.get("workflow_run") or {}
    return list(wr.get("workflows") or []), list(wr.get("types") or [])


def test_hourly_capture_keeps_its_cron_and_manual_trigger():
    _, on = _on(HOURLY)
    assert on["schedule"] == [{"cron": "23 * * * *"}]
    assert "workflow_dispatch" in on


def test_every_scheduled_workflow_feeds_the_hourly_capture():
    listed, types = _hourly_workflow_run()
    assert types == ["completed"]
    scheduled = _scheduled_names()
    assert scheduled, "no scheduled workflows found — the glob or the parser broke"
    missing = sorted(set(scheduled) - set(listed))
    assert not missing, (
        f"scheduled workflow(s) not listed under workflow_run.workflows in {HOURLY.name}: "
        f"{missing} (files {[scheduled[n] for n in missing]}). Add them so their completions "
        "also trigger a GFL perimeter capture (docs/decisions/026 addendum 2026-12-02)."
    )


def test_nothing_listed_is_unscheduled_or_chained():
    listed, _ = _hourly_workflow_run()
    scheduled = _scheduled_names()
    extra = sorted(set(listed) - set(scheduled))
    assert not extra, f"listed but has no schedule trigger (or no such workflow): {extra}"
    chained = sorted(set(listed) & _chained_names())
    assert not chained, (
        f"{chained} are themselves workflow_run-triggered; listing them risks the "
        "three-level chain limit and a capture that never fires"
    )


@pytest.mark.parametrize("name", sorted(_scheduled_names()))
def test_listed_names_match_each_workflow_name_field(name):
    """workflow_run matches on a workflow's `name:` field, not its file name."""
    listed, _ = _hourly_workflow_run()
    assert name in listed
