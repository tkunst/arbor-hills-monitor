# External scheduler for the time-critical workflows (Cloudflare Worker cron)

**Why.** GitHub Actions `schedule` events for this repo have arrived hours late and mostly
been dropped since late August 2026 (platform-wide, not something the repo did:
<https://github.com/orgs/community/discussions/207346>). Measured here on 2026-12-02: the
"hourly" GFL capture ran 1-5 times a day, the daily `gfl-air` fired 4-10 hours late every day,
and the monthly `gfl-feed-snapshot` did not start at all on 2026-12-02. `workflow_dispatch`
runs, by contrast, start within seconds. The community fix is an external cron that calls
the `workflow_dispatch` REST endpoint. This runbook sets that up on a Cloudflare Worker
(Trisha already runs Cloudflare for arborhillsmonitor.org; Workers cron triggers are on the
free plan). The in-repo `workflow_run` piggyback in `gfl-air-hourly-capture.yml` (ADR 026
addendum 2026-12-02) stays as the no-infrastructure fallback, and every workflow keeps its
cron.

**What it dispatches** (all on `main`):

| Worker cron (UTC) | Workflow file | Why this one |
| --- | --- | --- |
| `23 * * * *` | `gfl-air-hourly-capture.yml` | the one-hour capture window (ADR 026) |
| `0 13 * * *` | `gfl-air.yml` | the 8 AM ET screening email; has run 4-10 h late |
| `17 14 2 * *` | `gfl-feed-snapshot.yml` | monthly backstop; did not start on 2026-12-02 |

Extra dispatches are harmless: all three jobs are idempotent and keyed on their own cursors,
and each workflow's `concurrency` group serializes a dispatched run against a late scheduled one.

## Step 1 — a fine-grained GitHub token (Trisha; ~3 min)

GitHub → Settings → Developer settings → Personal access tokens → **Fine-grained tokens** →
Generate new token.

- Token name: `cloudflare-worker-dispatch`
- Resource owner: `tkunst`; Repository access: **Only select repositories →
  `arbor-hills-monitor`**
- Repository permissions: **Actions: Read and write** (Metadata: Read is added automatically).
  Nothing else.
- Expiration: 1 year. Put the renewal date in SUSPENSE (the Worker logs a 401 when it lapses,
  and the cron fallback keeps running meanwhile).

Copy the token once; it goes only into the Worker secret in step 3. Never into this repo,
`.env`, or chat.

## Step 2 — the Worker

```sh
npm create cloudflare@latest ahm-dispatch -- --type hello-world --no-deploy   # or: mkdir + wrangler init
cd ahm-dispatch
```

`wrangler.toml`:

```toml
name = "ahm-dispatch"
main = "src/index.js"
compatibility_date = "2026-12-01"

[triggers]
crons = ["23 * * * *", "0 13 * * *", "17 14 2 * *"]

[vars]
GH_OWNER = "tkunst"
GH_REPO = "arbor-hills-monitor"
GH_REF = "main"
```

`src/index.js`:

```js
// Which workflow each cron fires. Keys must match wrangler.toml [triggers].crons exactly.
const BY_CRON = {
  "23 * * * *": "gfl-air-hourly-capture.yml",
  "0 13 * * *": "gfl-air.yml",
  "17 14 2 * *": "gfl-feed-snapshot.yml",
};

async function dispatch(env, workflowFile) {
  const url = `https://api.github.com/repos/${env.GH_OWNER}/${env.GH_REPO}` +
              `/actions/workflows/${workflowFile}/dispatches`;
  const res = await fetch(url, {
    method: "POST",
    headers: {
      "Authorization": `Bearer ${env.GITHUB_PAT}`,
      "Accept": "application/vnd.github+json",
      "X-GitHub-Api-Version": "2022-11-28",
      "User-Agent": "ahm-dispatch-worker",
      "Content-Type": "application/json",
    },
    body: JSON.stringify({ ref: env.GH_REF }),
  });
  // 204 = accepted. Anything else is logged (visible in the Worker's logs / Logpush).
  console.log(`${workflowFile}: HTTP ${res.status}${res.status === 204 ? "" : " " + (await res.text())}`);
  return res.status;
}

export default {
  async scheduled(event, env, ctx) {
    const wf = BY_CRON[event.cron];
    if (!wf) { console.log(`no workflow mapped for cron ${event.cron}`); return; }
    ctx.waitUntil(dispatch(env, wf));
  },
  // GET / shows the mapping; nothing else is exposed. No secrets are returned.
  async fetch() {
    return new Response(JSON.stringify(BY_CRON, null, 2), { headers: { "content-type": "application/json" } });
  },
};
```

## Step 3 — secret + deploy (Trisha; ~2 min)

```sh
npx wrangler login                       # browser flow, Cloudflare account
npx wrangler secret put GITHUB_PAT       # paste the token from step 1
npx wrangler deploy
```

## Step 4 — verify (~2 min)

Fire the hourly cron once by hand from the Cloudflare dashboard (Workers → ahm-dispatch →
Triggers → Cron Triggers → "Run"), or wait for `:23`. Then:

```sh
gh run list -R tkunst/arbor-hills-monitor --workflow=gfl-air-hourly-capture.yml --limit 3
```

A new run with event `workflow_dispatch` within a minute means it works. After a day,
`gh run list --workflow=gfl-air-hourly-capture.yml --limit 30` should show ~24 dispatch runs
at `:23`-`:24` plus whatever `schedule` and `workflow_run` runs GitHub managed.

## Failure modes and what you would see

- **Token expired / revoked** → the Worker logs `HTTP 401`; the cron + `workflow_run`
  fallbacks keep running, so the capture degrades back to today's 1-5 runs a day, nothing
  stops. SUSPENSE carries the renewal date.
- **Workflow file renamed** → `HTTP 404` in the Worker log; update `BY_CRON`.
- **GitHub Actions outage** (like 2026-12-02) → `HTTP 204` accepted but the run queues until
  Actions recovers; nothing to do.
- **Cloudflare cron misses** are rare and independent of GitHub's scheduler; the GitHub
  cron still exists as a second, independent trigger.

## Not done here, on purpose

The token and the Worker are created by Trisha: the Cloudflare account is a Tier-1
(security-vault) account and the PAT can start workflows in a public repo, so neither is
created or stored by an automated session. Nothing in this repo references the Worker;
removing it returns the repo to the cron + `workflow_run` behaviour.
