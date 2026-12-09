import { decide, tick } from "./src/index.js";
const now = Date.parse("2026-12-08T21:30:00Z");
const run = (status, at) => ({ status, created_at: at, id: 1 });
const sent = [{ name: "all-sent", conclusion: "success" }], skipped = [{ name: "all-sent", conclusion: "skipped" }];
const cases = [
  ["no runs yet", decide(undefined, [], now), "dispatch"],
  ["check in progress", decide(run("in_progress", "2026-12-08T21:29:00Z"), [], now), "skip"],
  ["check queued", decide(run("queued", "2026-12-08T21:29:00Z"), [], now), "skip"],
  ["last check: still waiting", decide(run("completed", "2026-12-08T21:20:00Z"), skipped, now), "dispatch"],
  ["last check: all sent 10 min ago", decide(run("completed", "2026-12-08T21:20:00Z"), sent, now), "skip"],
  ["last check: all sent 2 h ago", decide(run("completed", "2026-12-08T19:20:00Z"), sent, now), "dispatch"],
  ["all sent 10 min ago, quiet period 0", decide(run("completed", "2026-12-08T21:20:00Z"), sent, now, 0), "dispatch"],
  ["last check failed (no step)", decide(run("completed", "2026-12-08T21:20:00Z"), [], now), "dispatch"],
];
let bad = 0;
for (const [name, got, want] of cases) { const ok = got.startsWith(want); bad += !ok; console.log(ok ? "ok  " : "FAIL", name, "->", got); }
// Real GitHub read path, with the dispatch call replaced so nothing is started.
const real = globalThis.fetch;
globalThis.fetch = (url, init) => (init && init.method === "POST")
  ? Promise.resolve(new Response(null, { status: 204 })) : real(url, init);
console.log("live read, dispatch mocked ->", await tick({ GH_TOKEN: process.env.T }));
process.exit(bad ? 1 : 0);
