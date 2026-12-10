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
const env = (mode: string) => makeEnv({ BEACON_MODE: mode, BEACON_HMAC_KEY: "k".repeat(32) });

it("production refuses enforce and sets the setup flag", async () => {
  await handleView(beacon(), env("enforce"), NOW);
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

it("keeps the seam out of the entry point and enforce unavailable", () => {
  expect(indexSource).not.toContain("handleViewForTest");
  expect(modeSource).toMatch(/export const ENFORCE_AVAILABLE\s*=\s*false\s*;/);
});

it("uses the availability override only for enforce", () => {
  expect(parseBeaconMode("enforce", false)).toBeNull();
  expect(parseBeaconMode("enforce", true)).toBe("enforce");
  expect(parseBeaconMode("observe", false)).toBe("observe");
  expect(parseBeaconMode("off", false)).toBe("off");
  expect(parseBeaconMode("enforce")).toBeNull();
  expect(parseBeaconMode(undefined)).toBe("off");
  expect(parseBeaconMode("observe")).toBe("observe");
});
