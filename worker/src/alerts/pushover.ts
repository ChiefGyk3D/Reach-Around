// SPDX-License-Identifier: Apache-2.0
//
// Pushover channel adapter (issue #642): fixed HTTPS endpoint, form-encoded
// POST with application token, user key, title and plain-text summary.
// Never accepts a caller-supplied URL (zero SSRF surface) and never logs keys.

import { deliver } from "./http";
import type { Channel } from "./types";

export const PUSHOVER_URL = "https://api.pushover.net/1/messages.json";

// Pushover application tokens and user keys are 30-character ASCII alphanumerics.
const PUSHOVER_KEY_RE = /^[A-Za-z0-9]{20,64}$/;

export function validatePushoverKey(raw: unknown): string | null {
  return typeof raw === "string" && PUSHOVER_KEY_RE.test(raw) ? raw : null;
}

export function createPushoverChannel(token: unknown, user: unknown): Channel | null {
  const validToken = validatePushoverKey(token);
  const validUser = validatePushoverKey(user);
  if (validToken === null || validUser === null) return null;
  return {
    id: "pushover",
    textMode: "plain",
    send: (message, deps) => {
      const form = new URLSearchParams();
      form.set("token", validToken);
      form.set("user", validUser);
      form.set("title", message.subject);
      form.set("message", message.text);
      return deliver(deps, PUSHOVER_URL, {
        method: "POST",
        headers: { "Content-Type": "application/x-www-form-urlencoded" },
        body: form.toString(),
      });
    },
  };
}
