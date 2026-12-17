<!-- SPDX-License-Identifier: Apache-2.0 -->
# Cutover runbook: from Beacons to Reach Around

Issue #597 (rollback rehearsal), under #344 (the switch) and epic #246. This is
the one document for the whole cutover, from the frozen release candidate to the
day Beacons is canceled. It holds placeholders only: `example.com` for the
zone, `links.example.com` for the production host and
`links-staging.example.com` for the staging host. Real hostnames, account ids,
database ids, tokens and the owner's private notes stay in approved private
locations, never here. Raw exports never go in any Git repository; store them
in the encrypted non-Git backup location described in [backup-restore.md](backup-restore.md#the-privacy-rule).

How to read the marks: **verified** means read from a named source on the date
given; **inferred** means reasoned and not yet run, so rehearse it before the
real switch.

## The decisions this runbook carries out

1. **The switch and the shutdown are two separate steps.** The switch moves the
   production host from Beacons to Reach Around. The shutdown cancels Beacons.
   Beacons stays live, with nothing deleted on its side, as the fallback until
   Reach Around is 1:1 with it, **including the media kit with real generated
   data**, and for **at least 30 days**, whichever is later.
2. **The real site is built from the private instance repository**, never from
   the engine's demo (`examples/instance`). The engine is public and pinned; the
   instance is private and consumes the pin.
3. **Release path:** engine release candidate frozen and approved, engine
   released, the instance repository pins that release by commit and image
   digest, the instance deploys to its `staging` environment, and `production`
   is deployed only by a manual run behind the reviewer's approval.
4. **Every DNS write waits for the owner's explicit word in chat**, quoted with
   its time in the record of the step. No agent writes DNS on a general go-ahead.
5. **The kit gate is off at cutover** (#605, #263), meaning the Worker
   `KIT_KILL` switch is engaged and the kit routes answer closed while the
   build keeps `features.kit_gate: true` (the config is refused otherwise when the
   kit has gated content, `src/reach_around/config/models.py`), the funnel `landings` and
   `hops` lists are off in the production config (#595), and the Workers paid
   plan is approved (#610). Off at cutover does not mean the kit is optional:
   parity (analytics and the kit) is built before the switch, and Beacons is
   not shut down until Reach Around is 1:1 with it, including a media kit shown
   with real generated data (owner decisions of 2026-11-20, in
   [research/beacons-parity.md](research/beacons-parity.md)). Beacons is
   canceled only after that verification.

## Deployment and cutover (#1234, epic #246)

1. **Stage 1 (MVP): first production deploy and soak.** Prove the frozen
   release on staging, then deploy and verify production while Beacons still
   serves all public traffic. Leave the public record, TTL and Beacons untouched.
2. **Stage 2 (Cutover): API connections, Beacons export/import and DNS switch.**
   Start only after the production soak passes. The owner authorizes the switch
   separately. Monitor for 48 hours, then check parity at day 30 before shutdown.

## Who does what

Marks: **O** = the owner (credentials, an account, or the explicit word in
chat); **A** = the assistant (runs read-only checks, prepares and reviews, files
the results); **O+A** = the assistant prepares, the owner does the write.

| # | Step | Who | Needs |
|---|---|---|---|
| 1 | Approve the release candidate SHA (#595) | O | the owner's word in chat |
| 2 | Tag the engine release, verify signature, SBOM, provenance ([releasing.md](releasing.md)) | A | tag push is the maintainer's step, done once the owner approves |
| 3 | Open the instance PR that moves the three `engine.lock` lines | A | none |
| 4 | Merge the instance PR, deploy to staging | O+A | the owner's merge |
| 5 | Stage 1: approve production, prepare Worker secrets and local containers | O+A | Owner declares the project live in production before any `prd` access |
| 6 | Record the Time Travel bookmark, backup and scratch restore drill (2.4) | O+A | D1 read for export, edit for scratch restore. Check empty databases separately per 2.4 |
| 7 | Dispatch production from `main` with reviewer approval. Apply D1 migrations while quiet, deploy the Worker, then publish Pages (#596) | O | Step 6 recorded, scoped D1 write, guarded workflow (2.3) |
| 8 | Verify and soak production for 48 hours with Beacons serving the public host | O+A | Production evidence in 2.4, public DNS unchanged |
| 8a | Stage 2: connect the approved production APIs and verify fresh results | O+A | Successful Stage 1, owner grants each connection |
| 9 | Export the Beacons data (links list, analytics CSV, forms and leads), the latest export before the import ([intake checklist](export-intake.md)) | O | Beacons login |
| 10 | Import the Beacons history (#376) from that export, with its last date and digest recorded; import again from any newer export | A | the private CSV, supplied by the owner |
| 11 | Lower the TTL to 300 seconds, at least 48 hours ahead | O | DNS write, explicit word |
| 12 | Run the rollback rehearsal (#597) | O+A | DNS write on a throwaway hostname, explicit word |
| 13 | The switch: change the production record | O | DNS write, explicit word, quoted |
| 14 | Verification commands and the phone and laptop check | A and O | none for A; the phone is the owner's |
| 15 | Rollback, if called | O | DNS write, explicit word |
| 16 | 48-hour monitoring and reconciliation (#1236) | A | read-only |
| 17 | Day-30 parity run (#1237, #1068) and 1:1 sign-off | A prepares, O signs | the owner's word |
| 18 | Cancel Beacons (the shutdown) | O | Beacons login and billing |
| 19 | Remove the old provider's DNS records 7 days after cancellation, revoke cutover scopes (#346) | O | DNS write, explicit word; token revocation |

## Stage 1 (MVP): first production deploy and soak

### Part 1. The release path

Keep public traffic on Beacons throughout Parts 1 and 2 until the Stage 2 gate.

#### 1.1 Freeze and approve the candidate (#595)

1. Record the release candidate SHA in #595. Use this frozen SHA for both
   stages. Any code change after the freeze creates a new candidate and
   restarts both the staging and production soaks.
2. The security review rounds on the candidate are closed: no open Critical or
   High finding, the findings tracked privately are fixed or carded (#605, #271,
   #373). Reviews run on the owner's cyber-program tier.
3. The owner approves the SHA in chat. Quote the message and its time in #595.

#### 1.2 Release the engine

Follow [releasing.md](releasing.md): `__version__`, `CHANGELOG.md`, merge with
`ci / CI green`, signed tag, watch the `Release` run, then verify the image from
outside (`cosign verify`, `cosign verify-attestation`, `gh attestation verify`).
Record the image digest the run prints. A bad release is never retagged; fix
forward with the next number.

#### 1.3 Pin it in the instance repository

The instance repository pins the release in `engine.lock`, three lines that move
together: `ENGINE_IMAGE` (tag **and** digest), `ENGINE_REPO`, and `ENGINE_REF`
(the commit of the release tag). Renovate opens one grouped pull request; it can
also be done by hand ([instance-repos.md](instance-repos.md)). The pull
request's `Preview` run builds the real site with the new engine and comments the
result. Read the engine `CHANGELOG.md`, then merge once `CI green` is green.

#### 1.4 Staging, then production

The instance repository has two GitHub environments, `staging` and `production`.

- A push to `main` deploys to **staging** (the host `links-staging.example.com`).
- **Production** is deployed only by a manual run of the `Deploy` workflow with
  `target: production`, and the job then waits for the `production` environment's
  required reviewer. Deployment branches are limited to `main`.
- The Cloudflare token comes from the secret manager over OIDC, one masked value
  handed to the publish step only. Staging uses its own `stg` config in the
  private instance (note: the shipped example caller
  `examples/instance-repo/.github/workflows/deploy.yml` currently passes
  `doppler_config: dev` for staging; update the private instance workflow to
  `stg` before relying on separate staging credentials). Reserve `dev` for test.
  Use `prd` only after the owner says in his own words that the project is live
  in production. Record that statement and time privately.

In Stage 1, follow 2.3 and 2.4 for the first production deploy (#596).
Apply the D1 baselines before the Worker, publish Pages and soak production
before any DNS switch. Production approval grants no permission to move traffic.

#### 1.5 Staging test deploy map (#860)

State read on 2026-12-05 from the open issues and pull requests. Goal: a test
deploy with real data on the staging host before the production deploy.
Marks: **O** owner only (a credential, an account or his word), **A** agent doable. Anything not read from a named source is marked
**inferred**; whether the staging host and its Pages custom domain exist today
is **unverified** and is the first owner read in step 5.

**No longer blockers (merged, so do not re-open them):**
the Bluesky provider (#934) and the Mastodon provider (#936); the fediverse
wiring, config, refresh, history and kit feed (#941); backups that treat a
missing table as a failure (#935), so a backup taken before that merge must be
taken again; the probe results for both providers (#943); the edge settings
module and the read-only drift check (#734); the D1 rollback check as a manual
procedure (#929, merged); the counts history guard (#913); the leads split
(#850, merged) and legacy data move card (#772, closed); the fediverse snapshot
template carry (#942, closed); and the KV permission and staging namespace
(#1058, closed). The private hardening series
is parked and is not on this path. Open Low follow-ups (#938, #944, #945) are
batched and do not block a test deploy.

**Ordered blockers**

| # | Blocker | Who | Exact next action | Issue | Unblocks |
|---|---|---|---|---|---|
| 1 | Leads database deploy remains. | O, then A | The split (#850) is merged and #772 is closed. The reusable `deploy-worker.yml` binds `LEADS_DB` through its optional `leads_database_id` input; the test deploy `deploy-test.yml` reads the test environment variable `LEADS_D1_DATABASE_ID` (#1051, #1021). The dev leads database exists and the test variable is set. Owner runs the dev deploy. Where legacy lead rows exist, follow the documented sequence in order: `--freeze`, lock the window (kill switches deployed), `--copy`, `--purge --locked-window-confirmed`, then `--verify`. Create separate staging and production leads databases the same way, following [deploy.md, The leads database (LEADS_DB)](deploy.md#the-leads-database-leads_db). | No open card identified | `LEADS_DB` is deployed and ready for the kit with real data. |
| 2 | Template carry for the fediverse snapshot. | O, then A | The template carry card #942 is closed. Verify the fediverse numbers in the staging build. | No open card identified | The private instance repository can carry the fediverse numbers into its staging build. |
| 3 | Edge rate rule on `/e/` is not written. The read gate is verified and answers NOT MET until the rule exists. | O | Owner runs the write pair (step 5 of the edge steps) in the morning, adding the rule to the existing phase and never replacing it. Then the agent re-runs the gate with `--live` and expects exit 0. Bot Fight Mode stays off until real beacon traffic is measured. | #613, #734 | Real beacon traffic can hit staging; the zone is shared, so this also protects production. |
| 4 | Secrets for staging. | O | See the secrets plan below. Set `VIEW_HASH_SECRET` by name from the secret manager, never in chat; confirm with `npx wrangler secret list`. | #553, #602, #610 | Step 6 (Worker deploy). |
| 5 | Staging host, Pages custom domain and `/e/*` route. | O, A reads | Owner reads whether `links-staging.example.com` is Active under the Pages project and whether the zone route covers `/e/*` (the agent can check both read-only with the edge token). If missing, the owner adds the record and the custom domain, on his explicit word. | #959 (open), #1036 (open) | A place to deploy to; the click route counts only with the route. |
| 6 | Staging D1 and Worker with migrations, in the quiet order. | O+A | Agent prepares the `deploy-worker.yml` call (a staging Worker name that is not the test Worker, per its `worker_name` input) and the checklist; owner follows the backup and restore checks in 2.4, then runs the order in 2.3: quiet with all three switches, migrate, deploy, clear. The instance pins an engine release. The first release after 2026-12-08 that includes #1121 adds `first_deploy`, fail-closed reads, the existence check (HTTP 404 with error code 10007), and the recognized-owner-tag rule. Workers with only truncated legacy owner tags require one manual adoption deploy as described in "Single owner". A newer matching hash tag makes the guard ignore only older truncated legacy artifacts ending in `...`; other malformed or foreign markers still block. Check the pinned release and caller against the [instance README](../examples/instance-repo/README.md). Stop if the caller cannot forward `first_deploy` for a new Worker (#1138). With no zone name configured there is no route; the workflow warns that the post-deploy probe and automatic rollback are unavailable on that run. See [deploy.md](deploy.md), "Rollback" and "Single owner". Create the staging leads database as in row 1. Repeat the proven order for the production Worker and migrations in Stage 1 (#596). Enable analytics before cutover (#366). | #596 (open), #366 (open), #1064 (open) | A Worker and databases that can take real visits. |
| 7 | Frozen release candidate, pinned in the instance. | O+A | Owner approves the SHA in chat. Tag and verify the next release candidate; agent opens the instance PR moving the three `engine.lock` lines; owner merges it, which deploys staging. #1014 and #1061 are open and blocked on a release candidate. | #595, #605, #1071 (open), #1014 (open), #1061 (open) | The soak has a fixed subject; real site built from real config. |
| 8 | Real data in the private instance. | O+A | Use existing staging data and a private staging history file. Reserve production API connections and the fresh Beacons export and import for Stage 2. The staging parity audit #984 is open and its first gap list is posted. | #1063 (open), #984 (open) | Real numbers, real history and the media kit with real generated data. |
| 9 | Smoke and the synthetic check. | A, O | Agent runs `bash scripts/smoke.sh https://links-staging.example.com` and `check-dump.py` on a fresh export. Owner opens the page once from a labeled source in a normal browser and clicks one outbound link; agent reads the report within the hour. | #366 (open) | B1, B2, B3 evidence. |
| 10 | 48 hour analytics soak. | O supplies the CSV, A runs | After two full UTC days, owner supplies the matching daily analytics CSV for comparison only; agent runs `scripts/proof-export.sh` and `check-analytics.py` and records the result line. The soak restarts if the candidate changes. | #366, [analytics-acceptance.md](analytics-acceptance.md) | A3 and clearance to deploy production. |

Cutover follow-ups: test the support-page staging redirect against a real
Cloudflare rule (#1070); set `cutover_date` after the verified switch (#1067);
perform day-one monitoring and the 48 hour report (#1065, #1236); run day-30 parity
(#1237, #1068); and export before canceling Beacons, then cancel it (#1069).

Also needed before the real switch, not before the test deploy: the privacy page
approved (#598), the security review rounds closed on the frozen candidate
(#605), the hand checks in 2.2 and 2.3, the `--live` edge gate at exit 0, and
the owner's separate word for production. Not blockers: #915 (wiki sync), #604
(Free-plan limits revisit), and the kit PDF and Beacons CSV items that belong to
the 30 day parity (Part 7).

**Secrets plan per environment.** Give staging its own `stg` config and
identity. The test deploy reads `dev`. Create and use `prd` with its own
identity only after the owner says the project is live in production (1.4).
Before merging the instance PR, check both the Worker and Pages staging
jobs in the private workflow. Stop if either still points to `dev` as in
the [example workflow](../examples/instance-repo/.github/workflows/deploy.yml).
The edge read identity has its own config and its own token;
the deploy identity is split from the counts job after cutover (#602). The
Worker's `VIEW_HASH_SECRET` is a different value for staging and production, set
by name and never in a file, a variable or chat.

**Rehearsal checklist the owner can run** (each line is a command or a look; no
values are posted):

- [ ] `npx wrangler secret list` shows the secret names on the staging Worker.
- [ ] `bash scripts/smoke.sh https://links-staging.example.com` exits 0.
- [ ] A fresh export passes `python3 -I scripts/check-dump.py dump.sql`.
- [ ] One labeled visit and one outbound click show in
      `reach-around report --input export.json --days 1` within the hour.
- [ ] `/socials?x=1` lands on `/` with the query kept (302 on staging).
- [ ] Check each Beacons path with and without the trailing slash, without
      following redirects, using the staging host (illustrated as `example.test`):

      ```sh
      for path in support socials productrecs contact; do
        for suffix in "" /; do
          curl -sI "https://example.test/chiefgyk3d/${path}${suffix}?x=1" | grep -i -e '^HTTP' -e '^location'
        done
      done
      ```

      Each returns 302 and retains `?x=1`; destinations match the generated
      `_redirects` and the actual built support, socials, product-recs and
      contact pages. Also check an unrelated path remains unaffected. Record
      results; query forwarding is unverified until this check passes.

- [ ] `POST /e/c/unknown` answers 204; the edge gate `--live` exits 0.
- [ ] The kit gate and `KIT_KILL` behave as 2.2 says, with no lead row written.
- [ ] `reach-around counts stale --config site.yaml` exits 0 and the kit shows
      the fediverse numbers.
- [ ] A restore drill passed on a scratch database from the new backup.
- [ ] The staging reconciliation exits 0. Record the result before production.

### Part 2. Production readiness

Record evidence privately and post only result lines in #344. Complete the
staging checks first. The production soak in 2.4 is a separate requirement.

#### 2.1 Release and staging soak

- [ ] The release candidate SHA is frozen and approved (1.1).
- [ ] **48 hour soak** on the **same frozen SHA**, running through the instance
      deploy path (the instance's staging deploy, not the engine's
      `deploy-test.yml`). The soak restarts if the candidate changes.
- [ ] During the soak: `bash scripts/smoke.sh https://links-staging.example.com`
      exits 0, and `python3 -I scripts/check-dump.py dump.sql` on a fresh export
      exits 0 (no address, no user agent, no unexpected column).
- [ ] 48 hour analytics reconciliation passes with Beacons live:
      `python3 -I scripts/check-analytics.py --beacons beacons-days.csv --ours ours-days.csv --since <day1> --until <day2>`
      exits 0 ([analytics-acceptance.md](analytics-acceptance.md)).
      `scripts/proof-export.sh` builds `ours-days.csv` and can run this check in one
      command ("Day-2 export in one command" in that page).
- [ ] The synthetic visit and click appear in the report (B3).
- [ ] Security review rounds closed on the final candidate, on the cyber tier,
      bounded to three rounds (#271, #373, #605, #610). Hardening detail stays
      in the private tracker.
- [ ] The privacy page is approved by the owner (#598 merged; the approval is the
      owner's word, quoted in #344).

#### 2.2 Configuration

- [ ] **Kit gate off at cutover**: the Worker `KIT_KILL` switch is engaged
      (`worker/src/kit/env.ts`: unset or empty is off, so set it explicitly; a
      malformed value fails closed) and the kit routes answer closed. The
      production config keeps `features.kit_gate: true`, because a kit with
      gated content is refused otherwise. Check on staging with the same
      setting that `POST /k/gate` and `GET /k/view` are refused and no lead
      row is written; whether the built pages still show a cookie notice is
      read from the built output, not assumed.
- [ ] The funnel `landings` and `hops` lists are **absent** from the production
      config (#595). The analytics baseline includes the former
      migration `0017` (2.3).
- [ ] **Beacon token mode** is the mode chosen under #610. The public repository
      does not define it; the design and its owner decisions are in the private
      tracker. Record the mode name (not its detail) in the cutover record.
- [ ] `cutover_date` is **not** set yet. It is set on the day the DNS switch is
      verified end to end ([deploy.md](deploy.md), "Setting the cutover date").
- [ ] `redirects.socials` is `301` in the production build and was tested as
      `302` on staging (query string kept, other paths unaffected).
- [ ] `reach-around check --config site.yaml --production` has no warning other
      than the unset `cutover_date`.

#### 2.3 Cloudflare and local containers (Stage 1)

- [ ] Run the [local containers](containers.md) with the pinned image digest
      and private instance config. Verify the build exits 0 and writes the
      expected site to `/out`. Keep the manifest and inventory outside the site.
- [ ] Identify an approved isolated test path to production Pages and the
      production Worker (for example a dedicated soak hostname or the
      route-less deploy with `production_zone_name` left unset) that leaves
      Beacons and `<production_site_host>/e/*` untouched. Do not bind the
      production `<site_host>/e/*` Worker route in Stage 1 while public DNS
      still points at Beacons, or live click/view paths could be intercepted
      before Stage 2 switch approval. If no isolated path is available, stop.
      Never use a staging response as proof of production.
- [ ] **Workers paid plan** is active (#610). This reconciles the Free-first
      decision in [deploy.md](deploy.md): the funnel caps and budgets are
      re-checked against the paid plan before the production config is frozen.
- [ ] Prepare Worker secrets, by name only, never in a file, variable or chat:
      `VIEW_HASH_SECRET` (32 or more random bytes, base64) and every other
      secret the production config needs (`TOKEN_HMAC_KEY` only if the gate is
      on, which it is not at cutover; alert channel credentials if alerts are on).
      Set them on the production Worker and check by name with
      `npx wrangler secret list`. For a new Worker, wait for guarded creation
      before setting secrets. Keep traffic isolated until verification passes.
- [ ] **D1 migrations applied with the Worker quiet.** "Quiet" means no
      request route and no scheduled job writes to D1. The two route switches
      alone do not do that: the hourly scheduled run (cron `5 * * * *`: lead
      retention, health, purges, rollups, funnel rollups, counter purges) keeps
      writing, so a third switch pauses it. Order, from the proven staging run:
      0. Record the applicable recovery checks in 2.4 before migrating.
      1. For a Worker that already exists and was deployed through the workflow
         before, with tagged deployment history, quiet it from a clean checkout
         of the release tag by deploying with all three switches on,
         `npx wrangler deploy --var CLICKS_KILL:1 --var VIEWS_KILL:1 --var SCHEDULED_KILL:1 --var KIT_KILL:1`.
         For a brand-new production Worker there is nothing to quiet yet: skip
         this raw deploy, which would create an unowned Worker. Proceed with the
         checks in 2.4 and migrations, then use the guarded first deploy in step 4.
         For an existing Worker, `SCHEDULED_KILL` makes every scheduled trigger (the hourly jobs and
         the Live poller) return at once with no D1 read or write
         ([deploy.md](deploy.md)). It does not stop a run that had already
         started when the deploy landed, so verify before migrating: watch
         `npx wrangler tail` (or the Worker's logs in the Cloudflare
         dashboard) until the next scheduled trigger returns immediately, and
         confirm no earlier scheduled invocation is still active. Do not start
         migrations until that is confirmed.
         What the window costs: with `SCHEDULED_KILL` on, the health sampling
         and its alerts and notifications are paused for the whole window, the
         live status goes stale, and the window shows in reports as a `-`
         outage gap, not as `kill_switch`. Keep it short and clear it as soon
         as the migrations are done.
         The three switches cover the click, view and scheduled paths only,
         not the kit routes. The quiet state assumes `KIT_KILL` is engaged
         (2.2) and the inquiry route is off or handled as that item says; if
         either is on, the kit routes can still write to D1, so engage
         `KIT_KILL` (read in `worker/src/kit/env.ts`) before this step counts
         as quiet.
      2. For an existing database, refresh the bookmark and backup while
         quiet and record both before step 3.
      3. `npx wrangler d1 migrations list <DATABASE> --remote`, then apply.
         Migrations are forward only. For empty databases, apply each
         `0001_baseline.sql` to its own binding, `worker/migrations` to `DB`
         and `worker/leads-migrations` to `LEADS_DB`. Apply subsequent
         migrations in order and verify none remain pending. A
         database that still holds the old chain is not upgraded by it (see
         `docs/design/baseline-reset-2026-12.md`); stop and decide before
         applying. Read the migration notes in [deploy.md](deploy.md) first.
      4. Use the manual production workflow (1.4). The shipped example caller
         (`examples/instance-repo/.github/workflows/deploy.yml`) passes
         `PRODUCTION_*_KILL` variables rather than forwarding the reusable
         workflow's `quiet` input; for an existing Worker, either keep all four
         `PRODUCTION_*_KILL` variables set to `true` (or run the step 1 quiet
         deploy) before applying migrations, and require `PRODUCTION_KIT_KILL`
         set to `true` on every Worker call while the kit is closed. Verify
         migrations finish before the Worker deploy and Pages publishes after
         the Worker. For a new Worker only, set `first_deploy` true on this run
         (row 6 in 1.5); there is no previous version to roll back to. Leave
         `production_zone_name` unset during Stage 1 (or use a dedicated soak
         host) so the workflow creates no public `<site_host>/e/*` route while
         Beacons serves visitors; note the workflow warns that the post-deploy
         probe and automatic rollback are unavailable without a zone route.
         See [deploy.md](deploy.md), "Rollback" and "Single owner".
      5. Verify the secrets and smoke the isolated route. Once migrations
         finish, clear any active maintenance switches together from the same
         clean checkout, keeping `KIT_KILL` engaged (2.2):
         `--var CLICKS_KILL:0 --var VIEWS_KILL:0 --var SCHEDULED_KILL:0 --var KIT_KILL:1`.
         Leave the three maintenance switches unset in the committed
         `wrangler.toml`. Retention, purges and rollups catch up on the
         next hourly run.
- [ ] **Existing leads moved, in a locked window** (only for an installation
      that collected leads in the analytics database; [deploy.md](deploy.md),
      "The one-time move of existing leads"). Order: `--freeze`; engage
      `KIT_KILL` and `SCHEDULED_KILL` in one deploy (the gate, the view and
      inquiry routes and the hourly lead purge then write neither database;
      the click and view switches above are separate) and confirm no older
      Worker or script still writes either database; `--purge
      --locked-window-confirmed`; `--verify` exits 0. The purge records a
      fresh Time Travel bookmark and a private recovery export before each
      destructive attempt. Keep the current-attempt bookmark line in the
      change record and keep every `lead-recovery-*.json` file private.
      The tool cannot prove the window is locked, it only checks what it can
      (the freeze, the destination, two equal reads some seconds apart), so
      the locked window is the operator's word. The tool's own ids are
      checked against `npx wrangler d1 info <NAME> --json` for both databases.
      Recovery first uses `--recover-from-export` (one step: it restores only the
      deleted lead rows, is idempotent and always freezes again). Time Travel is the last resort:
      restoring its bookmark rolls back every write to analytics after that
      bookmark, including views and clicks. Exit 4 means a partial purge
      (safe to run again), exit 5 means verify first.
- [ ] **Edge rules**: Browser Cache TTL is "Respect Existing Headers"; no zone
      rule rewrites `/` or `/socials`; the Pages `*.pages.dev` hostname and the
      Worker `workers.dev` hostname are handled as in the threat model (T-13);
      Pages production branch is `main`.
- [ ] Health alerts: the `analytics_health` alert is on and a test alert reached
      the owner's device ([alerts.md](alerts.md)). `QUERY_BUDGET` is 12 or more.
- [ ] The write budget check printed under 80 percent of the plan quota.

#### 2.4 Recovery checks and production soak

- [ ] Before migration, verify the target and schema of each database.
      For an existing installation, stop if the backup or scratch restore
      fails. For a confirmed empty new database, record its initial state
      and bookmark before applying the baseline. The table backup rejects
      missing tables (#935). Run the full backup and scratch restore as soon
      as the schema exists, before the soak. Never treat missing tables in
      an existing installation as an empty database.
- [ ] For the analytics backup, a Time Travel bookmark is saved
      (`npx wrangler d1 time-travel info <DATABASE>`; VERIFIED against
      https://developers.cloudflare.com/d1/reference/time-travel/, read
      2026-11-24, which also says a restore overwrites the database in place and
      returns the previous bookmark), a backup is taken
      (`scripts/backup-d1.sh <DATABASE> <BACKUPS> --apply`), and a restore
      drill on a scratch database passed ([backup-restore.md](backup-restore.md)).
      The bookmark and the backup identifiers are in the private cutover record.
- [ ] **48-hour production soak.** On the isolated production path, run
      `bash scripts/smoke.sh <production-test-url>` and verify the Pages build,
      Worker response and a labeled visit and click in the production report.
      Check scheduled rollups, alerts and local container output throughout.
      Confirm the public host still serves Beacons. Repeat the smoke check and
      run `python3 -I scripts/check-dump.py dump.sql` on a fresh production
      export at the end (#373). Record the SHA, start and end times and results.
      Stop on failure and repeat the soak after a fix or candidate change.

## Stage 2 (Cutover): API connections, Beacons export/import and DNS switch

Start only when Stage 1 has passed. Keep Beacons live as the fallback.

### Cutover preparations

#### Production data and parity

- [ ] The owner connects the approved production APIs. Run the collectors,
      verify fresh counts and check the generated kit against the source data.
- [ ] The Beacons history import ran from the latest export (step 9), with that
      file's digest and last date written in the private cutover record; if a
      newer export is taken later, the import and verify run again. `reach-around counts history-import-beacons`
      with `--dry-run`, then for real into its own file, then
      `reach-around counts history-verify --file beacons-pre-cutover-history.jsonl`.
      The record count is twice the daily-row count
      ([beacons-history-import.md](beacons-history-import.md)). The original CSV
      stays in the encrypted non-Git backup location.
- [ ] The full Beacons export (step 9 in the who-does-what table) is in the encrypted
      non-Git backup location before the switch (D1).
- [ ] Link inventory parity against Beacons:
      `reach-around parity --site out --expected old-links.csv` exits 0 (no
      missing, extra, reordered or changed link). The export of the Beacons link
      list stays in the encrypted non-Git backup location ([export-intake.md](export-intake.md)). Then a scripted request of
      each external URL, and the affiliate flags (`rel` contains `sponsored`),
      which `parity` does not cover.
- [ ] Tier 1 follower numbers (Twitch, YouTube, TikTok, Threads, Instagram) show
      an `as_of` within 30 days and the owner has compared each with Beacons by
      eye (A2).

#### 2.4a Payments and support rails

Issue #888. The Support page is link-out cards only. Nothing is checked until it
is run on the staging host.

- [ ] **The five rails are on the Support page:** Patreon, StreamElements,
      Ko-fi, cryptocurrency and merch. Ko-fi and StreamElements are separate
      tipping platforms, so each has its own card.
- [ ] **Each link-out answers (agent-ready).** "Answers" is defined per rail
      and is checked without following redirects, so a hop to an unexpected
      host cannot hide. For each provider URL on the staging Support page run
      `curl --proto '=https' -sSI --max-time 20 "<provider URL>"` (no `-L`) and
      read the status line and `Location` header only. Pass means either
      status `200`, or a `3xx` whose `Location` host is exactly the provider
      host the owner wrote down for that rail in the private cutover record
      (Patreon, StreamElements, Ko-fi, the cryptocurrency page or wallet
      service, the merch store). Any other `Location` host fails the rail.
      If the first hop is on the expected host, repeat the same command on that
      `Location`, at most 3 hops, applying the same host rule to every hop.
      Record status and `Location` host only (no query values, no cookies). A
      provider that blocks automated requests is reported as not checked, not
      as passing.
- [ ] **Each link-out works (owner-only).** The owner opens each card on a phone
      and a laptop and confirms it lands on the right provider page. This
      navigation check is the whole requirement and needs no payment. A real
      transaction is never required to complete this checklist, and the
      default is to make none. The provider help pages for refunds were not
      readable by an agent on 2026-11-25 (HTTP 403 for the StreamElements
      "Tipping FAQ for viewers", the Ko-fi "Supporter payments FAQ" and the
      Patreon "Why are there refunds I didn't initiate" pages), so what each
      rail does on a refund, cancellation or chargeback is **UNVERIFIED** here.
      Secondary indications only, not a source: StreamElements tips may be
      final by default with refunds through support; a Ko-fi one-time payment
      goes through the payment processor; canceling a Patreon pledge stops
      future charges but need not reverse one already taken. Therefore: check
      the provider's help before tipping; the tip may not be refundable, and
      processing fees may not be returned. If the owner still chooses to test,
      it is one tip of the provider's minimum amount on a tipping rail only
      (not merch, and not cryptocurrency, because on-chain transfers cannot be
      refunded), made by the owner personally with the owner's own payment
      method, after the owner has read that rail's current refund page and
      noted in the private record what it says. An agent never makes a payment.
- [ ] **OWNER DECISION: the tips host.** The tips host was reported to answer a
      301 to the StreamElements tip page. That state is UNVERIFIED here: no
      observation is recorded in this repository. Immediately before the
      decision, check it read-only (`curl --proto '=https' -sSI
      "https://tips.example.com/"`, no `-L`; record status and `Location` host
      only). At cutover it either stays that 301, or points at the in-site
      Support page. Not decided; do not change it until the owner says
      which, in chat, with the cutover word.
- [ ] **The old support host is ready for consolidation** under the redirect plan in 3.5, with
      the owner's explicit word on cutover day.
- [ ] **No payment data touches the site.** Link-out only: no form, no script and
      no frame from a payment provider on the page. A Ko-fi frame is optional
      later and needs the privacy page line and a per-path `frame-src`.

#### 2.5 DNS inputs

- [ ] The current record at the production host is written down in the private
      cutover record: type, name, content, TTL, proxy status, and every other
      record under that name (wildcard, certificate-validation records; #346).
- [ ] Lower the TTL per 3.2 at least 48 hours ahead. Run the rollback
      rehearsal in Part 5 (#597, #1066) and record passing times before 3.3.
- [ ] Prepare the Pages custom domain and `/e/*` Worker route (3.1 and
      [deploy.md](deploy.md)). Defer any action that could change public
      traffic, including automatic DNS changes, until the switch approval.

### Part 3. The DNS plan

DNS is a Cloudflare write or a write at whichever provider holds the zone. The
assistant never writes it. The owner writes it on the explicit word, and the
assistant verifies.

#### 3.1 The record change, generically

Before: the production host points at Beacons.

```
links.example.com.   300   IN   CNAME   <old-provider-target>.
```

After: it points at the Pages project.

```
links.example.com.   300   IN   CNAME   <pages-project>.pages.dev.
```

Notes:

- A subdomain needs only the CNAME. If the host were the zone apex the zone would
  need to be on Cloudflare (CNAME flattening). Verified, Cloudflare Pages
  "Custom domains" page, read 2026-11-19: a subdomain does not need the site to be
  a Cloudflare zone; an apex custom domain must be a zone in the same account.
- **Associate the domain with the Pages project first** (Pages project, Custom
  domains, Set up a custom domain). Verified, same page: a manual CNAME to
  `<project>.pages.dev` without first going through that process fails to resolve
  and returns a 522. When the zone is on Cloudflare the CNAME is then added
  automatically after confirming; here an old record already exists at that
  name, so the owner edits the existing record, not adds a second one.
  **Inferred, not tested**: how the dashboard behaves when a record with the
  same name already points elsewhere. The rehearsal (Part 5) must include a
  pre-existing record to settle this.
- **Proxy status.** Keep whatever the record has now unless the owner decides
  otherwise; the Pages certificate and the `/e/*` Worker route both work with the
  proxied setting on a Cloudflare zone (inferred). Write down the current value.
- **Leave the old provider's other records alone** (wildcard,
  certificate-validation). Remove them 7 days after cancellation (7.3, #346).
  Removing them early can break the fallback.
- **The old provider keeps its custom-domain setting** for the whole fallback
  window, so restoring the record brings Beacons back at once.

#### 3.2 Lower the TTL in advance

At least 48 hours before the switch, with the owner's word, set the TTL of the
production record to 300 seconds. Change nothing else. Verify it later than one
old TTL after the change (the old TTL may be hours), from two resolvers:

```sh
dig +noall +answer links.example.com @1.1.1.1
dig +noall +answer links.example.com @8.8.8.8
```

The second column is the remaining TTL and counts down from 300 once caches
refresh. Do not switch until both show 300 or less as the maximum on a fresh
query (query twice, a minute apart, and compare).

#### 3.3 The switch, in order

1. Confirm both the production soak and all Stage 2 prerequisites through
   2.5 passed. Open Beacons in a browser and confirm it still serves the host.
2. The owner says "switch the record" in chat. Quote the exact words and time
   in the private record. Without that explicit approval, stop.
3. The owner associates the domain first (3.1), checks for an automatic change
   and edits the existing record only if needed. Record the change time `T0`.
   Verify the custom domain is Active and the production `/e/*` route is in place.
4. Verify propagation:

   ```sh
   for r in 1.1.1.1 8.8.8.8 9.9.9.9; do
     echo "== $r"; dig +noall +answer links.example.com @$r
   done
   curl -sI https://links.example.com/ | head -n 12
   bash scripts/smoke.sh https://links.example.com
   ```

   With the record proxied, `dig` shows proxy addresses, not the Pages target, so
   the HTTP check is the proof: the response carries the Reach Around headers
   (`Content-Security-Policy`, `X-Content-Type-Options: nosniff`) and the page
   carries the Reach Around title, where Beacons does not.
5. Check the redirect and routes:

   ```sh
   curl -sI "https://links.example.com/socials?x=1" | grep -i -e '^HTTP' -e '^location'
   curl -s -o /dev/null -w '%{http_code}\n' -X POST https://links.example.com/e/c/unknown   # expect 204
   ```

6. Real devices: see 3.4. Then the owner sets `cutover_date` (the UTC day of the
   verified switch), rebuilds and deploys the instance through the same path, and
   `reach-around check --config site.yaml --production` has no unset warning.

#### 3.4 What the owner checks on the phone and the laptop

- Phone, on mobile data (not the home network, not a VPN): open the production
  host in a fresh private tab. It shows the new page. Open one tab, tap one
  outbound link, tap the media kit button (the kit page opens, the gate is off).
- Phone: open an old shared link ending in `/socials`. It lands on the home page.
- Laptop, in a private window, and again in a normal window: the same page, no
  certificate warning (click the lock and check the host name only).
- Laptop: hard reload once. If the old page still shows after 10 minutes, flush
  the OS resolver cache and try the phone on mobile data before concluding
  anything.
- Tell the assistant the time of each check. A page that looks right on one
  device and wrong on another is a propagation or cache difference, not yet a
  rollback reason (see 4.1).

#### 3.5 Support page consolidation (draft, owner approves each step)

Issue #888 (under #860). Owner decision of 2026-11-25: "Consolidate at cutover,
I will approve the redirect then". The old support host
(`support.example.com` here) is replaced by the in-site Support page on the new
site (`links.example.com/support/` here). This is a draft plan, **inferred and
not yet run**.

Two separate approvals apply, and neither covers the other:

- **Staging rehearsal approval (once, before cutover day).** The owner approves
  one edit for the staging host only: a single redirect rule on
  `support-staging.example.com`, status `302`, target
  `https://links-staging.example.com/support/`, query string preserved. The
  approval lists that exact edit, is quoted with its time in the private
  cutover record, and covers nothing on a production host.
- **Production cutover approval (cutover day).** Every DNS or redirect edit on
  a production host waits for the owner's explicit word on cutover day, quoted
  with its time in the cutover record. Until then the old support host is
  untouched and stays the live page.

The engine's `redirects` switch ([deploy.md](deploy.md), "Redirecting the old
/socials path") only writes rules for paths on the site's own host. The old
support host is a different hostname, so its rule is a redirect on that host in
Cloudflare, written by the owner. The wording is the same as for `/socials`.

**Vendor behavior (read 2026-11-25).** Cloudflare Single Redirects take a status
code of 301, 302, 307 or 308 and a "Preserve query string" setting
(https://developers.cloudflare.com/rules/url-forwarding/single-redirects/settings/).
The default edge cache TTL, when the response carries no `Cache-Control` or
`Expires`, is 120 minutes for 301 and 20 minutes for 302 and 303
(https://developers.cloudflare.com/cache/how-to/configure-cache-status-code/).
Single-file purge removes a cached redirect response itself, not the content at
the destination
(https://developers.cloudflare.com/cache/how-to/purge-cache/purge-by-single-file/).
INFERRED, not verified: whether a rule-generated redirect response can carry a
chosen `Cache-Control` (check the rule's settings and a `curl -sSI` on staging
before relying on it), and how long a given browser keeps a 301 with no
`Cache-Control` (heuristic, per client).

1. **Rule.** On the old support host, redirect every request for `/` to
   `https://links.example.com/support/`, keep the query string, and leave other
   paths unaffected (a path the old page served that has no new home is listed
   in the private cutover record before the switch). Cloudflare Redirect Rules
   (or a Bulk Redirect) hold this; the owner reads the current screens in the
   vendor docs before the edit, not this runbook.
2. **Staging first, status 302.** Point the staging copy of the rule at
   `https://links-staging.example.com/support/` with status `302`.
3. **Staging checks** (agent-ready, read-only). Run the verifier, which never
   follows redirects and fails closed:

   ```sh
   SRC_HOST=support-staging.example.com EXP_HOST=links-staging.example.com \
     scripts/verify-support-redirect.sh
   echo "exit=$?"
   ```

   Both hosts are required and their normalized authorities must differ.
   Normalization lowercases the host, removes one trailing dot, and removes
   `:443` for HTTPS or `:80` for HTTP before comparison. A host is a valid DNS
   name containing only lowercase ASCII letters, digits, hyphens and dots after
   normalization, with a maximum length of 253 characters and labels of 1
   through 63 characters that do not begin or end with a hyphen, or a canonical
   IPv4 dotted quad with four decimal octets from 0 through 255 and no leading
   zeros. Empty hosts, control characters, and legacy numeric or hexadecimal
   IPv4 spellings are rejected. An optional decimal port is from 1 through
   65535 without a leading zero; userinfo, slashes and spaces are rejected.
   Nothing is defaulted. Every request is a direct GET made by a validated,
   absolute curl executable owned by root and not group or world writable.
   Its resolved target and every parent directory through `/` must also be
   root-owned and not group or world writable. Symlinks are resolved before
   validation and the resolved target is executed. The remaining theoretical
   race in which root replaces a validated root-owned executable is accepted.
   The verifier supports only Linux systems that provide `/usr/bin/bash` and a
   root-owned curl at `/usr/bin/curl` or `/bin/curl` (that is an explicit
   prerequisite; layouts such as NixOS are not supported, and the test suite
   skips when `/usr/bin/bash` is missing). Its shebang is `#!/usr/bin/bash -p`,
   so bash ignores `BASH_ENV`, `ENV`, `SHELLOPTS`, `BASHOPTS` and exported shell
   functions instead of running caller-controlled code before the first
   statement. Run it as the executable (`scripts/verify-support-redirect.sh`),
   or as `/usr/bin/bash -p scripts/verify-support-redirect.sh`, never as plain
   `bash scripts/verify-support-redirect.sh`: a shell script cannot secure
   itself before bash has started, so the script refuses to run without
   privileged mode, and that refusal is only an accident guard.
   Its first executable statement replaces the caller's `PATH` with
   `/usr/bin:/bin`, exports it, and its security-sensitive utilities are invoked
   by absolute path so later `PATH` changes cannot select substitutes. Curl runs
   in a clean environment containing only that fixed safe `PATH`, `LC_ALL=C`,
   and an empty private temporary `HOME`. Caller proxy, curl, certificate, TLS
   key logging, and other environment settings cannot affect the request.
   Response headers are captured in that private directory with a 64 KiB
   file-size limit (`ulimit -f 64`, in 1024-byte units). The body is discarded and redirects are never followed. It
   is never HEAD, because browsers navigate with GET and a rule or origin can
   treat HEAD differently.
   It exits `0` only after every
   check ran and passed: two probe requests (`?probe=a%2Fb&probe=two` and
   `?q=x%20y&utm_source=mail&empty=`) each return status `302` and exactly one
   `Location` header (two or more fail), equal, character for character, to
   `https://links-staging.example.com/support/` plus the exact query sent (so a
   rule that hard-codes a query fails); the other path (`OTHER_PATH`, default
   `/other-path`) is not redirected at all: it answers `OTHER_EXPECT_STATUS`
   (default `200`; set it, for example to `404`, to the status that page
   really serves) with no `Location` header, so a redirect to Support, to
   another host or to itself fails; and the Support page (`/support/`) answers
   `200`. Each request has a connect timeout and a total time limit. A failed
   request, an oversized header capture, an unparsable final response status
   line, an obsolete folded header, or a missing or duplicated `Location` is a
   failure (exit `1`). If curl returns multiple response header blocks, only
   the last block is evaluated.
   A missing, equal or malformed host or an invalid port is a usage error (exit
   `2`). It is tested against local servers (which record every request
   path and query) in `tests/test_verify_support_redirect.py`, and each check
   was revert-proved by breaking it and watching a test fail. It has not yet
   been run against a real Cloudflare rule.
4. **Cutover build, short-lived redirect first.** After the owner's cutover
   word, create the production rule with status `302`, not `301`, and (if the
   rule settings allow it, otherwise INFERRED unavailable) a short
   `Cache-Control: max-age` of 300 seconds or less on the redirect response.
   Verify with the same script on the real hosts, both set explicitly:

   ```sh
   SRC_HOST=support.example.com EXP_HOST=links.example.com \
     scripts/verify-support-redirect.sh
   echo "exit=$?"
   ```
5. **Soak, then permanent.** The owner decides the promotion; these health
   gates must all hold first, and the evidence for each is recorded in the
   private cutover record before the owner is asked for the second word:
   - the verifier exits `0` on staging and, freshly (same day as the request),
     on production;
   - the Support page answers `200` and each card passes the 2.4a checks;
   - the analytics report (or the host's error-rate view) shows no spike in
     errors or in visitors landing on the old host, compared with before the
     switch, and no unresolved incident is open;
   - the stated soak of at least 7 days (the owner may lengthen it) has passed,
     with the verifier run at least once a day and every run passing.
   If any gate fails, the rule stays a `302` or is rolled back; time alone never
   promotes it. Only then, on a second explicit word from the owner, switch the
   rule to `301`. Record the soak start and end, the gate evidence and the
   owner's word.
6. **Rollback and client recovery.** While the rule is a `302`, deleting it (or
   restoring the written-down previous state) returns the old page once any
   cached copy is gone. Cloudflare's cache page gives a default edge TTL of 20
   minutes for a `302` (read 2026-11-25, URL above), but that page frames it
   around origin responses. **INFERRED, not established:** that a redirect
   produced by a Single Redirect rule enters the cache under that default, and
   how quickly a rule change or removal takes effect (the Single Redirects
   page, https://developers.cloudflare.com/rules/url-forwarding/single-redirects/,
   read 2026-11-25, states neither). Measure it on staging first: request the
   staging redirect twice and record `CF-Cache-Status` and `Age`, remove the
   rule, and record how long the old behavior takes to return.
   After removing the rule, purge every cached redirect for the old host, not
   only the probe URL. Cloudflare lists these purge options, available on all
   plans (https://developers.cloudflare.com/cache/how-to/purge-cache/, read
   2026-11-25): by single URL, by hostname, by prefix, by tag and purge
   everything. Single-URL purge covers only the URLs given, and the page says
   nothing about query-string variants (INFERRED: each variant is its own
   URL), so it cannot enumerate unknown query variants. Use **purge by
   hostname** for the old support host, which covers every variant under that
   hostname, and then request `/` and one query variant and confirm `CF-Cache-Status` is not
   `HIT` (the page notes a purge is not confirmed by Cloudflare, so verify).
   **A served `301` is not undone by removing the rule.** Browsers and
   intermediaries that cached it keep sending visitors to the new page until
   their cache expires or is cleared, and the runbook cannot reach those
   clients. After the switch to `301`, the recovery path is on the destination
   side: keep the Support page live and correct, disable individual cards
   without touching the rule, or serve a replacement redirect from the old
   host's path only if the owner decides. A browser's cached `301` is cleared
   by clearing the site's cache in that browser; a hard reload is not a
   guaranteed way to drop it. This is why the `301` waits for the health gates.
7. Record the rule, its status, the time, the owner's quoted words and the
   `curl` output lines (status and `Location` only, no cookies) in the private
   cutover record.

### Part 4. Rollback

#### 4.1 When to roll back

Roll back to Beacons if any of these holds after the switch:

- the host does not answer, or answers with a certificate error, for more than
  10 minutes after propagation should have finished;
- the link page differs from Beacons in a way that costs visitors (a missing or
  wrong link that cannot be fixed by a quick deploy);
- the owner says to.

If only analytics or the Worker misbehaves, do **not** roll back DNS: use the
kill switches and leave the static page up
([operations.md](operations.md), "Roll back analytics"):

Deploy both switches in one command, from a clean checkout of the exact
release tag that is live (no local edits; `git status` is empty and the tag is
the one the instance pins), so the deploy carries the released Worker code and
nothing else:

```sh
npx wrangler deploy --var CLICKS_KILL:1 --var VIEWS_KILL:1
```

Every `wrangler deploy` replaces the Worker's plain variables with the ones in
the committed config plus the `--var` values on that command line, unless
`--keep-vars` is passed (VERIFIED against the Wrangler command reference,
https://developers.cloudflare.com/workers/wrangler/commands/workers/, read
2026-11-24: without the flag, variables changed in the dashboard are overridden
on the next deploy; secrets are never deleted). So never run one switch per
deploy: the second command would not carry the first. Check the live variable
list in the Cloudflare dashboard (Worker, Settings, Variables) before and after
and compare it with the config; any other variable that was set there by hand
is passed on the same command line, or the deploy is run with `--keep-vars`.

Verify remotely, not from the laptop's files: the dashboard variable list
shows both `CLICKS_KILL` and `VIEWS_KILL` as `1`, `npx wrangler deployments list`
shows the new deployment as the active one, and a test click and a test page
view on the staging host are not counted in the next report (INFERRED; confirm
on staging first).

Rollback of this step: `npx wrangler rollback` returns the Worker to the
previous deployment, and the dashboard variable list is checked again after it.
To turn collection back on, repeat the one-command deploy from the same clean
checkout with `--var CLICKS_KILL:0 --var VIEWS_KILL:0`.

A bad site deploy is rolled back from the Pages deployments list (Rollback to
this deployment) or by re-running the instance deploy from the previous good
commit. A bad Worker is rolled back with `wrangler rollback`.

#### 4.2 The DNS rollback

What the owner does:

1. Says "roll back" in chat (the explicit word). Note the time `R0`.
2. Edits the one record back to the exact value written down in 2.5 (type,
   content, TTL 300, proxy status as it was).
3. Leaves the Pages custom domain attached for now. Removing it is not part of
   the rollback.

How long it takes: resolvers that cached the new answer keep it for at most the
TTL, so **about 5 minutes (300 seconds) plus a minute or two**, when the TTL was
lowered in advance. Browsers, operating systems and some mobile carriers can hold
an answer longer; plan for up to 15 minutes and say so to the owner. The
rehearsal records the real figure (Part 5). If the TTL was **not** lowered, the
time is the old TTL, which can be hours: that is why the switch does not go ahead
without 3.2.

How to know it worked:

```sh
for r in 1.1.1.1 8.8.8.8 9.9.9.9; do
  echo "== $r"; dig +noall +answer links.example.com @$r
done
curl -s https://links.example.com/ | grep -i -c '<the Beacons page marker>'
```

If the record is proxied, public `dig` returns the provider's own addresses
whichever target the record holds, so it shows reachability and the TTL only.
The record's content is read in the DNS provider's dashboard or API (read-only)
and compared with the value written down in 2.5. What the `dig` loop shows for
a record that is not proxied is the old content on all three resolvers. In both
cases the served page is what proves the rollback: the marker count above is
not zero, and the page is Beacons' page again, checked on the owner's phone on
mobile data. Leads collected
during the window are kept and exportable; rolling back deletes nothing.

#### 4.3 After a rollback

Keep the Worker's kill switches on so the analytics do not count a dead path.
Open an issue for the cause (private detail stays private), fix forward on a new
candidate, and restart the 48 hour soak. The switch is repeated only with a fresh
explicit word.

### Part 5. Rollback rehearsal script (#597)

Purpose: prove the whole switch-and-back cycle, on a **throwaway hostname**,
before the real switch, and record how long each step took. The record goes in
#597 as one comment, **times only**: no hostnames, no addresses, no values.

Setup, owner actions (the assistant prepares nothing in DNS):

Use the [rehearsal setup and cleanup guide](../examples/rehearsal/README.md) for the throwaway pages and host.

- A throwaway host such as `rehearsal.example.com` in a zone the owner controls.
  It must carry a **pre-existing record** pointing at a placeholder old target,
  so the edit-in-place behavior (3.1) is exercised.
- Two tiny Pages pages that differ by one visible marker word each: the "old"
  target serves the word `OLD`, the "new" one serves `NEW`. Use a throwaway
  Pages project for each target; do not reuse the real staging project.
- The TTL on the throwaway record is set to 300 seconds, as the real one will be,
  and the script is run from the owner's laptop on its normal network.

The script never writes DNS. It waits for the owner to do each edit, timestamps
it, and then polls (bounded) until the page shows the expected marker.

```sh
#!/usr/bin/env bash
# Rollback rehearsal for the Beacons cutover (issue #597).
# Usage: HOST=rehearsal.example.com ./rehearse.sh
# Writes no DNS. Every record edit is done by the owner; this only times it.
set -euo pipefail

HOST="${HOST:?set HOST to the throwaway hostname}"
OLD_MARK="${OLD_MARK:-OLD}"     # word the old target's page contains
NEW_MARK="${NEW_MARK:-NEW}"     # word the new target's page contains
INTERVAL="${INTERVAL:-10}"      # seconds between polls
MAX_WAIT="${MAX_WAIT:-1800}"    # give up after this many seconds (bounded)
RESOLVERS=(1.1.1.1 8.8.8.8 9.9.9.9)

now() { date +%s; }

page_has() {   # page_has MARK -> 0 if the page body holds the word
  curl -fsS --max-time 10 "https://${HOST}/" 2>/dev/null | grep -q -- "$1"
}

resolvers_show() {   # print one answer line per resolver (info only)
  local r
  for r in "${RESOLVERS[@]}"; do
    printf '%s: ' "$r"
    dig +short +time=3 +tries=1 "$HOST" @"$r" | tr '\n' ' '
    echo
  done
}

wait_for() {   # wait_for MARK START -> seconds from START until the page shows MARK
  local mark="$1" start="$2" t
  while :; do
    t=$(( $(now) - start ))
    if page_has "$mark"; then echo "$t"; return 0; fi
    if (( t >= MAX_WAIT )); then echo "TIMEOUT"; return 1; fi
    sleep "$INTERVAL"
  done
}

echo "Step 0: baseline. The page must show ${OLD_MARK}."
resolvers_show
page_has "$OLD_MARK" || { echo "baseline is not ${OLD_MARK}; stop"; exit 1; }
echo "TTL as the first resolver sees it (second column):"
dig +noall +answer "$HOST" @"${RESOLVERS[0]}" || true

echo
T0=$(now)
read -r -p "Step 1: owner edits the record to the NEW target, then presses Enter. " _
E0=$(now)
echo "switch edit started at: $(date -u +%H:%M:%SZ), confirmed after $(( E0 - T0 ))s"
SWITCH_SECONDS=$(wait_for "$NEW_MARK" "$E0") || { echo "switch TIMEOUT; stop"; exit 1; }
SWITCH_TOTAL=$(( $(now) - T0 ))
echo "switch visible ${SWITCH_SECONDS}s after the edit, ${SWITCH_TOTAL}s from the start of the edit"
resolvers_show

echo
read -r -p "Step 2: check the owner's phone on mobile data shows ${NEW_MARK}, then press Enter. " _
PHONE_SWITCH=$(( $(now) - T0 ))
echo "phone confirmed ${PHONE_SWITCH}s from the start of the edit"

echo
R0=$(now)
read -r -p "Step 3: owner edits the record BACK to the OLD target, then presses Enter. " _
RE0=$(now)
echo "rollback edit started at: $(date -u +%H:%M:%SZ), confirmed after $(( RE0 - R0 ))s"
ROLLBACK_SECONDS=$(wait_for "$OLD_MARK" "$RE0") || { echo "rollback TIMEOUT; stop"; exit 1; }
ROLLBACK_TOTAL=$(( $(now) - R0 ))
echo "rollback visible ${ROLLBACK_SECONDS}s after the edit, ${ROLLBACK_TOTAL}s from the start of the edit"
resolvers_show

echo
read -r -p "Step 4: check the owner's phone on mobile data shows ${OLD_MARK}, then press Enter. " _
PHONE_ROLLBACK=$(( $(now) - R0 ))
echo "phone confirmed ${PHONE_ROLLBACK}s from the start of the edit"

echo
echo "=== Record this in #597 (times only) ==="
echo "switch visible on laptop: ${SWITCH_TOTAL}s; on phone: ${PHONE_SWITCH}s (both from the start of the edit)"
echo "rollback visible on laptop: ${ROLLBACK_TOTAL}s; on phone: ${PHONE_ROLLBACK}s (both from the start of the edit)"
echo "TTL used: 300s"
```

Pass criteria (times run from the start of each edit): the switch and the rollback both show on the laptop within
about 600 seconds and on the phone within about 900 seconds; the bounded wait
never times out; the edit-in-place worked with the pre-existing record
(including the Pages custom-domain association, 3.1). If a figure is worse, the
comment says so and the real switch waits for an explanation. The comment in
#597 is the record, in this form (times only):

```
Rollback rehearsal, <UTC date>
TTL 300 s
Switch: laptop <n> s, phone <n> s
Rollback: laptop <n> s, phone <n> s
No timeout; edit in place worked: yes/no
```

After the rehearsal the owner restores or removes the throwaway record and
removes the throwaway custom domain from the Pages project (the dangling-DNS
risk in the threat model, T-13), and the assistant lists the records for the
throwaway host to confirm none is left.

### Part 6. 48-hour monitoring and reconciliation (#1236)

For the first 48 hours after the switch the assistant checks the list below at
the switch, at 1 hour, at 6 hours, at 24 hours and at 48 hours, read-only, and
posts one line each to #344 (counts and results, never values). The owner glances
at the alert channel as usual ([operations.md](operations.md)).

| Check | How | Expected |
|---|---|---|
| Site answers | `bash scripts/smoke.sh https://links.example.com` | exit 0 |
| Health alerts | the alert channel; `analytics_health` conditions ([alerts.md](alerts.md)) | none, or understood: `zero_views`, `rollup_stale`, `view_budget_hit`, `click_ceiling_reached` |
| Rollup heartbeat | the `view_meta` query in [deploy.md](deploy.md) | `rollup_err` is `none`; `rollup_last_ok` under 2 days old |
| Page views and clicks against Beacons | the same days on both sides; `check-analytics.py` with default tolerance once a full UTC day has closed | pass, or a gap explained by the expected-differences table |
| Error rate | Worker observability and `npx wrangler tail` for `exceededCpu` and error 1102; the 4xx and 5xx share in Cloudflare Analytics | none; a handful of 404s is normal |
| Click ceiling | `click_ceiling_reached` alert | not reached; if reached, record the day and decide on the ceiling, do not roll back |
| D1 writes | rows written per day against the plan quota | under 80 percent of the plan |
| The old path | `/socials` returns the redirect | 301 to `/` |
| Beacons | its own dashboard still counts visits | it will, until the TTL drains; the drop in Beacons visits is itself a signal that the switch is working |
| Cache | one hashed and one stable file `Cache-Control` ([deploy.md](deploy.md), "Caching and stale files") | immutable and revalidate |
| Counts | `reach-around counts stale --config site.yaml` | exit 0 |
| Owner tasks | social bios updated to the new host (#348) | done within the week |

At 48 hours, record the reconciliation for matching complete UTC days,
explain discrepancies and flag unresolved gaps in the report to #344.
A missing stretch is a gap, never a zero ([failure-modes.md](failure-modes.md)).

### Part 7. Day-30 parity (#1237, #1068) and shutdown

The shutdown is a separate decision from the switch. It needs **both**: at least
30 days since the switch, **and** Reach Around 1:1 with Beacons.

#### 7.1 What 1:1 means

| Area | Check | Evidence |
|---|---|---|
| Links | `reach-around parity --site out --expected old-links.csv` exits 0 against a fresh Beacons export; every URL answers | exit code and counts |
| Analytics history | the Beacons `Daily` history is imported and verified (`history-verify`); the imported window is shown in its own labeled block, never summed into collected numbers (C3) | the success line, record count twice the daily rows |
| Analytics now | `check-analytics.py` over the 30 UTC days since the switch exits 0 at default tolerance (A3) | the table in the cutover record |
| Social counts | each Tier 1 platform number has an `as_of` within 30 days and matches Beacons and the platform dashboard by eye (A2) | the owner's word |
| Media kit | the kit shows **real generated data** (live numbers, the dated "Live since" line, the PDF generated from a real build) and equals what Beacons' kit offered; the owner compares them side by side on desktop and phone. The gate ships off at cutover; if the real-data kit is not 1:1 yet, the shutdown waits (decision 5) | the owner's word |
| Forms and leads | every form Beacons had is either rebuilt or deliberately dropped (the parity doc rules out forms beyond the kit gate); any leads Beacons collected are exported to the encrypted non-Git backup location | opaque backup ID and row count |
| QR codes | every QR code that points at the old page still resolves to the new page (scan each on a phone); none is a shortener of the old host | the owner's phone |
| Redirects | `/socials` and `/socials/` redirect to `/` with the query string kept; any other old path people shared answers or redirects; the `301` is in place | `curl -sI` lines |
| Privacy and safety | the privacy page lists every feature that is on; the dump check passes on the production host; the kill switches were tested on staging | exit codes |
| Cost | the D1 write quota and the paid plan figure are measured over the 30 days and the owner's decision on the plan is recorded (#332) | the owner's word |

#### 7.2 Export before canceling (D1, D2)

Store all raw files in the encrypted non-Git backup location governed by
[backup-restore.md](backup-restore.md#the-privacy-rule), never in any Git
repository, workflow artifact, issue or chat. Commit only non-sensitive metadata:
an opaque backup ID, timestamp, row counts and digest. Use files from that
location for the import and parity checks, without copying them into a checkout.

1. The all-time **Link in Bio analytics** CSV (the verified format is in
   [beacons-history-import.md](beacons-history-import.md)). Take a fresh one at
   day 30 as well as the earlier one.
2. The list of links and the social icon targets, as the `url,label` file used by
   `parity`.
3. Every lead, subscriber or form submission Beacons holds, and the kit content
   (partners, case studies, rates card) as the owner wrote it.
4. Screenshots of the page and the kit on desktop and phone, for the record.
5. Check each file opens and has the expected row counts; record only the
   non-sensitive metadata above.

#### 7.3 Cancellation steps (owner actions)

The steps in Beacons' own account screens are the owner's to read and follow; this
runbook does not describe them from memory. The order is:

1. The owner says "the 1:1 check is green, cancel" in chat (the word, quoted).
2. Confirm 7.1 and 7.2 are done and the day-30 table is in the cutover record (D3).
3. Remove the custom domain from the Beacons account only **after** the DNS no
   longer needs it as a fallback.
4. Cancel the Beacons subscription and keep the confirmation in the private
   record.
5. After 7 more days: remove the old provider's wildcard and certificate-validation
   DNS records, and revoke the write scopes granted for the cutover (#346).
6. Close #344 and #246's cutover items with the final evidence; move the board
   cards in the same response.

Canceling earlier than this list is a rollback hazard: the fallback is gone.

## Part 8. The cutover record

Keep one private record (private instance repository) with, per step: the
time, who did it, the owner's quoted word where one is required, and the result
line. Public issues get counts, exit codes and times only. Template:

| Step | UTC time | Who | Word quoted (time) | Result |
|---|---|---|---|---|
| RC SHA approved | | O | | |
| Engine tagged, image verified | | A | | |
| Staging soak passed | | O+A | | |
| Production declaration and reviewer approval | | O | | |
| Recovery checks, D1 migrations, Worker secrets, Pages and local containers | | O+A | | |
| Production soak passed, Beacons still serving | | O+A | | |
| Production APIs verified, Beacons export and import checked | | O+A | | |
| TTL lowered to 300 s | | O | | |
| Rehearsal done (#597) | | O+A | | |
| Switch edit | | O | | |
| Verified on phone and laptop | | O+A | | |
| Monitoring and reconciliation (1 h, 6 h, 24 h, 48 h) | | A | | |
| Day-30 parity run | | A | | |
| 1:1 sign-off | | O | | |
| Beacons canceled | | O | | |
| Old records removed, scopes revoked (#346) | | O | | |
