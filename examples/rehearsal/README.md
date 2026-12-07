<!-- SPDX-License-Identifier: Apache-2.0 -->
# Rollback rehearsal setup

Use only a throwaway host and two throwaway Pages projects. O means the owner
performs the step. Keep hostnames, record values, and project names out of the
public rehearsal record. Follow Part 5 of the [cutover runbook](../../docs/cutover-runbook.md#part-5-rollback-rehearsal-script-597) and post times only.

## Setup

1. **O:** Create two throwaway Pages projects, deploying `old/` to one and
   `new/` to the other. Record which project serves each marker.
   **ROLLBACK:** Delete only projects created solely for this rehearsal after
   removing any custom domain and DNS record as described in Cleanup.
2. **O:** Choose a throwaway custom domain and attach it to the old Pages
   project. Make sure the domain and certificate are active before testing.
   **ROLLBACK:** Remove the custom domain from the project, then delete any DNS
   record created for it.
3. **O:** Ensure the throwaway host has a pre-existing DNS record pointing to
   the old target. Record its type, content, proxy status, and TTL privately.
   Confirm the host serves `OLD` before proceeding. The rehearsal edits this
   record in place; do not create a second record for the switch.
   **ROLLBACK:** Delete the throwaway record after removing the custom domain.
4. **O:** Set the record TTL to 300 seconds at least 48 hours before the
   rehearsal. Confirm the setting in DNS. If the provider does not allow this
   TTL for the chosen record, stop and resolve that before proceeding.
   **ROLLBACK:** Restore the recorded TTL if retaining the record; otherwise
   remove the domain and record in the Cleanup order.

Follow Part 5 for the switch and rollback. DNS alone does not establish a Pages
custom domain. Run the rehearsal only with the owner's word.

1. **Before the Step 1 DNS edit:** Associate the throwaway custom domain with
   the NEW Pages project and confirm the domain and certificate are active.
   Only then edit DNS to NEW and confirm the host serves `NEW`.
   **ROLLBACK:** If the association or certificate is not active, stop before
   editing DNS and restore the OLD association if it was changed.
2. **Before the Step 3 rollback DNS edit:** Associate the throwaway custom
   domain with the OLD Pages project and confirm the domain and certificate are
   active. Only then edit DNS back to OLD and confirm the host serves `OLD`.
   **ROLLBACK:** If the association or certificate is not active, stop before
   editing DNS and restore the NEW association if it was changed.

## Cleanup

1. **O:** Remove the custom domain from whichever Pages project has it attached.
   Check both projects and remove any remaining association.
2. **O:** Delete the throwaway DNS record.
3. **O:** Delete only Pages projects created solely for this rehearsal.
   **PROTECT:** Do not delete any pre-existing project, including the real
   staging project.
4. **O:** Check the DNS zone for the throwaway host and confirm no record remains.
   If a record remains, delete it and check again.
