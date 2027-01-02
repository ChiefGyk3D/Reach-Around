Status: DRAFT (awaiting owner approval; not in effect until approved)

# Standing merge policy for Reach Around

The owner authorized drafting on 2026-11-24 under issue #849, Epic #757.
This draft grants no merge authority. Only explicit owner approval of the
text would allow routine PRs to merge without a separate decision per batch.

## Exclude these PRs from automatic merging

Check the entire diff, including renamed files. A single match requires
manual handling even after review or sign-off. Apply every matching rule.

| Change or finding | Required action |
|---|---|
| `.github/workflows/**`, `.github/scripts/**`, `deploy/**`, `docs/privacy.md` or `docs/security/**` | Record a Daybreak security review on an owner-approved cyber tier. |
| Any `worker/src/**` change, including authentication, the wall between public and gated content, leads, retention, budgets, cryptography and ingress | Record the same Daybreak review. |
| Any `scripts/**` change, including host operations, secrets, backups, monitoring and retention maintenance | Record the same Daybreak review. |
| Credential or secret-manager wiring, Cloudflare resources or bindings, or other security-sensitive changes anywhere in the tree | Record the same Daybreak review. See the [threat model](security/threat-model.md) and [deployment guide](deploy.md). |
| Copy in the owner's public voice or changes affecting live assets | Obtain explicit owner sign-off. Keep live assets read-only and leave promotion of work-in-progress copies to the owner. |
| Billable or irreversible infrastructure changes | Obtain explicit owner sign-off covering cost and impact. A merge grants no permission to apply the change. |
| Dependency policy exceptions, including shortening the seven-day cooldown after release | Obtain explicit owner sign-off for the specific exception. Keep dependencies pinned. |
| Unresolved High or Critical findings or an unaccepted Medium residual | Block the merge. Fix High and Critical findings and verify the fixes through Daybreak. Fix Medium findings or record the owner's explicit acceptance of the remaining risk. |

Record the reviewed head SHA, verdict and applicable owner decisions with
the PR or linked issue. Keep sensitive finding details in the private tracker.
If the scope or evidence is unclear, hold the PR for manual review.

## Check each routine PR

1. Confirm that the PR targets `main`, links its issue with `Refs #N` or
   `Closes #N`, and matches the issue and its current Project #12 card.
   All review threads must be resolved.
2. Read the full 40-character PR head SHA. Require `MERGEABLE` and verify
   separately that the branch is up to date with `main`.
3. Verify every applicable check on this PR's own run for that exact head.
   Both workflows currently run on every PR and every push to `main`,
   including documentation changes. Require both gates to succeed.

   | Workflow | Gate | Additional checks |
   |---|---|---|
   | [CI](../.github/workflows/ci.yml) | Python CI via GYST, `ci / CI green` | Check the separate `Podman smoke test` job too. |
   | [Worker CI](../.github/workflows/worker-ci.yml) | `CI green` | Requires `Worker tests` to pass npm tests and TypeScript checking. |

   Missing, skipped, canceled, pending or stale gate results do not qualify.
   A green run on another PR or on `main` cannot qualify this head.
4. Recheck the head and base immediately before merging. If either changed,
   repeat eligibility checks. Use only the tested SAFO merge watcher, one
   PR at a time, with the verified head pinned.

   ```text
   safo merge --repo ChiefGyk3D/Reach-Around --head <40-sha> <PR-number>
   ```

   Stop on watcher refusal. Never bypass a check or use a second merge
   mechanism, including for dependency updates.

## Verify and report before the next PR

Read back the merge and identify the resulting commit on `main`. Verify
both push runs for that commit before continuing. Update the issue and
Project #12 card to reflect the actual outcome. A `Refs` link alone does
not establish that the issue is complete.

Report every automatic merge with the PR number, full merged PR head SHA,
linked issue, verified `main` CI and Worker CI run URLs or IDs, and Project
#12 card transition (previous and new status). If verification fails or is
incomplete, report the merge immediately with the missing or failed evidence
and hold the queue.

## Stop, pause and revoke

Stop the whole batch at the first conflict, red gate or failed `main` CI
run. Never skip ahead to another PR. Any unexpected `main` failure or
false-green gate automatically pauses routine merges until the cause has
been inspected and the affected checks verified again.

The owner can pause or revoke standing authority in one message, effective
immediately. An owner pause lasts until the owner lifts it. Revocation
requires fresh approval before routine merges can resume.

## Where the policy lives

Keep the proposal in `docs/standing-merge-policy.md`. Only after approval,
record the decision in an owner-approved memory note. A guard-file change
requires a separate explicit owner instruction, a backup and a diff.
