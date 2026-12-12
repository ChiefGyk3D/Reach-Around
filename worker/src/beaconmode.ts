// SPDX-License-Identifier: Apache-2.0
//
// BEACON_MODE, kept in a file of its own so the deploy-time budget check can read it without the routes.

/**
 * Whether BEACON_MODE may be `enforce`. It is selectable: the default stays off, and nothing is enforced
 * until the owner sets BEACON_MODE=enforce on a deployment (test site first; docs/deploy.md). Enforce
 * needs BEACON_BOT_CHECK of pow or both (the deploy check refuses it otherwise) and BEACON_HMAC_KEY (without
 * the key the click route sets the click_setup_invalid health flag). A token still proves only that the page
 * asked the Worker for one, so the per-token claim, the mint caps and the lowered click ceiling carry the
 * protection. Set this to false to make `enforce` an unusable value again (clicks and views refused with the
 * same empty 204 and the health flag set). Observe only records the lane; it changes nothing.
 */
export const ENFORCE_AVAILABLE = true;

export type BeaconMode = "off" | "observe" | "enforce";

/** BEACON_MODE: unset or empty is off; the exact words off and observe are usable; anything else is null (unusable). */
export function parseBeaconMode(v: unknown, enforceAvailable = ENFORCE_AVAILABLE): BeaconMode | null {
  if (v === undefined || v === "") return "off";
  if (v === "off" || v === "observe") return v;
  return v === "enforce" && enforceAvailable ? v : null;
}
