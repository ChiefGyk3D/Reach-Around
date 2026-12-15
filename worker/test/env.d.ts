// SPDX-License-Identifier: Apache-2.0
import type { D1Migration } from "@cloudflare/vitest-plugin";

declare global {
  namespace Cloudflare {
    interface Env {
      PUB: KVNamespace;
      KIT: KVNamespace;
      LIVE_KV: KVNamespace;
      DB: D1Database;
      LEADS_DB: D1Database;
      SITE_HOST: string;
      LINK_IDS: string;
      DESTINATION_KINDS: string;
      TEST_MIGRATIONS: D1Migration[];
      TEST_LEADS_MIGRATIONS: D1Migration[];
    }
  }
}

export {};
