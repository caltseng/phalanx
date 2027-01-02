(() => {
  "use strict";

  const GLYPH = { attn: "!", ok: "✓", fail: "✕", muted: "–" };
  const DISPLAY_LABEL = { checked_in: "Merged", no_change: "Verified no change" };
  // Flag kind: [what happened, who acts next]. Recorded owner notices and recovery text can override the actor.
  const FLAG_KINDS = {
    active_overdue: ["Still running after 90 minutes", "captain"],
    captain_idle_with_work: ["Ready for over an hour with no writer", "captain"],
    captain_stale: ["Stopped sending heartbeats", "captain"],
    checks_failed: ["Required PR checks failed", "writer"],
    checks_refresh_failed: ["Prepared checks could not be refreshed", "captain"],
    deployed: ["Deployed", "nobody"],
    deployment_failed: ["Deployment failed", "captain"],
    deployment_missing: ["Deployment did not finish within 24 hours", "you"],
    deployment_pending: ["Deployment has not finished yet", "nobody"],
    draft_required: ["PR is ready but should have stayed a draft", "writer"],
    duplicate_writer: ["A second session is working on this item", "captain"],
    flaky_test_suspected: ["Test looks flaky", "captain"],
    head_drift: ["PR changed after its last recorded version", "writer"],
    host_merge_authorization: ["Your permission is needed to merge this PR", "you"],
    host_merge_unconfigured: ["Allowed merge has no machine that can run it", "captain"],
    idle_capacity_with_queued_work: ["Still queued although writer slots are free", "captain"],
    independent_review_gate_violation: ["Merged without a recorded independent review", "captain"],
    independent_review_order_uncertain: ["Unclear whether the review came before the merge", "captain"],
    launch_unconfirmed: ["Writer never confirmed that it started", "captain"],
    merge_after_execution_stopped: ["Merged after the work was stopped", "captain"],
    merge_conflict: ["PR conflicts with its base branch", "writer"],
    merge_outside_check_in_target: ["Merged when it should have stopped at ready", "captain"],
    no_live_captain: ["No Captain is running while work is open", "captain"],
    no_progress: ["Writer has reported no progress for over two hours", "captain"],
    observation_stale: ["GitHub status is out of date", "captain"],
    orphan_session: ["Not registered to any writer or Captain", "captain"],
    pickup_blocked: ["Ready to start, but no Captain can pick it up", "captain"],
    pr_closed: ["PR was closed without merging", "captain"],
    pre_pr_checks_failed: ["Local checks failed", "writer"],
    quarantine_soak_overdue: ["Quarantined test has not finished its trial runs", "captain"],
    queue_backlogged: ["Waiting longer than usual for a writer", "nobody"],
    reconciler_stale: ["Stopped reporting to the server", "captain"],
    review_feedback: ["PR has unresolved review feedback", "writer"],
    unpublished_branch_merged: ["Branch merged without a pull request", "captain"],
    writer_stopped: ["Writer stopped without a result", "captain"],
    wrong_base: ["PR targets the wrong branch", "writer"]
  };
  const RUNTIME_NAMES = new Map([
    ["codex", "Codex"], ["copilot-app", "GitHub Copilot app"],
    ["copilot-cli", "GitHub Copilot CLI"], ["claude-code", "Claude Code"]
  ]);
  const absolute = new Intl.DateTimeFormat(undefined, { dateStyle: "medium", timeStyle: "medium" });
  const localTime = value => absolute.format(value);
  const { h, svg, duration, relativeAge } = window.PhalanxOperatorHelpers;
  const BRAND_ASSET = new URL("phalanx-brand.svg", document.currentScript.src).href;

  function brand() {
    const use = (id, props = {}) => svg("use", { href: BRAND_ASSET + "#" + id, ...props });
    const shield = svg("svg", { class: "brand-shield", viewBox: "0 0 64 64",
      "aria-hidden": "true", focusable: "false" },
    use("shield", { class: "brand-rank brand-rank-two" }),
    use("shield", { class: "brand-rank brand-rank-one" }),
    use("field"), use("rim"), use("rim-cap", { class: "brand-rim-cap" }),
    svg("g", { class: "brand-crest" }, use("tip-outline", { class: "brand-tip-outline" }), use("chevron")));
    return h("div", { class: "brand" },
      h("h1", { tabindex: "-1" },
        h("a", { class: "brand-lockup", href: "/operator/", "aria-label": "Phalanx — Push forward" },
          shield, h("span", { class: "brand-letters", "aria-hidden": "true" },
            h("span", { class: "brand-name", text: "PHALANX" }),
            h("span", { class: "brand-motto", text: "Push forward" })))),
      h("span", { class: "faint sub", text: "Scribe" }));
  }

  function label(value) {
    return DISPLAY_LABEL[value] || (value ? String(value).replaceAll("_", " ") : "unknown");
  }

  // Some stored kinds end in a hash that separates otherwise identical flags.
  const flagKind = flag => String(flag.kind || "").replace(/_[0-9a-f]{12,}$/, "");

  function flagName(flag) {
    const kind = flagKind(flag);
    if (kind === "orphan_session" && flag.retained) return "Kept until its writer ends";
    if (kind === "orphan_session" && /^Session \S+ archive /.test(flag.reason || "")) return "Could not be archived";
    return FLAG_KINDS[kind]?.[0] || sentenceCase(label(kind));
  }

  function flagActor(flag) {
    const recovery = flag.recovery || "";
    if (flag.notifyOwner || /^(The owner|Operator)\b/.test(recovery)) return "you";
    if (/^(Informational|Acknowledged)\b/.test(recovery)) return "nobody";
    if (/^(The writer|Assessment\/action actor: Writer)\b/.test(recovery)) return "writer";
    return FLAG_KINDS[flagKind(flag)]?.[1] || "captain";
  }

  const sentenceCase = text => text.charAt(0).toUpperCase() + text.slice(1);

  function short(value) {
    return value ? String(value).slice(0, 8) : "";
  }

  function firstLine(value) {
    return value ? String(value).split("\n").find(line => line.trim())?.trim() || "" : "";
  }

  function epoch(value) {
    if (value == null || value === "") return null;
    const time = typeof value === "number" ? value : Date.parse(value);
    return Number.isFinite(time) ? time : null;
  }

  function stamp(value) {
    const time = epoch(value);
    if (time == null) return "Unknown";
    return localTime(time) + " · " + new Date(time).toISOString().replace(".000", "");
  }

  function closedDuration(delta, wholeHoursAfter) {
    const hours = Math.floor(delta / 3600000);
    return hours >= wholeHoursAfter ? hours + "h" : duration(delta);
  }

  function closedTiming(item) {
    if (outcomeKey(item) === "cancelled" && !item.activeStartedAt) return h("span", { class: "dur" });
    const queued = epoch(item.itemCreatedAt);
    const activated = epoch(item.itemActiveStartedAt);
    const merged = outcomeKey(item) === "checked_in" ? epoch(item.delivery?.mergedAt) : null;
    const closed = epoch(item.closedAt);
    const validActivation = activated != null &&
      (queued == null || queued <= activated) && (closed == null || activated <= closed);
    const worked = validActivation && merged != null && activated <= merged && (closed == null || merged <= closed);
    const hasQueue = validActivation && queued != null;
    const queueText = hasQueue && "Queued " + closedDuration(activated - queued, 1);
    return h("span", { class: "dur" },
      worked && h("strong", { class: "worked-time", title: "Activated " + stamp(activated) + " · Merged " + stamp(merged) },
        "Worked " + closedDuration(merged - activated, 10)),
      worked && hasQueue && " ",
      hasQueue && h("span", { class: "queue-time", title: "Enqueued " + stamp(queued) + " · Activated " + stamp(activated) },
        worked ? "(" + queueText + ")" : queueText));
  }

  // A relative age with the local and UTC time on hover.
  function ago(value, now, attrs = {}) {
    const time = epoch(value);
    if (time == null) return h("span", { class: "faint", text: "—", ...attrs });
    const { "aria-label": context, ...rest } = attrs;
    const node = h("time", { datetime: new Date(time).toISOString(), title: stamp(time), ...rest,
      "data-age-context": context });
    updateAge(node, now);
    return node;
  }

  function updateAge(node, now) {
    const time = epoch(node.dateTime);
    const text = relativeAge(time - now, node.dataset.age || "compact");
    if (node.textContent === text) return;
    node.textContent = text;
    node.setAttribute("aria-label", [node.dataset.ageContext, text, node.title].filter(Boolean).join(" · "));
  }

  function sessionTarget(record) {
    return record?.sessionLink || { url: null, reason: "session unavailable" };
  }

  function sessionNode(record, props, ...children) {
    const target = sessionTarget(record);
    const attrs = { ...props, title: [props.title, target.reason].filter(Boolean).join(" · "),
      "aria-label": (props["aria-label"] || "Open session") + " · " + target.reason };
    return target.url ? h("a", { ...attrs, href: target.url }, ...children)
      : h("span", { ...attrs, "aria-disabled": "true" }, ...children);
  }

  function prNumber(url) {
    const match = /\/pull\/(\d+)/.exec(url || "");
    return match ? "#" + match[1] : "PR";
  }

  // The server outcome is authoritative: a PR merged elsewhere (e.g. into the wrong base) is not a verified check-in.
  function outcomeKey(item) {
    return String(item.outcome || "").toLowerCase().replaceAll(" ", "_");
  }

  function legacySupersedingItem(cancellation) {
    if (typeof cancellation?.reason !== "string" || Object.keys(cancellation).length !== 1) return null;
    return /^Superseded before launch by ([0-9a-f]{32}), \S/.exec(cancellation.reason)?.[1] ?? null;
  }

  function shortfall(item) {
    const outcome = outcomeKey(item);
    if (!item.target || !outcome || outcome === "cancelled" || outcome === "no_change" || outcome === item.target ||
        (item.target === "report" && outcome === "report_stored")) return "";
    const rank = { draft_published: 1, ready_for_check_in: 2, checked_in: 3 };
    if (rank[outcome] && rank[item.target] && rank[outcome] >= rank[item.target]) return "";
    return "wanted: " + label(item.target).toLowerCase();
  }

  const FILL = { fill: "currentColor" };
  const LINE = { fill: "none", stroke: "currentColor", "stroke-width": "1.5" };
  const TOOL = { ...LINE, "stroke-linecap": "round", "stroke-linejoin": "round" };
  const SHIELD = ["M8 1 14 3V7Q14 12 8 15 2 12 2 7V3Z", LINE];
  const FLAG = (fill) => ["0 0 16 16", ["M3 15V1", LINE],
    ["M4 2Q7 0 10 2T15 2L12 6 15 9Q12 11 9 9T4 9Z", { ...LINE, fill, class: "pennant" }]];
  // Each icon is [viewBox, ...[path, attributes]].
  const ICONS = {
    run: ["0 0 12 16",
      ["M2 4.5C1.9 5.8 .2 6.7 .6 7.9L2 9.3 3.4 7.9C3.8 6.7 2.1 5.8 2 4.5ZM1.4 8.8H2.6V14.5H1.4Z",
        { ...FILL, class: "spear spear-left" }],
      ["M10 4.5C9.9 5.8 8.2 6.7 8.6 7.9L10 9.3 11.4 7.9C11.8 6.7 10.1 5.8 10 4.5ZM9.4 8.8H10.6V14.5H9.4Z",
        { ...FILL, class: "spear spear-right" }],
      ["M6 2.5C5.8 4.2 3.8 5.5 4.3 7L6 8.6 7.7 7C8.2 5.5 6.2 4.2 6 2.5ZM5.3 8H6.7V15H5.3Z",
        { ...FILL, class: "spear spear-center" }]],
    captain: ["0 0 64 64",
      ["M7 29C4 15 15 3 31 3C43 3 52 9 57 17L50 22C43 14 35 12 28 15C21 18 19 23 19 29Z", FILL],
      ["M17 33C17 23 24 17 33 17C44 17 50 24 50 34V36H37V43L46 47L41 61L24 52L29 37H16Z", FILL],
      ["M14 37H23L18 52H9Z", FILL]],
    machine: ["0 0 16 16", ["M2 2H14V11H2ZM8 11V14M5 14H11", TOOL]],
    tooling: ["0 0 16 16", ["M5 4 1 8 5 12M11 4 15 8 11 12M9 2 7 14", TOOL]],
    flag: FLAG("none"),
    notify: FLAG("currentColor"),
    handoff: ["0 0 16 16", ["M9 2A6 6 0 1 0 13.5 10M8 5L12 8L8 11M4 8H12", { ...TOOL, "stroke-width": "1.7" }]],
    idle: ["0 0 16 16", SHIELD],
    wait: ["0 0 16 16", SHIELD, ["M5 6H11M5 9H11", LINE]],
    search: ["0 0 16 16", ["M10.5 10.5 15 15M12 7A5 5 0 1 1 2 7a5 5 0 0 1 10 0", TOOL]],
    filters: ["0 0 16 16", ["M2 3h12L9 8v5l-2 1V8Z", TOOL]],
    theme: ["0 0 16 16", ["M8 1v2m0 10v2M1 8h2m10 0h2M3 3l1.5 1.5m7 7L13 13M3 13l1.5-1.5m7-7L13 3M11 8a3 3 0 1 1-6 0 3 3 0 0 1 6 0", TOOL]],
    moon: ["0 0 16 16", ["M13.5 10A6 6 0 0 1 6 2.5a6 6 0 1 0 7.5 7.5Z", TOOL]],
    auto: ["0 0 16 16", ["M8 2a6 6 0 1 0 0 12 6 6 0 0 0 0-12Zm0 0v12M8 5h4M8 8h6M8 11h4", TOOL]],
    settings: ["0 0 16 16", ["M6 2h4l.5 2 2 .5 1.5 3.5-1.5 1.5.5 2-3 2-2-1-2 1-3-2 .5-2L2 8l1.5-3.5 2-.5ZM10 8a2 2 0 1 1-4 0 2 2 0 0 1 4 0", TOOL]],
    refresh: ["0 0 16 16", ["M13 6a5.5 5.5 0 1 0 .4 4M13 2v4H9", TOOL]],
    create: ["0 0 16 16", ["M8 2v12M2 8h12", TOOL]],
    account: ["0 0 16 16", ["M8 8.5a3 3 0 1 0 0-6 3 3 0 0 0 0 6ZM2.5 14.5c.6-2.8 2.8-4.3 5.5-4.3s4.9 1.5 5.5 4.3", TOOL]]
  };

  function icon(kind, size, props = {}) {
    const [viewBox, ...paths] = ICONS[kind];
    return svg("svg", { viewBox, width: size, height: size, "aria-hidden": "true", focusable: "false", ...props },
      ...paths.map(([d, attrs]) => svg("path", { d, ...attrs })));
  }

  const mark = kind => icon(ICONS[kind] ? kind : "idle", "1em", { class: "status-mark mark-" + kind });
  const toolbarIcon = kind => icon(kind, "18");

  function identityHash(id) {
    let hash = 2166136261;
    for (const char of id) hash = Math.imul(hash ^ char.charCodeAt(0), 16777619);
    return hash >>> 0;
  }

  function colorIdentity(id, node, reserved) {
    // Golden-angle spacing avoids near-identical colors for neighboring ID hashes.
    const hue = identityHash(id) * 137.508 % 360;
    const [light, dark] = reserved || ["hsl(" + hue + " 65% 30%)", "hsl(" + hue + " 65% 74%)"];
    // Set the property through CSSOM; style attributes are blocked by the dashboard CSP.
    node.style.setProperty("--identity-color", "light-dark(" + light + ", " + dark + ")");
    return node;
  }

  // [light, dark] pairs, one for each Captain the API can list. The first HELMET_FIRST_CHOICES are the furthest apart.
  const HELMET_COLORS = [
    ["#15586a", "#249ebd"], ["#8a7b1d", "#f5e05d"], ["#685bfc", "#c4c9fc"], ["#2e066b", "#9174f9"],
    ["#84097f", "#fa6cf1"], ["#1d2f04", "#61911c"], ["#80361b", "#c5907e"], ["#d13760", "#f9356f"],
    ["#227008", "#88bf7c"], ["#4d2641", "#c967ac"], ["#8d5a6a", "#f89fbb"], ["#523a9a", "#9d97c8"],
    ["#37796d", "#72e5d0"], ["#537abb", "#477ed8"], ["#1c500e", "#4ace21"], ["#b0451a", "#ea5b1e"],
    ["#914aa1", "#c951e4"], ["#aa27ed", "#cb91f4"], ["#675e2d", "#d5bf36"], ["#13284b", "#659dfb"],
    ["#7a3258", "#ff4fb2"], ["#ad0445", "#eb7289"], ["#431c03", "#f88f4f"], ["#563e0e", "#967c4f"],
    ["#3a00b6", "#787caa"]
  ];
  const HELMET_FIRST_CHOICES = 8;
  const HELMET_KEY = "phalanx-scribe-helmets";
  let helmets = savedHelmets();

  function savedHelmets() {
    try { return new Map(Object.entries(JSON.parse(localStorage.getItem(HELMET_KEY)) || {})); } catch { return new Map(); }
  }

  // Open Captains hold distinct colors until they end. Saving them keeps reloads and other tabs consistent.
  function reserveHelmets(captains) {
    const open = captains.filter(captain => captain.state !== "ended").map(captain => captain.id).sort();
    const next = new Map();
    const used = new Set();
    const reserve = (id, color) => {
      if (next.has(id) || used.has(color) || !Object.hasOwn(HELMET_COLORS, color)) return;
      next.set(id, color);
      used.add(color);
    };
    const saved = savedHelmets();
    for (const held of [saved, helmets]) for (const id of open) if (held.has(id)) reserve(id, held.get(id));
    for (const id of open) {
      reserve(id, identityHash(id) % HELMET_FIRST_CHOICES);
      reserve(id, HELMET_COLORS.findIndex((_, color) => !used.has(color)));
    }
    helmets = next;
    try { localStorage.setItem(HELMET_KEY, JSON.stringify(Object.fromEntries(next))); } catch { /* Storage may be unavailable. */ }
  }

  // Unmodified Copilot and Codex app icons, and the Claude symbol on white; see runtime-icons/SOURCES.md.
  // Other runtimes keep the tooling glyph.
  const RUNTIME_APP_ICONS = new Map([["copilot-app", "github-copilot-app"], ["codex", "codex-app"],
    ["claude-code", "claude-app"]]);
  const RUNTIME_ICON_BASE = new URL("runtime-icons/", document.currentScript.src).href;

  function runtimeIcon(runtime, label) {
    const name = label || RUNTIME_NAMES.get(runtime) || runtime || "Tooling unknown";
    const app = RUNTIME_APP_ICONS.get(runtime);
    const glyph = app ? h("img", { src: RUNTIME_ICON_BASE + app + "-32.png", alt: "", width: "16", height: "16",
      srcset: RUNTIME_ICON_BASE + app + "-32.png 32w, " + RUNTIME_ICON_BASE + app + "-64.png 64w",
      sizes: "16px", decoding: "async", draggable: "false" }) : icon("tooling", "16");
    return h("span", { class: "runtime-icon", role: "img", title: name, "aria-label": name }, glyph);
  }

  function tone(item) {
    if (item.outcome) {
      const outcome = outcomeKey(item);
      if (["draft_published", "ready_for_check_in"].includes(outcome)) return "handoff";
      return outcome === "failed" ? "fail" : outcome === "cancelled" ? "muted" : "ok";
    }
    if (item.status === "waiting_for_input") return "attn";
    if (item.status === "failed") return "fail";
    if (item.status === "running") return "run";
    if (item.finalizationStalled) return "attn";
    if (item.status === "waiting_for_external" || item.waitReason) return "wait";
    return "idle";
  }


  function glyph(kind, text, markKind) {
    return h("span", { class: "glyph t-" + kind, title: text },
      markKind || ["run", "wait", "idle", "handoff"].includes(kind) ? mark(markKind || kind) : h("span", { "aria-hidden": "true", text: GLYPH[kind] }),
      h("span", { class: "sr-only", text }));
  }

  function flagGlyph(notify, informational = false) {
    const text = notify ? "notifies owner" : informational ? "information" : "flag";
    return h("span", { class: "glyph flag-mark", title: text },
      informational && !notify ? h("span", { "aria-hidden": "true", text: "i" }) :
        mark(notify ? "notify" : "flag"), h("span", { class: "sr-only", text }));
  }

  function captainEnvironment(captain) {
    return (RUNTIME_NAMES.get(captain.runtime) || captain.runtime || "Tooling unknown") +
      " · " + (captain.machineName || "Machine not reported by this Captain client");
  }

  function captainHelmet(id, captain, focus) {
    const health = captain?.live ? "run" : captain?.stale ? "attn" : "muted";
    const word = captain?.live ? "live" : captain?.stale ? "stale" : captain?.state || "status unavailable";
    return colorIdentity(id, sessionNode(captain, { class: "captain-helmet",
      title: "Captain " + short(id) + " · " + word,
      "aria-label": "Open Captain " + short(id), "data-focus": focus, "data-tooltip": "Captain " + short(id) },
    glyph(health, word, "captain")), HELMET_COLORS[helmets.get(id)]);
  }

  function machineMarker(name) {
    return name && colorIdentity(name, h("span", { class: "machine-marker", role: "img",
      title: "Machine: " + name, "aria-label": "Machine: " + name }, icon("machine", "16")));
  }

  window.PhalanxOperatorFormat = { brand, label, short, firstLine, epoch, localTime, stamp, ago, updateAge,
    flagKind, flagName, flagActor,
    closedTiming, sessionTarget, sessionNode, prNumber, outcomeKey, legacySupersedingItem, shortfall, tone,
    toolbarIcon, runtimeIcon, glyph, flagGlyph, captainEnvironment, captainHelmet, reserveHelmets, machineMarker };
})();
