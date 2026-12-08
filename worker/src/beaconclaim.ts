// SPDX-License-Identifier: Apache-2.0
import { claimOnce } from "./kit/limits";

/** Claim a beacon token and reserve one budget unit atomically. */
export async function claimBeaconToken(db: D1Database, jti: string, iat: number, budgetKey: string, bucket: string, cap: number): Promise<boolean> {
  try {
    return await claimOnce(db, jti, iat, budgetKey, bucket, cap, "jt-");
  } catch {
    return false;
  }
}
