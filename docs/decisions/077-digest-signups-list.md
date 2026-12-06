# ADR 077: a separate recipient list for people who asked for the Sunday digest

**Date:** 2026-12-05 · **Status:** accepted (Trisha-directed)

## Context

The Sunday digest's audience is `alert_recipients` (config) plus the private
`DIGEST_RECIPIENTS_EXTRA` secret, which Trisha fills by hand (commissioners,
allies). On 2026-12-05 a "Volunteer or get updates" button went onto the Monitor
homepage, its visualizations and every policy-site page, linking a Google Form
("Arbor Hills Monitor updates", owned by kunst.trisha) that now asks for an
email, how the person wants to take part (Sunday digest / volunteer), what they
could help with, and their city or township. Trisha wants to tell at a glance
who she added by hand and who asked.

## Decision

- A second private supplement, **`DIGEST_RECIPIENTS_SIGNUPS`** (same
  comma/semicolon format), merged into the digest audience after
  `DIGEST_RECIPIENTS_EXTRA`, de-duplicated. Digest-only, like EXTRA: the
  same-day [URGENT] send never reads it.
- The footer's "why you are receiving this" line differs by list:
  `unsubscribe.receiving_reason_signup` for an address on the SIGNUPS list,
  `unsubscribe.receiving_reason` for everyone else. Matching is by normalized
  address (`_norm_email`).
- Unsubscribe is unchanged: `UNSUBSCRIBED_EMAILS` suppresses across every list
  (ADR 040).
- The secret is **regenerated**, not appended, by a weekly pass outside this
  repo (Lotext `scripts/digest_signups.py`, surfaced in Trisha's Monday morning
  briefing): it reads the form's response Sheet through the Lotext service
  account, keeps the rows that ticked "Get the Sunday email digest" (and the
  pre-question rows), drops owner addresses, and on Trisha's go sets the secret
  with `gh secret set`. Volunteers (rows that ticked "Volunteer") are listed for
  her reply, never put on a list automatically. No address is stored in Lotext;
  only a row-count watermark.

## Consequences

- Secrets are write-only on GitHub, so the Sheet is the source of truth for the
  SIGNUPS list and the pass rebuilds it in full each time. Removing someone =
  unsubscribe (ADR 040) or deleting their row.
- An address on both lists gets one copy (dedup) and the sign-up footer.
- Until the first pass sets the secret, the env is empty and nothing changes.
