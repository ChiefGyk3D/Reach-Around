import { killSwitch } from "./sites";
import { anonCountsMode, purgeAnonymous } from "./anonymous";
import { withCounterLedger, type CounterBinding } from "./doledger";
// SPDX-License-Identifier: Apache-2.0
import { handleMint, MINT_ROUTE, POW_ROUTE, type MintEnv } from "./beacon";
import { QueryMeter, meteredDb, queryBudget } from "./d1budget";
import { handleClick, MAX_URL_LENGTH, type Env as ClickEnv } from "./click";
import { HEALTH_MIN_BUDGET, HEALTH_QUERIES, runHealth, type HealthEnv } from "./health";
import { handleLive, LIVE_CRON, LIVE_ROUTE, runLivePoller, type LiveEnv } from "./live";
import { isLeadsDb } from "./kit/env";
import { handleGate, isGateRoute, type GateEnv } from "./kit/gate";
import { handleInquiry, isInquiryRoute, type InquiryEnv } from "./kit/inquiry";
import { handleQuote, isQuoteRoute, type QuoteEnv } from "./kit/quote";
import { QUOTE_PURGE_QUERIES, purgeExpiredQuotes } from "./kit/quotestore";
import { LEAD_PURGE_QUERIES, purgeExpiredLeads } from "./kit/leadretention";
import { LeadsSeparationError, SEPARATION_QUERIES } from "./kit/separation";
import { CLAIM_PURGE_MAX_QUERIES, TOKEN_CLAIM_PURGE_MAX_QUERIES, purgeOldClaims, purgeOldCounters, purgeOldTokenClaims } from "./kit/limits";
import { logEvent } from "./kit/log";
import { rollupClickFunnel } from "./clickfunnel";
import { loadSites } from "./sites";
import { handlePublic, PUBLIC_KIT_KEY, PUBLIC_KIT_ROUTE, STATS_PREFIX, statsKey, statsPolicy, type PublicEnv } from "./public";
import { renderStats } from "./stats";
import { runSnapshotsCron } from "./snapshotcron";
import { handleIngest, ingestKind, type SnapshotsEnv } from "./snapshots";
import { purgeOldEvents } from "./retention";
import { handleView, VIEW_PREFIX, type ViewEnv } from "./view";
import { purgeViews } from "./viewretention";
import { rollupClosedDays } from "./viewrollup";

export type { Env } from "./click";
export type { ViewEnv } from "./view";
// The hot counter object class. Declared here so the runtime can bind it; the binding itself is only a
// commented template in wrangler.toml (issue #1216, gate G3 is the owner's). Inert unless DO_COUNTERS is on.
export { CounterLedgerDO } from "./counter_do";

/** Everything the deployed Worker is bound to: the click route's plus the view route's. */
type WorkerEnv = ClickEnv & PublicEnv & { STATS_KILL?: string; MIN_CELL?: string; UTM_ALLOWLIST?: string; DO_COUNTERS?: string; COUNTER_DO?: CounterBinding } &
  Omit<ViewEnv, "DB" | "SITES" | "SITE_HOST" | "PAGE_IDS" | "LINK_IDS"> &
  LiveEnv &
  SnapshotsEnv &
  Partial<Pick<InquiryEnv, "INQUIRY_LIMITER" | "TOKEN_HMAC_KEY" | "TOKEN_HMAC_KEY_PREVIOUS" | "KIT_KILL" | "ALERTS_CONFIG">> &
  Partial<Pick<GateEnv, "KIT" | "LEADS_DB" | "GATE_LIMITER" | "TURNSTILE_SECRET" | "TOKEN_TTL_SECONDS">>;

type FetchEnv = WorkerEnv &
  Partial<Pick<QuoteEnv, "QUOTE_LIMITER" | "SPONSOR_PRICE_TABLE" | "QUOTE_ADMIN_TOKEN" | "QUOTE_RETENTION_DAYS">>;

/** D1 queries the kit counter purge takes from the invocation's meter. */
const COUNTER_PURGE_QUERIES = 1;

/**
 * The smallest QUERY_BUDGET that guarantees the lead purge its query (see scheduled()): the 8 queries one
 * rollup day needs, the purge's own query, and the separation proof's worst case (issue #772).
 */
export const LEAD_FIRST_MIN_BUDGET = 8 + LEAD_PURGE_QUERIES + SEPARATION_QUERIES;
export const QUOTE_FIRST_MIN_BUDGET = LEAD_FIRST_MIN_BUDGET + QUOTE_PURGE_QUERIES;
export const TOKEN_CLAIM_FIRST_MIN_BUDGET = LEAD_FIRST_MIN_BUDGET + TOKEN_CLAIM_PURGE_MAX_QUERIES;

function isViewRoute(request: Request): boolean {
  // Same length guard as the click route: an oversize URL is never parsed here.
  if (request.url.length > MAX_URL_LENGTH) return false;
  try {
    return new URL(request.url).pathname.startsWith(VIEW_PREFIX);
  } catch {
    return false;
  }
}

function isMintRoute(request: Request): boolean {
  if (request.url.length > MAX_URL_LENGTH) return false;
  try {
    return new URL(request.url).pathname === MINT_ROUTE || new URL(request.url).pathname === POW_ROUTE;
  } catch {
    return false;
  }
}

function isKitInquiryRoute(request: Request): boolean {
  // No analytics URL cap here, same as the gate: the inquiry handler ignores the query, and an oversize
  // URL must still reach its origin, cookie and method checks, not fall through to the click route's 204.
  try {
    return isInquiryRoute(new URL(request.url).pathname);
  } catch {
    return false;
  }
}

function isKitQuoteRoute(request: Request): boolean {
  try {
    return isQuoteRoute(new URL(request.url).pathname);
  } catch {
    return false;
  }
}

function isKitGateRoute(request: Request): boolean {
  // No analytics URL cap here: the gate ignores the query, and an oversize URL must still reach its
  // origin and cookie checks and get its fixed redirect, not fall through to the click route's 204.
  try {
    return isGateRoute(new URL(request.url).pathname);
  } catch {
    return false;
  }
}

function isLiveRoute(request: Request): boolean {
  // Exact path only (no trailing slash, no prefix). The query string is
  // ignored by the handler. Oversize URLs are never parsed here.
  if (request.url.length > MAX_URL_LENGTH) return false;
  try {
    return new URL(request.url).pathname === LIVE_ROUTE;
  } catch {
    return false;
  }
}

export default {
  /**
   * The click handler supplies the empty 204 fallback. Public JSON reads
   * get a fresh object containing only the public namespace.
   */
  async fetch(request: Request, workerEnv: FetchEnv, ctx?: ExecutionContext): Promise<Response> {
    // Collector snapshot ingest (issue #1219): inert unless SNAPSHOTS_INGEST_ENABLED is exactly "1".
    const ingest = ingestKind(request);
    if (ingest) return handleIngest(request, workerEnv, ingest, Date.now());
    // DO_COUNTERS off (the default): the same env, so every handler keeps the D1 ledger. On: the counter
    // ledger, or a ledger that refuses everything when the binding is missing. Invalid: refuses everything.
    const env = withCounterLedger(workerEnv);
    if (request.url.length <= MAX_URL_LENGTH && (env.STATS_KILL ?? "1") === "0" && env.PUB) {
      const path = new URL(request.url).pathname;
      if (path === PUBLIC_KIT_ROUTE || path.startsWith(STATS_PREFIX)) {
        if (request.method !== "GET") return new Response(null, { status: 204 });
        if (path === PUBLIC_KIT_ROUTE) return handlePublic({ PUB: env.PUB }, PUBLIC_KIT_KEY);
        const site = loadSites(env).sites.find(s => s.id === path.slice(STATS_PREFIX.length));
        if (!site) return new Response(null, { status: 204 });
        const { digest } = await statsPolicy(site, env.MIN_CELL, env.UTM_ALLOWLIST);
        return handlePublic({ PUB: env.PUB }, statsKey(site.id), digest);
      }
    }
    if (isLiveRoute(request)) return handleLive(request, env);
    if (isViewRoute(request)) return handleView(request, env);
    if (isMintRoute(request)) return handleMint(request, env as unknown as MintEnv);
    if (isKitGateRoute(request)) return handleGate(request, env as unknown as GateEnv, ctx === undefined ? {} : { ctx });
    if (isKitInquiryRoute(request)) return handleInquiry(request, env as unknown as InquiryEnv);
    if (isKitQuoteRoute(request)) return handleQuote(request, env as unknown as QuoteEnv);
    return handleClick(request, env);
  },

  /**
   * The 2-minute live cron (LIVE_CRON) runs ONLY the live poller. Any other
   * trigger runs the hourly jobs below exactly as before.
   *
   * Hourly cron, in this order: lead purge (its query and the separation proof guaranteed at QUERY_BUDGET 12
   * or more; last under 12), token purge at 15 or more, click purge, page-view purge, page-view rollup. The purges come BEFORE the rollup so a rollup that fails, runs out
   * of CPU or is cut off can never block retention (the purge only deletes
   * days that are already rolled, plus rows past the hard ceiling). Each step
   * is isolated: one failing never stops the others, and nothing here throws.
   */
  async scheduled(
    controller: ScheduledController,
    env: ClickEnv & PublicEnv &
      LiveEnv &
      HealthEnv & import("./aewriter").HourlyEnv & {
      RAW_KEEP_DAYS?: string;
      GEO_LEVEL?: string;
      TOP_SOURCES?: string;
      MIN_CELL?: string;
      ROLLUP_GRACE_HOURS?: string;
      QUERY_BUDGET?: string;
      ROLLUP_MAX_ROWS_PER_DAY?: string;
      UTM_ALLOWLIST?: string;
      LEAD_RETENTION_DAYS?: string;
      QUOTE_RETENTION_DAYS?: string;
      /** The leads database (issue #772); optional here because the hourly job must still run without it. */
      LEADS_DB?: D1Database;
      SCHEDULED_KILL?: string;
    } & SnapshotsEnv,
    ctx: ExecutionContext,
  ): Promise<void> {
    // Maintenance switch (SCHEDULED_KILL): "1" or "true" (any case) makes every scheduled run return at
    // once, before any D1 read or write and before the Live poller. Read on every run, never cached, so a
    // deploy takes effect for the next trigger. Unset, empty, "0" or "false" leaves the jobs on; any other
    // non-empty value fails closed and turns them off. docs/cutover-runbook.md sets it with the other two
    // switches while migrations run.
    if (killSwitch(env.SCHEDULED_KILL)) return; // CONTROL:scheduled-kill
    if (controller.cron === LIVE_CRON) {
      ctx.waitUntil(runLivePoller(env, Date.now()));
      return;
    }
    ctx.waitUntil(
      (async () => {
        const now = Date.now();
        // One meter for the whole invocation (Free allows 50 D1 queries, a
        // batch counts as one). The purge is held to half of it; the rollup
        // takes what is left.
        const budget = queryBudget(env.QUERY_BUDGET);
        const meter = new QueryMeter(budget);
        const whole = meteredDb(env.DB, meter);
        const purgeDb = meteredDb(env.DB, meter.slice(Math.floor(budget / 2)));
        // Lead retention (issue #265). GUARANTEE: at QUERY_BUDGET 12 (LEAD_FIRST_MIN_BUDGET) or more it
        // runs FIRST and takes exactly one bounded, metered D1 query
        // (LEAD_PURGE_QUERIES) before any other job can spend the meter, so a
        // busy purge or rollup can never starve it; the rollup gets the budget
        // minus one. WHICH ONE WINS BELOW 9: the smallest budget in which one
        // rollup day still completes is 8 (worker/test/views/rollup_budget.test.ts),
        // so under 12 the rollup keeps its queries and the lead purge runs last,
        // on whatever is left, with no guarantee (it also needs SEPARATION_QUERIES for the proof in
        // separation.ts, uncached; short of them it logs over_budget and purges nothing). Keep QUERY_BUDGET at 12 or more
        // (default 40); docs/deploy.md says so.
        const leadsFirst = budget >= LEAD_FIRST_MIN_BUDGET;
        let leadsSeparationProven = false;
        const purgeLeads = async (): Promise<void> => {
          // Leads are in their own database (issue #772). Unbound, or the same object as DB, there is
          // nothing safe to purge: skip with one closed line. Never fall back to the analytics database.
          if (!isLeadsDb(env.LEADS_DB, env.DB)) {
            logEvent("purge", "closed", "binding");
            return;
          }
          try {
            const leadDb = meteredDb(env.LEADS_DB, meter.slice(LEAD_PURGE_QUERIES));
            await purgeExpiredLeads({ DB: env.DB, LEADS_DB: leadDb, LEAD_RETENTION_DAYS: env.LEAD_RETENTION_DAYS }, now, {
              separationMeter: meter.slice(SEPARATION_QUERIES),
              onSeparationProven: () => {
                leadsSeparationProven = true;
              },
            });
          } catch (e) {
            // Separation not proven (same database, wrong identity, lead rows left in analytics): closed.
            if (e instanceof LeadsSeparationError) logEvent("purge", "closed", "binding");
            else logEvent("purge", "failed", "other");
          }
        };
        const quotesFirst = budget >= QUOTE_FIRST_MIN_BUDGET;
        const purgeQuotes = async (): Promise<void> => {
          const quoteNeeded = QUOTE_PURGE_QUERIES + (leadsSeparationProven ? 0 : SEPARATION_QUERIES);
          if (!isLeadsDb(env.LEADS_DB, env.DB) || meter.remaining() < quoteNeeded) return;
          try {
            const quoteDb = meteredDb(env.LEADS_DB, meter.slice(QUOTE_PURGE_QUERIES));
            await purgeExpiredQuotes(
              { DB: env.DB, LEADS_DB: quoteDb, QUOTE_RETENTION_DAYS: env.QUOTE_RETENTION_DAYS },
              now,
              leadsSeparationProven
                ? { separationAlreadyProven: true }
                : { separationMeter: meter.slice(SEPARATION_QUERIES) },
            );
          } catch (e) {
            if (e instanceof LeadsSeparationError) logEvent("purge", "closed", "binding");
            else logEvent("purge", "failed", "other");
          }
        };
        const claimsFirst = budget >= TOKEN_CLAIM_FIRST_MIN_BUDGET;
        const purgeTokens = async (queries: number): Promise<void> => {
          try {
            await purgeOldTokenClaims(meteredDb(env.DB, meter.slice(queries)), now, undefined, queries);
          } catch {
            logEvent("purge", "failed", "other");
          }
        };
        if (leadsFirst) await purgeLeads();
        // At QUOTE_FIRST_MIN_BUDGET (13) or more, reserve the quote purge before variable-cost jobs.
        if (quotesFirst) await purgeQuotes();
        // At 15 or more, reserve the full token purge before variable-cost jobs.
        if (claimsFirst) await purgeTokens(TOKEN_CLAIM_PURGE_MAX_QUERIES);
        // Collection coverage and analytics health alerts (issues #401, #402): two metered queries when
        // idle, a slice of HEALTH_QUERIES at most, skipped under HEALTH_MIN_BUDGET. Runs before the
        // purges and the rollup so a long backlog cannot starve it, and never throws.
        if (budget >= HEALTH_MIN_BUDGET) {
          try {
            await runHealth(env, meteredDb(env.DB, meter.slice(HEALTH_QUERIES)), now);
          } catch {
            logEvent("log", "failed", "other");
          }
        }
        try {
          await purgeOldEvents({ ...env, DB: whole }, now);
        } catch {
          // Next run retries; nothing request-derived to report.
        }
        const anonMode = anonCountsMode(env);
        try {
          if (anonMode === "on" || anonMode === "cleanup") await purgeAnonymous(whole, now);
        } catch {
          // Next run retries.
        }
        try {
          await purgeViews({ ...env, DB: purgeDb }, now);
        } catch {
          // Same.
        }
        try {
          await rollupClosedDays({ ...env, DB: whole }, now);
        } catch {
          // The heartbeat in view_meta records the failure class.
        }
        try {
          await rollupClickFunnel({ DB: whole, sites: loadSites(env).sites.map((x) => x.id) }, now);
        } catch {
          // Next run retries; every step is a predicate on age.
        }
        if (!leadsFirst) await purgeLeads();
        if (!quotesFirst) await purgeQuotes();
        // Reserve the generic counter purge's query first. The separate jt purge uses only the spare
        // capacity after the rollup and lead purge; starvation only grows storage.
        const claimQueries = Math.min(CLAIM_PURGE_MAX_QUERIES, meter.remaining() - COUNTER_PURGE_QUERIES);
        if (claimQueries >= 1) {
          try {
            await purgeOldClaims(meteredDb(env.DB, meter.slice(claimQueries)), now, undefined, claimQueries);
          } catch {
            logEvent("purge", "failed", "other");
          }
        }
        if (!claimsFirst) {
          const spare = Math.min(TOKEN_CLAIM_PURGE_MAX_QUERIES, meter.remaining() - COUNTER_PURGE_QUERIES);
          if (spare >= 1) await purgeTokens(spare);
        }
        // Kit counters (route budgets and the single-use token claims): rows older than two UTC days,
        // at most COUNTER_PURGE_BATCH per run, one metered query. It runs last, on what the meter has
        // left, so it can never take a query from the rollup or the lead purge; a backlog continues
        // on the next hourly run.
        try {
          await purgeOldCounters(meteredDb(env.DB, meter.slice(COUNTER_PURGE_QUERIES)), now);
        } catch {
          logEvent("purge", "failed", "other");
        }
        if (controller.cron === "5 * * * *" && env.AE_EVENTS !== "0" && env.AE_EVENTS_DATASET) {
          try {
            const { writeHourlyEvents } = await import("./aewriter");
            await writeHourlyEvents({ ...env, DB: whole }, now);
          } catch {
            logEvent("log", "failed", "other");
          }
        }
        // Public rendering gets only the remaining budget, after all retention.
        if (env.PUB) {
          try {
            await renderStats({
              ...env, DB: whole,
              LEADS_DB: env.LEADS_DB && meteredDb(env.LEADS_DB, meter),
            }, now);
          } catch {
            // Preserve the prior value and its as_of. Retry next hour.
            logEvent("stats", "failed", "other");
          }
        }
        // Collector snapshots (issue #1219): owner and YouTube retention, then the public JSON. These
        // read only the snapshot databases, which are unbound unless the owner adds them (gate G6).
        try {
          await runSnapshotsCron(env, now, meter);
        } catch {
          logEvent("stats", "failed", "other");
        }
      })(),
    );
  },
};
