/* Scripted Scribe demo for landing-page recordings. Every record here is fictional. */
(() => {
  "use strict";
  const root = document.querySelector("main");
  const cursor = document.querySelector("#demo-cursor");
  const scene = new URLSearchParams(location.search).get("scene") || "flow";
  if (new URLSearchParams(location.search).get("theme") === "dark") document.documentElement.dataset.theme = "dark";
  try { localStorage.removeItem("phalanx-board-theme"); } catch { /* Storage may be unavailable. */ }
  const start = Date.now();
  const at = minutes => new Date(start - minutes * 60000).toISOString();
  const sleep = ms => new Promise(resolve => setTimeout(resolve, ms));
  const cues = [];
  let playStart = 0;
  const say = text => cues.push({ at: (performance.now() - playStart) / 1000, text });
  let posterAt = null;
  const poster = () => { posterAt = (performance.now() - playStart) / 1000; };
  async function reveal(selector, block = "center") {
    const node = root.querySelector(selector);
    node?.scrollIntoView({ behavior: "smooth", block });
    await sleep(900);
  }
  const captain = { id: "cap-demo", state: "active", live: true, stale: false, heartbeatAt: at(0),
    wakeCount: 4, compactionCount: 0, charterRevision: "demo", focus: [], sessionLink: { url: null, reason: "fictional demo session" } };
  const sessionLink = { url: null, reason: "fictional demo session" };
  const writer = (state = "busy") => ({ state, runtime: "agent-app", captainId: captain.id, sessionLink });

  const items = new Map();
  function put(id, fields) {
    items.set(id, { id, itemId: "item-" + id, target: "checked_in", createdAt: at(40),
      lastAdvancedAt: at(1), ...(items.get(id) || {}), ...fields });
  }
  const events = new Map();
  function log(id, stage, status, reason, fromStage, when = new Date().toISOString()) {
    const list = events.get(id) || [];
    list.unshift({ at: when, event: "result", fromStage, stage, status, reason });
    events.set(id, list);
  }
  let question = null;
  let flags = [];

  const open = () => [...items.values()].filter(item => !["completed", "failed", "cancelled"].includes(item.status));
  const closed = () => [...items.values()].filter(item => ["completed", "failed", "cancelled"].includes(item.status))
    .sort((a, b) => Date.parse(b.closedAt) - Date.parse(a.closedAt));
  const source = {
    async list({ kind }) { return { items: kind === "open" ? open() : kind === "closed" ? closed() : [], nextCursor: null }; },
    async flags() { return { flags }; },
    async captains() { return { captains: [{ ...captain, focus: open().filter(i => i.writer).map(i => i.itemId) }] }; },
    async overview() {
      const rows = open();
      return { sections: {
        needs_you: rows.filter(i => i.status === "waiting_for_input").length,
        running: rows.filter(i => i.status === "running").length,
        queued: rows.filter(i => i.status === "queued").length,
        blocked: 0, waiting_on_checks: rows.filter(i => i.status === "waiting_for_external").length } };
    },
    async detail({ id }) {
      const item = items.get(id);
      return { item, attempt: "demo-attempt", nextAction: item.nextAction,
        question: item.status === "waiting_for_input" ? question : null,
        dependencies: [], events: events.get(id) || [], nextCursor: null };
    }
  };
  root.dataset.demo = scene;
  window.PhalanxOperatorBoard.mount(root, source, { page: "home" });

  const refresh = () => root.querySelector('[data-action="refresh"]').click();
  async function point(selector) {
    const node = typeof selector === "string" ? root.querySelector(selector) : selector;
    if (!node) return null;
    const box = node.getBoundingClientRect();
    cursor.style.transform = `translate(${box.left + Math.min(40, box.width / 2) - 11}px, ${box.top + box.height / 2 - 11}px)`;
    await sleep(650);
    return node;
  }
  async function click(selector) {
    const node = await point(selector);
    cursor.classList.add("press");
    node?.click();
    await sleep(180);
    cursor.classList.remove("press");
  }
  async function step(change, pause = 1500) {
    change();
    refresh();
    await sleep(pause);
  }
  function advance(id, stage, status, reason, extra = {}) {
    const from = items.get(id).stage;
    put(id, { stage, status, lastAdvancedAt: new Date().toISOString(), stageStartedAt: new Date().toISOString(), nextAction: reason, ...extra });
    log(id, stage, status, reason, from);
  }
  function merge(id, number) {
    put(id, { status: "completed", outcome: "checked_in", closedAt: new Date().toISOString(),
      writer: writer("ended"), output: { kind: "pr", url: "https://github.com/acme/web/pull/" + number },
      delivery: { mergeCommit: "5f3c9a1" + "0".repeat(33), method: "squash_or_rebase", mergedAt: new Date().toISOString() } });
    log(id, "delivery", "completed", "Merged after independent review and green CI", "delivery");
  }

  const scenes = {
    // Intake fans out to parallel writers; each item walks its stages to a merged PR.
    async flow() {
      say("Four work items arrive in the queue; capacity allows three Building writers.");
      put("search", { title: "Add full-text search to docs", repo: "acme/docs", stage: "development", status: "queued", createdAt: at(3) });
      put("billing", { title: "Fix rounding in invoice totals", repo: "acme/api", stage: "development", status: "queued", createdAt: at(2) });
      put("a11y", { title: "Keyboard navigation for settings", repo: "acme/web", stage: "development", status: "queued", createdAt: at(1) });
      put("cache", { title: "Cache dashboard queries", repo: "acme/api", stage: "development", status: "queued", createdAt: at(1) });
      flags = [{ kind: "queue_backlogged", executionId: "cache", itemId: "item-cache",
        reason: "Waiting for writer capacity: 3 of 3 Building slots occupied", recovery: "Starts when a writer releases Building",
        firstSeen: at(0), notifyOwner: false }];
      refresh();
      await sleep(1800);
      say("The Captain launches one isolated writer per item, each in its own worktree.");
      for (const id of ["search", "billing", "a11y"]) {
        await step(() => advance(id, "development", "running", "Captain launched an isolated writer",
          { writer: writer(), activeStartedAt: new Date().toISOString(), nextAction: "Writer is implementing in its own worktree" }), 700);
      }
      await sleep(900);
      say("Writers commit a candidate and self-review it.");
      await step(() => advance("search", "self_review", "running", "Candidate committed; reviewing the diff"));
      await step(() => advance("billing", "self_review", "running", "Candidate committed; reviewing the diff"));
      say("Self-review passes: the PR is published and the freed slot starts queued work.");
      await step(() => {
        advance("search", "publication", "running", "Self-review passed", { primaryPrUrl: "https://github.com/acme/docs/pull/41" });
        flags = [];
        advance("cache", "development", "running", "Building slot released; writer launched",
          { writer: writer(), activeStartedAt: new Date().toISOString() });
      });
      poster();
      say("Delivery waits on required CI and, where required, independent exact-head review.");
      await step(() => advance("search", "delivery", "waiting_for_external", "PR open; waiting on CI and independent review",
        { nextAction: "Waiting for required checks and exact-head review" }));
      await step(() => advance("billing", "publication", "running", "Self-review passed", { primaryPrUrl: "https://github.com/acme/api/pull/88" }));
      say("Gates pass: the PR merges and the item closes as Merged.");
      await step(() => merge("search", 41), 2600);
    },
    // A writer needs a decision: it surfaces under Needs you with options and a proposed default.
    async question() {
      say("Two writers are active; one more item is queued.");
      put("tz", { title: "Store report times in UTC", repo: "acme/api", goal: "Store report timestamps in UTC so exports agree across regions.", acceptanceCriteria: ["New reports store UTC", "Exports render in the viewer's zone"], stage: "development", status: "running",
        writer: writer(), activeStartedAt: at(6), createdAt: at(9) });
      put("export", { title: "CSV export for invoices", repo: "acme/web", stage: "self_review", status: "running",
        writer: writer(), activeStartedAt: at(14), createdAt: at(20) });
      put("lint", { title: "Enable strict lint rules", repo: "acme/web", stage: "development", status: "queued", createdAt: at(2) });
      refresh();
      await sleep(1600);
      say("A writer hits a decision only the owner can make and asks.");
      question = { prompt: "Existing reports were written in local time. Should the migration convert old rows to UTC, or only new ones?",
        options: ["Convert all rows", "New rows only"], proposedDefault: "New rows only" };
      await step(() => advance("tz", "development", "waiting_for_input", "Writer asked the owner a question",
        { waitReason: "Migration scope needs an owner decision" }), 1200);
      say("Needs you shows the question, options and a proposed default.");
      await click('button[data-item="tz"]');
      await sleep(700);
      await reveal(".block.ask");
      poster();
      await sleep(3400);
      await reveal(".sec-needs", "start");
      await click('button[data-item="tz"]');
      say("After the owner replies, the same writer resumes with full context.");
      await step(() => advance("tz", "development", "running", "Owner replied: New rows only; writer resumed",
        { waitReason: undefined }), 2600);
    },
    // Open a delivering item: timeline, PR and review evidence, then the reconciler records the merge.
    async delivery() {
      say("A writer's PR is in delivery; open it to follow the timeline.");
      put("auth", { title: "Rate-limit password reset", repo: "acme/web", goal: "Throttle password-reset requests per account and IP.", acceptanceCriteria: ["At most 5 requests per hour", "Tests cover the limit"], stage: "development", status: "running",
        writer: writer(), activeStartedAt: at(25), createdAt: at(30) });
      log("auth", "development", "running", "Captain launched an isolated writer", "development", at(25));
      log("auth", "self_review", "running", "Candidate 9e41c07 committed", "development", at(9));
      log("auth", "publication", "running", "Self-review passed on 9e41c07", "self_review", at(6));
      advance("auth", "delivery", "waiting_for_external", "PR #112 open on main",
        { primaryPrUrl: "https://github.com/acme/web/pull/112", nextAction: "Waiting for CI and independent exact-head review" });
      put("i18n", { title: "Translate onboarding emails", repo: "acme/web", stage: "development", status: "running",
        writer: writer(), activeStartedAt: at(4), createdAt: at(8) });
      refresh();
      await sleep(1500);
      await click('button[data-item="auth"]');
      await sleep(900);
      await reveal(".timeline");
      await sleep(600);
      say("CI passes on the exact candidate commit.");
      await step(() => log("auth", "delivery", "waiting_for_external", "CI green on 9e41c07", "delivery"), 1400);
      say("A reviewer independent of the author approves that exact head.");
      await step(() => log("auth", "delivery", "waiting_for_external", "Independent reviewer approved exact head 9e41c07", "delivery"), 1800);
      poster();
      say("The merge is observed and recorded as verified delivery.");
      await step(() => merge("auth", 112), 3000);
    }
  };
  window.demo = { cues, posterAt: () => posterAt, play: () => { playStart = performance.now(); return scenes[scene](); } };
  window.demoReady = true;
})();
