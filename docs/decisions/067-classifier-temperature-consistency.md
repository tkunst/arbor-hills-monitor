# ADR 067 — Temperature-consistency check on classifier text, alerts and severity

*Status: **BUILT** — 2026-10-12 (Trisha-directed: "fix the script, not the cells").*

## Context

`egle_doc_parser.parse_document()` asks Claude for each filing's summary, key data
point, severity and structured measurements. Those three text/label fields are
published verbatim on the Public Records pages and in the digest, and `severity` +
measurements drive `email_alerts.is_urgent()`. Nothing checked them against the
temperature values the code itself uses (131°F NSPS/EG watch, 145°F MACT urgent).
A read of the live Sheet (5,766 summary/key-data-point cells) found five documents
with wrong claims, e.g. "AHWW414R at 553°F … MACT limit of 204°F" (553 is the 2024
H2S survey in ppm), "the 135°F baseline MACT limit", "180°F (35°F above the 131°F
NSPS limit)". Causes: the prompt's own example ("180F - 35F above MACT limit") primed
limit arithmetic and presented a permitted ceiling as the headline; large documents
are keyword-windowed, so table rows can arrive without their column header; and no
deterministic check existed.

## Decision

1. **Prompt** (`_TEMPERATURE_RULES`): the only limits are 131°F and 145°F (HOVs must be
   stated in the document); limit arithmetic must name its limit and be exact; units
   come from the column header, and a number whose header isn't on the page shown is
   not reported; H2S/methane/CO are ppm. The old example is replaced by an as-found
   measured reading.
2. **`kdp_check.py`** (pure): checks summary + key data point. Flags a stated
   regulatory limit not in {131, 145}; an "N°F above X" gap that doesn't reconcile
   (±1.1°F) with the nearest reading and the limit/HOV values; a °F value above
   `max_plausible_wellhead_f` (250) in a sentence about wells (flare/combustion
   exempt). Reference values come from `config.yml temperature_thresholds`
   (`epa_gas_operating_f`, `mact_f`, new `hov_values_f`, `max_plausible_wellhead_f`).
3. **Enforcement in `parse_document`**: on failure, one retry with the problems named;
   still failing → the failing field is replaced by a fixed "withheld, see source"
   line (logged). Never raises into ingest.
4. **Alert gaps**: (a) a structured *measured* temperature above the plausibility cap
   (non-flare) is re-tagged `basis: unknown`, so `is_urgent`'s measured path ignores
   it; (b) the free-text fallback in `_max_temperature_f` only considers 50–250°F;
   (c) when text was withheld, an "urgent" severity stands only if a plausible
   measured temperature ≥145°F backs it, else it becomes "notable" (digest, no
   same-day email).
5. **Existing rows**: `scripts/recheck_key_data_points.py` + `kdp-recheck.yml`
   (dispatch-only, read-only, proposals as an artifact). Applying reviewed proposals
   is a local `--apply` step that writes only Summary/Key Data Point (+ Severity with
   `--update-severity`) on the feed row and its Evidence by Risk copies, and refuses
   a row whose text changed since review. No measurements, alerts, titles or _state.

## Consequences

- Wrong temperature claims can no longer reach the public pages unchecked; the cost
  is one extra classifier call only for a document that fails, and a withheld line
  instead of a plausible-looking wrong one.
- Validated against the live Sheet: exactly the 5 known-bad documents flag; the
  AHW272R4 180°F lines, HOV gaps and flare temperatures pass (tests pin both sets).
- `hov_values_f` must be updated when EGLE issues an HOV at a new value.
- Not covered: non-temperature claims (CO, methane, PFAS) and the model's severity on
  documents whose text passes. Older Haiku-era backfill rows are not re-classified
  (separate decision).

## Amendment (2026-10-15, coder:woi-layout-guard): flag, don't drop

Point 4's protections stay exactly as they are: a °F number above
`max_plausible_wellhead_f` (250) never fires an URGENT alert on its own. What
changes is that such a number is no longer dropped silently. Each one becomes a
row in a new append-only **Parser Review Flags** tab (`review_flags.py`):

- `measurement_temp_above_ceiling`: a classifier MEASURED reading that
  `sanitize_measurements` re-tagged `basis: unknown` (still kept in Measurements
  with its note, as before);
- `text_temp_above_ceiling`: when `is_urgent` had to fall back to free text
  (no structured temperature at all), each above-ceiling number that fallback
  skipped. Flare/combustion context (±150 characters) is not flagged: flare
  temperatures are real and expected;
- `woi_temp_above_ceiling`: a valid WOI gas-table reading above the ceiling.
  This is new protection, not only a new flag: `woi_router` used to emit any
  valid reading at or above the watch band as a measured temperature, so a
  shifted column (the 526.8°F case in ADR 005's 2026-10-15 addendum) would have
  fired a same-day URGENT alert and a `well_watch` email. Such readings are now
  held out of the urgency path, the per-well summary, the peak anchor and the
  readings passed to `well_watch`, and flagged. Like a re-tagged classifier
  reading, the as-found value stays in Measurements with `basis: unknown` and a
  note, so it is on record but never counts as a measured temperature.

The tab holds parser metadata only (document id, link, kind, value, well,
reading time, pages, a fixed-phrase detail); no classifier prose. It lives on
the PRIVATE Sheet (`GSHEET_ID_PRIVATE`, now also passed to the backfill
workflow), never the public case file: an above-ceiling value next to a well
id is an unverified number the pipeline itself judged implausible, and must not
read as a measured value there. With no private Sheet configured the flags are
only counted in the run log. Writes are best-effort and never block a document.
No email is sent from this path: `review_flags.flags_since()` is the read entry
point for a later owner-only email.

**Residual risk (accepted, follow-up queued):** a REAL wellhead reading above
250°F (e.g. a subsurface-fire excursion) is now held out of the URGENT path,
`well_watch` and the WOI summary, and is visible only in the review tab until
the owner-only email (`coder:owner-weekly-email`) surfaces it. The report still
alerts if any other reading is at or above 145°F. Likewise, a WOI report whose
gas-table header drifts into an unrecognized form is no longer read with the
9-column default: its rows are rejected (`rejected_gas_table`) and the report
falls back to the classifier's windowed sample, so that follow-up should treat
a rejected table on a detected WOI report as owner-alert material. And since
every page is now searched for the gas-table header, large compilations (e.g.
a Consent Judgment quarterly report) route too: their classifier temperature,
oxygen, methane and CO readings are replaced by the table's (other classifier
metrics are kept), so for them urgency is decided by the gas table alone.

## Amendment (2026-12-19, coder:freetext-urgent-guard): no URGENT from a plan's numbers

**Context.** On 11/30/2026 the monitor sent an [URGENT] email for "CM9 Folder:
PLAN - Landfill Gas Treatment System Preventative Maintenance 2022 - Arbor
Hills Landfill". Its severity was routine and it had no structured
temperature, so `email_alerts._urgency_decision()` fell to the free-text
fallback, and a 250°F alarm set-point in the plan crossed the 145°F
threshold. The classifier had already typed it `procedural` and written "no
specific measured exceedance is reported".

**Decision.** The fallback (only reached with no structured temperature at
all) no longer fires when `urgent.freetext_fallback_exclude` in `config.yml`
matches, and ALL of these must hold, so the exclusion stays narrow: the
document is a plan/procedure (`doc_type` `procedural`, or a title, the nSITE
document name, matching plan / procedure / preventive maintenance /
malfunction abatement / SSM / O&M); its key data point or summary says no
measured exceedance is reported; its title names none of the reading-driven
document kinds (HOV, higher operating value, corrective action, exceedance,
monitoring or status report, wellhead, wellfield, temperature, WOI,
remediation, fire, subsurface); and its key data point and summary name no
temperature at or above the urgent threshold in any wording ("165°F",
"165°", "165 degrees Fahrenheit"). So "no exceedance except AHW272R4 at
160°F", a "Corrective Action Plan" or an HOV request still alert. A
structured measured reading is never affected; an invalid pattern in the
config disables the exclusion rather than raising. (The queue spec let any
one of plan type, plan title or a no-exceedance phrase suppress on its own;
review round 1 showed that suppresses real readings in corrective-action
plans, HOV requests and monitoring reports, so all are required together.)
The title is passed in as a new optional `title` argument to `is_urgent()` /
`urgency_reason()` (the watcher, the urgent body and the hand-curated route
pass the document name). One pure helper, `email_alerts.freetext_fallback()`,
returns (temp, why-suppressed) and is read by both the urgency decision and
the review flag, so they cannot disagree.

**The signal is kept, privately.** A suppressed value becomes a
`text_temp_fallback_suppressed` row on the private Parser Review Flags tab
(it shows in the owner weekly email's review-flag section). The document
itself goes to the Sunday digest at its recorded severity, as any non-urgent
document does; it is not promoted to notable (the digest is a public-facing
data-layer product, and the flag is an unverified number). It is not one of
`review_flags.TEMP_KINDS`, so it sends no same-day owner email: that email's
text is about values above the plausibility ceiling.

**Residual risk (accepted).** A real wellhead reading that appears only in
the full text (not the key data point or summary) of a document typed
procedural or titled as a plan is now visible only in the review tab and the
owner weekly. Hand-curated documents have no review-flag path (they never run
through `doc_pipeline`); their fallback can only see the key data point.
If the key data point or summary repeats the set-point itself (e.g. "alarm
at 250°F"), the exclusion does not apply and the alert still fires
(fail-safe; the 11/30 document's summary did not). Removing the config block
restores the old always-fire behavior.
