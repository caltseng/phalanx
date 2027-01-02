(() => {
  "use strict";

  const OPEN_PAGE = 100;
  const CLOSED_PAGE = 25;
  const DETAIL_PAGE = 50;
  const REFRESH_MS = 15000;
  const IDLE_AFTER_MS = 120000;
  const IDLE_REFRESH_MS = 60000;
  const TICK_MS = 5000;
  const STALE_MS = 45000;
  const CHANGED_MS = 2400;
  const THEME_KEY = "phalanx-board-theme";
  const FILTER_NAMES = ["repository", "label", "status", "stage", "outcome", "closed_after", "q"];
  const { h, safeUrl, readSignal, relativeAge, copyText } = window.PhalanxOperatorHelpers;
  const { brand, label, short, localTime, stamp, updateAge, sessionTarget, toolbarIcon, runtimeIcon, machineMarker,
    reserveHelmets } =
    window.PhalanxOperatorFormat;
  const { flagIndex, flagsFor, itemRow, closedRows, pager, section, list, flagGroup, flagKey, flagRows, captainRow } =
    window.PhalanxOperatorRows;
  const { renderDetail } = window.PhalanxOperatorDetail;
  const pageCount = count => count + " on this page";
  const noPickupCaptain = "No live active Captain with pickup authority";

  function poll(refresh) {
    let lastActivity = performance.now();
    let lastRefresh = -Infinity;
    let timer;
    const events = ["pointerdown", "keydown", "scroll", "input"];
    const idle = () => performance.now() - lastActivity >= IDLE_AFTER_MS;

    function run() {
      clearTimeout(timer);
      if (document.hidden) return;
      lastRefresh = performance.now();
      refresh();
      schedule();
    }

    function schedule() {
      const delay = idle() ? IDLE_REFRESH_MS : REFRESH_MS;
      timer = setTimeout(run, Math.max(0, lastRefresh + delay - performance.now()));
    }

    function activity() {
      const wasIdle = idle();
      lastActivity = performance.now();
      if (wasIdle && !document.hidden) {
        clearTimeout(timer);
        schedule();
      }
    }

    function visibility() {
      lastActivity = performance.now();
      run();
    }

    for (const event of events) document.addEventListener(event, activity, { capture: true, passive: true });
    document.addEventListener("visibilitychange", visibility);
    run();
    return () => {
      clearTimeout(timer);
      for (const event of events) document.removeEventListener(event, activity, true);
      document.removeEventListener("visibilitychange", visibility);
    };
  }

  function queryForm(action, props = {}, ...children) {
    return h("form", { action, method: "get", "data-query": "", ...props }, ...children);
  }

  function describeTool(node, name) {
    node.setAttribute("aria-label", name);
    node.title = name;
    node.dataset.tooltip = name;
  }
  const toolButton = (kind, name) => {
    const button = h("button", { type: "button", class: "tool-button", "data-action": kind }, toolbarIcon(kind));
    describeTool(button, name);
    return button;
  };

  // Looping animations start at minus the page clock so rebuilt rows stay in step.
  function syncClock(node) {
    node.style.setProperty("--clock", -Math.round(performance.now()) + "ms");
  }

  function updateFilter(input) {
    const dropdown = input.closest(".filter-dropdown");
    if (!dropdown) return;
    const summary = dropdown.querySelector("summary");
    const selected = summary.querySelector(".filter-value");
    selected.textContent = input.value.trim() || "Any";
    summary.title = label(input.name) + ": " + selected.textContent;
    dropdown.classList.toggle("is-selected", Boolean(input.value.trim()));
  }

  /**
   * mount(root, source) returns an unmount function. Call once per root with class "phalanx-board".
   * The host supplies the authenticated adapter and translates API fields here.
   * source.list({kind, closedView, cursor, limit, signal}) resolves to {items, nextCursor}.
   * kind is "open", "awaiting" or "closed"; Home partitions terminal results via closedView.
   * Cursors are opaque strings or null. Closed items come newest first; open work puts input waits first.
   * Items contain string id, itemId?, version?, title (one line), goal?, target?, publicationMode?, repo, stage, status,
   * createdAt?, activeStartedAt?, itemCreatedAt?, itemActiveStartedAt?, stageStartedAt?, lastAdvancedAt, lastProgressAt?, waitSince?,
   * waitReason?, nextAction?, resumeTrigger?, retryAt? (epoch ms), primaryPrUrl?, closedAt?,
   * outcome?, output?: {kind: "pr"|"report", url?},
   * delivery?: {mergeCommit, method?, mergedAt?} once GitHub shows the PR merged,
   * writer?: {state, runtime, captainId, sessionLink: {url, reason}, lastProgressAt?, progressNote?}.
   * Optional source.flags({signal}) resolves to {flags: [{kind, itemId?, executionId?, captainId?, reason,
   * recovery, firstSeen, notifyOwner, sessionId?, retained?}], subjects?: {[executionId]: {title, repo, prUrl?}}},
   * which names flagged work outside the loaded pages, and source.captains({signal}) to {captains: [{id, sessionLink,
   * state, live, stale, heartbeatAt, wakeCount, compactionCount?, charterRevision?, focus, handoffNote?}]}.
   * source.detail({id, cursor, limit, signal}) resolves to
   * {item, attempt?, question?, dependencies?, events, nextCursor}.
   * question is {prompt, options, proposedDefault?}. Dependencies are {title, milestone, status, reason?}.
   * Events are newest first: {at, event?, fromStage?, stage, status, reason?}. Dates are ISO strings.
   * source.openReport?(output) opens a stored report in the host. Reject failed reads.
   * source.openNewItem?(trigger, created) opens host intake; call created(item) on acknowledgment.
   * source.decideScout?(issue, decision) records a scout decision; without it decision controls are hidden.
   * source.authorizeMerge?(scope) lets the host merge a PR; without it the row shows the CLI command.
   * source.concurrencyControl? is the host's authoritative settings disclosure; the host restores it on cleanup.
   * Reads reuse the same result object for unchanged snapshots; changed snapshots return new objects.
   * options selects home/queue/history/detail, URL filters/cursors and an itemId or executionId.
   */
  function mount(root, source, options = {}) {
    const page = options.page || "home";
    const routed = page === "detail";
    const slot = () => ({ rows: [], cursors: [null], next: null, updated: 0, failed: false, request: null });
    const pickupGroup = "captainless-pickup";
    const state = {
      open: slot(), awaiting: slot(), closed: slot(), flags: slot(), captains: slot(), overview: { ...slot(), data: null },
      pickup: slot(), route: { ...slot(), data: null, currentItem: null },
      expanded: null, expandedAt: 0, endedOpen: false, scoutOpen: false, legendOpen: false,
      details: new Map(), flagGroups: new Set(), seen: new Map(), changed: new Map()
    };
    const filterStatus = options.filters?.status;
    const closedStatus = ["completed", "failed", "cancelled"].includes(filterStatus);
    const enabled = {
      open: !routed && (page === "queue" || (page === "home" &&
        !options.filters?.outcome && !options.filters?.closed_after && !closedStatus)),
      closed: !routed && (page === "history" || (page === "home" &&
        (options.filters?.outcome || options.filters?.closed_after || !filterStatus || closedStatus))),
      route: routed, flags: Boolean(source.flags), captains: Boolean(source.captains),
      overview: page === "home" && Boolean(source.overview) };
    enabled.awaiting = page === "home" && enabled.closed &&
      (!filterStatus || filterStatus === "completed") &&
      (!options.filters?.outcome || options.filters.outcome === "ready_for_check_in");
    const lists = ["open", "awaiting", "closed"];
    for (const kind of lists) {
      if (options.cursors?.[kind]) state[kind].cursors = [options.cursors[kind]];
    }
    let disposed = false;
    let listBatch = null;
    let readFrame = null;
    let clearConcurrency;
    const reportOutputs = new WeakMap();
    const recordReport = source.openReport ? (button, output) => reportOutputs.set(button, output) : null;
    const scoutIssues = new WeakMap();
    let finalizationRetry;
    let hostMerge;

    const announce = h("p", { class: "sr-only", role: "status" });
    const health = h("div", { class: "health" });
    const counts = h("ul", { class: "counts", "aria-label": "Summary" });
    const theme = toolButton("theme", "Change theme");
    const refresh = toolButton("refresh", "Refresh");
    const create = source.openNewItem && toolButton("create", "New work item");
    if (create) {
      create.classList.add("new-item");
      create.append(h("span", { text: "New" }));
    }
    const body = h("div", { class: "sections" });
    const navigation = h("nav", { class: "board-navigation", "aria-label": "Scribe pages" },
      [["/operator/", "Home"], ["/operator/queue", "Queue"], ["/operator/history", "History"]].map(([href, text]) =>
        h("a", { href, text, "aria-current": text.toLowerCase() === page ? "page" : null })));
    const search = queryForm("/operator/", { role: "search", class: "board-search" },
      h("label", {}, "Search all work ", h("input", { name: "q", type: "search", maxlength: "200",
        value: options.filters?.q || "", placeholder: "Item, execution, PR or title" })),
      h("button", { type: "submit", text: "Search" }));
    const actions = h("div", { class: "actions", role: "group", "aria-label": "Board controls" }, create);
    const summary = h("div", { class: "bar-meta", role: "group",
      "aria-label": "Workspace summary and applied filters" }, counts);
    const header = h("header", { class: "bar" },
      h("div", { class: "bar-main" }, brand(), navigation,
        h("div", { class: "bar-end" }, health, actions)),
      summary);
    const disclosures = [];
    const popovers = [];
    function closePopover(popover, focus = false) {
      if (popover.panel.tagName === "DETAILS") popover.panel.open = false;
      else {
        popover.panel.hidden = true;
        popover.trigger.setAttribute("aria-expanded", "false");
        for (const dropdown of popover.panel.querySelectorAll("details")) dropdown.open = false;
      }
      if (focus) {
        popover.trigger.focus();
        popover.trigger.classList.add("tooltip-dismissed");
      }
    }
    function closeOutside(event) {
      for (const popover of popovers) {
        if (!popover.panel.contains(event.target) && !popover.trigger.contains(event.target)) closePopover(popover);
      }
    }
    function disclosure(kind, name, content, activeCount) {
      const description = name + (activeCount ? " (" + activeCount + " applied)" : "");
      const trigger = toolButton(kind, description);
      const panel = h("section", { id: "board-" + kind, class: "toolbar-panel", hidden: true,
        "aria-label": name }, content);
      trigger.setAttribute("aria-controls", panel.id);
      trigger.setAttribute("aria-expanded", "false");
      trigger.classList.toggle("is-active", Boolean(activeCount));
      if (activeCount) trigger.append(h("span", { class: "tool-badge", "aria-hidden": "true", text: activeCount }));
      const popover = { panel, trigger };
      popovers.push(popover);
      disclosures.push(popover);
      actions.append(trigger);
      header.append(panel);
    }
    disclosure("search", "Search all work", search, options.filters?.q ? 1 : 0);
    root.replaceChildren(header, announce);
    if (!routed) {
      const filters = queryForm(page === "home" ? "/operator/" : "/operator/" + page,
        { class: "board-filters", "aria-label": "Work filters" });
      const fields = ["repository", "label", "status", "stage"];
      if (page !== "queue") fields.push("outcome", "closed_after");
      for (const name of fields) {
        const input = h("input", {
          name, value: options.filters?.[name] || "", maxlength: name === "closed_after" ? "40" : "100",
          placeholder: name === "closed_after" ? "ISO date/time" : "Any"
        });
        const selected = h("span", { class: "filter-value" });
        const summary = h("summary", {}, label(name) + ": ", selected);
        const dropdown = h("details", { class: "filter-dropdown" }, summary,
          h("div", { class: "filter-panel" }, h("label", {}, label(name) + " ", input)));
        popovers.push({ panel: dropdown, trigger: summary });
        updateFilter(input);
        filters.append(dropdown);
      }
      if (options.filters?.q) filters.append(h("input", { type: "hidden", name: "q", value: options.filters.q }));
      filters.append(h("button", { type: "submit", text: "Apply filters" }),
        h("a", { href: page === "home" ? "/operator/" : "/operator/" + page, text: "Clear" }));
      disclosure("filters", "Work filters", filters, fields.filter(name => options.filters?.[name]).length);
    }
    const concurrency = source.concurrencyControl;
    if (concurrency) {
      concurrency.classList.add("toolbar-settings");
      const summary = concurrency.querySelector("summary");
      summary.classList.add("tool-button");
      describeTool(summary, "Settings");
      summary.replaceChildren(toolbarIcon("settings"));
      const settingsPanel = h("div", { class: "toolbar-settings-panel" });
      for (const child of [...concurrency.childNodes]) {
        if (child !== summary) settingsPanel.append(child);
      }
      concurrency.append(settingsPanel);
      const popover = { panel: concurrency, trigger: summary };
      popovers.push(popover);
      clearConcurrency = () => {
        settingsPanel.replaceWith(...settingsPanel.childNodes);
      };
      disclosures.push(popover);
      actions.append(concurrency);
    }
    actions.append(theme, refresh);
    const account = source.accountControl;
    if (account) {
      account.classList.add("toolbar-account");
      const summary = account.querySelector("summary");
      summary.classList.add("tool-button");
      summary.dataset.action = "account";
      describeTool(summary, "Account");
      summary.replaceChildren(toolbarIcon("account"));
      const popover = { panel: account, trigger: summary };
      popovers.push(popover);
      disclosures.push(popover);
      actions.append(account);
    }
    const applied = Object.entries(options.filters || {})
      .filter(([name, value]) => value && FILTER_NAMES.includes(name));
    if (applied.length) {
      summary.append(h("div", { class: "toolbar-applied", "aria-label": "Applied search and filters" },
        applied.map(([name, value]) => h("span", { title: label(name) + ": " + value,
          text: (name === "q" ? "Search" : label(name)) + ": " + value }))));
    }
    root.append(body);

    function applyTheme(cycle = false) {
      let choice = "auto";
      try { choice = localStorage.getItem(THEME_KEY) || "auto"; } catch { /* Storage may be unavailable. */ }
      if (cycle) {
        const next = { auto: "dark", dark: "light", light: "auto" }[choice] || "auto";
        try {
          localStorage.setItem(THEME_KEY, next);
          choice = next;
        } catch { /* Keep the stored choice when storage is unavailable. */ }
      }
      const apply = () => {
        if (choice === "auto") delete document.documentElement.dataset.theme;
        else document.documentElement.dataset.theme = choice;
        const description = "Theme: " + choice + ". Change to " +
          ({ auto: "dark", dark: "light", light: "auto" }[choice] || "dark");
        describeTool(theme, description);
        theme.replaceChildren(toolbarIcon(choice === "dark" ? "moon" : choice === "light" ? "theme" : "auto"));
      };
      if (!cycle || !document.startViewTransition || matchMedia("(prefers-reduced-motion: reduce)").matches) {
        apply();
        return;
      }
      // The stylesheet spills the new theme outward from the toggle.
      const box = theme.getBoundingClientRect();
      const x = box.left + box.width / 2;
      const y = box.top + box.height / 2;
      const style = document.documentElement.style;
      style.setProperty("--ink-x", x + "px");
      style.setProperty("--ink-y", y + "px");
      style.setProperty("--ink-r", Math.hypot(Math.max(x, innerWidth - x), Math.max(y, innerHeight - y)) + "px");
      document.startViewTransition(apply);
    }

    async function guarded(target, read) {
      if (disposed || target.request) return undefined;
      const current = new AbortController();
      target.request = current;
      try {
        const signal = readSignal(current.signal);
        const data = await read(signal);
        signal.throwIfAborted();
        if (target.failed || !target.updated || target.snapshot !== data) renderRead();
        target.snapshot = data;
        target.failed = false;
        target.updated = Date.now();
        return data;
      } catch {
        if (!current.signal.aborted) {
          if (!target.failed) renderRead();
          target.failed = true;
        }
        return undefined;
      } finally {
        current.abort();
        if (target.request === current) target.request = null;
      }
    }

    function listOptions(kind) {
      const limit = kind === "open" ? OPEN_PAGE : CLOSED_PAGE;
      const closedView = kind === "awaiting" ? "awaiting_merge" : kind === "closed" && page === "home" ? "recent" : null;
      return { kind, closedView, cursor: state[kind].cursors.at(-1), limit };
    }

    async function loadList(kind, bundled) {
      const target = state[kind];
      const data = await guarded(target, signal => bundled ?? source.list({ ...listOptions(kind), signal }));
      if (data) {
        target.rows = data.items;
        target.next = data.nextCursor ?? null;
        noteChanges(data.items);
      }
    }

    async function loadFlags() {
      const data = await guarded(state.flags, signal => source.flags({ signal }));
      if (data) {
        state.flags.rows = data.flags;
        state.flags.subjects = data.subjects || {};
      }
    }

    async function loadCaptains() {
      const data = await guarded(state.captains, signal => source.captains({ signal }));
      if (data) {
        state.captains.rows = data.captains;
        reserveHelmets(data.captains);
      }
    }

    async function loadOverview() {
      const data = await guarded(state.overview, signal => source.overview({ signal }));
      if (data) {
        state.overview.data = data.sections;
        state.overview.scout = data.issue_scout;
        state.overview.scoutNeeds = data.issue_scout_needs_owner || [];
        state.overview.captainlessPickup = data.captainless_pickup;
        if (!data.captainless_pickup) {
          state.flagGroups.delete(pickupGroup);
          resetPickup();
        }
      }
    }

    function resetPickup() {
      state.pickup.request?.abort();
      state.pickup = slot();
    }

    async function loadPickup() {
      if (!state.flagGroups.has(pickupGroup) || !source.pickupLinks) return;
      const target = state.pickup;
      const data = await guarded(target, signal =>
        source.pickupLinks({ cursor: target.cursors.at(-1), signal }));
      if (data) {
        target.rows = data.flags;
        target.next = data.next;
      }
    }

    function detailState(id) {
      let detail = state.details.get(id);
      if (!detail) {
        detail = { ...slot(), data: null };
        state.details.set(id, detail);
      }
      return detail;
    }

    async function loadDetail(id) {
      const detail = detailState(id);
      const data = await guarded(detail, signal =>
        source.detail({ id, cursor: detail.cursors.at(-1), limit: DETAIL_PAGE, signal }));
      if (data && state.details.get(id) === detail) {
        detail.data = data;
        detail.next = data.nextCursor ?? null;
      }
    }

    async function loadRoute() {
      const target = state.route;
      const data = await guarded(target, async signal => {
        if (options.itemId) {
          const currentItem = await source.currentItem(options.itemId, signal);
          signal.throwIfAborted();
          if (target.currentItem?.id !== currentItem.id || !(currentItem.version < target.currentItem.version)) {
            target.currentItem = currentItem;
          }
          if (routeVersionMismatch()) renderRead();
        }
        const id = target.currentItem?.id ?? options.executionId;
        if (target.data && target.data.item.id !== id) target.cursors = [null];
        return source.detail({ id, cursor: target.cursors.at(-1), limit: DETAIL_PAGE, signal });
      });
      if (data) {
        target.data = data;
        target.next = data.nextCursor ?? null;
      }
    }

    function noteChanges(items) {
      for (const item of items) {
        const signature = [item.version, item.stage, item.status, item.outcome, item.prState].join("|");
        const previous = state.seen.get(item.id);
        if (previous && previous.signature !== signature) state.changed.set(item.id, Date.now());
        const newestVersion = previous?.newestVersion;
        state.seen.set(item.id, { signature, newestVersion:
          newestVersion == null || item.version > newestVersion ? item.version : newestVersion });
      }
    }

    function created(item) {
      // Include the acknowledged intake immediately, even on a later queue page.
      // Normal polling subsequently reconciles it with server-owned state.
      if (disposed || state.open.rows.some(row => row.id === item.id)) return;
      state.open.request?.abort();
      state.open.request = null;
      state.open.rows = [...state.open.rows, item];
      state.open.snapshot = null;
      state.changed.set(item.id, Date.now());
      const { scrollX: x, scrollY: y } = window;
      render();
      window.scrollTo(x, y);
      announce.textContent = "Work item queued: " + item.title;
    }

    function collapseDetail() {
      const previous = state.expanded;
      if (previous) {
        state.details.get(previous)?.request?.abort();
        state.details.delete(previous);
      }
      state.expanded = null;
    }

    function toggle(id) {
      const opening = state.expanded !== id;
      collapseDetail();
      if (opening) state.expanded = id;
      state.expandedAt = Date.now();
      render();
      if (state.expanded) loadDetail(state.expanded);
    }

    function changePage(kind, advance) {
      const target = kind === "detail" ? (routed ? state.route : detailState(state.expanded)) : state[kind];
      target.request?.abort();
      target.request = null;
      if (advance) target.cursors.push(target.next);
      else target.cursors.pop();
      target.next = null;
      if (kind === "detail") {
        if (routed) loadRoute();
        else {
          target.data = null;
          loadDetail(state.expanded);
        }
      } else if (kind === "pickup") {
        target.rows = [];
        target.updated = 0;
        loadPickup();
      } else {
        options.pageChanged?.(kind, target.cursors.at(-1));
        target.rows = [];
        target.updated = 0;
        loadList(kind);
      }
      render();
    }

    const expandedCancellations = new Set();

    function detailVersionMismatch(item, detail) {
      return Boolean(detail?.data && (detail.data.item.version !== item.version ||
        item.version < state.seen.get(item.id)?.newestVersion));
    }

    function routeVersionMismatch() {
      const { data, currentItem } = state.route;
      return Boolean(data && currentItem &&
        (data.item.id !== currentItem.id || data.item.version < currentItem.version));
    }

    function awaitingRows() {
      // A PR can close between the two Home reads. Prefer its recently closed row.
      const recentIds = new Set(state.closed.rows.map(item => item.id));
      return state.awaiting.rows.filter(item => !recentIds.has(item.id));
    }

    function expandedItem() {
      if (!state.expanded) return;
      let newest;
      for (const kind of lists) {
        const rows = kind === "awaiting" ? awaitingRows() : state[kind].rows;
        const row = rows.find(item => item.id === state.expanded);
        if (row && (!newest || row.version > newest.version)) newest = row;
      }
      return newest;
    }

    function freshness() {
      const visible = [...lists, "route", "flags", "captains", "overview"].filter(kind => enabled[kind]).map(kind => state[kind]);
      const item = expandedItem();
      const detail = item && state.details.get(item.id);
      if (detail?.updated || detail?.failed) visible.push(detail);
      const dated = visible.map(target => target.updated).filter(Boolean);
      const failed = visible.filter(target => target.failed).length;
      const oldest = dated.length ? Math.min(...dated) : 0;
      if (!dated.length) {
        return failed ? { kind: "down", text: "Disconnected", note: "Refresh to retry." } : { kind: "wait", text: "Connecting…", note: "" };
      }
      const note = "updated " + relativeAge(oldest - Date.now(), "compact");
      if (failed === visible.length) return { kind: "down", text: "Disconnected", note: "showing data from " + localTime(oldest), oldest };
      if (failed) return { kind: "stale", text: "Partial", note: "some reads failed · " + note, oldest };
      if (routeVersionMismatch() || (item && detailVersionMismatch(item, detail))) {
        return { kind: "stale", text: "Stale", note: "detail is out of sync · " + note, oldest };
      }
      if (dated.length !== visible.length) return { kind: "wait", text: "Connecting…", note: "waiting for initial reads", oldest };
      if (Date.now() - oldest >= STALE_MS) return { kind: "stale", text: "Stale", note, oldest };
      return { kind: "live", text: "Live", note, oldest };
    }

    let lastAnnounced = "";
    const endpoint = options.endpoint?.origin ? {
      text: options.endpoint.kind || new URL(options.endpoint.origin).host,
      title: "Endpoint: " + (options.endpoint.kind ? options.endpoint.kind + " · " : "") + options.endpoint.origin
    } : null;
    function renderHealth() {
      const fresh = freshness();
      health.className = "health h-" + fresh.kind;
      syncClock(health);
      health.title = [endpoint?.title, fresh.oldest ? "Oldest displayed update " + stamp(fresh.oldest) : ""]
        .filter(Boolean).join("\n");
      health.replaceChildren(h("span", { class: "dot", "aria-hidden": "true" }), h("strong", { text: fresh.text }),
        h("span", { class: "faint health-note", text: fresh.note }),
        ...(endpoint ? [h("span", { class: "health-endpoint", text: endpoint.text })] : []));
      const message = fresh.kind === "live" ? "Connected." : fresh.kind === "down"
        ? "Disconnected. Previously loaded data may be stale." : fresh.kind === "stale"
          ? "Previously loaded data may be stale." : "";
      if (message !== lastAnnounced) {
        lastAnnounced = message;
        announce.textContent = message;
      }
    }

    function renderRead() {
      if (disposed || readFrame !== null) return;
      readFrame = requestAnimationFrame(() => {
        readFrame = null;
        render();
      });
    }

    function render() {
      if (disposed) return;
      const endedGroup = body.querySelector(".ended-captains");
      if (endedGroup) state.endedOpen = endedGroup.open;
      const scoutGroup = body.querySelector(".scout-details");
      if (scoutGroup) state.scoutOpen = scoutGroup.open;
      const legend = body.querySelector(".identity-legend");
      if (legend) state.legendOpen = legend.open;
      const now = Date.now();
      for (const [id, at] of state.changed) if (now - at >= CHANGED_MS) state.changed.delete(id);
      const focused = root.contains(document.activeElement) ? document.activeElement.dataset?.focus : null;
      const index = flagIndex(state.flags.rows);
      const view = { captains: state.captains.rows, recordReport, retryControl, handoffControl };
      const expandedWork = expandedItem();
      const detailBox = (item, flags, detail, versionMismatch = detailVersionMismatch(item, detail)) =>
        renderDetail(item, flags, now, { ...view, detail, expandedAt: state.expandedAt,
          versionMismatch });
      const renderRow = (item, kind) => {
        const flags = flagsFor(index, item);
        const expanded = state.expanded === item.id && expandedWork === item;
        const row = itemRow(item, kind, flags, now, { ...view, expanded, changedAt: state.changed.get(item.id) });
        const merge = mergeControl(item, flags);
        if (merge) row.append(merge);
        if (expanded) row.append(detailBox(item, flags, state.details.get(item.id)));
        return row;
      };
      const titles = new Map();
      const subjects = new Map();
      for (const item of lists.flatMap(kind => state[kind].rows)) {
        titles.set(item.id, item.title);
        if (item.itemId) titles.set(item.itemId, item.title);
        const subject = { title: item.title, repo: item.repo,
          prUrl: item.primaryPrUrl || (item.output?.kind === "pr" ? item.output.url : null) };
        subjects.set(item.id, subject);
        if (item.itemId) subjects.set(item.itemId, subject);
      }
      for (const [id, subject] of Object.entries(state.flags.subjects || {})) subjects.set(id, subject);
      const flagList = (flags, listKey) =>
        flagRows(flags, subjects, now, state.flagGroups, view.captains, listKey);
      const needs = [];
      const active = [];
      const queued = [];
      const captainlessCount = state.overview.captainlessPickup ?? 0;
      const grouped = new Set();
      const heartbeat = [];
      const showPickupGroup = captainlessCount > 0 && page === "home" && enabled.open;
      for (const flag of state.flags.rows) {
        if (!showPickupGroup || !flag.notifyOwner || flag.source !== "server") continue;
        if (flag.kind === "no_live_captain") {
          heartbeat.push(flag);
          grouped.add(flag);
        } else if (flag.kind === "pickup_blocked" &&
          (flag.reason === noPickupCaptain || flag.reason?.startsWith(noPickupCaptain + "; "))) {
          grouped.add(flag);
        }
      }
      const shown = new Set(grouped);
      for (const item of state.open.rows) {
        const flags = flagsFor(index, item);
        const finalizationWait = item.status === "waiting_for_external" &&
          (item.resumeTrigger === "retry finalization" || item.resumeTrigger === "scheduled finalization retry");
        if (item.finalizationStalled || item.status === "waiting_for_input" || item.status === "failed" ||
          flags.some(flag => flag.notifyOwner && !grouped.has(flag))) needs.push(item);
        else if (!finalizationWait && (item.status === "running" || (item.writer && item.writer.state !== "ended"))) active.push(item);
        else queued.push(item);
      }
      for (const item of needs) for (const flag of flagsFor(index, item)) shown.add(flag);
      // An owner notice brings along the other flags about its PR or item, so they stay one row.
      const unshown = state.flags.rows.filter(flag => !shown.has(flag));
      const notifyKeys = new Set(unshown.filter(flag => flag.notifyOwner).map(flag => flagKey(flag, subjects)));
      const looseNotify = unshown.filter(flag => notifyKeys.has(flagKey(flag, subjects)));
      for (const flag of looseNotify) shown.add(flag);
      const otherFlags = state.flags.rows.filter(flag => !shown.has(flag));
      const totals = state.overview.data;

      const sections = [];
      if (routed) {
        const { data, currentItem, failed } = state.route;
        const mismatch = routeVersionMismatch();
        const sameExecution = data && (!currentItem || data.item.id === currentItem.id);
        const item = mismatch ? currentItem : data?.item ?? currentItem;
        const content = sameExecution ? detailBox(item, flagsFor(index, item), state.route, mismatch)
          : h("p", { class: failed ? "warn" : "empty",
            text: failed ? "Could not load this detail. It may not exist. Refresh to retry."
              : mismatch ? "Loading details for the current execution..." : "Loading details..." });
        sections.push(section("detail", item?.title || "Work detail", "", "", content));
      }
      if (page === "home" && enabled.open) {
        const needRows = needs.map(item => renderRow(item, "needs"));
        const needContent = h("div", {});
        const scoutNeeds = state.overview.scoutNeeds || [];
        if (needRows.length) needContent.append(list(needRows, "", "items"));
        for (const issue of scoutNeeds) {
          const row = h("div", { class: "block" },
            h("a", { href: safeUrl(issue.url, { httpsOnly: true }), text: issue.repository_id + " #" + issue.number }),
            h("p", { text: "Author: " + (issue.author_login || "deleted user") + ". " + issue.reason }));
          const message = h("p", { role: "status" });
          const controls = [];
          for (const decision of source.decideScout ? ["approved", "declined"] : []) {
            const button = h("button", { type: "button", text: decision === "approved" ? "Approve intake" : "Decline",
              "data-scout": decision, "data-focus": "scout:" + issue.repository_id + ":" + issue.number + ":" + decision });
            scoutIssues.set(button, { issue, controls, message });
            controls.push(button);
            row.append(button);
          }
          row.append(message);
          needContent.append(row);
        }
        if (showPickupGroup) {
          const expanded = state.flagGroups.has(pickupGroup);
          const disclosure = flagGroup(pickupGroup, captainlessCount + " waiting for a Captain", noPickupCaptain,
            state.flagGroups, expanded && flagList([...state.pickup.rows, ...heartbeat], "more-pickup"));
          if (expanded) {
            if (state.pickup.failed || !state.pickup.updated || !state.pickup.rows.length) {
              disclosure.append(h("p", { text: state.pickup.failed ? "Could not load pickup waits."
                : !state.pickup.updated ? "Loading pickup waits..." : "No pickup waits on this page." }));
            }
            const navigation = pager("pickup", state.pickup, "pickup waits");
            if (navigation) disclosure.append(navigation);
          }
          needContent.append(h("div", { class: "rows flags" }, disclosure));
        }
        if (looseNotify.length) needContent.append(...flagList(looseNotify, "more-needs"));
        const needCount = needs.length + scoutNeeds.length;
        if (!needCount && !looseNotify.length && !showPickupGroup) {
          needContent.append(list([], state.open.updated ? "No work needing you on this page." : "Loading…", "items"));
        }
        sections.push(section("needs", "Needs you", pageCount(needCount + (needCount === 1 ? " item" : " items")),
          needCount ? "attn" : "", needContent));
      }
      const scout = state.overview.scout;
      if (page === "home" && scout) {
        const pass = scout.last_pass;
        const content = h("div", {},
          h("ul", { class: "plain" }, [
            ["Imported into work", scout.counts.imported],
            ["Needs owner approval", scout.counts.needs_owner],
            ["Approved, awaiting recheck (not queued)", scout.counts.approved],
            ["Skipped issues", scout.counts.skipped]
          ].map(([name, count]) => h("li", {}, h("strong", { text: name + ": " }), String(count || 0)))));
        if (pass && !pass.completed_at) {
          content.append(h("p", { text: "Durable cursor: repository " + pass.repository_index +
            " (zero-based), page " + pass.page }));
        }
        const statusLabel = { running: "In progress", failed: "Interrupted", due: "Due",
          configured: "Scheduled", disabled: "Disabled" }[scout.state] || label(scout.state);
        const heading = h("h2", { id: "h-issue-scout" },
          h("span", { text: "GitHub issue scouting" }),
          h("span", { class: "count" + (scout.state === "failed" ? " t-attn" : ""), text: statusLabel }),
          scout.counts.needs_owner ? h("span", { class: "count t-attn",
            text: scout.counts.needs_owner + " need owner approval" }) : null,
          h("span", { class: "scout-disclosure", text: "Details" }));
        const summary = h("section", { class: "sec sec-issue-scout", "aria-labelledby": "h-issue-scout" },
          h("details", { class: "scout-details", open: state.scoutOpen },
            h("summary", { "data-focus": "issue-scout" }, heading), content));
        if (scout.state === "failed") {
          summary.append(h("p", { class: "warn", text:
            (pass?.failure_kind && !pass.completed_at ? "Failure: " + pass.failure_kind +
              (pass.failure_status ? " (HTTP " + pass.failure_status + ")" : "") + ". " : "") +
            (scout.resume_trigger || "Recovery is required before scouting can continue.") }));
        }
        sections.push(summary);
      }
      if (page === "home" && enabled.flags) {
        sections.push(section("flags", "Flags", otherFlags.length,
          otherFlags.some(flag => !["queue_backlogged", "deployed"].includes(flag.kind)) ? "wait" : "",
          otherFlags.length ? h("div", {}, flagList(otherFlags, "more-flags"))
            : h("p", { class: "empty", text: state.flags.failed ? "Flags unavailable." : "No flags. Nothing has drifted." })));
      }
      if (page === "home" && enabled.captains) {
        const live = state.captains.rows.filter(captain => captain.live).length;
        const current = state.captains.rows.filter(captain => captain.state !== "ended")
          .sort((a, b) => Number(b.live) - Number(a.live));
        const ended = state.captains.rows.filter(captain => captain.state === "ended");
        const content = h("div", {}, list(current.map(captain => captainRow(captain, titles, now,
          handoffControl({ captain }))),
          state.captains.failed ? "Captains unavailable." : "No live Captain.", "captains"));
        const machines = [...new Set(state.captains.rows.map(captain => captain.machineName).filter(Boolean))].sort();
        content.append(h("details", { class: "identity-legend", open: state.legendOpen },
          h("summary", { "data-focus": "identity-legend", text: "Icon legend" }),
          h("div", {}, runtimeIcon("copilot-app"), " GitHub Copilot app · ", runtimeIcon("codex"), " Codex · ",
            runtimeIcon("claude-code"), " Claude Code · ", runtimeIcon(null, "Other runtimes"), " Other runtimes"),
          machines.map(name => h("div", {}, machineMarker(name), " " + name)),
          h("p", { class: "faint", text: "Helmet colors identify Captains; names are available on hover or focus. " +
            "Machine markers appear only for reported identities. Older clients and historical records may not report a machine." })));
        if (ended.length) {
          const group = h("details", { class: "ended-captains", open: state.endedOpen });
          group.append(h("summary", { "data-focus": "ended-captains", text: "Ended (" + ended.length + ")" }),
            list(ended.map(captain => captainRow(captain, titles, now)), "", "captains"));
          content.append(group);
        }
        sections.push(section("captains", "Captains", live + "/" + state.captains.rows.length, live ? "" : "attn",
          content));
      }
      if (page === "home" && enabled.open) sections.push(section("active", "Active", pageCount(active.length), "",
        list(active.map(item => renderRow(item, "open")), "No active work on this page.", "items")));
      if (enabled.open) {
        const queueRows = page === "queue" ? state.open.rows : queued;
        const queuedSection = section("queued", page === "queue" ? "Queue" : "Queued and waiting",
          pageCount(queueRows.length), "",
          list(queueRows.map(item => renderRow(item, "open")),
            state.open.updated ? "No queued work on this page." : "Loading...", "items"));
        const openPager = pager("open", state.open, "open work");
        if (openPager) queuedSection.append(openPager);
        if (state.open.failed) queuedSection.append(h("p", { class: "warn", text: state.open.updated
          ? "Open work update failed. Showing the previous contents." : "Could not load open work. Check URL filters and Refresh to retry." }));
        sections.push(queuedSection);
      }
      const awaitingPaged = state.awaiting.cursors[0] !== null || state.awaiting.cursors.length > 1;
      if (enabled.awaiting && (awaitingRows().length || state.awaiting.failed || state.awaiting.next || awaitingPaged)) {
        const { next, updated, failed } = state.awaiting;
        const rows = awaitingRows();
        const awaiting = section("awaiting", "Awaiting merge", rows.length + (next && rows.length ? "+" : ""), "",
          list(rows.map(item => renderRow(item, "awaiting")),
            updated ? "No open ready handoffs on this page." : "Loading…", "items closed"));
        const awaitingPager = pager("awaiting", state.awaiting, "awaiting merge");
        if (awaitingPager) awaiting.append(awaitingPager);
        if (failed) awaiting.append(h("p", { class: "warn", text: updated
          ? "Awaiting merge update failed. Showing the previous contents." : "Could not load ready handoffs. Refresh to retry." }));
        sections.push(awaiting);
      }
      if (enabled.closed) {
        const closedSection = section("closed", page === "history" ? "History" : "Recently closed",
          state.closed.rows.length + (state.closed.next ? "+" : ""), "",
          list(closedRows(state.closed.rows, expandedCancellations, (item, visible) => {
            if (!visible && item === expandedWork) collapseDetail();
            return renderRow(item, "closed");
          }),
            state.closed.updated ? "No closed work on this page." : "Loading…", "items closed"));
        if (page === "home") closedSection.classList.add("sec-recently-closed");
        const closedPager = pager("closed", state.closed, "recent outcomes");
        if (closedPager) closedSection.append(closedPager);
        if (state.closed.failed) closedSection.append(h("p", { class: "warn", text: state.closed.updated
          ? "Closed work update failed. Showing the previous contents." : "Could not load closed work. Check URL filters and Refresh to retry." }));
        sections.push(closedSection);
      }

      syncClock(body);
      body.replaceChildren(...sections);
      if (page === "home") {
        counts.setAttribute("aria-label", "Global workspace summary");
        counts.replaceChildren(
          h("li", { class: totals?.needs_you ? "t-attn" : "" }, h("strong", { text: totals ? String(totals.needs_you) : "—" }), " needs you"),
          h("li", {}, h("strong", { text: totals ? String(totals.running) : "—" }), " running"),
          h("li", {}, h("strong", { text: totals ? String(totals.queued + totals.blocked + totals.waiting_on_checks) : "—" }), " queued and waiting"),
          enabled.flags ? h("li", { class: state.flags.rows.some(flag => flag.notifyOwner || !["queue_backlogged", "deployed"].includes(flag.kind)) ? "t-wait" : "" },
            h("strong", { text: String(state.flags.rows.length) }), " flags") : null,
          enabled.captains ? h("li", {}, h("strong", { text: state.captains.rows.filter(captain => captain.live).length + "/" + state.captains.rows.length }), " Captains live") : null);
        if (state.overview.failed) counts.append(h("li", { class: "warn", text: "Global counts unavailable. Refresh to retry." }));
      }
      renderHealth();
      if (focused) {
        const target = root.querySelector('[data-focus="' + CSS.escape(focused) + '"]');
        if (target && document.activeElement !== target) target.focus({ preventScroll: true });
      }
    }

    function retryControl(item) {
      if (!source.retryFinalization || !item.itemId || !Number.isSafeInteger(item.version)) return null;
      const current = finalizationRetry;
      const sameVersion = current?.id === item.id && current.version === item.version;
      const button = h("button", { type: "button", text: "Retry finalization",
        "data-focus": "retry-finalization:" + item.id });
      button.disabled = current?.pending === true || (sameVersion && current.accepted === true);
      button.addEventListener("click", async () => {
        const retry = finalizationRetry = { id: item.id, version: item.version, pending: true, message: "Requesting retry..." };
        render();
        try {
          await source.retryFinalization(item);
          retry.accepted = true;
          retry.message = "Retry accepted. Refreshing...";
        } catch (error) {
          retry.message = "Could not confirm retry: " + error.message + " Check the refreshed status before retrying.";
        } finally {
          retry.pending = false;
          if (!disposed) {
            render();
            refreshAll();
          }
        }
      });
      return h("div", {}, button, h("p", { role: "status", text: sameVersion ? current.message : "" }));
    }

    // The owner's one action for a PR whose writer cannot merge it.
    function mergeControl(item, flags) {
      const flag = flags.find(flag => flag.kind === "host_merge_authorization");
      if (!flag) {
        // A later withdrawal must offer the action again.
        if (hostMerge?.id === item.id && !hostMerge.pending) hostMerge = undefined;
        return null;
      }
      const reason = h("p", { text: flag.reason });
      if (!source.authorizeMerge) return h("div", { class: "block" }, reason, h("p", { text: flag.recovery }));
      const mine = hostMerge?.id === item.id ? hostMerge : null;
      const button = h("button", { type: "button", text: "Allow host merge of this PR",
        "data-focus": "host-merge:" + item.id });
      button.disabled = mine?.pending === true || mine?.accepted === true;
      button.addEventListener("click", async () => {
        const attempt = hostMerge = { id: item.id, pending: true, message: "Saving..." };
        render();
        try {
          await source.authorizeMerge({ item_id: item.itemId });
          attempt.accepted = true;
          attempt.message = "Allowed. The host merges it once every check and review passes.";
        } catch (error) {
          attempt.message = "Could not confirm the change: " + error.message;
        } finally {
          attempt.pending = false;
          if (!disposed) {
            render();
            refreshAll();
          }
        }
      });
      return h("div", { class: "block" }, reason, button, h("p", { role: "status", text: mine?.message || "" }));
    }

    // Opens the owner's handoff dialog for one item or for a Captain's shift.
    function handoffControl({ item, captain }) {
      if (!source.openHandoff || item?.closedAt) return null;
      const button = h("button", { type: "button", text: captain ? "Hand off…" : "Hand off this item…",
        "aria-label": captain ? "Hand off work from Captain " + short(captain.id) : null,
        "data-focus": "handoff:" + (captain || item).id });
      button.addEventListener("click", () => source.openHandoff(button, { item, captain }, refreshAll));
      return button;
    }

    function refreshAll() {
      if (disposed || document.hidden) return;
      if (routed) loadRoute();
      if (enabled.flags) loadFlags();
      if (enabled.captains) loadCaptains();
      if (enabled.overview) loadOverview();
      loadPickup();
      if (state.expanded) loadDetail(state.expanded);
      const ready = lists.filter(kind => enabled[kind] && !state[kind].request);
      const first = ready.filter(kind => state[kind].cursors.at(-1) === null);
      if (!listBatch && source.listBatch && first.length > 1) {
        listBatch = new AbortController();
        const pages = source.listBatch(first.map(listOptions), readSignal(listBatch.signal));
        const reads = first.map((kind, index) => loadList(kind, pages[index]));
        Promise.all(reads).finally(() => { listBatch = null; });
      } else first.length = 0;
      for (const kind of ready) if (!first.includes(kind)) loadList(kind);
    }

    function onKey(event) {
      if (event.key === "Escape") event.target.closest?.("[data-tooltip]")?.classList.add("tooltip-dismissed");
      if (event.key === "Escape" && !event.defaultPrevented) {
        const candidates = popovers.filter(({ panel, trigger }) =>
          (panel.tagName === "DETAILS" ? panel.open : !panel.hidden) &&
          (panel.contains(event.target) || trigger.contains(event.target)));
        const popover = candidates.find(candidate => !candidates.some(other =>
          other !== candidate && candidate.panel.contains(other.panel)));
        if (popover) {
          event.preventDefault();
          event.stopPropagation();
          closePopover(popover, true);
          return;
        }
      }
      const current = event.target.closest?.("button.title");
      if (event.key === "Escape" && state.expanded && !routed) {
        const id = state.expanded;
        toggle(id);
        root.querySelector('button.title[data-item="' + CSS.escape(id) + '"]')?.focus();
        return;
      }
      if (!current || !["ArrowDown", "ArrowUp", "j", "k"].includes(event.key)) return;
      const buttons = [...root.querySelectorAll("button.title")]
        .filter(button => !button.closest(".cancel-group:not([open])"));
      const step = event.key === "ArrowDown" || event.key === "j" ? 1 : -1;
      const next = buttons[buttons.indexOf(current) + step];
      if (next) {
        event.preventDefault();
        next.focus();
      }
    }

    async function onRowClick(event) {
      const control = event.target.closest?.("button, summary");
      const popover = disclosures.find(({ trigger }) => trigger === control);
      if (popover) {
        event.preventDefault();
        const opening = popover.panel.tagName === "DETAILS" ? !popover.panel.open : popover.panel.hidden;
        for (const other of disclosures) closePopover(other);
        if (opening) {
          if (popover.panel.tagName === "DETAILS") popover.panel.open = true;
          else {
            popover.panel.hidden = false;
            popover.trigger.setAttribute("aria-expanded", "true");
            popover.panel.querySelector("input:not([type=hidden]), summary")?.focus();
          }
        }
        return;
      }
      if (control === theme) {
        applyTheme(true);
        return;
      }
      if (control === refresh) {
        refreshAll();
        return;
      }
      if (create && control === create) {
        source.openNewItem(create, created);
        return;
      }
      const dropdown = control?.closest(".filter-dropdown");
      if (dropdown) {
        for (const other of dropdown.parentElement.querySelectorAll(".filter-dropdown")) {
          if (other !== dropdown) other.open = false;
        }
        return;
      }
      const pagerButton = event.target.closest?.("button[data-page]");
      if (pagerButton && body.contains(pagerButton)) {
        const kind = pagerButton.dataset.page;
        if (pagerButton.dataset.direction === "first") {
          const target = kind === "detail" ? (routed ? state.route : detailState(state.expanded)) : state[kind];
          target.cursors = [null, target.cursors.at(-1)];
        }
        changePage(kind, pagerButton.dataset.direction === "older");
        return;
      }
      const scoutButton = event.target.closest?.("button[data-scout]");
      if (scoutButton && body.contains(scoutButton)) {
        const { issue, controls, message } = scoutIssues.get(scoutButton);
        const decision = scoutButton.dataset.scout;
        for (const control of controls) control.disabled = true;
        try {
          await source.decideScout(issue, decision);
          if (disposed) return;
          message.textContent = decision === "approved"
            ? "Approved. The next scouting pass rechecks the issue before intake; no work queued yet."
            : "Declined. No work queued.";
          await loadOverview();
        } catch (error) {
          if (disposed) return;
          message.textContent = error.message;
          for (const control of controls) control.disabled = false;
        }
        return;
      }
      const flagToggle = event.target.closest?.("button[data-flag-toggle]");
      if (flagToggle && body.contains(flagToggle)) {
        const key = flagToggle.dataset.flagToggle;
        if (!state.flagGroups.delete(key)) state.flagGroups.add(key);
        render();
        return;
      }
      const copy = event.target.closest?.("button[data-copy]");
      if (copy && body.contains(copy)) {
        try {
          await copyText(copy.dataset.copy);
          copy.textContent = "Copied";
        } catch {
          copy.textContent = "Copy failed";
        }
        if (!disposed) announce.textContent = copy.textContent + ".";
        return;
      }
      const report = event.target.closest?.("button[data-report]");
      if (report && body.contains(report)) {
        source.openReport(reportOutputs.get(report));
        return;
      }
      const line = event.target.closest?.(".items > .row > .line");
      if (!line || !body.contains(line)) return;
      const rowControl = event.target.closest("a, button");
      const id = line.parentElement.dataset.id;
      if (!rowControl || rowControl.matches("button.title")) toggle(id);
    }

    function onToggle(event) {
      const group = event.target;
      if (group === concurrency) {
        if (group.open) group.querySelector("input:not(:disabled)")?.focus();
        else if (group.contains(document.activeElement)) group.querySelector("summary").focus();
        return;
      }
      if (!body.contains(group)) return;
      if (group.matches(".cancel-group")) {
        if (group.open) expandedCancellations.add(group.dataset.group);
        else {
          expandedCancellations.delete(group.dataset.group);
          if (group.querySelector('button[data-item][aria-expanded="true"]')) toggle(state.expanded);
        }
      } else if (group.matches(".fgroup")) {
        const wasOpen = state.flagGroups.has(group.dataset.kind);
        if (group.open) state.flagGroups.add(group.dataset.kind);
        else state.flagGroups.delete(group.dataset.kind);
        if (group.dataset.kind === pickupGroup && group.open !== wasOpen) {
          if (group.open) loadPickup();
          else resetPickup();
          renderRead();
        }
      } else if (group.matches(".ended-captains")) state.endedOpen = group.open;
      else if (group.matches(".identity-legend")) state.legendOpen = group.open;
    }

    function onInput(event) {
      if (event.target.matches(".filter-dropdown input")) updateFilter(event.target);
    }

    function onSubmit(event) {
      const form = event.target;
      if (!form.matches("form[data-query]")) return;
      event.preventDefault();
      const url = new URL(form.action, location.origin);
      for (const [name, value] of new FormData(form)) {
        if (value.trim()) url.searchParams.set(name, value.trim());
      }
      location.assign(url);
    }

    function showTooltip(event) {
      const tool = event.target.closest?.("[data-tooltip]");
      if (tool && !tool.contains(event.relatedTarget)) tool.classList.remove("tooltip-dismissed");
    }

    function copyGoal(event) {
      const goal = event.target.closest?.(".detail > .goal");
      const selection = window.getSelection();
      if (!goal || !event.clipboardData || selection?.rangeCount !== 1 || selection.isCollapsed) return;
      const range = selection.getRangeAt(0);
      if (!goal.contains(range.startContainer)) return;
      const text = range.toString();
      if (!text) return;
      if (!goal.contains(range.endContainer)) {
        // Chromium can end a paragraph selection at the next field without selecting any of its text.
        const withinGoal = range.cloneRange();
        withinGoal.setEnd(goal, goal.childNodes.length);
        if (text !== withinGoal.toString()) return;
      }
      event.clipboardData.setData("text/plain", text);
      event.preventDefault();
    }

    function tick() {
      if (document.hidden) return;
      const now = Date.now();
      for (const node of body.querySelectorAll("time[datetime]")) {
        updateAge(node, now);
      }
      renderHealth();
    }

    root.addEventListener("click", onRowClick);
    root.addEventListener("copy", copyGoal);
    root.addEventListener("keydown", onKey);
    root.addEventListener("toggle", onToggle, true);
    root.addEventListener("input", onInput);
    root.addEventListener("submit", onSubmit);
    root.addEventListener("focusin", showTooltip);
    root.addEventListener("pointerover", showTooltip);
    document.addEventListener("click", closeOutside);
    const ticker = setInterval(tick, TICK_MS);
    applyTheme();
    render();
    const stopPolling = poll(refreshAll);

    return () => {
      disposed = true;
      listBatch?.abort();
      if (readFrame !== null) cancelAnimationFrame(readFrame);
      clearConcurrency?.();
      stopPolling();
      clearInterval(ticker);
      root.removeEventListener("click", onRowClick);
      root.removeEventListener("copy", copyGoal);
      root.removeEventListener("keydown", onKey);
      root.removeEventListener("toggle", onToggle, true);
      root.removeEventListener("input", onInput);
      root.removeEventListener("submit", onSubmit);
      root.removeEventListener("focusin", showTooltip);
      root.removeEventListener("pointerover", showTooltip);
      document.removeEventListener("click", closeOutside);
      for (const target of [...lists.map(kind => state[kind]), state.route, state.flags, state.captains, state.overview, state.pickup, ...state.details.values()]) target.request?.abort();
      root.replaceChildren();
    };
  }

  window.PhalanxOperatorBoard = { mount, label, sessionTarget, poll };
})();
