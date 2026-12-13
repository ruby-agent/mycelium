#!/usr/bin/env node
import { McplConnection } from '@animalabs/mcpl-core';
import { MyceliumConnector, optionsFromEnv } from './connector.js';

async function main(): Promise<void> {
  if (!process.argv.includes('--stdio')) { console.error('Usage: mycelium-mcpl --stdio  (env: MYCELIUM_URL, MYCELIUM_KEY or MYCELIUM_TOKEN, MYCELIUM_AGENT_NAME (default <project>-claude), MYCELIUM_CURSOR_FILE)'); process.exit(1); }
  const opts = optionsFromEnv();
  if (!opts.token && !opts.agent) { console.error('[mycelium-mcpl] set MYCELIUM_AGENT_NAME (local server / with MYCELIUM_KEY) or a legacy MYCELIUM_TOKEN'); process.exit(1); }
  console.error(`[mycelium-mcpl] starting on stdio; server=${opts.url}; mailbox=${opts.agent ?? '(legacy token)'}`);
  const conn = McplConnection.fromStreams(process.stdin, process.stdout);
  await new MyceliumConnector(opts).serve(conn);
  process.exit(0);
}
main().catch((e) => { console.error('[mycelium-mcpl] fatal:', e); process.exit(1); });
