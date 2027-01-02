/* Open operator-board-fixture.html in a browser. Sample data lives only here. */
(async () => {
  const root = document.querySelector("main");
  const result = document.querySelector("#result");
  const now = new Date().toISOString();
  const hourAgo = new Date(Date.now() - 3600000).toISOString();
  const minutesBeforeClose = minutes => new Date(Date.parse(now) - minutes * 60000).toISOString();
  const nativeId = "12345678-1234-1234-1234-123456789abc";
  const copilotUrl = "ghapp://sessions/" + nativeId;
  const codexUrl = "codex://threads/" + nativeId;
  const sessionLink = url => ({ url, reason: "recorded session; existence unverified" });
  const waiting = {
    id: "wait", itemId: "item-wait", version: 3, title: "<img src=x> Choose deployment target",
    goal: "<img src=x> Choose deployment target.\nTwo targets match.", repo: "example/service",
    stage: "development", status: "waiting_for_input", lastAdvancedAt: hourAgo, createdAt: hourAgo,
    waitReason: "Two targets match the work request.", primaryPrUrl: "javascript:alert(1)",
    writer: { state: "idle", runtime: "claude-code", captainId: "cap-2", sessionLink: sessionLink(null) }
  };
  const waitingSecond = { ...waiting, id: "wait-second", itemId: "item-wait-second",
    title: "Choose the retention period for the next release", waitReason: "Owner input required to continue." };
  const running = {
    id: "run", itemId: "item-run", title: "Update telemetry", goal: "Update telemetry", target: "checked_in",
    repo: "example/service", stage: "self_review", status: "running", lastAdvancedAt: now, createdAt: hourAgo,
    activeStartedAt: now, stageStartedAt: now,
    primaryPrUrl: "https://example.com/pull/7",
    nextAction: "A worker is running the self_review stage",
    writer: { state: "launching", runtime: "copilot-app", captainId: "cap-1", sessionId: nativeId,
      sessionLink: sessionLink(copilotUrl) }
  };
  const headerOnly = new URLSearchParams(location.search).has("header-only");
  const checkActiveLayout = headerOnly && innerWidth > 480;
  const layoutRows = [
    ...(headerOnly ? [{ ...running, id: "layout-delivery", itemId: "item-layout-delivery", stage: "delivery",
      title: "Check the release with a long title and two flags", activeStartedAt: hourAgo,
      writer: { ...running.writer, state: "idle" } }] : []),
    { ...running, id: "layout-development", itemId: "item-layout-development", stage: "development",
      title: "Verify development with a longer relative age and no pull request",
      activeStartedAt: new Date(Date.now() - (2 * 60 + 13) * 60000).toISOString(),
      primaryPrUrl: null, writer: { state: "busy", captainId: "cap-2", runtime: "codex",
        sessionLink: sessionLink(codexUrl) } }
  ];
  const queued = {
    id: "queue", itemId: "item-queue", title: "Tidy docs", repo: "example/docs",
    goal: "Explain how to run the dashboard locally.",
    acceptanceCriteria: Array.from({ length: 6 }, (_, index) => "Criterion " + (index + 1)),
    contextLinks: ["Keep the setup steps short."],
    stage: "development", status: "queued", lastAdvancedAt: hourAgo, createdAt: hourAgo, publicationMode: "draft",
    nextAction: "Waiting on a prerequisite with a very long explanation that must stay discoverable without stacking desktop metadata. " +
      "The prerequisite has not cleared and the next writer will resume this work after the dependency is ready."
  };
  const external = { ...queued, id: "external", title: "Await CI before releasing the next dashboard update",
    repo: "example/dashboard-release-monitor", status: "waiting_for_external" };
  const upstreamIds = ["a1".repeat(16), "725408f472f0484e90cc9af8fd3774d6"];
  const blocked = { ...queued, id: "blocked", itemId: "item-blocked", title: "Animate the motion surface",
    publicationMode: "ready", nextAction: null,
    waitReason: "Waiting for Add the host-configurable motion contract to merge; item 725408f4 to reach its milestone " +
      "(Prerequisite execution is missing. Repair or replace it.)",
    waitDependencies: [
      { itemId: upstreamIds[0], title: "Add the host-configurable motion contract", milestone: "checked_in",
        phrase: "to merge", reason: "Waiting for prerequisite milestone checked_in" },
      { itemId: upstreamIds[1], title: "item 725408f4", milestone: "",
        phrase: "to reach its milestone (Prerequisite execution is missing. Repair or replace it.)",
        reason: "Prerequisite execution is missing. Repair or replace it." }
    ] };
  const resumed = { ...queued, id: "resumed", title: "Resumed work", nextAction: null,
    writer: { state: "ended", runtime: "codex", captainId: "cap-ended", sessionId: nativeId, sessionLink: sessionLink(codexUrl) } };
  const failure = {
    id: "fail", title: "Audit build", repo: "example/service", stage: "report_drafting",
    status: "failed", outcome: "failed", target: "checked_in", closedAt: now, createdAt: hourAgo,
    output: { kind: "report", url: "https://example.com/reports/build" }
  };
  const success = {
    ...failure, id: "done", title: "Verify rollout", status: "completed", outcome: "checked_in",
    itemCreatedAt: minutesBeforeClose(672), itemActiveStartedAt: minutesBeforeClose(78),
    createdAt: minutesBeforeClose(33), activeStartedAt: minutesBeforeClose(30), stageStartedAt: minutesBeforeClose(20),
    output: { kind: "pr", url: "https://example.com/pull/1" },
    writer: { state: "ended", runtime: "codex", captainId: "cap-1", sessionId: nativeId, sessionLink: sessionLink(codexUrl) },
    delivery: { mergeCommit: "a40536e" + "0".repeat(33), method: "squash_or_rebase", mergedAt: minutesBeforeClose(15) }
  };
  const longMerge = {
    ...success, id: "long", title: "Restore recently closed timing without hiding the outcome or age",
    closedAt: minutesBeforeClose(90), itemCreatedAt: minutesBeforeClose(8260), itemActiveStartedAt: minutesBeforeClose(751),
    writer: { ...success.writer, captainId: "cap-stale" },
    delivery: { ...success.delivery, mergedAt: minutesBeforeClose(92) }
  };
  const combinedMerge = {
    ...success, id: "combined", title: "Complete a long rollout",
    itemCreatedAt: minutesBeforeClose(8114), itemActiveStartedAt: minutesBeforeClose(614)
  };
  const historicalMerge = { ...success, id: "historical", itemCreatedAt: minutesBeforeClose(98),
    delivery: { ...success.delivery, mergedAt: null } };
  const inconsistentMerge = { ...success, id: "inconsistent",
    delivery: { ...success.delivery, mergedAt: minutesBeforeClose(100) } };
  const futureMerge = { ...success, id: "future",
    delivery: { ...success.delivery, mergedAt: minutesBeforeClose(-5) } };
  const draft = {
    ...success, id: "draft", title: "Reviewable draft", outcome: "draft_published",
    target: "ready_for_check_in", publicationMode: "draft", delivery: undefined,
    output: { kind: "pr", url: "https://example.com/pull/2" }
  };
  const observed = { ...success, id: "observed", title: "PR merged into another base",
    outcome: "ready_for_check_in", prState: "merged", delivery: undefined };
  const ready = { ...observed, id: "ready", title: "Ready-only rerun", target: "ready_for_check_in", prState: "open" };
  const short = { ...ready, id: "short", title: "Ready but wanted merge", target: "checked_in" };
  const laterReady = { ...ready, id: "later-ready", title: "Another ready handoff",
    output: { kind: "pr", url: "https://example.com/pull/42" } };
  const cancelled = { ...failure, id: "cancelled", title: "Cancelled rollout", outcome: "cancelled", status: "cancelled",
    itemCreatedAt: success.itemCreatedAt, itemActiveStartedAt: success.itemActiveStartedAt, activeStartedAt: null,
    cancellation: { reason: "Owner withdrew the rollout", reason_category: "withdrawn" } };
  const superseded = { ...cancelled, id: "superseded-a", title: "Original rollout plan",
    cancellation: { reason: "Rollout scope moved to the new plan", group_reason: "Rollout plan v2", reason_category: "superseded",
      superseded_by: [{ item_id: "rollout-v2", title: "Rollout plan v2" }] } };
  const supersededTwo = { ...superseded, id: "superseded-b", title: "Original rollout follow-up",
    cancellation: { ...superseded.cancellation, reason: "Rollout follow-up moved to the new plan" } };
  const separated = { ...superseded, id: "superseded-c", title: "Separate original rollout" };
  const report = { ...failure, id: "report", title: "Stored report", outcome: "report_stored", target: "report", status: "completed" };
  const failedWithPr = { ...failure, id: "fail-pr", title: "Audit build with partial PR",
    primaryPrUrl: "https://example.com/pull/9", prState: "open" };
  const cancelledWithPr = { ...cancelled, id: "cancelled-pr", title: "Cancelled rollout with draft PR",
    primaryPrUrl: "https://example.com/pull/10", prState: "closed" };
  const flags = [
    { kind: "deployed", executionId: "done", reason: "deploy succeeded", recovery: "Informational", firstSeen: now, notifyOwner: false },
    { kind: "queue_backlogged", itemId: "item-queue", executionId: "queue", reason: "Waiting for writer capacity: 5 of 5 writer slots occupied",
      recovery: "Wait for a registered writer to finish or release its slot", firstSeen: hourAgo, notifyOwner: false },
    { kind: "captain_idle_with_work", itemId: "item-overdue", executionId: "overdue",
      reason: "Dispatch overdue: runnable for 60 min; 1 of 5 writer slots occupied",
      recovery: "A Captain launches it", firstSeen: hourAgo, notifyOwner: false },
    { kind: "head_drift", executionId: "run", reason: "Head moved", recovery: "Reconcile", firstSeen: now, notifyOwner: false },
    ...["active_overdue", "checks_failed"].map(kind => ({
      kind, executionId: "layout-delivery", reason: kind, recovery: "Reconcile", firstSeen: now, notifyOwner: false
    })).filter(() => checkActiveLayout),
    { kind: "no_live_captain", reason: "No Captain heartbeat", recovery: "Start a Captain", firstSeen: now, notifyOwner: true, source: "server" },
    ...Array.from({ length: 67 }, (_, index) => ({
      kind: "orphan_session", reason: "Unregistered session " + (index + 1),
      recovery: "Inspect the session handoff", firstSeen: now, notifyOwner: true, source: "server"
    })),
    { kind: "captain_session", captainId: "cap-ended", reason: "Ended session", recovery: "Review handoff", firstSeen: now, notifyOwner: false }
  ];
  const captains = [
    { id: "cap-ended", state: "ended", live: false, stale: false, heartbeatAt: hourAgo, compactionCount: 2 },
    { id: "cap-stale", sessionRef: codexUrl, sessionLink: sessionLink(codexUrl), runtime: "codex", machineName: "laptop",
      state: "active", live: false, stale: true, heartbeatAt: hourAgo },
    { id: "cap-1", sessionRef: copilotUrl, state: "active", live: true, stale: false, heartbeatAt: now,
      sessionLink: sessionLink(copilotUrl), runtime: "copilot-app", machineName: "workstation",
      wakeCount: 3, compactionCount: 0, charterRevision: "abcdef1234", focus: ["item-run"] },
    { id: "cap-2", state: "active", live: true, heartbeatAt: now, sessionLink: sessionLink(null),
      runtime: "claude-code", machineName: "workstation" }
  ];
  if (checkActiveLayout) captains[2].handoffNote =
    "A long representative Captain handoff explains the next delivery action without creating a second desktop row";
  let flagSubjects = {};
  let offline = false;
  let waitingRow = waiting;
  let closedWaitingRow = null;
  let waitingDetailFails = false;
  let supersededDetailFails = false;
  let regroupCancellations = false;
  let pending;
  let pendingSignal;
  const calls = [];
  const openedReports = [];
  const usageTokens = { input: 4251793, output: 0, cache_read: 4065808, cache_write: null, reasoning: null, total: null };
  const usageSummary = { tokens: usageTokens, field_sessions: { input: 1, output: 1, cache_read: 0,
    cache_write: 0, reasoning: 0, total: 0 }, covered_sessions: 1, bound_sessions: 2, status: "partial" };
  const usageFixture = {
    execution: { ...usageSummary, status: "pending_final", bound_sessions: 1, credits_status: "provisional",
      credits: { amount: "64.46", unit: "GitHub AI credits", basis: "provider_reported", source: "native UI" } },
    item: usageSummary,
    overhead: "Captain/shared reviewer usage unallocated; not included",
    capabilities: { "copilot-app": "App-bound usage", codex: "Codex capability" },
    sessions: [{
      execution_id: "run", runtime: "copilot-app", session_id: nativeId, status: "pending_final", included: true,
      reason: "<img src=x> Final native turn not observed",
      snapshot: { provider: "github-copilot", model: "Fixture model", source: "app_session_metadata",
        source_version: "fixture-v1", origin: "local", window_start: hourAgo, cutoff: now,
        observed_at: now.replace(/\.(\d{3})Z$/, ".$1123Z"), scope: "item_exclusive", tokens: usageTokens,
        credits: { amount: "1.25", unit: "provider credit", basis: "estimated", source: "native UI" },
        money: null }
    }]
  };
  function checkClaudeUsage() {
    const tokens = { input: 1234, output: 37624, cache_read: 4065808, cache_write: 312345, reasoning: 9876, total: 4417011 };
    const subagent = { input: 34, output: 12269, cache_read: 65808, cache_write: 12345, reasoning: null, total: 90456 };
    const main = { input: 1200, output: 25355, cache_read: 4000000, cache_write: 300000, reasoning: 9876, total: 4326555 };
    const priced = { currency: "USD", price_date: "2027-01-01", price_source: "https://platform.claude.com/docs/en/about-claude/pricing" };
    const snapshot = { provider: "anthropic", model: null, source: "claude_code_session_jsonl", source_version: "claude-code 2.1.356",
      origin: "local-transcript", window_start: hourAgo, cutoff: now, observed_at: now, scope: "item_exclusive", tokens,
      subagents: { included: 1, missing: 1 }, credits: null, money: null, model_usage: [
        { agent: "main", model: "claude-opus-5-6", pricing: "standard", messages: 40, tokens: main, cache_write_1h: 300000 },
        { agent: "subagent", model: "claude-haiku-5-5", pricing: "over_100k", messages: 1, tokens: subagent, cache_write_1h: 0 }] };
    const show = (estimate, changes = {}, counts = tokens) => {
      const fields = Object.fromEntries(Object.entries(counts).map(([key, value]) => [key, value == null ? 0 : 1]));
      const subtotal = { tokens: counts, field_sessions: fields, covered_sessions: 1, bound_sessions: 1, status: "partial", estimate };
      const node = window.PhalanxOperatorDetail.renderDetail(running, [], Date.now(), { captains: [], detail: { cursors: [null], data: {
        ...detailData(running), usage: { execution: subtotal, item: subtotal, overhead: "", capabilities: {}, sessions: [{
          execution_id: running.id, runtime: "claude-code", session_id: nativeId, status: "partial", included: true,
          reason: "Transcript usage", estimate, snapshot: { ...snapshot, tokens: counts, ...changes } }] } } } });
      node.id = "claude-usage";
      root.append(node);
      return node;
    };
    const visible = node => {
      const copy = node.cloneNode(true);
      for (const hidden of copy.querySelectorAll(".sr-only")) hidden.remove();
      return copy.textContent;
    };
    const compact = value => new Intl.NumberFormat(undefined, { notation: "compact", maximumSignificantDigits: 3 }).format(value);

    let node = show({ ...priced, amount: "3.456789" });
    const block = node.querySelector(".observed-usage");
    const details = block.querySelector("details");
    const lead = block.querySelector(".usage-lead");
    const at = " at " + innerWidth + "px";
    assert(visible(lead) === `$3.46 estimated cost · ${compact(4417011)} tokens · claude-opus-5-6, claude-haiku-5-5 · 1h observed`,
      "Claude usage leads with cost, total, models and duration: " + visible(lead));
    assert(lead === block.querySelector("h5").nextElementSibling && !details.open,
      "The usage line comes first and session details stay collapsed" + at);
    details.remove();
    const rows = Object.fromEntries([...block.querySelectorAll("dl > div")].map(row =>
      [row.querySelector("dt").textContent, visible(row.querySelector("dd"))]));
    for (const [name, text] of [["New input tokens", compact(1234)], ["Cache write tokens", compact(312345)],
      ["Output tokens", compact(37624) + " including " + compact(9876) + " reasoning"],
      ["Cache read tokens", compact(4065808) + " reused, not new"],
      ["Main session", compact(4326555) + " of total"], ["Subagents", compact(90456) + " of total"]]) {
      assert(rows[name] === text, name + " is readable: " + rows[name]);
    }
    assert(block.textContent.includes("Estimated at published API token prices as of 2027-01-01, without per-use tool fees. Not a bill.") &&
      block.querySelector('a[href^="https://platform.claude.com/"]') &&
      block.textContent.includes("Partial coverage: 1 subagent transcript is missing or unreadable") &&
      !block.textContent.includes("Not reported"), "The estimate names its basis and partial coverage" + at);
    for (const exact of block.querySelectorAll(".exact")) {
      exact.focus({ focusVisible: true });
      const tip = getComputedStyle(exact, "::after");
      const box = exact.getBoundingClientRect();
      assert(document.activeElement === exact && tip.content.includes(exact.dataset.tooltip) &&
        exact.querySelector(".sr-only").textContent.includes(exact.dataset.tooltip),
      "Keyboard focus shows the exact value: " + tip.content);
      assert(box.left >= 0 && box.left + parseFloat(tip.width) <= innerWidth && box.right <= innerWidth,
        "The exact value stays on screen" + at + ": " + exact.textContent);
    }
    assert(block.textContent.includes((4417011).toLocaleString()) && block.scrollWidth <= block.clientWidth + 1 &&
      document.documentElement.scrollWidth <= innerWidth + 1, "Usage summary fits" + at);
    node.remove();

    node = show({ ...priced, reason: "No published price is recorded for <b>new</b>" });
    assert(node.textContent.includes("No cost estimate: No published price is recorded for <b>new</b>.") &&
      !node.textContent.includes("estimated cost"), "An unpriced model says why there is no estimate");
    node.remove();

    // A record from before model usage was collected.
    node = show({ ...priced, reason: "This record has no usage by model" },
      { model_usage: undefined, subagents: undefined }, { ...tokens, reasoning: null, total: null });
    const old = node.querySelector(".observed-usage");
    assert(visible(old.querySelector(".usage-lead")) === "1h observed" &&
      old.textContent.includes("Not reported: reasoning tokens, total tokens, model") &&
      old.textContent.includes((37624).toLocaleString()) && !old.textContent.includes("Main session"),
    "Older Claude usage still displays: " + visible(old));
    node.remove();
  }

  const detailData = (item, cursor) => ({
    item: item.id === "wait" ? { ...item, acceptanceCriteria: ["Confirm the deployment region."] } : item,
    attempt: "att2",
    usage: item.id === "run" ? usageFixture : undefined,
    question: item.id === "wait" ? { prompt: "Which target?", options: ["staging", "prod"], proposedDefault: "staging" } :
      item.id === waitingSecond.id ? { prompt: "How long should we retain releases?", options: ["30 days", "90 days"] } : null,
    dependencies: item.waitDependencies || [{ title: "Build", milestone: "verified", status: "satisfied" }],
    events: [{
      at: now, event: "result", fromStage: cursor ? "development" : "self_review",
      stage: cursor ? "self_review" : "development", status: "queued", reason: "Review loop"
    }],
    nextCursor: cursor ? null : "older-events"
  });
  let releaseOpen;
  const firstOpen = new Promise(resolve => { releaseOpen = resolve; });
  let openReady = false;
  let retainSnapshots = false;
  let closedBetweenReads = false;
  let noHandoffs = false;
  const snapshots = new Map();
  const newItemRequests = [];
  function snapshot(key, data) {
    if (retainSnapshots && snapshots.has(key)) return snapshots.get(key);
    snapshots.set(key, data);
    return data;
  }

  const source = {
    openReport(output) { openedReports.push(output); },
    openNewItem(trigger) { newItemRequests.push(trigger); },
    concurrencyControl: document.querySelector("#operator-settings"),
    async list({ kind, closedView, cursor, limit }) {
      calls.push([kind, cursor, limit]);
      if (offline) throw new Error("API offline");
      if (kind === "open") {
        if (!openReady) await firstOpen;
        return snapshot("open:" + cursor, { items: cursor ? [queued] :
          [waitingRow, waitingSecond, running, ...layoutRows, queued, blocked, external, resumed],
        nextCursor: cursor ? null : "more-open" });
      }
      if (kind === "awaiting") {
        if (noHandoffs) return { items: [], nextCursor: null };
        return snapshot("awaiting:" + cursor, { items: cursor ? [laterReady] : [ready, short],
          nextCursor: cursor ? null : "more-handoffs" });
      }
      return snapshot("closed:" + cursor, { items: cursor ? [] :
        [success, observed, ...(closedView !== "recent" ? [ready, short] :
          closedBetweenReads ? [{ ...ready, prState: "closed" }] : []), failure, draft, cancelled,
          ...(regroupCancellations ? [{ ...superseded, id: "superseded-new" }] : []), superseded, supersededTwo, report, separated,
          historicalMerge, inconsistentMerge, futureMerge, longMerge, combinedMerge, failedWithPr, cancelledWithPr,
          ...(closedWaitingRow ? [closedWaitingRow] : [])],
      nextCursor: cursor ? null : "older-closed" });
    },
    async flags() {
      if (offline) throw new Error("API offline");
      return snapshot("flags", { flags, subjects: flagSubjects });
    },
    async captains() {
      if (offline) throw new Error("API offline");
      return snapshot("captains", { captains });
    },
    async detail({ id, cursor, limit, signal }) {
      calls.push([id, cursor, limit]);
      if (offline) throw new Error("API offline");
      if (id === superseded.id && supersededDetailFails) throw new Error("Detail unavailable");
      if (id === "wait") {
        if (waitingDetailFails) throw new Error("Detail unavailable");
        pendingSignal = signal;
        return new Promise(resolve => { pending = resolve; });
      }
      return snapshot("detail:" + id + ":" + cursor,
        detailData([running, waitingSecond, success, observed, ready, short, failure, draft, queued, blocked, failedWithPr,
          cancelledWithPr, superseded]
          .find(row => row.id === id), cursor));
    }
  };
  let releaseOverview;
  const firstOverview = new Promise(resolve => { releaseOverview = resolve; });
  let overviewReady = false;
  let captainlessPickup = [];
  const pickupReads = [];
  const scoutDecisions = [];
  let scoutState = "failed";
  let scoutCompleted = false;
  let scoutNeeds = [1, 2].map(number => ({
    repository_id: "example", number, url: "https://github.com/example/project/issues/" + number,
    author_login: "<img src=x>", reason: "Other author requires owner approval.",
    fingerprint: String(number).repeat(64)
  }));
  source.decideScout = async (issue, decision) => {
    scoutDecisions.push([issue.number, decision, issue.fingerprint]);
    scoutNeeds = scoutNeeds.filter(row => row.number !== issue.number);
  };
  source.overview = async () => {
    if (offline) throw new Error("API offline");
    if (!overviewReady) await firstOverview;
    return snapshot("overview", {
      sections: { needs_you: 10, running: 200, queued: 9390, blocked: 0, waiting_on_checks: 400 },
      issue_scout: { state: scoutState, settings: { enabled: true, cadence_minutes: 60, due_at: hourAgo },
        counts: { imported: 3, needs_owner: scoutNeeds.length,
          approved: scoutDecisions.filter(row => row[1] === "approved").length, skipped: 14 },
        last_pass: { failure_kind: "github", failure_status: 403, repository_index: 0, page: 2,
          completed_at: scoutCompleted ? hourAgo : null, retry_at: now },
        resume_trigger: "Restore GitHub access; next Captain wake resumes." },
      issue_scout_needs_owner: scoutNeeds,
      captainless_pickup: captainlessPickup.length
    });
  };
  source.pickupLinks = async ({ cursor }) => {
    pickupReads.push(cursor);
    return snapshot("pickup", {
      flags: cursor ? captainlessPickup.slice(2) : captainlessPickup.slice(0, 2),
      next: !cursor && captainlessPickup.length > 2 ? "pickup-more" : null
    });
  };
  const accountControl = document.createElement("details");
  accountControl.id = "operator-account";
  const accountSummary = document.createElement("summary");
  accountSummary.textContent = "Account";
  accountControl.append(accountSummary);
  const accountPanel = document.createElement("div");
  accountPanel.className = "account-panel";
  accountPanel.append(document.createElement("button"));
  accountControl.append(accountPanel);
  source.accountControl = accountControl;

  const tick = () => new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve)));
  const assert = (condition, message) => { if (!condition) throw new Error(message); };
  const button = name => root.querySelector('button[aria-label="' + name + '"]');
  const item = id => root.querySelector('button[data-item="' + id + '"]');
  function checkClosedTiming() {
    const line = id => item(id).closest(".line");
    const timing = id => line(id).querySelector(".dur");
    assert(timing("done").textContent === "Worked 1h 3m (Queued 9h)",
      "Worked uses first activation and actual merge; initial queue uses original enqueue");
    const workedWeight = getComputedStyle(timing("done").querySelector(".worked-time")).fontWeight;
    const queueWeight = getComputedStyle(timing("done").querySelector(".queue-time")).fontWeight;
    assert(workedWeight === "400" && workedWeight === queueWeight, "Worked and Queued use regular weight");
    assert(timing("long").textContent === "Worked 10h (Queued 125h)", "Long durations show whole hours");
    assert(timing("combined").textContent === "Worked 9h 59m (Queued 125h)",
      "Worked retains minutes below ten hours alongside a long queue duration");
    for (const id of ["ready", "observed", "inconsistent", "future"]) {
      assert(timing(id).textContent === "Queued 9h",
        "Queue remains meaningful without a verified, chronologically valid merge: " + id);
    }
    assert(timing("historical").textContent === "Queued 20m", "Sub-hour queue keeps minutes");
    for (const id of ["fail", "report", "cancelled"]) {
      assert(!timing(id).textContent, "Missing activation must not become a fabricated duration: " + id);
    }
    for (const row of root.querySelectorAll(".closed .line")) {
      if (!row.getClientRects().length) continue;
      const bands = [];
      for (const cell of row.children) {
        const { top, height, width } = cell.getBoundingClientRect();
        if (!width || !height) continue;
        const mid = top + height / 2;
        if (!bands.some(other => Math.abs(mid - other) < 3)) bands.push(mid);
        if (cell.matches(".glyph, .stage, .age, .dur, .pr")) {
          assert(cell.scrollWidth <= cell.clientWidth + 1,
            "Closed cell clips at " + innerWidth + "px: " + cell.textContent);
        }
      }
      if (innerWidth >= 360) {
        const mobileLines = row.querySelector(".reason.faint")?.textContent ? 3 : 2;
        assert(bands.length <= (innerWidth > 760 ? 1 : mobileLines),
          "Closed row uses too many lines at " + innerWidth + "px: " + row.textContent);
      }
      assert(!row.querySelector(".writer"), "Closed row omits the ended writer");
    }
    assert(line("long").querySelector(".age").textContent.includes("closed 1h 30m ago"),
      "A two-unit closed age remains distinct from worked and queued time");
    if (innerWidth > 760) {
      const closedLines = [...root.querySelectorAll(".sec-closed > .rows > .row > .line")];
      assert(line("draft").querySelector(".reason").title === "wanted: ready for check in" &&
        closedLines.every(row => row.querySelector(".name").clientWidth >= 100) &&
        closedLines.every(row => row.querySelector("button.title").clientWidth >= 55),
      "Desktop closed titles remain visible even with a long shortfall: " +
        closedLines.map(row => [row.querySelector(".name").clientWidth, row.querySelector("button.title").clientWidth]));
      for (const selector of [".repo", ".stage", ".age", ".pr", ".dur"]) {
        const starts = closedLines.map(row => row.querySelector(selector).getBoundingClientRect().left);
        assert(Math.max(...starts) - Math.min(...starts) < 1,
          "Shortfall does not move the closed " + selector + " column");
      }
    }
    if (innerWidth >= 1920) {
      assert(item("long").scrollWidth <= item("long").clientWidth, "Desktop gives the long title enough room");
    }
  }
  const section = id => root.querySelector(".sec-" + id);
  // Distance in OKLab, where about 0.02 is the smallest difference people notice side by side.
  function colorDistance(first, second) {
    const [a, b] = [first, second].map(color => {
      const [red, green, blue] = color.match(/[\d.]+/g).slice(0, 3).map(value => {
        const channel = Number(value) / 255;
        return channel <= .04045 ? channel / 12.92 : ((channel + .055) / 1.055) ** 2.4;
      });
      const l = Math.cbrt(.4122214708 * red + .5363325363 * green + .0514459929 * blue);
      const m = Math.cbrt(.2119034982 * red + .6806995451 * green + .1073969566 * blue);
      const s = Math.cbrt(.0883024619 * red + .2817188376 * green + .6299787005 * blue);
      return [.2104542553 * l + .793617785 * m - .0040720468 * s,
        1.9779984951 * l - 2.428592205 * m + .4505937099 * s,
        .0259040371 * l + .7827717662 * m - .808675766 * s];
    });
    return Math.hypot(...a.map((value, index) => value - b[index]));
  }

  async function checkOpenCaptains() {
    const refresh = () => root.querySelector('[data-action="refresh"]').click();
    const previous = captains.slice();
    const previousWriter = running.writer;
    const priorTheme = document.documentElement.dataset.theme;
    // These IDs share a first-choice color, and their hashed hues are within 3 degrees.
    const colliding = ["cfcd208495d565ef66e7dff9f98764da", "11b921ef080f7736089c757404650e40",
      "a01610228fe998f515a72dd730294d87", "1f3202d820180a39f736f20fce790de8"];
    const helmet = id => root.querySelector('[data-focus="captain-helmet:' + id + '"]');
    const color = node => getComputedStyle(node.querySelector(".mark-captain")).color;
    const checkDistinct = (ids, minimum) => {
      for (const theme of ["light", "dark"]) {
        document.documentElement.dataset.theme = theme;
        const colors = ids.map(id => color(helmet(id)));
        for (const [index, one] of colors.entries()) for (const other of colors.slice(index + 1)) {
          const distance = colorDistance(one, other);
          assert(distance >= minimum, theme + ": open Captains " + one + " and " + other + " are only " +
            distance.toFixed(3) + " apart");
        }
      }
    };
    const styles = ids => ids.map(id => helmet(id).getAttribute("style")).join("|");
    const open = (id, values) => ({ id, state: "active", live: true, stale: false, heartbeatAt: now,
      sessionLink: sessionLink(null), runtime: "codex", machineName: "workstation", ...values });
    const rows = [
      open(colliding[0], { wakeCount: 12345, compactionCount: 128, focus: ["item-run"] }),
      open(colliding[1], { live: false, stale: true, heartbeatAt: minutesBeforeClose(23 * 60 + 58), wakeCount: 7 }),
      open(colliding[2], { state: "ending", handoffNote: "Handing off", compactionCount: 0 }),
      { ...open("ended-row", { compactionCount: 3 }), state: "ended", live: false }
    ];
    captains.splice(0, captains.length, ...rows);
    running.writer = { ...running.writer, captainId: colliding[0] };
    refresh();
    await tick();
    const first = colliding.slice(0, 3);
    checkDistinct(first, .12);
    const held = styles(first);

    const group = root.querySelector(".ended-captains");
    const wasOpen = group.open;
    group.open = true;
    const lines = [...root.querySelectorAll(".captains .line")];
    assert(lines.length === 4, "Alignment covers open and ended Captain rows");
    for (const [name, index] of [["heartbeat", 2], ["wakes", 3], ["compactions", 4], ["focus", 5]]) {
      const cells = lines.map(line => line.children[index]).filter(cell => cell.textContent);
      const lefts = cells.map(cell => cell.getBoundingClientRect().left);
      assert(cells.length > 1 && Math.max(...lefts) - Math.min(...lefts) < 1,
        "Captain " + name + " lines up at " + innerWidth + "px: " + lefts.join(", "));
      // scrollWidth rounds, which hides a clip of less than a pixel that still draws an ellipsis.
      if (name !== "focus") assert(cells.every(cell => {
        const text = document.createRange();
        text.selectNodeContents(cell);
        return text.getBoundingClientRect().width <= cell.getBoundingClientRect().width;
      }),
        "Captain " + name + " is not cut off at " + innerWidth + "px");
    }
    assert(lines.every(line => {
      const [mark, name] = line.children;
      return mark.getBoundingClientRect().right <= name.getBoundingClientRect().left &&
        name.scrollWidth <= name.clientWidth;
    }), "The helmet leads an unclipped Captain name and state at " + innerWidth + "px");
    group.open = wasOpen;
    assert(first.every(id => helmet(id).closest(".line").textContent.includes("Captain " + id.slice(0, 8))),
      "Captain rows always show the short ID");

    const assigned = item("run").closest("li").querySelector(".captain-helmet");
    assert(color(assigned) === color(helmet(colliding[0])), "Work rows use the open Captain's reserved color");
    const priorFocus = document.activeElement;
    assigned.focus({ preventScroll: true, focusVisible: true });
    const tooltip = getComputedStyle(assigned, "::after");
    assert(document.activeElement === assigned && tooltip.content === '"Captain ' + colliding[0].slice(0, 8) + '"' &&
      assigned.title.includes(colliding[0].slice(0, 8)),
    "A work-row helmet reveals the short ID on focus and hover, even without a session link");
    assigned.dispatchEvent(new KeyboardEvent("keydown", { key: "Escape", bubbles: true, cancelable: true }));
    assert(getComputedStyle(assigned, "::after").content === "none", "Escape dismisses the helmet's focus tooltip");
    priorFocus.focus({ preventScroll: true });

    // A second copy of the module stands in for another tab or a reload.
    const loaded = window.PhalanxOperatorFormat;
    await new Promise((resolve, reject) => {
      const script = document.createElement("script");
      script.src = "../server/assets/operator-format.js?reload";
      script.onload = resolve;
      script.onerror = reject;
      document.head.append(script);
    });
    const reloaded = window.PhalanxOperatorFormat;
    window.PhalanxOperatorFormat = loaded;
    assert(first.map(id => reloaded.captainHelmet(id).getAttribute("style")).join("|") === held,
      "A reloaded view keeps every open Captain's color");

    // Colors stay put when a colliding Captain arrives, one goes stale and another ends.
    captains.splice(0, captains.length, open(colliding[3]), { ...rows[0], live: false, stale: true },
      rows[2], { ...rows[1], state: "ended", stale: false });
    refresh();
    await tick();
    assert(styles([first[0], first[2]]) === [held.split("|")[0], held.split("|")[2]].join("|"),
    "Open Captains keep their colors while others come and go");
    checkDistinct([first[0], first[2], colliding[3]], .12);

    const full = Array.from({ length: 25 }, (_, index) => "full-page-" + index);
    captains.splice(0, captains.length, ...full.map(id => open(id)));
    refresh();
    await tick();
    checkDistinct(full, .08);

    if (priorTheme) document.documentElement.dataset.theme = priorTheme;
    else delete document.documentElement.dataset.theme;
    running.writer = previousWriter;
    captains.splice(0, captains.length, ...previous);
    refresh();
    await tick();
  }

  function checkCompactRows() {
    const line = id => item(id).closest("li").querySelector(".line");
    for (const id of ["queue", "resumed"]) {
      const row = line(id);
      const name = row.querySelector(".name").getBoundingClientRect();
      const title = item(id).getBoundingClientRect();
      const status = row.querySelector(".glyph").getBoundingClientRect();
      const unassigned = row.querySelector(".item-captain");
      assert(Math.abs(title.left - name.left) < 1 && status.right <= name.left &&
        unassigned.textContent === "Captain unassigned" && getComputedStyle(unassigned).position === "absolute",
      "Unassigned title starts at the name-column edge after the status icon, retaining its accessible description");
    }
    const captain = root.querySelector('[data-focus="captain-helmet:cap-1"]');
    const color = node => getComputedStyle(node.querySelector(".mark-captain")).color;
    const active = line("run").querySelector(".captain-helmet");
    const closed = line("done").querySelector(".captain-helmet");
    assert(color(captain) === color(active) && color(active) === color(closed),
      "Captain color follows the same identity across active and completed rows");
    const helmets = [...root.querySelectorAll(".captains .captain-helmet")];
    assert(new Set(helmets.map(color)).size === helmets.length, "Captain identities have distinct colors");
    assert(active.getAttribute("href") === copilotUrl && closed.getAttribute("href") === copilotUrl,
      "Active and completed helmets use only the recorded Captain link");
    const assigned = line("run").querySelector(".item-captain");
    const priorFocus = document.activeElement;
    active.focus({ preventScroll: true });
    assert(document.activeElement === active && assigned.getBoundingClientRect().width > 0 &&
      assigned.querySelector(".runtime-icon").getBoundingClientRect().width > 0 &&
      assigned.getBoundingClientRect().right <= item("run").getBoundingClientRect().left,
    "Assigned Captain and runtime remain visible before the title, with a focusable Captain control");
    priorFocus.focus({ preventScroll: true });
    const workRows = ["run", "done", "long", ...layoutRows.map(row => row.id)].map(line);
    for (const selector of [".item-captain .mark-captain", ".item-captain .runtime-icon"]) {
      const offsets = workRows.map(row => row.querySelector(selector).getBoundingClientRect().left);
      assert(Math.max(...offsets) - Math.min(...offsets) < 1,
        selector + " aligns across short and long work titles at " + innerWidth + "px: " + offsets.join(", "));
    }
    const captainTools = [...root.querySelectorAll(".captains .captain-environment .runtime-icon")]
      .filter(node => node.getClientRects().length).map(node => node.getBoundingClientRect().left);
    assert(captainTools.length > 1 && Math.max(...captainTools) - Math.min(...captainTools) < 1,
      "Captain tool icons align across live and stale rows");
    for (const row of workRows) {
      const icons = row.querySelector(".item-captain").getBoundingClientRect();
      const repo = row.querySelector(".repo").getBoundingClientRect();
      assert(icons.right <= repo.left || icons.bottom <= repo.top || repo.bottom <= icons.top,
        "Work-row icons do not overlap repository metadata");
    }
    if (innerWidth <= 760) {
      const longTitle = item("long");
      assert(getComputedStyle(longTitle).textOverflow === "ellipsis" &&
        (innerWidth > 480 || longTitle.scrollWidth > longTitle.clientWidth),
      "Long closed titles use ellipsis and overflow at compact widths");
    }
    assert(!root.querySelector(".sec-queued .machine-marker") &&
      !root.querySelector(".items .machine-marker") &&
      !root.querySelector(".items .captain-environment"), "Work items never repeat machine attribution");
    assert([...root.querySelectorAll(".captain-environment .runtime-icon")].every(node =>
      node.getAttribute("aria-label") && node.title && !node.textContent.trim()),
    "Tool icons retain accessible names without runtime text filler");
    const appIcons = { "GitHub Copilot app": "github-copilot-app", Codex: "codex-app",
      "Claude Code": "claude-app" };
    const markers = [...root.querySelectorAll(".captains .runtime-icon, .items .runtime-icon, .identity-legend .runtime-icon")];
    for (const scope of [".captains", ".items", ".identity-legend"]) {
      const names = new Set(markers.filter(node => node.closest(scope)).map(node => node.getAttribute("aria-label")));
      assert(Object.keys(appIcons).every(name => names.has(name)), "App icons cover " + scope);
    }
    for (const node of markers) {
      const app = appIcons[node.getAttribute("aria-label")];
      const image = node.querySelector("img");
      if (!app) {
        assert(!image && node.querySelector("svg"), "Runtimes without an official app icon keep the tooling glyph");
        continue;
      }
      const sources = [image?.src, ...(image?.srcset || "").split(",").map(part => part.trim().split(" ")[0])];
      assert(image && image.alt === "" && sources.length === 3 && sources.every(source => source &&
        new URL(source).origin === location.origin && new URL(source).pathname.includes("/runtime-icons/" + app + "-")),
      "Runtime app icons are bundled same-origin vendor files");
      const box = image.getBoundingClientRect();
      assert(!node.getClientRects().length || box.width === 16 && box.height === 16, "Runtime app icons render at row size");
    }
    assert(root.querySelector('.identity-legend [aria-label="Other runtimes"] svg'),
      "Legend explains the generic fallback without inventing marks");
    assert(root.querySelector(".identity-legend").textContent.includes("workstation") &&
      !root.querySelector(".captains .captain-ended .machine-marker"),
    "Machine legend describes reported markers without inventing historical identity");
    const machines = [...root.querySelectorAll('.machine-marker[aria-label="Machine: workstation"]')];
    assert(machines.length >= 2 && machines.every(node =>
      getComputedStyle(node).getPropertyValue("--identity-color").trim()) &&
      new Set(machines.map(node => getComputedStyle(node).color)).size === 1,
    "Machine and legend colors survive the production style policy");
    assert(!line("resumed").querySelector(".captain-helmet"),
      "An ended open-work binding does not claim a current Captain");
    assert(line("resumed").querySelector(".writer").textContent === "session",
      "Historical session links do not repeat meaningless ended labels");
    const blockedReason = line("blocked").querySelector(".reason");
    const queueReason = line("queue").querySelector(".reason");
    const queueStyle = getComputedStyle(queueReason);
    assert(queueReason.textContent === queued.nextAction && queueReason.title === queued.nextAction &&
      queueReason.clientWidth > 0 && queueReason.scrollWidth > queueReason.clientWidth &&
      queueStyle.whiteSpace === "nowrap" && queueStyle.textOverflow === "ellipsis" &&
      line("queue").querySelector(".repo").clientWidth > 0,
    "Long queue reason truncates in the final cell without hiding the repository at " + innerWidth + "px");
    assert(line("resumed").querySelector(".reason").textContent === "queued" &&
      line("done").querySelector(".stage").textContent === "Merged", "Rows without a reason keep their status labels");
    for (const row of [running, ...layoutRows, queued, external]) {
      const summary = line(row.id);
      const repo = summary.querySelector(".repo");
      const title = item(row.id);
      const titleBox = title.getBoundingClientRect();
      const repoBox = repo.getBoundingClientRect();
      assert(repo.textContent === row.repo && repo.title === row.repo && repo.clientWidth > 0 &&
        title.clientWidth > 0 && titleBox.right <= repoBox.left && titleBox.top < repoBox.bottom &&
        repoBox.top < titleBox.bottom && getComputedStyle(title).textOverflow === "ellipsis" &&
        getComputedStyle(repo).textOverflow === "ellipsis" &&
        repoBox.right <= summary.getBoundingClientRect().right &&
        repoBox.top <= summary.querySelector(".stage").getBoundingClientRect().top,
      "Title and repository share the first line ahead of metadata at " + innerWidth + "px: " + row.id);
    }
    const dependencyLinks = [...blockedReason.querySelectorAll("a.dependency")];
    assert(blockedReason.innerText === blocked.waitReason && !/[0-9a-f]{32}/.test(blockedReason.innerText) &&
      dependencyLinks.length === 2 && dependencyLinks[0].getAttribute("href") === "/operator/items/" + upstreamIds[0] &&
      dependencyLinks[0].textContent === "Add the host-configurable motion contract" &&
      dependencyLinks[1].textContent === "item 725408f4",
    "Dependency waits name each prerequisite by its linked title rather than a bare ID");
    assert(upstreamIds.every(id => blockedReason.title.includes(id)) &&
      blockedReason.title.includes("Prerequisite execution is missing"),
    "The dependency tooltip keeps full IDs and recorded reasons");
    assert(dependencyLinks.every(link => innerWidth <= 760 ? !link.getClientRects().length :
      getComputedStyle(link).display === "inline" && link.getClientRects().length > 0),
    "Prerequisite links stay inline on desktop and leave the tab order on narrow rows");
    if (innerWidth > 760) {
      for (const selector of [".captains", ".sec-active .items", ".sec-queued .items", ".closed"]) {
        const rows = [...root.querySelectorAll(selector + " > .row > .line")];
        assert(rows.length, "Geometry covers " + selector);
        for (const row of rows) {
          assert(row.getBoundingClientRect().height <= 40,
            "Desktop row remains one line at " + innerWidth + "px: " + row.textContent);
          const visible = [...row.querySelectorAll(".captain-name > *, .item-captain > *, .dur > *")]
            .filter(node => node.getClientRects().length);
          const bounds = row.getBoundingClientRect();
          assert(visible.every(node => {
            const rect = node.getBoundingClientRect();
            return rect.top >= bounds.top && rect.bottom <= bounds.bottom;
          }), "Nested row metadata stays on the same desktop line");
        }
      }
    } else {
      assert(document.documentElement.scrollWidth <= innerWidth, "Mobile has no horizontal page overflow");
      assert(getComputedStyle(line("run").querySelector(".reason")).whiteSpace === "normal",
        "Mobile explanations can wrap rather than disappear");
    }
  }
  const flagRow = (id, text) => [...section(id).querySelectorAll(".flag-row")].find(row => row.textContent.includes(text));
  const toggleFlag = row => {
    const button = row.querySelector("[data-flag-toggle]");
    button.focus();
    button.click();
  };
  async function checkFlagRows() {
    const saved = flags.slice();
    const sha = "0123456789abcdef".repeat(3).slice(0, 40);
    const executions = [1, 2, 3, 4].map(number => String(number).repeat(32));
    const url = "https://github.com/example/trainyobrain/pull/155";
    const merged = (executionId, reason) => ({ executionId, itemId: executionId + "--long-item-slug", firstSeen:
      new Date(Date.now() - 41.5 * 3600000).toISOString(), notifyOwner: false, source: "stored",
      kind: "independent_review_gate_violation", reason, recovery: "The Captain verifies who authorized the merge" });
    const flaky = "flaky_test_suspected_" + sha.slice(0, 24);
    flagSubjects = {
      [executions[0]]: { title: "Add a practice mode", repo: "trainyobrain", prUrl: url },
      [executions[1]]: { title: "Track practice streaks", repo: "trainyobrain", prUrl: url },
      [executions[2]]: { title: "Move image uploads " + sha, repo: "churchtree", prUrl: null },
      [executions[3]]: { title: "Import question packs", repo: "trainyobrain", prUrl: null }
    };
    flags.splice(0, flags.length,
      merged(executions[0], url + " merged head " + sha), merged(executions[1], url + " merged head " + sha),
      { ...merged(executions[2], "deploy on merge commit " + sha + ": failed"), kind: "deployment_failed",
        firstSeen: now, recovery: "The owner checks the failed deployment on GitHub" },
      { ...merged(executions[3], "Active work overdue: 131.50 elapsed minutes (7890 s) since " + hourAgo),
        kind: "active_overdue", captainId: "cap-1", firstSeen: hourAgo,
        recovery: "Assessment/action actor: Writer " + sha + "; Captain cap-1 coordinates" },
      { kind: flaky, firstSeen: hourAgo, notifyOwner: false, source: "stored",
        reason: "churchtree: test tests/visitor.spec.ts > shows times suspected flaky across 2 source(s) in 7 days.",
        recovery: "Captain: file or reuse one quarantine-and-investigate item" },
      { kind: "orphan_session", captainId: "cap-1", firstSeen: hourAgo, notifyOwner: false, source: "server",
        sessionId: nativeId, reason: "Session " + nativeId + " (Old planning chat) has no registered writer or Captain",
        recovery: "A Captain archives it" },
      { kind: "queue_backlogged", executionId: "not-loaded", firstSeen: hourAgo, notifyOwner: false, source: "server",
        reason: "Waiting for writer capacity", recovery: "Wait for the affected capacity" });
    refresh();
    await tick();
    const rows = [...section("flags").querySelectorAll(".flag-row")];
    const nexts = rows.map(row => row.querySelector(".flag-next").textContent);
    assert(rows.length === 6 && rows[0].classList.contains("t-attn") && rows[0].textContent.includes("Move image uploads") &&
      nexts.join("|") === "You act next|" + "A Captain acts next|".repeat(3) + "A writer acts next|Nobody needs to act",
    "Owner flags lead, then rows follow who acts next: " + nexts.join("|"));
    const pair = flagRow("flags", "#155");
    assert(executions.slice(0, 2).every(id => pair.querySelector('a[href="/operator/executions/' + id + '"]')) &&
      pair.querySelector(".flag-ref").href === url && pair.querySelector(".flag-ref").textContent === "trainyobrain #155" &&
      pair.querySelector(".flag-what").textContent === "Merged without a recorded independent review." &&
      pair.querySelector(".flag-age").textContent === "41h",
    "Flags about one PR share a row that links both items and the PR");
    assert(flagRow("flags", "tests/visitor.spec.ts > shows times · churchtree") && flagRow("flags", "Session Old planning chat"),
      "Flags without an item name their test and repository or session");
    for (const row of rows) {
      assert(!/[0-9a-f]{12}|\d{4}-\d\d-\d\dT|\d s\b/.test(row.textContent + row.querySelector(".flag-age").title),
        "Collapsed flag omits hashes, raw timestamps and second counts: " + row.textContent);
      for (const cell of row.querySelectorAll(".flag-subject, .flag-what, .flag-next, .flag-age, button")) {
        const box = cell.getBoundingClientRect();
        assert(cell.scrollWidth <= cell.clientWidth + 1 && box.width > 0 && box.left >= 0 && box.right <= innerWidth,
          "Flag text is never cut off at " + innerWidth + "px: " + cell.textContent);
      }
      if (innerWidth <= 760) assert([...row.querySelectorAll("a, button")].every(node =>
        node.getBoundingClientRect().height >= 44 && node.getBoundingClientRect().width >= 44), "Phone flag targets are at least 44px");
    }
    toggleFlag(pair);
    const open = flagRow("flags", "#155");
    const control = open.querySelector("[data-flag-toggle]");
    const values = [...open.querySelectorAll("[data-copy]")].map(node => node.dataset.copy);
    assert(document.activeElement === control && control.getAttribute("aria-expanded") === "true" &&
      document.getElementById(control.getAttribute("aria-controls")) === open.querySelector(".flag-details") &&
      control.getAttribute("aria-label") === "Details for Add a practice mode and Track practice streaks",
    "The disclosure keeps focus and names its work and state");
    assert([flags[0].reason, flags[0].recovery, flags[0].firstSeen, flags[0].kind, flags[0].itemId, executions[1], url]
      .every(value => values.includes(value)) && open.textContent.includes(sha),
    "Expanded flags retain exact copyable evidence, recovery, IDs and timestamps");
    assert(document.documentElement.scrollWidth <= innerWidth + 1, "Expanded flags do not widen the page");
    toggleFlag(open);
    assert(!flagRow("flags", "#155").querySelector(".flag-details"), "Flag details collapse again");
    flags[0] = { ...flags[0], notifyOwner: true };
    refresh();
    await tick();
    assert(!flagRow("flags", "#155") && flagRow("needs", "#155").querySelectorAll(".flag-titles > a").length === 2,
      "An owner notice keeps its PR's other flags in the same row");
    flags.splice(0, flags.length, ...Array.from({ length: 23 }, (_, index) => ({ ...merged("bulk-" + index, "Waiting"),
      kind: "queue_backlogged" })));
    refresh();
    await tick();
    const fold = section("flags").querySelector('[data-kind="more-flags"]');
    assert(!fold.open && fold.querySelector("summary").textContent.includes("3 more") &&
      fold.querySelectorAll(".flag-row").length === 3, "A deep flag list folds after 20 rows");
    flagSubjects = {};
    flags.splice(0, flags.length, ...saved);
    refresh();
    await tick();
  }
  function checkNeedsRows() {
    const needs = section("needs");
    const group = flagRow("needs", "67 sessions");
    assert(needs.querySelector("h2 .count").textContent === "4 items on this page" &&
      group.textContent.includes("67 sessions") && group.textContent.includes("You act next") &&
      group.classList.contains("t-attn") && !group.querySelector(".flag-details"),
    "Four owner items and 67 folded operational notices have separate counts");
    for (const row of [waiting, waitingSecond]) {
      const title = item(row.id);
      const line = title.closest(".line");
      const action = document.getElementById(title.getAttribute("aria-describedby"));
      assert(title.textContent === row.title && action?.textContent === "Review and reply" &&
        !line.querySelector(".reason, .stage, .age, .writer, .chip") &&
        Boolean(line.compareDocumentPosition(group) & Node.DOCUMENT_POSITION_FOLLOWING) &&
        title.clientWidth > 0 && action.getBoundingClientRect().right <= line.getBoundingClientRect().right,
      "A collapsed request shows its title and action ahead of notices at " + innerWidth + "px");
    }
    const approval = needs.querySelector('[data-scout="approved"]');
    assert(Boolean(approval.compareDocumentPosition(group) & Node.DOCUMENT_POSITION_FOLLOWING) &&
      !calls.some(([id]) => id === waiting.id || id === waitingSecond.id),
    "Approval controls stay above notices and collapsed requests use only list data");
    toggleFlag(group);
    const open = flagRow("needs", "67 sessions");
    assert(open.querySelectorAll(".flag-details > li").length === 67 &&
      open.querySelector(".flag-details").textContent.includes("Inspect the session handoff") &&
      document.activeElement === open.querySelector("[data-flag-toggle]"),
      "Expanded notices retain recovery evidence and keyboard focus");
    toggleFlag(open);
  }
  const status = () => root.querySelector('[role="status"]').textContent;
  const refresh = () => root.querySelector('[data-action="refresh"]').click();
  const contrastEvidence = [];
  function checkPalette() {
    const canvas = document.createElement("canvas");
    canvas.width = canvas.height = 1;
    const context = canvas.getContext("2d", { willReadFrequently: true });
    const luminance = color => {
      context.clearRect(0, 0, 1, 1);
      context.fillStyle = color;
      context.fillRect(0, 0, 1, 1);
      const rgb = [...context.getImageData(0, 0, 1, 1).data].slice(0, 3)
        .map(value => value / 255).map(value => value <= .04045 ? value / 12.92 : ((value + .055) / 1.055) ** 2.4);
      return rgb[0] * .2126 + rgb[1] * .7152 + rgb[2] * .0722;
    };
    const ratio = (a, b) => {
      const x = luminance(a), y = luminance(b);
      return (Math.max(x, y) + .05) / (Math.min(x, y) + .05);
    };
    const background = node => {
      for (let parent = node; parent; parent = parent.parentElement) {
        const color = getComputedStyle(parent).backgroundColor;
        if (color !== "rgba(0, 0, 0, 0)" && color !== "transparent") return color;
      }
      throw new Error("Missing actual icon surface");
    };
    const priorTheme = document.documentElement.dataset.theme;
    const surface = document.createElement("span");
    root.append(surface);
    for (const theme of ["light", "dark"]) {
      document.documentElement.dataset.theme = theme;
      const colors = selector => getComputedStyle(root.querySelector(selector)).color;
      assert(colors(".captains .t-run .mark-captain") !== colors(".mark-run"), theme + ": Captain is not Active blue");
      assert(new Set([...root.querySelectorAll(".captains .mark-captain")].map(node =>
        getComputedStyle(node).color)).size > 1, theme + ": Captain identities use distinct helmet colors");
      surface.style.color = theme === "light" ? "#1d5fbf" : "#79b8ff";
      assert(colors(".mark-run") === getComputedStyle(surface).color, theme + ": approved blue reaches Active spears");
      assert(colors(".glyph.t-wait") === colors(".glyph.t-idle") &&
        colors(".glyph.t-wait") !== colors(".glyph.t-attn"), theme + ": automatic waits are quiet, not attention");
      assert(colors(".glyph.t-handoff") !== colors(".glyph.t-ok") &&
        colors(".glyph.t-fail") !== colors(".glyph.t-attn"), theme + ": handoff/success and failure/attention differ");
      let iconMinimum = Infinity, textMinimum = Infinity;
      for (const token of ["--bg", "--surface", "--raised", "--hover"]) {
        surface.style.background = "var(" + token + ")";
        const bg = getComputedStyle(surface).backgroundColor;
        for (const text of ["--faint", "--accent", "--captain"]) {
          surface.style.color = "var(" + text + ")";
          assert(ratio(getComputedStyle(surface).color, bg) >= 4.5,
            theme + ": secondary text and every brand glint stop meet AA on " + token);
        }
        surface.style.color = "var(--line-strong)";
        assert(ratio(getComputedStyle(surface).color, bg) >= 3,
          theme + ": control boundaries meet non-text AA on " + token);
      }
      for (const glyph of root.querySelectorAll(".rows .glyph")) {
        const icon = glyph.querySelector("svg") || glyph;
        const color = getComputedStyle(icon).color;
        const adjacent = [background(glyph)];
        for (const token of ["--bg", "--surface", "--raised", "--hover"]) {
          surface.style.background = "var(" + token + ")";
          adjacent.push(getComputedStyle(surface).backgroundColor);
        }
        for (const bg of adjacent) {
          const value = ratio(color, bg);
          iconMinimum = Math.min(iconMinimum, value);
          assert(value >= 3, theme + ": " + glyph.title + " icon contrast " + value.toFixed(2));
        }
      }
      for (const node of root.querySelectorAll(".stage, .stat, .repo, .writer, .reason, .chip, .faint, .count, .counts")) {
        if (!node.getClientRects().length || !node.textContent.trim()) continue;
        const value = ratio(getComputedStyle(node).color, background(node));
        textMinimum = Math.min(textMinimum, value);
        assert(value >= 4.5, theme + ": text contrast " + value.toFixed(2) + " for " + node.className);
      }
      contrastEvidence.push({ theme, iconMinimum, textMinimum });
    }
    surface.remove();
    if (priorTheme) document.documentElement.dataset.theme = priorTheme;
    else delete document.documentElement.dataset.theme;
  }
  const addListener = EventTarget.prototype.addEventListener;
  const removeListener = EventTarget.prototype.removeEventListener;
  let rowClickRegistrations = 0;
  let rowClickRemovals = 0;
  let perRowRegistrations = 0;
  let perControlRegistrations = 0;
  EventTarget.prototype.addEventListener = function(type, listener, options) {
    if (this === root && type === "click") rowClickRegistrations++;
    if (type === "click" && this.matches?.(".line, button.title, button[data-report]")) perRowRegistrations++;
    if (this !== root && this instanceof Element) perControlRegistrations++;
    return addListener.call(this, type, listener, options);
  };
  EventTarget.prototype.removeEventListener = function(type, listener, options) {
    if (this === root && type === "click") rowClickRemovals++;
    return removeListener.call(this, type, listener, options);
  };
  const endpoint = { origin: "http://127.0.0.1:8000", kind: "Local" };
  let unmount = window.PhalanxOperatorBoard.mount(root, source, { endpoint });

  try {
    if (new URLSearchParams(location.search).has("selection")) {
      openReady = overviewReady = true;
      retainSnapshots = true;
      releaseOpen();
      releaseOverview();
      await tick();
      item("queue").click();
      await tick();
      assert(root.querySelector("#detail-queue .goal"), "Queued item detail loaded");
      result.textContent = "READY";
      return;
    }
    await tick();
    const lockup = root.querySelector(".brand-lockup");
    const header = root.querySelector(".bar");
    const headerMain = header.querySelector(".bar-main");
    const health = header.querySelector(".health");
    const actions = header.querySelector(".actions");
    const headerGroups = innerWidth <= 1100
      ? [headerMain.querySelector(".brand"), headerMain.querySelector(".board-navigation"), health, actions]
      : [...headerMain.children];
    const summary = header.querySelector(".bar-meta");
    const crest = lockup.querySelector(".brand-crest");
    const cap = lockup.querySelector(".brand-rim-cap");
    const motto = lockup.querySelector(".brand-motto");
    const name = lockup.querySelector(".brand-name");
    const reducedBrand = matchMedia("(prefers-reduced-motion: reduce)").matches;
    const box = node => {
      const { x, y, width, height } = node.getBoundingClientRect();
      return { x, y, width, height };
    };
    const restingBox = box(lockup);
    assert(lockup.getAttribute("href") === "/operator/" &&
      lockup.getAttribute("aria-label") === "Phalanx — Push forward",
    "Brand is a labeled keyboard-accessible home link, not an inert animation control");
    assert(root.querySelector(".brand .sub").textContent === "Scribe" &&
      getComputedStyle(root.querySelector(".brand .sub")).display !== "none",
    "Scribe remains a visible product label on every viewport");
    const expectedGroups = innerWidth <= 1100
      ? ["brand", "board-navigation", "health", "actions"]
      : ["brand", "board-navigation", "bar-end"];
    assert(headerGroups.length === expectedGroups.length &&
      headerGroups.every((node, index) => node.classList.contains(expectedGroups[index])) &&
      summary.getAttribute("aria-label") === "Workspace summary and applied filters",
    "Brand, primary navigation, live controls and workspace metrics have explicit groups");
    assert(actions.querySelectorAll(".tool-button").length >= 5,
      "Every primary action remains present");
    assert(actions.querySelector("#operator-account summary[aria-label='Account']")?.tabIndex >= 0,
      "The account control remains present, labeled, and keyboard-accessible");
    for (const control of actions.querySelectorAll(".tool-button")) {
      const nativeDisclosure = control.tagName === "SUMMARY" && control.closest("details") &&
        !control.hasAttribute("tabindex");
      assert(control.getAttribute("aria-label")?.trim() && (control.tabIndex >= 0 || nativeDisclosure),
        "Icon-only actions retain an accessible name and keyboard focus");
    }
    const headerWidth = document.documentElement.clientWidth;
    const boxes = headerGroups.map(node => node.getBoundingClientRect());
    assert(header.scrollWidth <= headerWidth &&
      boxes.every(rect => rect.left >= 0 && rect.right <= headerWidth),
    "Header groups stay within the viewport at " + innerWidth + "px");
    for (let left = 0; left < boxes.length; left++) for (let right = left + 1; right < boxes.length; right++) {
      const a = boxes[left], b = boxes[right];
      assert(a.right <= b.left || b.right <= a.left || a.bottom <= b.top || b.bottom <= a.top,
        "Header groups do not overlap at " + innerWidth + "px");
    }
    if (innerWidth > 1100) {
      assert(boxes.every(rect => rect.top < boxes[0].bottom && rect.bottom > boxes[0].top) &&
        boxes[1].left >= boxes[0].right && boxes[1].right <= boxes[2].left,
      "Desktop aligns navigation between the brand and operator controls: " +
        JSON.stringify(boxes.map(({ x, y, width, height }) => ({ x, y, width, height }))));
    } else if (innerWidth <= 1100) {
      assert(boxes[1].top >= boxes[0].bottom &&
        (innerWidth <= 480
          ? boxes[2].top >= boxes[1].bottom && boxes[3].top >= boxes[2].bottom
          : boxes[2].top < boxes[1].bottom && boxes[2].bottom > boxes[1].top &&
            boxes[3].top >= boxes[1].bottom),
      "Narrow header places live context alongside or below navigation before actions: " +
        JSON.stringify(boxes.map(({ x, y, width, height }) => ({ x, y, width, height }))));
    }
    const originalHealthMarkup = health.innerHTML;
    const originalHealthClass = health.className;
    health.className = "health h-down";
    health.querySelector("strong").textContent = "Disconnected";
    health.querySelector(".health-note").textContent = "showing data from December 11, 2026, 12:00:00 AM";
    health.querySelector(".health-endpoint").textContent = "phalanx-operator.prod.example-company.com";
    const overlaps = (a, b) => a.left < b.right && b.left < a.right &&
      a.top < b.bottom && b.top < a.bottom;
    const disconnectedHealthBox = health.getBoundingClientRect();
    assert(!overlaps(lockup.getBoundingClientRect(), disconnectedHealthBox) &&
      !overlaps(root.querySelector(".brand .sub").getBoundingClientRect(), disconnectedHealthBox),
    "Long disconnected status and custom endpoint do not overlap rendered brand content at " +
      innerWidth + "px: " + JSON.stringify({
        brand: box(lockup), product: box(root.querySelector(".brand .sub")), health: box(health)
      }));
    health.innerHTML = originalHealthMarkup;
    health.className = originalHealthClass;
    if (innerWidth <= 1100 || headerOnly) {
      overviewReady = true;
      releaseOverview();
      openReady = true;
      releaseOpen();
      await tick();
      assert(health.textContent.includes("Live") && health.textContent.includes("Local") &&
        summary.querySelector(".counts").textContent.includes("200 running"),
      "Live/source context and global summary metrics remain visible: " +
        JSON.stringify({ health: health.textContent, counts: summary.querySelector(".counts").textContent }));
      checkClaudeUsage();
      checkClosedTiming();
      checkCompactRows();
      await checkOpenCaptains();
      checkNeedsRows();
      await checkFlagRows();
      if (innerWidth <= 760) {
        item("blocked").closest(".line").lastElementChild.click();
        await tick();
        const detail = document.getElementById(item("blocked").getAttribute("aria-controls"));
        assert(item("blocked").getAttribute("aria-expanded") === "true" &&
          upstreamIds.every(id => detail?.querySelector(`a[href="/operator/items/${id}"]`)?.getClientRects().length),
        "Clicking the narrow summary expands the item with both prerequisite links");
      }
      if (checkActiveLayout) {
        const rows = [...section("active").querySelectorAll(".line")];
        const cells = selector => rows.map(row => row.querySelector(selector));
        const ages = cells(".age");
        const ageStarts = ages.map(age => {
          const prefix = document.createRange();
          prefix.selectNode(age.firstChild);
          return prefix.getBoundingClientRect().left;
        });
        assert(rows.length === 3 && new Set(ages.map(age => age.textContent)).size === 3,
          "Active layout uses mixed states and relative age lengths");
        if (innerWidth > 760) {
          for (const selector of [".repo", ".stage", ".age", ".pr", ".writer", ".reason"]) {
            assert(new Set(cells(selector).map(cell => box(cell).x)).size === 1,
              "Active " + selector + " cells share a column");
          }
          assert(new Set(ageStarts).size === 1 && ageStarts[0] === box(ages[0]).x,
            "Active age text starts at the column edge: " + ageStarts.join(", "));
        } else {
          assert(ages.every((age, i) => box(age).x > box(cells(".stage")[i]).x &&
            Math.abs(box(age).y - box(cells(".stage")[i]).y) < 1 && age.scrollWidth <= age.clientWidth),
          "Narrow Active rows keep complete ages inline after the stage");
        }
      }
      result.textContent = "PASS";
      result.dataset.status = "passed";
      return;
    }
    assert(motto.getBoundingClientRect().top > name.getBoundingClientRect().bottom &&
      motto.getBoundingClientRect().left >= lockup.querySelector("svg").getBoundingClientRect().right,
    "Motto remains below PHALANX and to the right of the shield");
    assert(getComputedStyle(motto).fontStyle === "italic" &&
      getComputedStyle(motto, "::before").height === "1px" &&
      getComputedStyle(motto, "::after").height === "1px", "Engraved italic retains its fine rules");
    assert([...lockup.querySelectorAll("use")].every(node =>
      node.getAttribute("href").includes("phalanx-brand.svg#")) &&
      !lockup.querySelector("path"), "All shield instances reuse the canonical SVG");
    assert(lockup.getAnimations({ subtree: true }).length === 0, "Brand has no idle animation");
    lockup.focus({ preventScroll: true });
    await new Promise(resolve => setTimeout(resolve, 650));
    const crestStyle = getComputedStyle(crest);
    assert(JSON.stringify(box(lockup)) === JSON.stringify(restingBox), "Focus motion never shifts layout");
    if (reducedBrand) {
      assert(crestStyle.transform === "none" && getComputedStyle(cap).opacity === "1" &&
        getComputedStyle(lockup.querySelector(".brand-rank-one")).opacity === "0" &&
        lockup.getAnimations({ subtree: true }).length === 0,
      "Actual reduced-motion preference preserves the static resting shield without transitions");
    } else {
      const transform = new DOMMatrixReadOnly(crestStyle.transform);
      assert(transform.m41 === 0 && transform.m42 === -16 &&
        getComputedStyle(cap).opacity === "0" &&
        getComputedStyle(lockup.querySelector(".brand-tip-outline")).opacity === "1" &&
        +getComputedStyle(lockup.querySelector(".brand-rank-one")).opacity === .23,
      "Keyboard focus advances the existing chevron UP through the parted rim with formation trail: " +
        JSON.stringify({ transform: crestStyle.transform, cap: getComputedStyle(cap).opacity,
          tip: getComputedStyle(lockup.querySelector(".brand-tip-outline")).opacity,
          rank: getComputedStyle(lockup.querySelector(".brand-rank-one")).opacity, reducedBrand }));
    }
    if (lockup.matches(":focus-visible")) {
      assert(getComputedStyle(lockup).outlineStyle !== "none", "Keyboard focus remains visible");
    }
    lockup.blur();
    await new Promise(resolve => setTimeout(resolve, 650));
    result.dataset.brand = JSON.stringify({ reduced: reducedBrand, width: innerWidth,
      lockup: restingBox, motto: box(motto), motion: "upward-only", layoutShift: false });
    assert(root.querySelector(".health").textContent.includes("Connecting") &&
      !root.querySelector(".h-live"), "Live waits for every initial read, including overview");
    overviewReady = true;
    releaseOverview();
    await tick();
    assert(!root.querySelector(".h-live"), "A delayed initial open read cannot show Live");
    openReady = true;
    releaseOpen();
    await tick();
    assert(root.querySelector(".h-live"), "Live appears after all enabled reads succeed");
    assert(health.textContent.includes("Live") && health.textContent.includes("Local") &&
      summary.querySelector(".counts").textContent.includes("200 running"),
    "Live/source context and global summary metrics remain visible");
    const listCalls = () => calls.filter(call => call[0] === "open" || call[0] === "closed");
    assert(listCalls().length === 2 && listCalls().every(call => call[2] > 0 && call[2] <= 100),
      "Initial reads are two bounded lists");
    checkNeedsRows();
    const scoutTiming = window.PhalanxOperatorHelpers.scoutTiming;
    const clock = Date.parse("2026-11-30T19:00:00Z");
    const future = "2026-11-30T19:30:00Z";
    const past = "2026-11-30T18:30:00Z";
    const scheduled = { state: "configured", settings: { enabled: true, cadence_minutes: 60, due_at: future } };
    const local = new Intl.DateTimeFormat(undefined, { dateStyle: "medium", timeStyle: "long" }).format(Date.parse(future));
    assert(scoutTiming(scheduled, clock).includes(local + " (in 30 minutes)") &&
      scoutTiming(scheduled, clock).startsWith("Next scan due at"),
    "Schedule includes visible local date/time/timezone, relative timing and eligibility rather than an exact-start promise");
    const overdue = { ...scheduled, settings: { ...scheduled.settings, due_at: past } };
    assert(scoutTiming(overdue, clock).startsWith("Scan due since") &&
      scoutTiming(overdue, clock).includes("30 minutes ago") &&
      scoutTiming(overdue, clock).includes("Captain wake"), "Overdue scans wait for a wake, not a fictional future run");
    assert(scoutTiming(scheduled, Date.parse(future)).startsWith("Scan due since"),
      "The relative clock crosses from future eligibility to due at the boundary");
    const active = { ...overdue, state: "running", last_pass: { completed_at: null } };
    assert(scoutTiming(active, clock) === "Scan in progress. Pages advance on Captain wakes. " +
      "The next scan is scheduled 60 minutes after this scan finishes.",
    "An active pass never presents its old due timestamp as the next run");
    const retry = { ...active, state: "failed", last_pass: { retry_at: future } };
    assert(scoutTiming(retry, clock).startsWith("Retry no earlier than " + local + " (in 30 minutes)") &&
      scoutTiming(retry, clock).includes("same scan"), "Retry uses retry_at, not the original due time or a new scan");
    assert(scoutTiming({ ...retry, last_pass: { retry_at: past } }, clock).startsWith("Retry eligible since"),
      "Overdue retries do not claim to be running");
    assert(scoutTiming({ ...retry, last_pass: {}, resume_trigger: "Restore access." }, clock) ===
      "Scan interrupted. Restore access.", "Missing retry time surfaces recovery without inventing a schedule");
    assert(scoutTiming({ ...active, settings: { ...active.settings, enabled: false } }, clock) ===
      "Scouting is disabled. No scan is scheduled.", "Disabled settings override retained pass history");
    assert(scoutTiming({ ...scheduled, settings: { enabled: true, due_at: "invalid" } }, clock).includes("unavailable"),
      "Invalid timing is explicit, never a fabricated due time");
    assert(scoutTiming({ ...scheduled, last_pass: { completed_at: past } }, clock).startsWith("Next scan due at"),
      "Completed history uses the next configured due time");
    const scoutDetails = () => section("issue-scout").querySelector("details");
    const scoutSummary = () => scoutDetails().querySelector("summary");
    const noScoutTimes = () => !section("issue-scout").querySelector("time, [data-scout-timing]") &&
      !/ago|due since|Last scan|2026-|retry no earlier/i.test(section("issue-scout").textContent);
    assert(!scoutDetails().open && !scoutDetails().querySelector("ul").checkVisibility() &&
      scoutSummary().textContent.includes("Interrupted") &&
      scoutSummary().textContent.includes("2 need owner approval") &&
      section("issue-scout").querySelector(".warn").checkVisibility() &&
      section("issue-scout").querySelector(".warn").textContent.includes("Failure: github (HTTP 403)") &&
      section("issue-scout").querySelector(".warn").textContent.includes("Restore GitHub access"),
    "Scouting collapses routine counters while keeping status, approval needs and recovery visible");
    scoutSummary().focus();
    assert(document.activeElement === scoutSummary(), "Native scouting disclosure is keyboard focusable");
    scoutSummary().click();
    assert(scoutDetails().open && scoutDetails().querySelector("ul").checkVisibility() &&
      scoutDetails().textContent.includes("page 2") &&
      scoutDetails().textContent.includes("Imported into work: 3") &&
      scoutDetails().textContent.includes("Skipped issues: 14") && noScoutTimes(),
    "Expanded scouting retains accurate counts and cursor without timestamps or ages");
    scoutState = "running";
    refresh();
    await tick();
    assert(scoutSummary().textContent.includes("In progress") && scoutDetails().open &&
      document.activeElement === scoutSummary() && noScoutTimes() &&
      !section("issue-scout").textContent.includes("Failure:"),
    "Live updates retain open disclosure and focus while removing historical failure");
    scoutSummary().click();
    for (const [state, expected] of [["configured", "Scheduled"], ["due", "Due"], ["disabled", "Disabled"]]) {
      scoutState = state;
      scoutCompleted = true;
      refresh();
      await tick();
      assert(!scoutDetails().open && scoutSummary().textContent.includes(expected) && noScoutTimes() &&
        !section("issue-scout").textContent.includes("Durable cursor"),
      state + " scouting stays compact and timestamp-free, including completed scan history");
      scoutSummary().click();
      assert(scoutDetails().open && noScoutTimes(), state + " expanded scouting has no timestamps");
      scoutSummary().click();
    }
    scoutState = "running";
    scoutCompleted = false;
    result.dataset.scout = "passed";
    assert([...section("needs").querySelectorAll("img")].every(image => image.closest(".runtime-icon")) &&
      section("needs").textContent.includes("<img src=x>"), "Scouted author is untrusted text");
    const scoutButton = name => [...section("needs").querySelectorAll("button")].find(node => node.textContent === name);
    scoutButton("Approve intake").click();
    await tick();
    assert(section("issue-scout").textContent.includes("Approved, awaiting recheck (not queued): 1"),
      "Approval remains visibly distinct from queued intake after the decision row leaves Needs you");
    scoutButton("Decline").click();
    await tick();
    assert(JSON.stringify(scoutDecisions.map(row => row.slice(0, 2))) === '[[1,"approved"],[2,"declined"]]' &&
      scoutDecisions.every(row => row[2].length === 64), "Needs you sends explicit revision-bound owner decisions");
    assert(!scoutButton("Approve intake") && !scoutButton("Decline"),
      "Resolved scouting decisions leave Needs you without fabricating a queued work row");
    assert(!scoutSummary().textContent.includes("owner approval") && !scoutDetails().open,
      "Zero approval needs stay out of the default summary after owner decisions");
    scoutSummary().click();
    assert(scoutDetails().textContent.includes("Approved, awaiting recheck (not queued): 1") &&
      scoutDetails().textContent.includes("Imported into work: 3") &&
      scoutDetails().querySelector("ul").scrollWidth <= scoutDetails().clientWidth,
    "Expanded approval count is not imported work and fits the available width");
    scoutSummary().click();
    result.dataset.scoutLayout = JSON.stringify({ width: innerWidth,
      height: section("issue-scout").getBoundingClientRect().height,
      overflow: section("issue-scout").scrollWidth > section("issue-scout").clientWidth });
    const activeAge = item("run").closest("li").querySelector(".age");
    const queuedAge = item("queue").closest("li").querySelector(".age");
    assert(activeAge.textContent.startsWith("active ") &&
      activeAge.querySelector("time").dateTime === now,
      "A newly active writer uses activation, not its hour-old intake or stage clock");
    assert(queuedAge.textContent.startsWith("queued ") &&
      queuedAge.querySelector("time").dateTime === hourAgo,
      "Never-active queue age is explicitly labeled and retains intake time");
    assert([activeAge, queuedAge].every(node => node.scrollWidth <= node.clientWidth),
      "Clock labels and durations remain visible without truncation");
    assert(root.querySelector(".counts").textContent.includes("200 running") &&
      root.querySelector(".counts").textContent.includes("9790 queued and waiting"),
    "Home counts cover the entire queue, not the loaded page");
    assert(item("run").closest("li").querySelector(".reason").textContent === running.nextAction,
      "Running rows retain the server's next action");
    const manager = id => item(id).closest("li").querySelector(".item-captain");
    assert(manager("run").title === "cap-1" && !manager("wait"),
      "The running summary identifies its Captain while the collapsed question prioritizes the owner action");
    assert(manager("queue").title === "Captain unassigned" && manager("resumed").title === "Captain unassigned",
      "A never-assigned item and an item with an ended writer both show as unassigned");
    const target = window.PhalanxOperatorBoard.sessionTarget;
    assert(target({ sessionLink: sessionLink(copilotUrl) }).url === copilotUrl &&
      target({ sessionLink: sessionLink(codexUrl) }).url === codexUrl, "Server-resolved links retain their host");
    assert(!target({ sessionId: nativeId }).url && !target({ sessionRef: nativeId }).url &&
      !target({ runtime: "copilot-cli", sessionId: nativeId }).url, "Legacy identity never guesses its provider");
    assert(!target({ sessionUrl: copilotUrl }).url, "Browser never resolves a raw session reference");
    for (const availability of ["missing", "deleted"]) {
      const record = { sessionLink: { url: null, reason: "session " + availability } };
      assert(!target(record).url && target(record).reason.includes(availability),
      "Known " + availability + " session is explicitly unavailable");
    }
    assert(target({ sessionLink: sessionLink(copilotUrl) }).reason.includes("unverified"),
      "Recorded URL does not claim verified existence");
    const captainLinks = root.querySelectorAll('a[href="' + copilotUrl + '"]');
    assert(captainLinks.length >= 3 && [...captainLinks].every(link => link.tabIndex === 0),
      "Helmet, Captain name and writer are native keyboard-accessible links");
    const helmetLink = [...captainLinks].find(link => link.querySelector(".mark-captain"));
    helmetLink.focus();
    const enter = new KeyboardEvent("keydown", { key: "Enter", bubbles: true, cancelable: true });
    helmetLink.dispatchEvent(enter);
    assert(document.activeElement === helmetLink && !enter.defaultPrevented,
      "Keyboard activation retains native browser external-app confirmation");
    assert(item("run").closest("li").querySelector('a.writer[href="' + copilotUrl + '"]') &&
      item("resumed").closest(".sec-queued").querySelector('a.writer[href="' + codexUrl + '"]') &&
      !item("queue").closest("li").querySelector("a.writer"), "Only writer-bound open rows link to sessions");
    const concurrency = source.concurrencyControl;
    const settingsSummary = concurrency.querySelector("summary");
    const settingsInput = concurrency.querySelector("input");
    assert(root.querySelector(".actions #operator-settings") === concurrency &&
      settingsSummary.getAttribute("aria-label") === "Settings",
    "Toolbar reparents the canonical settings node instead of duplicating settings");
    settingsSummary.click();
    await tick();
    assert(concurrency.open && document.activeElement === settingsInput, "Settings disclosure focuses its existing input");
    assert(concurrency.querySelector("p").getBoundingClientRect().bottom <=
      concurrency.querySelector("form").getBoundingClientRect().top, "Canonical settings body stays in one non-overlapping panel");
    settingsInput.value = "7";
    root.querySelector('[data-action="search"]').click();
    assert(!concurrency.open, "Opening search closes canonical settings");
    settingsSummary.click();
    await tick();
    assert(root.querySelector("#board-search").hidden && settingsInput.value === "7",
      "Settings closes search and retains its canonical form state");
    settingsInput.dispatchEvent(new KeyboardEvent("keydown", { key: "Escape", bubbles: true }));
    assert(!concurrency.open && document.activeElement === settingsSummary, "Settings Escape restores summary focus");
    const filterTrigger = root.querySelector('[data-action="filters"]');
    const filterPanel = root.querySelector("#board-filters");
    filterTrigger.click();
    const dropdown = filterPanel.querySelector("details");
    dropdown.open = true;
    dropdown.querySelector("input").focus();
    dropdown.querySelector("input").dispatchEvent(new KeyboardEvent("keydown", {
      key: "Escape", bubbles: true, cancelable: true
    }));
    assert(!dropdown.open && !filterPanel.hidden && document.activeElement === dropdown.querySelector("summary"),
      "Nested Escape closes only the innermost popover and restores its focus");
    dropdown.querySelector("summary").dispatchEvent(new KeyboardEvent("keydown", {
      key: "Escape", bubbles: true, cancelable: true
    }));
    assert(filterPanel.hidden && document.activeElement === filterTrigger,
      "The next Escape closes the parent disclosure and restores its trigger");
    filterTrigger.querySelector("path").dispatchEvent(new MouseEvent("click", { bubbles: true }));
    const filterInput = dropdown.querySelector("input");
    filterInput.value = " example/service ";
    filterInput.dispatchEvent(new Event("input", { bubbles: true }));
    assert(dropdown.querySelector(".filter-value").textContent === "example/service" &&
      dropdown.classList.contains("is-selected"), "Delegated filter input updates its summary");
    dropdown.querySelector("summary").click();
    const secondDropdown = filterPanel.querySelectorAll("details")[1];
    secondDropdown.querySelector("summary").click();
    assert(!dropdown.open && secondDropdown.open, "Delegated filter summaries close sibling dropdowns");
    filterTrigger.click();
    const themeButton = root.querySelector('[data-action="theme"]');
    const storedTheme = localStorage.getItem("phalanx-board-theme");
    const viewTransition = document.startViewTransition;
    let transitionCalls = 0;
    document.startViewTransition = apply => { transitionCalls++; apply(); };
    localStorage.setItem("phalanx-board-theme", "auto");
    for (const choice of ["dark", "light", "auto"]) {
      themeButton.querySelector("path").dispatchEvent(new MouseEvent("click", { bubbles: true }));
      assert(localStorage.getItem("phalanx-board-theme") === choice &&
        (document.documentElement.dataset.theme || "auto") === choice &&
        themeButton.getAttribute("aria-label").startsWith("Theme: " + choice + "."),
      "Delegated theme cycle updates storage, document and label together: " + choice);
    }
    assert(transitionCalls === (matchMedia("(prefers-reduced-motion: reduce)").matches ? 0 : 3),
      "Theme cycling preserves transitions and reduced-motion behavior");
    document.startViewTransition = viewTransition;
    if (storedTheme === null) localStorage.removeItem("phalanx-board-theme");
    else localStorage.setItem("phalanx-board-theme", storedTheme);
    themeButton.focus();
    themeButton.dispatchEvent(new KeyboardEvent("keydown", { key: "Escape", bubbles: true }));
    assert(themeButton.classList.contains("tooltip-dismissed"), "Delegated Escape dismisses a tool tooltip");
    themeButton.querySelector("path").dispatchEvent(new PointerEvent("pointerover", { bubbles: true }));
    assert(!themeButton.classList.contains("tooltip-dismissed"), "Delegated pointer entry restores a tool tooltip");
    const createButton = root.querySelector('[data-action="create"]');
    createButton.querySelector("path").dispatchEvent(new MouseEvent("click", { bubbles: true }));
    assert(newItemRequests.length === 1 && newItemRequests[0] === createButton,
      "Nested New control delegates once with its original trigger");
    settingsSummary.click();
    await tick();
    result.click();
    assert(!concurrency.open && settingsInput.value === "7",
      "Outside click closes the shared settings popover without clearing its form");
    assert(listCalls().every(call => call[2] > 0 && call[2] <= 100), "Refreshed reads remain bounded lists");
    assert(section("needs").contains(item("wait")) && !section("needs").textContent.includes(waiting.waitReason),
      "The input wait stays discoverable without repeating its detail");
    assert(section("needs").textContent.includes("No Captain is running"), "Owner-notify flag without an item needs the owner");
    assert(section("active").contains(item("run")) && section("queued").contains(item("queue")), "Active and queued split");
    assert(item("queue").closest("li").textContent.includes("draft only"), "Open draft-only policy is visible");
    const noCaptainReason = "No live active Captain with pickup authority";
    const pickupFlag = (executionId, itemId, reason = noCaptainReason) => ({
      kind: "pickup_blocked", executionId, itemId, reason,
      recovery: "Start or heartbeat an authorized Captain", firstSeen: hourAgo, notifyOwner: true, source: "server"
    });
    const noLive = flags.find(flag => flag.kind === "no_live_captain");
    flags.splice(flags.indexOf(noLive), 1);
    captainlessPickup = [
      pickupFlag(queued.id, queued.itemId),
      pickupFlag(resumed.id, resumed.itemId, noCaptainReason + "; previous Captain is stale"),
      pickupFlag("off-page", "item-off-page")
    ];
    const differentBlocker = pickupFlag(blocked.id, blocked.itemId, "Repository checkout mapping is missing");
    const derivedPickup = captainlessPickup[0];
    const storedPickup = { ...pickupFlag("stored-off-page", "stored-item", noCaptainReason + "; review independently"),
      source: "stored", recovery: "Review the stored pickup alert" };
    const storedHeartbeat = { ...noLive, source: "stored", reason: "Separate heartbeat notice",
      recovery: "Review the stored heartbeat alert" };
    flags.push(noLive, differentBlocker, derivedPickup, storedPickup, storedHeartbeat);
    const previousCaptains = captains.slice();
    captains.splice(0, captains.length, ...previousCaptains.map(captain => ({ ...captain, live: false })));
    refresh();
    await tick();
    const pickupGroup = () => section("needs").querySelector('[data-kind="captainless-pickup"]');
    const pickupDisclosure = pickupGroup();
    assert(pickupDisclosure && !pickupDisclosure.open && pickupDisclosure.querySelector("summary").textContent.includes("3 waiting"),
      "One collapsed entry counts every affected execution, including off-page work");
    assert(!pickupReads.length && !pickupDisclosure.querySelector("a"),
      "Closed disclosure neither fetches nor renders pickup links");
    assert(section("needs").querySelector("h2 .count").textContent === "3 items on this page" &&
      section("needs").querySelector('.flag-row a[href="/operator/executions/stored-off-page"]') &&
      flagRow("needs", "No Captain is running") &&
      section("needs").contains(item("wait")) && section("needs").contains(item("blocked")) &&
      section("queued").contains(item("queue")) && section("queued").contains(item("resumed")),
      "Captain-less pickup collapses without hiding owner questions or other blockers");
    pickupDisclosure.querySelector("summary").click();
    await tick();
    assert(pickupReads.length === 1 && pickupGroup().open && pickupGroup().textContent.includes("No Captain is running") &&
      !pickupGroup().querySelector('a[href="/operator/executions/off-page"]'),
    "The first page is bounded and the disclosure retains heartbeat recovery");
    pickupGroup().querySelector('[data-direction="older"]').click();
    await tick();
    assert(pickupGroup().open && pickupGroup().querySelector('a[href="/operator/executions/off-page"]') &&
      pickupGroup().querySelector("summary").textContent.includes("3 waiting"),
    "Paging reveals the off-page link without changing the total");
    const sharedWork = { ...pickupFlag("off-page", "item-off-page"), kind: "active_overdue", notifyOwner: false };
    flags.push(sharedWork);
    refresh();
    await tick();
    const inFlags = () => flagRow("flags", "Still running after 90 minutes");
    toggleFlag(inFlags());
    const detailIds = [...root.querySelectorAll(".flag-details")].map(node => node.id);
    assert(detailIds.length === 1 && inFlags().contains(document.activeElement) &&
      document.getElementById(inFlags().querySelector("[data-flag-toggle]").getAttribute("aria-controls")).closest(".sec-flags"),
      "Work in both the pickup and Flags lists expands and keeps focus only where it was opened");
    toggleFlag(inFlags());
    flags.splice(flags.indexOf(sharedWork), 1);
    flags.splice(flags.indexOf(noLive), 1);
    captainlessPickup = [];
    captains.splice(0, captains.length, ...previousCaptains);
    refresh();
    await tick();
    assert(!pickupGroup() && section("needs").contains(item("blocked")) && section("needs").contains(item("wait")) &&
      section("needs").contains(item("queue")) && flagRow("needs", "no Captain can pick it up") &&
      flagRow("needs", "No Captain is running"),
      "Without a pickup group, no pickup or heartbeat alert is suppressed");
    for (const flag of [derivedPickup, storedPickup, storedHeartbeat]) flags.splice(flags.indexOf(flag), 1);
    flags.splice(flags.indexOf(differentBlocker), 1, noLive);
    refresh();
    await tick();
    const backlog = flagRow("flags", "Waiting longer than usual for a writer");
    assert(backlog.classList.contains("t-info") && backlog.textContent.includes("Nobody needs to act") &&
      backlog.querySelector(".sr-only").textContent === "information" && !backlog.querySelector(".pennant"),
      "Normal backlog has a labeled, non-alarm information marker");
    assert(backlog.querySelector('a[href="/operator/executions/queue"]').textContent === queued.title &&
      backlog.querySelector("time.flag-age"), "Backlog names its work and retains its link and age");
    assert(item("queue").closest("li").querySelector(".chip.c-info"), "Backlog row chip uses restrained information styling");
    assert(flagRow("flags", "Ready for over an hour with no writer").classList.contains("t-wait"),
      "An overdue dispatch says what happened");
    const savedFlags = flags.slice();
    const capacityFlag = flags.find(flag => flag.kind === "queue_backlogged");
    flags.splice(0, flags.length, capacityFlag);
    refresh();
    await tick();
    assert(!section("flags").querySelector("h2 .t-wait") &&
      [...root.querySelectorAll(".counts li")].find(node => node.textContent.includes(" flags")).className === "",
      "Backlog alone does not turn the section or summary count into a warning");
    flags[0] = savedFlags.find(flag => flag.kind === "deployed");
    refresh();
    await tick();
    assert(!section("flags").querySelector("h2 .t-wait") &&
      [...root.querySelectorAll(".counts li")].find(node => node.textContent.includes(" flags")).className === "" &&
      section("flags").querySelector(".flag-row.t-ok .mark-flag"),
      "Successful deployment flags retain their shape without warning severity");
    flags[0] = { ...capacityFlag, kind: "captain_idle_with_work", reason: "Dispatch overdue: capacity released" };
    refresh();
    await tick();
    assert(item("queue").closest("li").querySelector(".chip.c-warn") &&
      section("flags").textContent.includes("Ready for over an hour with no writer"), "Slot release refresh replaces information with overdue attention");
    flags.splice(0, flags.length, ...savedFlags);
    refresh();
    await tick();
    assert(item("draft").closest("li").textContent.includes("draft published"), "Draft delivery is not labeled ready");
    assert(item("run").closest("li").textContent.includes("PR changed after its last recorded version"), "Row carries its flag chip");
    assert(rowClickRegistrations === 1 && perRowRegistrations === 0,
      "Row clicks use one mount listener, not new listeners on rebuilt rows");
    assert(item("run").closest("li").textContent.includes("unconfirmed"), "Launching writer reads as unconfirmed");
    const captainLine = () => section("captains").querySelector(".captains li");
    assert(captainLine().textContent.includes("wakes 3") && captainLine().textContent.includes("compactions 0") &&
      captainLine().textContent.includes("focus:") && !section("captains").textContent.includes("abcdef1"),
      "Captain line labels native zero and retains wakes/focus without charter hash");
    const staleCaptainLine = () => section("captains").querySelector(".captains .t-attn");
    assert(!staleCaptainLine().textContent.includes("compactions"),
      "Missing runtime telemetry has no compaction badge");
    for (const count of [null, -1, 1.5, "2", Number.MAX_SAFE_INTEGER + 1]) {
      captains[1].compactionCount = count;
      refresh();
      await tick();
      assert(!staleCaptainLine().textContent.includes("compactions"),
        "Unknown or invalid runtime telemetry has no compaction badge: " + count);
    }
    const ended = () => section("captains").querySelector(".ended-captains");
    assert(!ended().open && ended().querySelector("summary").textContent === "Ended (1)", "Ended Captains collapsed by default");
    assert(ended().textContent.includes("compactions 2"), "Ended Captain retains session count");
    captains[2].compactionCount = 1;
    refresh();
    await tick();
    assert(captainLine().textContent.includes("compactions 1"), "Compaction telemetry refreshes on normal polling");
    captains[2].compactionCount = null;
    refresh();
    await tick();
    assert(!captainLine().textContent.includes("compactions") &&
      captainLine().textContent.includes("wakes 3") && captainLine().textContent.includes("focus:"),
      "Unavailable refreshed telemetry removes only the compaction badge");
    captains[2].launchBlocker = "Launch blocked: sign in";
    refresh();
    await tick();
    assert(captainLine().textContent.includes("Launch blocked: sign in"), "A launch blocker shows on its Captain");
    delete captains[2].launchBlocker;
    captains[2].compactionCount = 1;
    assert(section("captains").querySelector(".captains li").textContent.includes("cap-1"), "Live Captains sort first");
    assert([...section("captains").querySelectorAll(".captain-environment")].map(node => node.title).join("|") ===
      "GitHub Copilot app · workstation|Claude Code · workstation|Codex · laptop|Tooling unknown · Machine not reported by this Captain client",
      "Captain icons expose tooling and honest unknown metadata in details");
    checkCompactRows();
    await checkOpenCaptains();
    assert(/heartbeat \d+s ago/.test(section("captains").textContent), "Heartbeat age has context and ago");
    assert(section("captains").querySelector("time").getAttribute("aria-label").includes("T"), "Absolute time accessible");
    const formation = item("run").closest("li").querySelector(".mark-run");
    assert(formation?.querySelectorAll(".spear").length === 3 &&
      formation.getAttribute("aria-hidden") === "true" && formation.getAttribute("focusable") === "false" &&
      formation.parentElement.title === "running" &&
      formation.parentElement.querySelector(".sr-only").textContent === "running" &&
      !section("captains").querySelector(".mark-run"),
    "Running work has three spears, distinct from Captains, with unchanged accessible state");
    for (const [health, word] of [["run", "live"], ["attn", "stale"], ["muted", "ended"]]) {
      const row = section("captains").querySelector(".row.t-" + health);
      const glyph = row.querySelector(".glyph");
      const helmet = glyph.querySelector("svg.mark-captain");
      assert(helmet && helmet.getAttribute("aria-hidden") === "true" &&
        helmet.getAttribute("viewBox") === "0 0 64 64" &&
        [...helmet.querySelectorAll("path")].map(path => path.getAttribute("d")).join(";") ===
          "M7 29C4 15 15 3 31 3C43 3 52 9 57 17L50 22C43 14 35 12 28 15C21 18 19 23 19 29Z;" +
          "M17 33C17 23 24 17 33 17C44 17 50 24 50 34V36H37V43L46 47L41 61L24 52L29 37H16Z;" +
          "M14 37H23L18 52H9Z" &&
        [...helmet.querySelectorAll("path")].every(path => path.getAttribute("fill") === "currentColor") &&
        helmet.getAttribute("focusable") === "false" &&
        glyph.classList.contains("t-" + health) && glyph.title === word &&
        glyph.querySelector(".sr-only").textContent === word,
      "Captain helmet preserves " + word + " tone and accessible state text");
    }
    assert(item("queue").closest("li").querySelector(".mark-idle") &&
      item("external").closest("li").querySelector(".mark-wait"), "Queued and waiting have distinct shields");
    for (const id of ["ready", "short", "draft", "observed"]) {
      const glyph = item(id).closest("li").querySelector(".glyph");
      assert(glyph.querySelector(".mark-handoff") && glyph.querySelector(".sr-only").textContent ===
        (id === "draft" ? "draft published" : "ready for check in"), "Unmerged handoff keeps its outcome label: " + id);
    }
    for (const id of ["done", "report"]) {
      assert(item(id).closest("li").querySelector(".glyph.t-ok")?.textContent.includes("✓"),
        "Verified success retains the check mark: " + id);
    }
    assert(item("cancelled").closest("li").querySelector(".glyph.t-muted"), "Cancelled stays muted");
    const reduced = matchMedia("(prefers-reduced-motion: reduce)").matches;
    const spears = [...formation.querySelectorAll(".spear")].map(node => getComputedStyle(node));
    assert(spears.every(style => style.animationName === (reduced ? "none" : "formation")),
      "Active formation respects the actual reduced-motion preference");
    if (!reduced) {
      assert(spears.every(style => style.animationDuration === "2.2s") &&
        Math.abs(parseFloat(spears[1].animationDelay) - parseFloat(spears[0].animationDelay) - .44) < .001 &&
        Math.abs(parseFloat(spears[2].animationDelay) - parseFloat(spears[0].animationDelay) - .22) < .001,
      "Existing restrained wave retains its duration and left/center/right stagger");
    }
    assert(Math.abs(formation.getBoundingClientRect().width - 12) < .05 &&
      Math.abs(formation.getBoundingClientRect().height - 16) < .05,
      "Active keeps its normal dashboard size");
    checkPalette();
    assert(document.documentElement.scrollWidth <= innerWidth + 1, "Integrated icon rows do not widen the viewport");
    result.dataset.contrast = JSON.stringify(contrastEvidence);
    result.dataset.motion = reduced ? "reduced" : "normal";
    result.dataset.width = innerWidth;
    assert(root.querySelector(".flag-row .mark-notify") && root.querySelector(".flag-row .mark-flag") &&
      item("run").closest("li").querySelector(".chip .mark-flag"), "Red flags on both flag row kinds and chips");
    for (const id of ["done", "ready", "report"]) {
      assert(!item(id).closest("li").querySelector(".line > .reason").textContent.includes("wanted:"), "Met target has no shortfall: " + id);
    }
    const observedRow = item("observed").closest("li");
    assert(observedRow.querySelector(".stage").textContent === "Merge not verified" &&
      observedRow.querySelector(".reason").textContent === "wanted: merged",
    "A PR merged on GitHub without a verified delivery keeps the server's ready outcome");
    const awaiting = root.querySelector(".sec-awaiting");
    const recent = root.querySelector(".sec-recently-closed");
    assert(awaiting.querySelector("h2").textContent === "Awaiting merge2+" &&
      recent.querySelector("h2 .count").textContent === "16+" &&
      [ready, short].every(row => awaiting.contains(item(row.id))) &&
      item("ready").closest("li").querySelector("a.pr")?.href === ready.output.url &&
      !recent.contains(item("ready")) && !recent.contains(item("short")) && recent.contains(item("done")),
    "Awaiting merge counts and links open handoffs separately from Recently closed");
    closedBetweenReads = true;
    refresh();
    await tick();
    assert(root.querySelector(".sec-awaiting h2 .count").textContent === "1+" &&
      root.querySelector(".sec-recently-closed h2 .count").textContent === "17+" &&
      root.querySelectorAll('button[data-item="ready"]').length === 1 &&
      item("ready").closest("section").classList.contains("sec-recently-closed") &&
      item("ready").closest(".line").querySelector(".stage").textContent === "PR closed unmerged",
    "A handoff that closes between reads appears only in Recently closed and counts once");
    closedBetweenReads = false;
    noHandoffs = true;
    refresh();
    await tick();
    assert(!root.querySelector(".sec-awaiting") && !root.textContent.includes("No open ready handoffs") &&
      root.querySelector(".sec-recently-closed"),
    "Awaiting merge is hidden when there are no open ready handoffs");
    noHandoffs = false;
    refresh();
    await tick();
    assert(root.querySelector(".sec-awaiting h2 .count")?.textContent === "2+",
    "Awaiting merge reappears with its count once a handoff exists");
    const failedPrRow = item("fail-pr").closest("li");
    const failedOutputs = failedPrRow.querySelector(".line > .pr.outputs");
    assert(failedPrRow.querySelector(".stage").textContent === "failed" &&
      failedOutputs?.querySelector("button[data-report]")?.textContent === "report" &&
      failedOutputs.querySelector("a")?.textContent === "#9" &&
      failedOutputs.scrollWidth <= failedOutputs.clientWidth + 1,
    "A partial PR does not hide the stored failure report");
    const cancelledPrOutputs = item("cancelled-pr").closest("li").querySelector(".line > .pr.outputs");
    assert(cancelledPrOutputs?.querySelector("button[data-report]")?.textContent === "why" &&
      cancelledPrOutputs.querySelector("a")?.textContent === "#10",
    "Cancellation keeps its why report and the PR as a separate link");
    assert(item("short").closest("li").querySelector(".reason").textContent.endsWith("wanted: merged"), "Ready shortfall visible");
    assert(item("fail").closest("li").querySelector(".reason").textContent === "wanted: merged", "Failed shortfall visible");
    const cancelledRow = item("cancelled").closest("li");
    assert(cancelledRow.querySelector(".line").lastElementChild.textContent === cancelled.cancellation.reason &&
      !cancelledRow.querySelector(".stage").textContent &&
      !cancelledRow.querySelector(".name").textContent.includes(cancelled.cancellation.reason),
    "Cancellation explains why only in the final cell");
    assert(cancelledRow.querySelector(".pr").textContent === "why", "Cancellation report has a meaningful label");
    const group = root.querySelector(".cancel-group");
    assert(group && !group.open && group.querySelector("summary").textContent.includes("2 superseded items") &&
      group.contains(item("superseded-a")) && group.contains(item("superseded-b")) && !group.contains(item("superseded-c")),
    "Only adjacent cancellations for the same reason share a collapsed disclosure");
    for (const [from, to, key] of [["cancelled", "report", "ArrowDown"], ["report", "cancelled", "ArrowUp"]]) {
      item(from).focus();
      item(from).dispatchEvent(new KeyboardEvent("keydown", { key, bubbles: true }));
      assert(document.activeElement === item(to), "Keyboard navigation skips collapsed rows in both directions");
    }
    group.querySelector("summary").click();
    assert(group.open && [...group.querySelectorAll(".line > .reason-summary")]
      .map(node => node.textContent).join(", ") === "Superseded, Superseded",
    "Grouped items show the same short label in the final cell");
    await tick();
    item(superseded.id).click();
    await tick();
    assert(root.querySelector("#detail-" + superseded.id), "Grouped work can show its detail");
    root.querySelector(".cancel-group summary").click();
    await tick();
    supersededDetailFails = true;
    const detailReads = calls.filter(([id]) => id === superseded.id).length;
    refresh();
    await tick();
    assert(root.querySelector(".health strong").textContent === "Live" &&
      item(superseded.id).getAttribute("aria-expanded") === "false" &&
      calls.filter(([id]) => id === superseded.id).length === detailReads,
    "Closing the cancellation group collapses the detail and stops polling it");
    supersededDetailFails = false;
    root.querySelector(".cancel-group summary").click();
    await tick();
    item(superseded.id).click();
    await tick();
    assert(root.querySelector("#detail-" + superseded.id), "Detail is expanded before regrouping");
    regroupCancellations = true;
    supersededDetailFails = true;
    refresh();
    await tick();
    const regroupedReads = calls.filter(([id]) => id === superseded.id).length;
    refresh();
    await tick();
    const regrouped = root.querySelector('.cancel-group[data-group="superseded-new"]');
    assert(regrouped?.contains(item(superseded.id)) && !regrouped.open &&
      item(superseded.id).getAttribute("aria-expanded") === "false" &&
      root.querySelector(".health strong").textContent === "Live" &&
      calls.filter(([id]) => id === superseded.id).length === regroupedReads,
    "Refresh regrouping collapses hidden detail and stops polling it");
    regroupCancellations = false;
    supersededDetailFails = false;
    toggleFlag(flagRow("flags", "Captain session"));
    const endedFlag = flagRow("flags", "Captain session");
    assert(endedFlag.querySelector(".captain-ref.captain-ended .t-muted .mark-captain") &&
      endedFlag.querySelector(".captain-ref.captain-ended").textContent.includes("ended"),
    "Flag Captain reference uses a muted helmet and distinguishes ended");
    assert(/closed \d+s ago/.test(item("done").closest("li").querySelector(".age").textContent),
      "Closed age remains independent of check-in time");
    checkClosedTiming();
    ended().open = true;
    root.querySelector(".identity-legend").open = true;
    refresh();
    await tick();
    assert(ended().open, "Ended expansion survives refresh");
    assert(root.querySelector(".identity-legend").open, "Icon legend stays open across refresh");
    assert(item("wait").textContent === waiting.title &&
      [...root.querySelectorAll("img")].every(image => image.closest(".runtime-icon")), "Untrusted text stays text");
    assert(!root.querySelector('a[href^="javascript:"]'), "Unsafe link omitted");
    assert(section("closed").querySelector('a[href="' + success.output.url + '"]')?.textContent === "#1", "Closed PR link");
    assert(item("done").closest("li").querySelector(".chip.c-good > span:last-child")?.textContent === "Deployed",
           "Successful post-merge deployment is a non-warning chip on the closed row");
    item("wait").click();
    item("run").click();
    await tick();
    assert(pendingSignal.aborted, "Replaced detail aborted");
    assert(item("run").getAttribute("aria-expanded") === "true" && item("wait").getAttribute("aria-expanded") === "false", "One row expanded");
    pending(detailData(waiting, null));
    await tick();
    const detail = () => root.querySelector("#detail-run");
    assert(detail() && detail().previousElementSibling.contains(item("run")), "Detail opens in place under its row");
    retainSnapshots = true;
    const sectionsBefore = [...root.querySelector(".sections").children];
    const rowBefore = item("run");
    const detailBefore = detail();
    rowBefore.focus();
    let sectionRebuilds = 0;
    const observer = new MutationObserver(records => { sectionRebuilds += records.length; });
    observer.observe(root.querySelector(".sections"), { childList: true });
    refresh();
    await tick();
    observer.disconnect();
    assert(sectionRebuilds === 0 && sectionsBefore.every((node, index) =>
      node === root.querySelector(".sections").children[index]) &&
      rowBefore === item("run") && detailBefore === detail() && document.activeElement === rowBefore,
    "An unchanged poll rebuilds no sections and preserves expanded detail and focused row nodes");
    retainSnapshots = false;
    const usageBlock = detail().querySelector(".observed-usage");
    const usageText = usageBlock.textContent;
    for (const text of ["Observed usage", "Execution subtotal", "64.46 GitHub AI credits · provisional",
      (4251793).toLocaleString(), "Not reported: cache write tokens, reasoning tokens, total tokens", "1/1 sessions covered",
      "Fixture model", "Observed duration", "1.25 provider credit", "Current execution",
      "Captain/shared reviewer usage unallocated", "App-bound usage", "Final native turn not observed"]) {
      assert(usageText.includes(text), "Observed usage detail renders " + text);
    }
    assert(!usageText.includes("stimated cost") && !usageText.includes("cost estimate") && !usageText.includes("New input"),
      "Copilot usage keeps credits and its input meaning without a cost estimate");
    checkClaudeUsage();
    const sessionUsage = usageBlock.querySelector("details");
    assert(!sessionUsage.open && !usageText.includes("Item subtotal") && !usageText.includes("Codex capability"),
      "Usage hides duplicate subtotal and unrelated capability, and collapses session details by default");
    assert([...sessionUsage.querySelectorAll("time")].some(time => time.title.endsWith("123Z")),
      "Usage time tooltip preserves exact UTC precision");
    assert(!detail().querySelector("img"), "Usage provenance stays text, never HTML");
    const history = detail().querySelector(".timeline").textContent;
    assert(history.includes("self review") && history.includes("development") &&
      detail().textContent.includes("Prerequisites"), "Stage history and dependencies");
    assert(detail().textContent.includes("att2"), "Current fenced attempt");
    assert(detail().querySelector(".captain-ref .t-run .mark-captain") && ended().open,
      "Captain reference uses a live helmet and Ended state is retained in details");
    running.writer.captainId = "cap-stale";
    refresh();
    await tick();
    assert(detail().querySelector(".captain-ref .t-attn .mark-captain") &&
      detail().querySelector(".captain-ref").textContent.includes("stale"),
    "Stale Captain reference keeps its helmet and explicit state");
    assert(manager("run").title === "cap-stale" &&
      manager("run").querySelector(".captain-helmet").title.includes("stale"),
      "The compact row follows its new writer binding and exposes Captain health on hover");
    running.writer.captainId = "cap-unlisted";
    refresh();
    await tick();
    assert(detail().querySelector(".captain-ref .t-muted .mark-captain") &&
      detail().querySelector(".captain-ref").textContent.includes("status unavailable"),
    "Unlisted Captain reference keeps its helmet and unavailable state");
    running.writer.captainId = "cap-1";
    assert(detail().textContent.includes("Merged") && detail().querySelector(".chip .mark-flag"), "Mapped target and flag in details");
    assert(!detail().textContent.includes("Which target?"), "Late detail ignored");
    item("wait").click();
    await tick();
    pending(detailData(waiting, null));
    await tick();
    const waitingDetail = root.querySelector("#detail-wait");
    assert(waitingDetail.querySelector(".captain-ref").textContent.includes("cap-2") &&
      !waitingDetail.textContent.includes("workstation") &&
      !waitingDetail.querySelector(".machine-marker, .captain-environment"),
    "Expanded waiting work with a known Captain does not repeat machine metadata");
    const expandedQuestion = () => root.querySelector("#detail-wait");
    const healthLabel = () => root.querySelector(".health strong").textContent;
    const replyCommand = () => expandedQuestion()?.querySelector(".cmd")?.textContent;
    const collapsedRowText = () => {
      const row = item("run").closest(".line").cloneNode(true);
      // Refreshing can legitimately update the relative age; compare its underlying timestamp.
      const age = row.querySelector(".age time[datetime]");
      if (age) age.textContent = age.dateTime;
      return row.textContent;
    };
    const collapsedRow = collapsedRowText();
    assert(replyCommand()?.includes("--version 3"), "Matching detail exposes the versioned reply");

    waitingRow = { ...waiting, version: 4, waitReason: "Updated deployment constraints." };
    waitingDetailFails = true;
    refresh();
    await tick();
    assert(healthLabel() === "Partial" && expandedQuestion().querySelector(".warn")?.textContent.includes("stale") &&
      expandedQuestion().textContent.includes("Previous question (not current)") &&
      expandedQuestion().textContent.includes(waitingRow.waitReason) &&
      expandedQuestion().textContent.includes("Confirm the deployment region.") && !replyCommand(),
    "A failed detail read marks the board partial and keeps the new list version without the old reply");
    const refreshedRow = collapsedRowText();
    const refreshedExpanded = item("run").getAttribute("aria-expanded");
    assert(refreshedRow === collapsedRow && refreshedExpanded === "false",
      `Staleness does not change collapsed rows (before: ${JSON.stringify(collapsedRow)}, ` +
      `after: ${JSON.stringify(refreshedRow)}, aria-expanded: ${refreshedExpanded})`);

    waitingDetailFails = false;
    refresh();
    await tick();
    pending(detailData(waiting, null));
    await tick();
    assert(healthLabel() === "Stale" && expandedQuestion().querySelector(".warn")?.textContent.includes("out of sync") &&
      !replyCommand(), "A successful read at the wrong version does not restore the reply");
    waitingRow = { ...waitingRow, nextAction: "Await the owner's region decision." };
    refresh();
    await tick();
    pending({ ...detailData({ ...waitingRow, nextAction: "Next to run" }, null), question: { prompt: "Which region?" } });
    await tick();
    assert(healthLabel() === "Live" && !expandedQuestion().querySelector(".warn") &&
      expandedQuestion().textContent.includes("Which region?") && replyCommand()?.includes("--version 4") &&
      expandedQuestion().textContent.includes(waitingRow.nextAction) && !expandedQuestion().textContent.includes("Next to run"),
    "Matching detail restores freshness and only the latest reply");

    waitingRow = { ...waitingRow, writer: { ...waitingRow.writer, progressNote: "Fresh writer progress" } };
    waitingDetailFails = true;
    refresh();
    await tick();
    assert(healthLabel() === "Partial" && !replyCommand() &&
      expandedQuestion().textContent.includes("Fresh writer progress"),
    "A same-version failed detail hides the reply without replacing fresh list progress");
    item("wait").click();
    assert(healthLabel() === "Live" && !expandedQuestion(), "Collapsing excludes failed detail from board freshness");
    waitingDetailFails = false;
    item("wait").click();
    await tick();
    pending(detailData(waitingRow, null));
    await tick();

    closedWaitingRow = { ...waitingRow, version: 5, status: "cancelled", outcome: "cancelled", closedAt: now };
    refresh();
    await tick();
    assert(healthLabel() === "Stale" && root.querySelectorAll('button[data-item="wait"]').length === 2 &&
      root.querySelectorAll("#detail-wait").length === 1 &&
      expandedQuestion().closest(".sec-recently-closed") && !replyCommand(),
    "A newer closed row invalidates the reply even while the old open row and detail are still present");
    button("Next recent outcomes page").click();
    await tick();
    assert(healthLabel() === "Stale" && item("wait").getAttribute("aria-expanded") === "true" && !replyCommand(),
    "Paging away the newer closed row cannot resurrect the reply on the old open row");
    item("wait").click();
    closedWaitingRow = null;
    button("Previous recent outcomes page").click();
    await tick();
    waitingRow = waiting;
    item("run").click();
    await tick();
    button("Next history page").click();
    button("Next open work page").click();
    button("Next recent outcomes page").click();
    button("Next awaiting merge page").click();
    await tick();
    assert(["older-events", "more-open", "older-closed", "more-handoffs"].every(cursor => calls.some(call => call[1] === cursor)) &&
      item("later-ready").closest("li").querySelector("a.pr")?.href === laterReady.output.url,
    "All views page with cursors, including exact links on later handoff pages");
    button("Previous open work page").click();
    button("Previous recent outcomes page").click();
    button("Previous awaiting merge page").click();
    await tick();
    assert(item("wait") && item("fail"), "Previous pages restore their cursor");
    item("run").focus();
    refresh();
    await tick();
    assert(document.activeElement === item("run"), "Refresh restores focus to the work item");
    item("run").dispatchEvent(new KeyboardEvent("keydown", { key: "ArrowDown", bubbles: true }));
    assert(document.activeElement !== item("run") && document.activeElement.matches("button.title"), "Arrow keys move between rows");
    item("run").focus();
    item("run").dispatchEvent(new KeyboardEvent("keydown", { key: "Escape", bubbles: true }));
    assert(!detail() && document.activeElement === item("run"), "Escape collapses and keeps focus");
    item("run").closest(".line").querySelector(".stage").click();
    await tick();
    assert(detail(), "Nested non-control row cells delegate to the row toggle");
    item("run").closest(".line").querySelector(".stage").click();
    assert(!detail(), "Delegated row cells toggle exactly once");
    const linkClick = new MouseEvent("click", { bubbles: true, cancelable: true });
    const prLink = item("run").closest(".line").querySelector("a.pr");
    prLink.addEventListener("click", event => event.preventDefault(), { once: true });
    prLink.dispatchEvent(linkClick);
    assert(!detail(), "Native row links do not toggle details");
    item("fail").closest("li").querySelector("[data-report]").click();
    assert(openedReports.length === 1 && openedReports[0] === failure.output &&
      item("fail").getAttribute("aria-expanded") === "false",
    "Delegated report button opens the current output without toggling its row");
    item("done").click();
    await tick();
    const done = root.querySelector("#detail-done")?.textContent || "";
    assert(done.includes("Merged on GitHub") && done.includes("squash or rebase · a40536e00000"),
           "GitHub delivery shown apart from the Phalanx outcome");
    item("done").click();
    const fact = (id, name) => [...root.querySelectorAll("#detail-" + id + " .facts > div")]
      .find(row => row.querySelector("dt").textContent === name)?.querySelector("dd");
    for (const [id, status, pr, merged, report] of [["done", "Merged", "#1 ↗", true, null],
      ["observed", "ready for check in", "#1 ↗ · merged on GitHub; not a verified delivery", false, null],
      ["fail-pr", "failed", "#9 ↗", false, "report"], ["cancelled-pr", "cancelled", "#10 ↗", false, "why"]]) {
      item(id).click();
      await tick();
      assert(fact(id, "Status")?.textContent === status && fact(id, "PR")?.textContent === pr &&
        Boolean(fact(id, "Delivery")) === merged &&
        (fact(id, "Output")?.querySelector("button[data-report]")?.textContent ?? null) === report,
      "Detail shows the server outcome, the stored report and the PR separately: " + id);
      item(id).click();
    }
    for (const [kind, name] of [["deployment_pending", "Deployment has not finished yet"], ["deployment_failed", "Deployment failed"]]) {
      flags[0] = { ...flags[0], kind };
      refresh();
      await tick();
      assert(item("done").closest("li").querySelector(".chip.c-warn > span:last-child")?.textContent === name,
             "Deployment refresh updates the closed row without changing its outcome");
      assert(item("done").closest("li").textContent.includes("Merged"), "Deployment is separate from check-in");
    }
    await checkFlagRows();
    offline = true;
    refresh();
    await tick();
    assert(root.textContent.includes("Disconnected") && status().includes("stale"), "Disconnection and staleness shown");
    assert(item("fail") && item("run"), "Cached rows remain visible");
    offline = false;
    refresh();
    await tick();
    assert(status() === "Connected." && !root.textContent.includes("Disconnected"), "Refresh recovers");
    assert(rowClickRegistrations === 1 && perRowRegistrations === 0,
      "Renders and refreshes never register row listeners");
    assert(perControlRegistrations === 1,
      "Board controls never register listeners; only the fixture's one-shot native-link check does");
    unmount();
    assert(rowClickRemovals === 1, "Unmount removes the delegated row listener");
    unmount = window.PhalanxOperatorBoard.mount(root, source, { endpoint });
    assert(rowClickRegistrations === 2, "Remount registers one fresh row listener");
    settingsSummary.click();
    await tick();
    assert(concurrency.open, "Reusing canonical settings after unmount does not duplicate toggle handlers");
    concurrency.open = false;
    item("run").click();
    await tick();
    assert(item("run").getAttribute("aria-expanded") === "true",
      "Remounted row toggles once without an old delegated listener");
    const remountedTheme = root.querySelector('[data-action="theme"]');
    const choiceBefore = localStorage.getItem("phalanx-board-theme") || "auto";
    document.startViewTransition = apply => apply();
    remountedTheme.click();
    assert(localStorage.getItem("phalanx-board-theme") ===
      ({ auto: "dark", dark: "light", light: "auto" }[choiceBefore] || "auto"),
    "Remounted theme cycles once without an old delegated listener");
    document.startViewTransition = viewTransition;
    if (storedTheme === null) localStorage.removeItem("phalanx-board-theme");
    else localStorage.setItem("phalanx-board-theme", storedTheme);
    result.textContent = "PASS";
    result.dataset.status = "passed";
  } catch (error) {
    result.textContent = "FAIL – " + error.message;
    result.dataset.status = "failed";
  } finally {
    EventTarget.prototype.addEventListener = addListener;
    EventTarget.prototype.removeEventListener = removeListener;
    const preview = new URLSearchParams(location.search);
    if (!preview.has("preview") && !preview.has("selection")) unmount();
    else {
      document.documentElement.dataset.theme = preview.get("theme") || "light";
      document.documentElement.dataset.viewport = innerWidth;
      const ended = root.querySelector(".ended-captains");
      if (ended) ended.open = preview.get("ended") === "open";
    }
  }
})();
