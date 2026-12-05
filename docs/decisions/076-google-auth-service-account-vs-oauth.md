# ADR 076: Google auth, service account for Sheets, OAuth-as-user only to create Drive files

**Status:** accepted (Trisha, 2026-12-05). Formalizes the split that ADR 006 and ADR 007
already follow in this repo, and extends it to Trisha's private workspace and the
companion policy site (better-arbor-hills ADR 001).

## Context

Three Google identities touch the Arbor Hills Sheets and Drive folders:

1. **This monitor's service account** (`GDRIVE_SA_KEY`, `drive_client._credentials()`).
   Reads and edits the case-file Sheets it is shared on; no browser login, ever.
2. **This monitor's OAuth archiver** (ADR 007, `GOAUTH_*` secrets, `drive.file` scope).
   Exists only because a service account on a personal Gmail has **no Drive storage
   quota**, so it cannot create files in Trisha's Drive (ADR 006).
3. **The private workspace's Drive client**, an OAuth-as-Trisha client used for local,
   non-CI work (uploads into private folders, press-collab Sheets).

On 2026-12-04 the private workspace started writing Sheets through identity 3 after
Trisha had ruled "no OAuth, use the API" earlier the same day. Two notes then disagreed
about which pattern was the rule. Trisha asked what the monitor's own Sheets reader
(`scripts/gen_findings_feed.py`) uses: the service account. She chose that pattern as
the rule everywhere.

## Decision

1. **Reading or editing Google Sheets: a service account, shared on the Sheet (or its
   folder) as Editor.** No OAuth consent, no token refresh, no browser login. This is
   what `drive_client.sheets_service()` already does here.
2. **One service account per system, never shared keys.** The monitor keeps its own
   (CI identity; key in a GitHub secret). The private workspace has its own
   (in a separate Google Cloud project, created 2026-09-21), with its key kept outside every repo. A key is never committed,
   printed, or copied between systems.
3. **Creating or uploading files in Trisha's Drive: OAuth-as-user, narrowest scope,
   only where a service account cannot work** (it has 0 bytes of quota). In this repo
   that is the ADR 007 archiver (`drive.file`). In the private workspace it is the
   existing Drive client, kept for file creation/uploads only, not for Sheets.
4. **No new OAuth clients, consent screens or re-consent flows without Trisha's go.**
   If an OAuth token breaks, first ask whether the job can move to a service account.
5. **Reading public Drive folders: the service account.** Never the Google Drive
   desktop mount for scripts or jobs (it can hang with no error).
6. **Files a service account must "own" are created by Trisha in a shared folder**, then
   edited by the service account, so storage counts against her quota.

## Consequences and failure handling

| Failure | How we see it | Recovery |
|---|---|---|
| Sheet or folder not shared with the service account | HTTP 403 "The caller does not have permission" | Share the Sheet/folder with the SA email as Editor (Notify off); rerun |
| Service account asked to create a file | HTTP 403 storage-quota error | Route the job through the OAuth uploader (rule 3) or have Trisha create the file in a shared folder (rule 6) |
| Key leaked (committed, pasted, in a public folder) | Secret scanning alert, or found by review | Delete the key in Cloud Console, issue a new one, update the secret/file; audit Sheet edit history |
| OAuth uploader token revoked or expired | `invalid_grant` on refresh | Re-consent once with Trisha; consider whether the job can avoid file creation |
| Someone adds a new OAuth flow for Sheets | Code review / this ADR | Replace with the service account per rule 1 |

Residual risk accepted: the OAuth uploaders still depend on Trisha's Google login for
file creation; there is no service-account path for that on a personal Gmail.
