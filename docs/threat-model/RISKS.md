# Open risks

This is the ranked plain-language view of Open threats in `reach-around.threat-model.json`. The ranking weighs impact and the prerequisites needed to cause harm. The full descriptions, STRIDE categories, and data-flow context are in the model. The source content is `docs/security/threat-model.md`.

65 threats in 5 diagrams: 40 Mitigated, 25 Open.

| Scope | Total | Mitigated | Open | Accepted | Not Applicable |
| --- | ---: | ---: | ---: | ---: | ---: |
| 1 Build and publish path | 9 | 3 | 6 | 0 | 0 |
| 2 Visitor and owner request path | 23 | 16 | 7 | 0 | 0 |
| 3 Data stores, collectors and secrets | 12 | 8 | 4 | 0 | 0 |
| 4 Local editor | 15 | 8 | 7 | 0 | 0 |
| 5 Local container operations | 6 | 5 | 1 | 0 | 0 |
| All diagrams | 65 | 40 | 25 | 0 | 0 |

## Ranking

| Rank | T-id | Open risk | Severity | Cheapest next mitigation |
| ---: | --- | --- | --- | --- |
| 1 | T-03 | Live Cloudflare KV isolation and cutover settings for gated content remain unverified. | Critical | Verify live KV namespace isolation, Pages public bundle separation, and cutover checks at deploy (builder, `#1018` deploy confinement, and Worker gate auth are shipped). |
| 2 | T-02, T-19 | Credential exposure has an unclear blast radius or recovery path in CI and deploy. | Critical | Verify live GitHub Environment protections, add the name-only credential inventory, scope manifests, and tested revocation runbook (D-14). |
| 3 | T-04, T-21 | Planned single-use emailed link redemption, revocation-floor trigger/CLI, and binding policy remain unbuilt. | Critical | Build the revocation-floor trigger/CLI (`setSessionFloor` / `setUnstoredSessionFloor`), build `/k/send` atomic redemption, decide link/cookie binding policy (D-01), and verify live deployment (gate unlock cookie signing, rotation, lead-deletion revocation, and `authorizeSession` floor checks are shipped and mitigated). |
| 4 | T-06 | Kick snapshot collector allowlist and general fixture-entropy guard remain unbuilt. | Critical | Add the Python Kick collector typed allowlist and fixture-entropy guard (other shipped collectors and Worker Kick live polling are tested). |
| 5 | T-02, T-19 | Collector-host credential inventory, scope manifests, and revocation runbook remain incomplete. | Critical | Complete the collector credential inventory, scope manifests, rotation owners (D-14), and revocation drill (Doppler token sink and token health alerts are shipped). |
| 6 | T-18, T-11 | Platform-wide display-policy overrides and unread platform terms remain incomplete. | High | Complete repo-wide display-policy override approvals (D-11 to D-13) and Phase 5 terms review (kit audience projections and YouTube Analytics isolation are shipped). |
| 7 | T-09 | Remaining CI supply-chain controls and artifact provenance are incomplete. | High | Add `--ignore-scripts` to `worker-ci.yml`, supply-chain invariant tests, SBOM, provenance, and `verify-published` (harden-runner, shim pins, and image pin checks are shipped). |
| 8 | T-01 | Planned Mailgun `/k/send` route lacks delivery, per-address, and daily-budget controls. | High | Require fixed delivery, Turnstile, body limits, budgets, and fail-closed outage checks before `/k/send` ships (gate Turnstile fail-closed is shipped). |
| 9 | T-05, T-07 | Live edge limits, billing ceilings, and production `BEACON_MODE=enforce` rollout remain Open. | High | Complete Cloudflare edge limits, billing caps (G0/G1), and live rollout of `#1132` enforce mode (local beacon/PoW, single-use claims, and anonymous ceilings are shipped). |
| 10 | T-13 | Alternate provider hostnames can expose an unintended endpoint. | High | Add explicit `workers_dev = false`, Worker `Host` allowlist tests, and live preview/DNS checks at cutover (read-only edge drift checks are shipped). |
| 11 | T-14, T-63 to T-70 | Alert or inquiry provider retention and live gate deployment remain unverified. | High | Deploy the gate and record provider retention behavior (local inquiry and alert hardening and abuse tests are shipped). |
| 12 | T-12, T-17 | Provider roll-off windows and planned local lead copy/export registries remain incomplete. | High | Record provider roll-off windows, decide unverified-lead ceiling and deletion ledger (D-10), and build the export index (`LEADS_DB` split `#850`, `erasure-stores.json` `#856`, and `alert_dedup` clearing via the two-step `leads delete --yes ... --finish` workflow `#905` are shipped). |
| 13 | T-16 | Planned share export and executive summary lack audience projection and watermark decision. | High | Reuse audience projections with sentinel tests for Phase 4 share exports and decide D-09 (local kit PDF confinement T-55 to T-62 is shipped). |
| 14 | T-80 | Local container `Network=none` Quadlets, mount-based Grafana secret unit, and live host runtime verification remain Open. | High | Merge `#1227` and `#1228` hardened Quadlets/timers and record live host systemd, linger, and tmpfs runtime verification. |
| 15 | T-10, T-20 | Whole-build confinement snapshot test and published site image metadata policy remain incomplete. | High | Add whole-build confinement snapshot test and decide/implement metadata handling for published site images (D-08; reserved spoke IDs are shipped). |
| 16 | T-08 | Planned emailed-link landing page lacks Worker-set `no-referrer` header verification. | High | Add private-response and `no-referrer` header tests for `/k/send` when built (`/k/gate` and `/k/view` private headers are shipped). |
| 17 | T-24 | Editor session token address-bar clearing lacks browser verification. | High | Add browser verification for address-bar clearing and storage absence. |
| 18 | T-26 | Editor Phase 3 media confinement and save-time asset hooks remain unbuilt. | High | Connect the shared asset hook and test media links and special files (config, history, and preview folder confinement are shipped). |
| 19 | T-27 | Planned editor upload route lacks end-to-end controls and tests. | High | Implement generated names, exclusive writes, caps, metadata policy, and upload tests. |
| 20 | T-29 | Editor state or future media listing can disclose extra fields or neighboring secrets. | High | Schema-allowlist `/api/state` and add sentinel and media-listing tests. |
| 21 | T-34 | Editor preview isolation lacks browser-level frame and navigation tests. | High | Add live browser isolation tests for parent DOM and network blocking (built-site preview, separate origin, sandbox, and CSP shipped in `#204`). |
| 22 | T-79 | Inert storage activation gates (G3 to G8) remain unverified in Cloudflare. | Medium | Complete cost gates G0/G1 and activation gates G3 to G8 (`COUNTER_DO`, `PUB`, `ra_events`, snapshot D1s, `IMPORTS_R2`, Access JWKS/service token) before enabling switches. |
| 23 | T-25 | Future editor uploads and media counts lack resource caps. | Medium | Add upload-rate and 200-media-file count controls with tests. |
| 24 | T-36 | Editor lacks explicit page exit and `POST /api/shutdown` control. | Medium | Add `POST /api/shutdown`, `pagehide` exit control, and visible session state (30-minute idle timeout is shipped). |
| 25 | T-46 | Hourly lead purge schedule on `LEADS_DB` is unobserved before production deploy. | Medium | Deploy the Worker and observe the live hourly `kit_meta.last_purge_ts` heartbeat. |

## Reconciled since 2026-11-12

Three previously Open threats moved to Mitigated after full local controls and tests shipped on `main`, and gate unlock cookie controls were split out of T-04/T-21 as Mitigated:

- **T-03 (Worker route, `threat-034`)**: Mitigated by `worker/src/kit/gate.ts`, `worker/test/kit/gate.test.ts`, and `worker/test/abuse/ab3-gate-bypass.test.ts` (PR `#612`, `#270`). Live Cloudflare KV isolation stays Open in `threat-009`.
- **T-04 (Gate cookies, `threat-097`)**: Mitigated for cookie signing, key rotation, lead-deletion revocation, and `authorizeSession` floor-enforcement checks by `worker/src/kit/token.ts`, `worker/src/kit/session.ts`, `worker/test/kit/token.test.ts`, `worker/test/kit/session.test.ts`, and `worker/test/abuse/ab4-token.test.ts`. The unbuilt revocation-floor trigger/CLI (`setSessionFloor` / `setUnstoredSessionFloor`), planned `/k/send`, and D-01 stay Open in `threat-031`.
- **T-15 (`threat-059`)**: Mitigated by source labels, stale markers, collection gaps, bounded validation, atomic history updates, token health alerts, Doppler token sink, and CSV formula neutralization (`src/reach_around/funnel/csvout.py::safe_cell`, `tests/test_stale_numbers.py`, `tests/test_counts_history.py`, `tests/test_counts_token_health.py`, `tests/test_report_devices_csv.py`).
- **T-39 to T-40 (`threat-090`)**: Mitigated by click-to-load facades, named Twitch/Kick player origins, sandboxed iframes, and Live-path-only `frame-src` CSP (`src/reach_around/site/static/live.js`, `tests/site/test_live_render.py`, `tests/site/test_live_script.py`, `tests/site/test_live_client_visual.py`).

## Status rule and limits

Open means the needed control is planned, only partly present, depends on an undecided policy, or lives in a provider account or unverified live host runtime. Tested local controls are Mitigated in the model even when the relevant service has not been deployed. This model does not verify live Cloudflare, Mailgun, Turnstile, Doppler, source-control, DNS, platform-account, or Linux host runtime settings.
