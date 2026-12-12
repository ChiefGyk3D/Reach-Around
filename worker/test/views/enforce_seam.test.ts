// SPDX-License-Identifier: Apache-2.0
import { beforeEach, expect, it } from "vitest";
import { parseBeaconMode } from "../../src/beaconmode";
import { handleView, handleViewForTest } from "../../src/view";
import indexSource from "../../src/index.ts?raw";
import modeSource from "../../src/beaconmode.ts?raw";
import { DB, NOW, beacon, clearAll, makeEnv } from "./helpers";

beforeEach(async () => {
  await clearAll();
  await DB.prepare("DELETE FROM counters").run();
});

const count = async (key: string) => (await DB.prepare("SELECT count FROM counters WHERE key = ?1 AND day = ?2")
  .bind(key, new Date(NOW).toISOString().slice(0, 10)).first<{ count: number }>())?.count ?? 0;
const events = async () => (await DB.prepare("SELECT COUNT(*) AS n FROM view_events").first<{ n: number }>())!.n;
// Enforce also needs the pow bot check and its key (beaconSetup); observe and off do not.
const env = (mode: string) => makeEnv({ BEACON_MODE: mode, BEACON_HMAC_KEY: "k".repeat(32), ...(mode === "enforce" ? { BEACON_BOT_CHECK: "pow", BEACON_POW_HMAC_KEY: "p".repeat(32) } : {}) });

it("production accepts enforce: the view is recorded and the setup flag stays clear", async () => {
  await handleView(beacon(), env("enforce"), NOW);
  expect(await events()).toBe(1);
  expect(await count("pvl-u-links")).toBe(1);
  expect(await count("cs-bad")).toBe(0);
});

it.each([[undefined], ["none"], ["turnstile"]])("enforce with bot check %s records no view and sets the setup flag", async (bot) => {
  await handleView(beacon(), makeEnv({ BEACON_MODE: "enforce", BEACON_HMAC_KEY: "k".repeat(32), BEACON_POW_HMAC_KEY: "p".repeat(32), ...(bot ? { BEACON_BOT_CHECK: bot } : {}) }), NOW);
  expect(await events()).toBe(0);
  expect(await count("pvl-v-links")).toBe(0);
  expect(await count("cs-bad")).toBe(1);
});

it.each(["pow", "both"])("enforce with %s and no usable BEACON_POW_HMAC_KEY records no view and sets the setup flag", async (bot) => {
  await handleView(beacon(), makeEnv({ BEACON_MODE: "enforce", BEACON_HMAC_KEY: "k".repeat(32), BEACON_BOT_CHECK: bot }), NOW);
  expect(await events()).toBe(0);
  expect(await count("pvl-v-links")).toBe(0);
  expect(await count("cs-bad")).toBe(1);
});

it("enforce with pow and a usable BEACON_POW_HMAC_KEY records the view", async () => {
  await handleView(beacon(), makeEnv({ BEACON_MODE: "enforce", BEACON_HMAC_KEY: "k".repeat(32), BEACON_BOT_CHECK: "pow", BEACON_POW_HMAC_KEY: "p".repeat(32) }), NOW);
  expect(await events()).toBe(1);
  expect(await count("cs-bad")).toBe(0);
});

it("production still refuses a near-miss of the enforce word and sets the setup flag", async () => {
  await handleView(beacon(), env("enforced"), NOW);
  expect(await events()).toBe(0);
  expect(await count("pvl-u-links")).toBe(0);
  expect(await count("cs-bad")).toBe(1);
});

it("the seam accepts enforce and records the same view and lane as observe", async () => {
  await handleView(beacon(), env("observe"), NOW);
  expect(await events()).toBe(1);
  expect(await count("pvl-u-links")).toBe(1);
  await clearAll();
  await DB.prepare("DELETE FROM counters").run();
  await handleViewForTest(beacon(), env("enforce"), NOW, 1000, { enforce: true });
  expect(await events()).toBe(1);
  expect(await count("pvl-u-links")).toBe(1);
  expect(await count("cs-bad")).toBe(0);
});

it("keeps the seam out of the entry point and enforce selectable", () => {
  expect(indexSource).not.toContain("handleViewForTest");
  expect(modeSource).toMatch(/export const ENFORCE_AVAILABLE\s*=\s*true\s*;/);
});

it("uses the availability override only for enforce", () => {
  expect(parseBeaconMode("enforce", false)).toBeNull();
  expect(parseBeaconMode("enforce", true)).toBe("enforce");
  expect(parseBeaconMode("observe", false)).toBe("observe");
  expect(parseBeaconMode("off", false)).toBe("off");
  expect(parseBeaconMode("enforce")).toBe("enforce");
  expect(parseBeaconMode(undefined)).toBe("off");
  expect(parseBeaconMode("observe")).toBe("observe");
});
