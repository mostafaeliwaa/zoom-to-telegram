// Cloudflare Worker: every 10 minutes in the session windows it asks GitHub to run
// the timetable check (auto.yml). GitHub's own cron drops or delays runs for hours.
//
// It does not start a check when one is already queued or running, or when the last
// check, less than an hour ago, reported that every due session is sent.

const REPO = "mostafaeliwaa/zoom-to-telegram";
const QUIET_MINUTES = 60; // env.QUIET_MINUTES overrides it (0 in the live test)

function github(env, path, init = {}) {
  return fetch(`https://api.github.com/repos/${REPO}${path}`, {
    ...init,
    headers: {
      Authorization: `Bearer ${env.GH_TOKEN}`,
      Accept: "application/vnd.github+json",
      "X-GitHub-Api-Version": "2022-11-28",
      "User-Agent": "zoom-to-telegram-trigger",
    },
  });
}

// "skip: ..." or "dispatch", from the latest run and its job steps.
export function decide(run, steps, now, quietMs = QUIET_MINUTES * 60000) {
  if (!run) return "dispatch";
  if (run.status !== "completed") return "skip: a check is already queued or running";
  const allSent = (steps || []).some((s) => s.name === "all-sent" && s.conclusion === "success");
  const age = now - Date.parse(run.created_at);
  if (allSent && age < quietMs) return "skip: all due sessions were sent recently";
  return "dispatch";
}

export async function tick(env, now = Date.now()) {
  const res = await github(env, "/actions/workflows/auto.yml/runs?per_page=1");
  if (!res.ok) throw new Error(`list runs: ${res.status} ${await res.text()}`);
  const run = (await res.json()).workflow_runs[0];

  let steps = [];
  if (run && run.status === "completed") {
    const jobs = await github(env, `/actions/runs/${run.id}/jobs`);
    if (jobs.ok) steps = ((await jobs.json()).jobs[0] || {}).steps || [];
  }

  const decision = decide(run, steps, now, Number(env.QUIET_MINUTES ?? QUIET_MINUTES) * 60000);
  if (decision !== "dispatch") return decision;

  const d = await github(env, "/actions/workflows/auto.yml/dispatches", {
    method: "POST",
    body: JSON.stringify({ ref: "main" }),
  });
  if (!d.ok) throw new Error(`dispatch: ${d.status} ${await d.text()}`);
  return "dispatched";
}

export default {
  async scheduled(event, env, ctx) {
    console.log(await tick(env));
  },
  async fetch() {
    return new Response("zoom-to-telegram trigger", { status: 200 });
  },
};
