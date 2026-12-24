# Reach Around Threat Dragon model

`reach-around.threat-model.json` is the OWASP Threat Dragon 2.6.2 model for Reach Around. It translates the source threat model in `docs/security/threat-model.md` into five STRIDE data-flow diagrams covering 65 threats (40 Mitigated, 25 Open). `RISKS.md` is the ranked plain-language view of the threats that remain Open.

The five diagrams cover:

1. **1 Build and publish path**: owner configuration, engine loader, site builder, CI/deploy hardening, Pages, and Worker deploy.
2. **2 Visitor and owner request path**: link page, click/view routes, single-use beacon and Proof-of-Work admission (`/e/t`, `/e/p`), media-kit gate and gated fetch, separate `Analytics D1 (DB)` and `Leads D1 (LEADS_DB)` stores, lead retention and owner erasure CLI (`leads show`, standalone `leads delete --checklist`, and the two-step `leads delete --yes --alerts-database NAME --alerts-database-id UUID --leads-database-id UUID` workflow where step 1 verifies database identities and prints deletion SQL and step 2 with `--finish` confirms zero lead rows and clears and double-verifies `alert_dedup` per `#905`), Live status endpoint and click-to-load embeds, and inert storage bindings (`COUNTER_DO`, Analytics Engine `ra_events`, `PUB` public stats/kit JSON).
3. **3 Data stores, collectors and secrets**: platform collectors, platform tokens, local snapshot store, private PDF/export pipeline, and inert collector snapshot ingest (`/i/snapshots`, `/i/imports`, public/owner snapshot D1 databases, and private `IMPORTS_R2`).
4. **4 Local editor**: browser origins, loopback editor server, config/history/media store, and isolated built-site preview origin.
5. **5 Local container operations**: rootless Podman Quadlets and systemd timers, loopback-only local Grafana, Doppler boot secret sync (`sync-podman-secrets.py`), hourly aggregate pull (`pull-analytics-export.py`), local tri-state health monitor (`local-health.py`), local encrypted backups (`backup-local.py`), and image digest pin verification (`check-image-pins.py`).

A threat is Mitigated only when its control and a test are visible in this repository. Planned controls, undecided owner policies, live Cloudflare activation gates (G0 to G8), and controls that exist only in a provider account or unverified host runtime remain Open. Tested local controls are Mitigated even when the Worker is not deployed yet.

Scope note: the model carries T-01 to T-85 of `docs/security/threat-model.md` (including Section 15 for Stage 1 MVP and pre-cutover additions: `LEADS_DB` split, single-use beacon/PoW admission, inert storage architecture `#1216` to `#1219`, and local container ops `#1227` to `#1233`). Page-view analytics and rollup storage (the T-07, T-12, and T-17 additions) are covered by the T-05, T-07, T-12, and T-17 entries rather than separate threats. Sections 8, 9, and the maintainer decision lists of the source are not modeled because they hold test plans and questions, not threats.

## Open the model

In the Threat Dragon desktop app, choose Open from the welcome page and select `docs/threat-model/reach-around.threat-model.json`. The file targets Threat Dragon 2.6.2.

For the web app, run Threat Dragon with local-file support, choose Open, and select the same file. The hosted demo may not have access to local repository files.

## Regenerate and maintain the diagrams

1. Treat `docs/security/threat-model.md` as the content source of truth.
2. Open the JSON in Threat Dragon and update cells, flows, threats, and positions.
3. Keep the five diagram titles and scopes stable. Add a cell or flow when a trust boundary, process, store, actor, or data path changes.
4. Put the matching T-id from `docs/security/threat-model.md` at the start of every threat title, description, and mitigation.
5. Set a cell's `hasOpenThreats` to true exactly when at least one threat on that cell has status Open.
6. Move a threat to Mitigated only when the mitigation names a repository path and the control has a test. Provider settings, Cloudflare cost/activation gates, and unverified host runtimes stay Open until independently verified and recorded.
7. Save from Threat Dragon, then validate:

Run a Threat Dragon v2 model validator against `docs/threat-model/reach-around.threat-model.json` (valid JSON, Threat Dragon 2.6.2 schema, unique cell/threat IDs, valid edge endpoints, accurate `hasOpenThreats`, and matching counts in `RISKS.md` and `README.md`).

CI can run the same kind of check through the reusable `threat-model.yml` workflow in git-your-ship-together. It parses every file matching its `model-glob` input as a Threat Dragon v2 model and checks the threats. Its default glob is `docs/threat-model/*.threat-dragon.json`, so a caller here would set `model-glob: docs/threat-model/*.threat-model.json`. No caller is wired up yet.

Threat Dragon can regenerate rendered diagrams and reports from the model. Open the model, use its Report view, and print or export the selected diagrams. Do not treat a rendered report as the editable source.
