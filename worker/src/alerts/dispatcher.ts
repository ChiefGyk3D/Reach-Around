// SPDX-License-Identifier: Apache-2.0
//
// Owner alerts (issue #252): fan one AlertEvent out to the channels the site
// config enables.
//
// RULES.
// - Default off. No ALERTS_CONFIG, a bad one, or an event the owner did not
//   enable sends nothing and touches no network.
// - Nothing here throws into the caller. A channel that fails or times out
//   never blocks the others; the visitor never waits (scheduleAlert uses
//   ctx.waitUntil).
// - Status counters hold counts by channel and closed failure class, never
//   message content, addresses, URLs or secrets. Logging goes through the kit
//   logger (closed enums only).
// - Rate limit, daily budget and dedup are enforced in shared D1 state
//   (quota.ts, migration 0013), each one conditional statement, so isolates
//   cannot overshoot. Per channel, at most maxPerMinute messages a minute: the
//   last slot is the held-back notice, so the notice counts inside the limit.
//   The daily budget (DAILY_ALERT_BUDGET, default 20) counts events that obtained at least one send slot
//   (attempted sends); an event with no usable destination, no free slot or a failed admission step costs nothing. The
//   in-isolate counters are only a cheap first filter in front of D1. If D1
//   fails, nothing is sent (fail closed, like every other kit budget).
//   The summary of held-back alerts rides on the next minute's first message and
//   is kept in isolate memory (best effort).
// - Identical events (same kind and address) inside DEDUP_MS send once.
// - Secrets come from env bindings by name (docs/alerts.md) at call time.

import { loadKitLimits, type KitLimitsEnv } from "../kit/budgets";
import { forRequest } from "../kit/log";
import { parseAlertsConfig, type AlertsConfig } from "./config";
import { createDiscordChannel } from "./discord";
import { createEmailChannel, EMAIL_PROVIDERS } from "./email";
import { formatAlert } from "./format";
import { DEFAULT_TIMEOUT_MS } from "./http";
import { createMatrixChannel } from "./matrix";
import { createPushoverChannel } from "./pushover";
import {
  claimDedup,
  dedupKey,
  pruneAlertState,
  eventHash,
  MAX_WHO_CHARS,
  MINUTE_MS,
  refundQuota,
  refundWithAttemptBudget,
  releaseDedup,
  reserveQuota,
  siteKey,
  windowStart,
} from "./quota";
import { capMessage } from "./sanitize";
import type { AlertEvent, AlertMessage, Channel, ChannelId, FailureClass } from "./types";

/** Bindings the alerts read. SECRET ones are marked; set them in the secret manager, never in the repo. */
export interface AlertsEnv extends KitLimitsEnv {
  /** D1 binding that holds the alert quota and dedup tables (migration 0013). */
  DB: D1Database;
  /** The site host, used as the quota key. */
  SITE_HOST?: string;
  /** Plain variable: the alerts section of the site config as JSON. */
  ALERTS_CONFIG?: string;
  /** SECRET. https://discord.com/api/webhooks/<id>/<token>. */
  ALERT_DISCORD_WEBHOOK?: string;
  /**
   * SECRET. Matrix homeserver origin, https only. The homeserver and the access
   * token are ONE unit: whoever controls this name receives the token. It must
   * also be listed in alerts.matrix.allowed_hosts.
   */
  ALERT_MATRIX_SERVER?: string;
  /**
   * SECRET, at least 32 bytes. Keys the dedup hash (HMAC-SHA-256). Missing or too short: dedup is off
   * and counted (dedupDisabled); there is no built-in fallback key.
   */
  ALERT_DEDUP_KEY?: string;
  /** DEPRECATED plain variable, read only when ALERT_MATRIX_SERVER is unset. Same allowed_hosts rule. */
  ALERT_MATRIX_HOMESERVER?: string;
  /** Plain variable. Matrix room id. */
  ALERT_MATRIX_ROOM_ID?: string;
  /** SECRET. Access token of the account that posts. */
  ALERT_MATRIX_ACCESS_TOKEN?: string;
  /** Plain variable. Recipient of the email channel. */
  ALERT_EMAIL_TO?: string;
  /** Plain variable. Email provider name; unset or "none" disables email. */
  ALERT_EMAIL_PROVIDER?: string;
  /** SECRET. Pushover application API token (issue #642). */
  ALERT_PUSHOVER_TOKEN?: string;
  /** SECRET. Pushover user/group key (issue #642). */
  ALERT_PUSHOVER_USER?: string;
}

/** What THIS call delivered, per channel. `notice` is true when the per-minute slot sent a generic rate-limit notice instead of the event. */
export type NotifyReceipt = Array<{ channel: ChannelId; ok: boolean; notice?: boolean }>;

export interface DispatchDeps {
  /** Send only to these channels (a retry to the ones that have not taken a message yet). */
  only?: readonly ChannelId[];
  fetchFn?: typeof fetch;
  nowMs?: number;
  timeoutMs?: number;
}

export const WINDOW_MS = MINUTE_MS;
/** Daily units kept apart for the click-ceiling health signal (firing and cleared), outside DAILY_ALERT_BUDGET. */
export const CEILING_RESERVE = 2;
const CEILING_QUOTA_KEY = "ceiling";
/**
 * Daily refunds of the ceiling reserve after an event no channel took (#968). The reserve is spent on a
 * confirmed send, so a dead channel does not use it up before a working one can carry the signal.
 * The refund budget is counted in SEND ATTEMPTS, not events: a refund of an event that sent to N channels
 * takes N units of the "ceilfail" daily row (limit CEILING_FAIL_REFUNDS) and is refused if they do not all
 * fit. Refunded attempts total at most CEILING_FAIL_REFUNDS and the other events are the CEILING_RESERVE spent ones, so the outbound requests
 * for the signal are at most CEILING_RESERVE * N + CEILING_FAIL_REFUNDS a UTC day (N = configured channels):
 * 4 with one channel, 6 with two, 8 with three. Events may target different channel subsets, so the worst
 * case is cheap refunded events first (one attempt, one unit each) and full-width events after (N attempts
 * each, refund refused): with three channels 1 + 1 + 3 + 3 = 8.
 * The bounds are unchanged by the single-batch refund (all or nothing, so no unit leaks) and by the release of the
 * dedup claim (a retry is a new admitted event that takes a ceiling unit again). The refund is one query, so
 * with the cron's 8-query health slice it fits up to two channels; with three the batch finds no query left and
 * the unit stays spent (fail closed, never more sends).
 */
export const CEILING_FAIL_REFUNDS = 2;
const CEILING_FAIL_KEY = "ceilfail";
export const DEDUP_MS = 10 * 60_000;
const DEDUP_MAX_ENTRIES = 200;
/** Hard ceiling on the bytes of one outgoing message body. */
export const MAX_PAYLOAD_BYTES = 2000;

export interface ChannelStatus {
  sent: number;
  failed: Partial<Record<FailureClass, number>>;
  /** Held back by the per-minute limit. */
  suppressed: number;
}

export interface AlertStatus {
  channels: Partial<Record<ChannelId, ChannelStatus>>;
  /** Dropped as a repeat of a recent identical event. */
  deduped: number;
  /** Enabled in config but not fully configured (a missing or invalid binding). */
  unconfigured: number;
  /** Refused by the daily alert budget. */
  dailyRefused: number;
  /** Not sent because the shared quota state could not be used (fail closed). */
  quotaErrors: number;
  /** Events sent without dedup because ALERT_DEDUP_KEY is missing or too short. */
  dedupDisabled: number;
  /** Matrix homeserver read from the deprecated plain variable. */
  deprecatedHomeserver: number;
}

interface Window {
  minute: number; // floor(now / 60000)
  attempts: number; // cheap local filter only; D1 decides
  held: number; // held back in the current window
  carry: number; // held back in earlier windows, to report on the next message
}

export function buildChannels(
  env: AlertsEnv,
  enabled: ReadonlySet<ChannelId>,
  matrixAllowedHosts: readonly string[],
): { channels: Channel[]; unconfigured: number; deprecated: boolean } {
  const channels: Channel[] = [];
  let unconfigured = 0;
  let deprecated = false;
  const add = (id: ChannelId, ch: Channel | null): void => {
    if (!enabled.has(id)) return;
    if (ch === null) unconfigured++;
    else channels.push(ch);
  };
  add("discord", createDiscordChannel(env.ALERT_DISCORD_WEBHOOK));
  const secretServer = typeof env.ALERT_MATRIX_SERVER === "string" && env.ALERT_MATRIX_SERVER !== "";
  const server = secretServer ? env.ALERT_MATRIX_SERVER : env.ALERT_MATRIX_HOMESERVER;
  const mx = createMatrixChannel(server, env.ALERT_MATRIX_ROOM_ID, env.ALERT_MATRIX_ACCESS_TOKEN, matrixAllowedHosts);
  if (mx !== null && !secretServer && enabled.has("matrix")) deprecated = true;
  add("matrix", mx);
  const name = typeof env.ALERT_EMAIL_PROVIDER === "string" ? env.ALERT_EMAIL_PROVIDER : "none";
  const factory = Object.prototype.hasOwnProperty.call(EMAIL_PROVIDERS, name) ? EMAIL_PROVIDERS[name] : undefined;
  const provider = factory ? factory(env as unknown as Record<string, unknown>) : null;
  add("email", createEmailChannel(provider, env.ALERT_EMAIL_TO));
  add("pushover", createPushoverChannel(env.ALERT_PUSHOVER_TOKEN, env.ALERT_PUSHOVER_USER));
  return { channels, unconfigured, deprecated };
}

function bodyBytes(m: AlertMessage): number {
  return new TextEncoder().encode(JSON.stringify(m)).length;
}

function withinCap(message: AlertMessage): AlertMessage {
  let m = message;
  while (bodyBytes(m) > MAX_PAYLOAD_BYTES && m.text.length > 20) {
    m = { ...m, text: capMessage(m.text, Math.floor(m.text.length / 2)) };
  }
  return bodyBytes(m) > MAX_PAYLOAD_BYTES
    ? { subject: "Reach Around alert", text: "Reach Around: an alert was held back (too large)." }
    : m;
}

/** Per-field bound for the inquiry identity; the form's longest field is 800 characters. */
const INQUIRY_FIELD_CHARS = 1000;

export function createDispatcher() {
  const windows = new Map<ChannelId, Window>();
  const seen = new Map<string, number>();
  const status: AlertStatus = {
    channels: {},
    deduped: 0,
    unconfigured: 0,
    dailyRefused: 0,
    quotaErrors: 0,
    dedupDisabled: 0,
    deprecatedHomeserver: 0,
  };

  const chStatus = (id: ChannelId): ChannelStatus => (status.channels[id] ??= { sent: 0, failed: {}, suppressed: 0 });

  function who(event: AlertEvent): string {
    // A health event is identified by its closed condition and state words only.
    if (event.kind === "analytics_health") return `${String(event.condition)}:${String(event.state)}`.slice(0, MAX_WHO_CHARS);
    // An inquiry repeats when the same answers are sent again inside the window (a double submit);
    // a second, different inquiry from the same person is a new event.
    if (event.kind === "inquiry_received") {
      // Every field takes part, each length-prefixed and bounded on its own, so a long field cannot push a
      // later one out of the identity and a delimiter inside one field cannot blur two inquiries together.
      return [event.email ?? "", event.name, event.brand, event.budget, event.details]
        .map((f) => {
          const s = String(f).slice(0, INQUIRY_FIELD_CHARS);
          return `${s.length}:${s}`;
        })
        .join("");
    }
    if (event.kind === "quote_requested") {
      return String(event.ref).slice(0, MAX_WHO_CHARS);
    }
    return event.kind !== "gate_failed_repeatedly" && typeof event.email === "string"
      ? event.email.slice(0, MAX_WHO_CHARS)
      : "";
  }

  /** First filter only: a repeat already admitted by THIS isolate. Read-only; recorded after admission. */
  function localSeen(key: string, now: number): boolean {
    for (const [k, t] of seen) if (now - t >= DEDUP_MS || now < t) seen.delete(k);
    return seen.has(key);
  }

  function localForget(key: string): void {
    seen.delete(key);
  }

  function localRecord(key: string, now: number): void {
    if (seen.size < DEDUP_MAX_ENTRIES) seen.set(key, now);
  }

  function localWindow(id: ChannelId, now: number): Window {
    const minute = Math.floor(now / MINUTE_MS);
    let w = windows.get(id);
    if (w === undefined || w.minute !== minute) {
      w = { minute, attempts: 0, held: 0, carry: (w?.held ?? 0) + (w?.carry ?? 0) };
      windows.set(id, w);
    }
    return w;
  }

  async function notify(env: AlertsEnv, event: AlertEvent, deps: DispatchDeps = {}): Promise<NotifyReceipt> {
    const receipt: NotifyReceipt = [];
    const log = forRequest();
    try {
      const cfg = parseAlertsConfig(env?.ALERTS_CONFIG);
      if (cfg === null || typeof event !== "object" || event === null || !cfg.events.has(event.kind)) return receipt;
      const now = deps.nowMs ?? Date.now();
      const site = siteKey(env.SITE_HOST);

      // 1. Usable destinations first. An event with none is charged to nothing.
      const built = buildChannels(env, cfg.channels, cfg.matrixAllowedHosts);
      const { unconfigured, deprecated } = built;
      const channels = deps.only === undefined ? built.channels : built.channels.filter((c) => deps.only!.includes(c.id));
      status.unconfigured += unconfigured;
      if (channels.length === 0) return receipt;
      if (deprecated) status.deprecatedHomeserver++;

      // 2. Identity of the event (keyed; without the secret dedup is off and counted).
      const key = dedupKey(env.ALERT_DEDUP_KEY);
      let hash: string | null = null;
      if (key === null) status.dedupDisabled++;
      else {
        hash = await eventHash(key, site, event.kind, who(event));
        if (localSeen(hash, now)) {
          status.deduped++;
          return receipt;
        }
      }

      // 3. This isolate's cheap per-channel filter (read-only here).
      const limit = cfg.maxPerMinute;
      const candidates = channels.filter((ch) => {
        const w = localWindow(ch.id, now);
        if (w.attempts < limit) return true;
        w.held++;
        chStatus(ch.id).suppressed++;
        log.log("alert", "throttled", "route_budget");
        return false;
      });
      if (candidates.length === 0) return receipt;

      // 4. Shared admission: dedup claim, a minute slot per channel, then ONE daily unit for the event.
      // Every step that fails or refuses gives back what was taken, so a refused or failed event costs nothing.
      const minute = windowStart("minute", now);
      const day = windowStart("day", now);
      let claimed = false;
      let dailyTaken = false;
      let dailyKey = "all";
      const granted: Array<{ ch: Channel; count: number }> = [];
      const undo = async (): Promise<void> => {
        for (const g of granted) await refundQuota(env.DB, site, g.ch.id, "minute", minute).catch(() => undefined);
        if (dailyTaken) await refundQuota(env.DB, site, dailyKey, "day", day).catch(() => undefined);
        if (claimed && hash !== null) await releaseDedup(env.DB, site, hash).catch(() => undefined);
      };
      let errored = false;
      try {
        const dailyBudget = loadKitLimits(env).dailyAlertBudget;
        // Housekeeping runs exactly once per admitted event, so the row caps never fill with expired rows:
        // claimDedup does it in its own batch when dedup is configured, and we do it here when it is not.
        if (hash !== null) {
          if (!(await claimDedup(env.DB, site, hash, now, DEDUP_MS))) {
            status.deduped++;
            return receipt;
          }
          claimed = true;
        } else {
          await pruneAlertState(env.DB, now);
        }
        await Promise.all(
          candidates.map(async (ch) => {
            try {
              const count = await reserveQuota(env.DB, site, ch.id, "minute", minute, limit);
              if (count === null) {
                localWindow(ch.id, now).held++;
                chStatus(ch.id).suppressed++;
                log.log("alert", "throttled", "route_budget");
              } else granted.push({ ch, count });
            } catch {
              errored = true;
            }
          }),
        );
        if (granted.length === 0) {
          if (errored) status.quotaErrors++;
          await undo();
          return receipt;
        }
        // The click-ceiling health signal has its own small daily quota ("ceiling", CEILING_RESERVE units),
        // so the general budget cannot suppress it; the per-minute and per-channel limits above still apply.
        // An owner who set the general budget to 0 switched alerts off, and that still holds.
        const reserved = event.kind === "analytics_health" && event.condition === "click_ceiling_reached";
        dailyKey = reserved ? CEILING_QUOTA_KEY : "all";
        const dailyLimit = reserved ? (dailyBudget === 0 ? 0 : CEILING_RESERVE) : dailyBudget;
        if ((await reserveQuota(env.DB, site, dailyKey, "day", day, dailyLimit)) === null) {
          status.dailyRefused++;
          log.log("alert", "over_budget", "route_budget");
          await undo();
          return receipt;
        }
        dailyTaken = true;
      } catch {
        status.quotaErrors++;
        log.log("alert", "failed", "other");
        await undo();
        return receipt;
      }
      if (hash !== null) localRecord(hash, now);

      // 5. Send. Each granted channel is independent.
      let delivered = false;
      await Promise.all(
        granted.map(async ({ ch, count }) => {
          const sendDeps = { fetchFn: deps.fetchFn ?? fetch, timeoutMs: deps.timeoutMs ?? DEFAULT_TIMEOUT_MS };
          try {
            const w = localWindow(ch.id, now);
            w.attempts++;
            // The last slot of the minute carries the held-back notice instead of the event (limit 1: the event).
            const notice = limit > 1 && count >= limit;
            const base = formatAlert(event, cfg.visitorEmail, ch.textMode);
            let summary = "";
            if (!notice && w.carry > 0) {
              summary = ` (${w.carry} earlier alert${w.carry === 1 ? " was" : "s were"} held back by the rate limit.)`;
              w.carry = 0;
            }
            if (notice) {
              w.held++;
              chStatus(ch.id).suppressed++;
            }
            const message = withinCap(
              notice
                ? {
                    subject: base.subject,
                    text: "Reach Around: more alerts are arriving than the per-minute limit; further ones are held back and counted.",
                  }
                : { subject: base.subject, text: base.text + summary },
            );
            const res = await ch.send(message, sendDeps);
            const s = chStatus(ch.id);
            receipt.push(notice ? { channel: ch.id, ok: res.ok, notice: true } : { channel: ch.id, ok: res.ok });
            if (res.ok) {
              delivered = true;
              s.sent++;
              log.log("alert", "ok");
            } else {
              s.failed[res.failure] = (s.failed[res.failure] ?? 0) + 1;
              log.log("alert", "failed", "provider");
            }
          } catch {
            const s = chStatus(ch.id);
            s.failed.network = (s.failed.network ?? 0) + 1;
            log.log("alert", "failed", "other");
          }
        }),
      );
      // The ceiling reserve is spent only by a confirmed send: when no channel took the event, give the
      // daily unit back, paid for from a daily budget of CEILING_FAIL_REFUNDS send attempts (one unit per
      // channel attempt this event made). The refund, the budget units and the release of the event's dedup
      // claim (so the same failed event can be retried next tick) are ONE batch, which is also one query
      // against the cron's metered slice. Any state error, or the batch not fitting the slice, leaves the unit
      // spent and the claim in place (fail closed). A retry is a new admitted event that takes a ceiling or
      // a budget unit again, so releasing the claim cannot raise the daily bound.
      if (!delivered && dailyKey === CEILING_QUOTA_KEY) {
        try {
          const granted_ = await refundWithAttemptBudget(env.DB, site, CEILING_QUOTA_KEY, CEILING_FAIL_KEY, day, granted.length, CEILING_FAIL_REFUNDS, hash);
          if (granted_ && hash !== null) localForget(hash);
        } catch {
          // The unit stays spent.
        }
      }
    } catch {
      log.log("alert", "failed", "other");
    }
    return receipt;
  }

  return {
    notify,
    /** A copy of the counters. Counts only. */
    status: (): AlertStatus => JSON.parse(JSON.stringify(status)) as AlertStatus,
  };
}

const shared = createDispatcher();

/** Send an owner alert now (await it in tests). Never throws. */
export const notifyOwner = shared.notify;
export const alertStatus = shared.status;

/**
 * Fire and forget: the visitor's response never waits for, or learns about,
 * an alert. Without an execution context nothing is sent (an un-awaited
 * promise can be cut off when the response returns).
 */
export function scheduleAlert(
  env: AlertsEnv,
  ctx: { waitUntil(p: Promise<unknown>): void } | undefined,
  event: AlertEvent,
  deps: DispatchDeps = {},
): void {
  try {
    if (ctx === undefined || typeof ctx.waitUntil !== "function") return;
    ctx.waitUntil(shared.notify(env, event, deps));
  } catch {
    // An alert must never fail the request.
  }
}
