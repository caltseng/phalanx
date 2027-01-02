/* Serve the repository root and open this fixture's HTML. Uses real board/client/renderer. */
(async () => {
  if (new URLSearchParams(location.search).has("child")) return;
  const result = document.querySelector("#result");
  const frame = document.querySelector("#app");
  const preview = new URLSearchParams(location.search).get("preview");
  const assert = (value, message) => { if (!value) throw new Error(message); };
  function assertDockedActions(doc) {
    const header = doc.querySelector(".bar").getBoundingClientRect();
    const compact = doc.defaultView.innerWidth <= 1100;
    const groups = compact
      ? [".brand", ".board-navigation", ".health", ".actions"]
      : [".brand", ".board-navigation", ".bar-end"];
    const boxes = groups.map(selector => doc.querySelector(selector).getBoundingClientRect());
    const viewportWidth = doc.documentElement.clientWidth;
    assert(doc.querySelector(".bar").scrollWidth <= viewportWidth &&
      boxes.every(box => box.left >= 0 && box.right <= viewportWidth) &&
      boxes.every((box, index) => boxes.slice(index + 1).every(other =>
        box.right <= other.left || other.right <= box.left || box.bottom <= other.top || other.bottom <= box.top)),
    "Header groups stay within the viewport and do not overlap at " + doc.defaultView.innerWidth + "px: " +
      JSON.stringify(boxes.map(({ x, y, width, height }) => ({ x, y, width, height }))));
    const health = doc.querySelector(".health").getBoundingClientRect();
    const brandContent = [".brand-lockup", ".brand .sub"].map(selector =>
      doc.querySelector(selector).getBoundingClientRect());
    assert(brandContent.every(box => box.left >= 0 && box.right <= viewportWidth &&
      (box.right <= health.left || health.right <= box.left || box.bottom <= health.top || health.bottom <= box.top)),
    "Rendered brand content stays within the viewport and clear of live status at " +
      doc.defaultView.innerWidth + "px");
    const rows = new Map();
    for (const tool of doc.querySelectorAll(".actions .tool-button")) {
      const box = tool.getBoundingClientRect();
      assert(box.left >= header.left && box.right <= header.right + 1,
        "Every header action stays within the header");
      const top = Math.round(box.top);
      rows.set(top, Math.max(rows.get(top) || 0, box.right));
    }
    assert(rows.size && [...rows.values()].every(right => Math.abs(right - header.right) < 1),
      "Actual header buttons dock to the right edge on every wrapped row: " +
        JSON.stringify({ header: { left: header.left, right: header.right },
          groups: [".bar-main", ".bar-end", ".health", ".actions"].map(selector => {
            const node = doc.querySelector(selector);
            const box = node.getBoundingClientRect();
            return { selector, left: box.left, right: box.right, width: box.width,
              display: getComputedStyle(node).display };
          }),
          rows: [...rows.entries()], actions: [...doc.querySelectorAll(".actions .tool-button")].map(tool => {
            const box = tool.getBoundingClientRect();
            return { left: box.left, right: box.right, top: box.top, width: box.width };
          }) }));
  }
  const until = async (predicate, timeout = 15000) => {
    const deadline = Date.now() + timeout;
    while (!predicate()) {
      if (Date.now() > deadline) throw new Error("Timed out: " + predicate);
      await new Promise(resolve => setTimeout(resolve, 10));
    }
  };
  const id = "a".repeat(32) + "--searchable-report", execution = "b".repeat(32), previous = "c".repeat(32);
  const now = new Date().toISOString();
  const minutesAgo = minutes => new Date(Date.parse(now) - minutes * 60000).toISOString();
  const nativeId = "12345678-1234-1234-1234-123456789abc";
  const writerUrl = "ghapp://sessions/" + nativeId;
  const captainUrl = "codex://threads/" + nativeId;
  const row = { id: execution, item_id: id, title: "Searchable report", goal: "Keep the existing details",
    repository_id: "example", stage: "report_storage", status: "completed", created_at: now,
    last_advanced_at: now, active_started_at: now, stage_started_at: now,
    closed_at: now, outcome: "report_stored", output: { kind: "report" },
    delivery: { merged: true, merge_commit: "f".repeat(40), merged_at: now, merge_method: "merge" },
    writer: { state: "ended", runtime: "copilot-app", session_id: nativeId, session_url: writerUrl,
      session_availability: "unverified",
      session_link: { url: writerUrl, reason: "recorded session; existence unverified" } } };
  const retryRoute = "/operator/api/items/" + id + "/executions/" + execution + "/retry-finalization";
  let finalizationStalled = false;
  let retryPayload;
  const finalizationRow = () => ({
    ...row, title: "Quarterly inventory report", stage: "report_storage", version: 7,
    status: "waiting_for_external", closed_at: null, output: null, outcome: null, delivery: null,
    writer: { ...row.writer, state: "busy" },
    finalization_stalled: finalizationStalled,
    wait_reason: finalizationStalled ? "Final report storage stalled after 5 failures." : "Store the final Markdown report",
    resume_trigger: finalizationStalled ? "owner retry finalization" : "scheduled finalization retry"
  });
  const report = [
    "# Field report", "", "**Bold** and *emphasis* with `code <img src=x>`.", "",
    "- First", "- Second", "", "1. Ordered", "2. List", "", "> Quoted", "",
    "| Check | Result |", "| --- | --- |", "| Tests | Passed |", "",
    "[Safe](https://example.com/report) [Unsafe](javascript:alert%281%29)",
    "[Relative](/relative-report) [Empty]() [Credentials](https://user:password@example.com/report)",
    "![No image](https://example.com/tracker.png)", "",
    "<script>window.reportExecuted=true</script><img src=x onerror=alert(1)>",
    '<svg onload="alert(1)"><a href="javascript:alert(1)">HTML link</a></svg>', "",
    "```html", "<img src=x onerror=alert(1)>", "```"
  ].join("\n") + ("\n\n## More findings\n\n" + "Long report paragraph. ".repeat(30)).repeat(50);
  const approval = "Approve the following draft?\n\n" +
    "- Keep the complete first requirement.\n- Preserve the second requirement.\n\n" +
    "https://example.com/" + "long-path-".repeat(40) + "\n\n" + "long-filename-".repeat(40) + ".md\n\n" +
    "A detailed approval paragraph with all of its context. ".repeat(40) + "\n\nEnd of approval draft.";
  let emptyBrief = false;
  const criteria = ["<img src=x onerror=alert(1)>", "Complete requirement. ".repeat(100)];
  const context = ["A plain note\nwith two lines", "docs\\work-items.md", "https://example.com/brief",
    "javascript:alert(1)", "https://user:password@example.com/private", "<script>alert(1)</script>"];
  const withBrief = item => ({ ...item, acceptance_criteria: emptyBrief ? [] : criteria,
    context_links: emptyBrief ? [] : context });
  let readingLayout = false;
  const superseded = { reason: "Superseded before launch by " + id +
    ", which adopts both Graphiti fixes (hover preview and one scrollbar) in one ChurchTree repin",
    reason_category: "superseded", superseded_by: [{ item_id: id, title: "Plan v2" }] };
  const legacyTarget = "e".repeat(32);
  const legacy = { reason: "Superseded before launch by " + legacyTarget +
    ", which adopts both fixes in the replacement rollout.\nCarry forward the remaining criteria." };
  const withdrawn = { reason: "Owner withdrew the rollout while the downstream adoption is investigated and will " +
    "revisit the original criteria after confirming the replacement plan covers every remaining dependency.\n" + legacy.reason };
  const explicitCategory = { ...legacy, reason_category: "withdrawn" };
  const explicitTarget = { ...legacy, superseded_by: [{ item_id: id, title: "Recorded replacement" }] };
  const readingAges = [9, 12, 180, 2880, 3000, 3010, 3020, 3030];
  const readingCancellations = new Map([[2, superseded], [4, withdrawn], [5, legacy], [6, legacy],
    [7, explicitCategory], [8, explicitTarget]].map(([index, cancellation]) => [String(index).repeat(32), cancellation]));
  const cancelledItem = (id, cancellation) => ({ id, outcome: "cancelled", status: "cancelled", cancellation,
    target: "ready_for_check_in", title: "Adopt the Graphiti hover-preview drag fix on main-branch.com Church History",
    repository_id: "churchtree-with-a-long-repository-name", writer: { ...row.writer, captain_id: "captain-long-title" } });
  let ageOffset = 0, prerequisiteActor = false;
  const hb1 = "b".repeat(32) + "--hb1-heartbeat";
  const waitingRow = () => ({ ...row, status: prerequisiteActor ? "queued" : "waiting_for_input", outcome: null, output: null, closed_at: null,
    stage: "development", version: 3, wait_reason: approval, resume_trigger: approval,
    next_action: "The owner answers the open question", dispatch: { position: 2, of: 5 },
    next_step: { summary: "The writer asked the owner a question", action: "The owner answers the open question",
      actor: prerequisiteActor
        ? { kind: "prerequisite", name: "HB1 heartbeat", url: "/operator/items/" + hb1, session_link: null, captain_id: null }
        : { kind: "owner", name: "Owner", url: null, session_link: null, captain_id: null }, since: minutesAgo(30) },
    dependencies: [{ item_id: "a".repeat(32), title: "HB3 adoption", milestone: "checked_in", phrase: "to merge",
      reason: "Waiting for prerequisite milestone checked_in",
      chain: [{ item_id: "a".repeat(32), title: "HB3 adoption", pr_url: null },
        { item_id: hb1, title: "HB1 heartbeat", pr_url: "https://github.com/example/heartbeat/pull/429" }] }] });
  const replacement = "d".repeat(32);
  let routedRow = null;
  let holdRoutedTimeline = false;
  let releaseRoutedTimeline;
  let calls = [];
  // Expand bundled first-page reads into the standalone list queries they carry.
  const listReads = () => calls.flatMap(path => path.startsWith("/v1/operator/execution-pages?")
    ? ["open", "awaiting", "closed"].flatMap(section => {
      const query = new URL(path, location.origin).searchParams.get(section);
      return query === null ? [] : ["/v1/operator/executions?" + query];
    })
    : path.startsWith("/v1/operator/executions?") ? [path] : []);
  let conditionalReads = 0;
  let allNotModified = false;
  let pollFailure = false;
  let fail = false;
  let shell;
  let loadingPath;
  const errors = [];

  async function navigateFrame(path) {
    const previous = frame.contentDocument;
    const url = new URL(path, location.href).href;
    frame.src = url;
    // The shell written into the previous document can fire a late iframe load event.
    await until(() => {
      const doc = frame.contentDocument;
      return doc && doc !== previous && doc.URL === url && doc.readyState === "complete";
    });
  }

  async function load(path) {
    loadingPath = path;
    calls = [];
    await navigateFrame("operator-routes-fixture.html?child");
    const win = frame.contentWindow;
    const doc = win.document;
    const intervals = [];
    const createdNodes = [];
    const renderListeners = [];
    const createElement = doc.createElement.bind(doc);
    doc.createElement = (...args) => {
      const node = createElement(...args);
      createdNodes.push(node);
      return node;
    };
    const addListener = win.EventTarget.prototype.addEventListener;
    win.EventTarget.prototype.addEventListener = function (...args) {
      if (this.matches?.("[data-page], [data-scout], .fgroup, .ended-captains")) renderListeners.push(this);
      return addListener.apply(this, args);
    };
    win.setInterval = (callback, delay) => intervals.push({ callback, delay });
    win.clearInterval = () => {};
    const clock = win.Date.now();
    win.Date.now = () => clock + ageOffset * 60000;
    win.history.replaceState(null, "", path);
    doc.open();
    win.onerror = message => errors.push(message);
    win.addEventListener("error", ({ target }) => {
      if (target !== win) errors.push("Failed to load " + (target.src || target.href?.baseVal || target.href));
    }, true);
    win.fetch = async (path, options = {}) => {
      calls.push(String(path));
      if (pollFailure) throw new Error("Fixture poll disconnected");
      if (!path.startsWith("/v1/operator/execution-pages?")) return serve(path, options);
      // Compose the bundle from the same standalone list responses the server reuses.
      const params = new URL(path, location.origin).searchParams;
      let records = "";
      for (const section of ["open", "awaiting", "closed"]) {
        if (!params.has(section)) continue;
        const tag = params.get(section + "_etag");
        const response = await serve("/v1/operator/executions?" + params.get(section),
          { headers: tag ? { "If-None-Match": tag } : {} });
        const etag = response.headers.get("etag") ?? undefined;
        records += JSON.stringify({ section, status: response.status, etag,
          body: response.status === 200 ? await response.json() : undefined }) + "\n";
      }
      return new win.Response(records, { headers: { "content-type": "application/x-ndjson" } });
    };
    async function serve(path, options) {
      const json = (body, status = 200) => new win.Response(JSON.stringify(body), {
        status, headers: { "content-type": "application/json" }
      });
      if (allNotModified || path === "/v1/operator/overview" || path.startsWith("/v1/operator/executions?")) {
        if (!retryPayload && options.headers["If-None-Match"] === 'W/"fixture"') {
          conditionalReads++;
          return new win.Response(null, { status: 304, headers: { ETag: 'W/"fixture"' } });
        }
      }
      const snapshot = body => new win.Response(JSON.stringify(body), {
        headers: { "content-type": "application/json", ETag: 'W/"fixture"' }
      });
      if (path === "/operator/api/repositories") return json([{ id: "example" }]);
      if (path === retryRoute) {
        assert(options.method === "POST", "Finalization retry is posted");
        retryPayload = JSON.parse(options.body);
        finalizationStalled = false;
        return json({});
      }
      if (path === "/operator/api/items") {
        const payload = JSON.parse(options.body);
        return json({ id: "e".repeat(32), ...payload, execution: {
          id: "d".repeat(32), version: 1, created_at: now, updated_at: now,
          state: { target: payload.target, publication_mode: payload.publication_mode,
            stage: "development", status: "queued" }
        } }, 201);
      }
      if (path === "/v1/operator/overview") return snapshot({
        sections: { needs_you: 10, running: 200, queued: 9390, blocked: 0, waiting_on_checks: 400 }
      });
      if (path === "/v1/flags") return snapshot({ flags: [
        { kind: "head_drift", reason: "Head moved", recovery: "Reconcile the current head",
          first_seen: now, notify_owner: false }
      ] });
      if (path.startsWith("/v1/captains?")) return snapshot({ captains: [
        { id: "cap-live", session_ref: captainUrl,
          session_link: { url: captainUrl, reason: "recorded session; existence unverified" },
          state: "active", live: true, stale: false, heartbeat_at: now,
          wake_count: 7, compaction_count: 4, charter_revision: "opaque-hash", focus: [id] },
        { id: "cap-stale", state: "active", live: false, stale: true, heartbeat_at: now, compaction_count: null },
        { id: "cap-ended", state: "ended", live: false, stale: false, heartbeat_at: now, compaction_count: 0 }
      ] });
      if (path === "/v1/operator/items/" + id) return fail ? json({}, 404) :
        snapshot({ item: withBrief(routedRow ?? row) });
      if (readingLayout && path.startsWith("/v1/operator/executions/")) {
        const executionId = path.split("/")[4];
        const cancellation = readingCancellations.get(executionId);
        if (cancellation) return snapshot({ item: withBrief({ ...row, ...cancelledItem(executionId, cancellation) }),
          events: [], next_cursor: null });
      }
      if (routedRow && path.startsWith("/v1/operator/executions/" + routedRow.id + "/timeline?")) {
        const item = routedRow;
        if (holdRoutedTimeline) await new Promise(resolve => { releaseRoutedTimeline = resolve; });
        return snapshot({ item: withBrief(item), events: [], next_cursor: null,
          question: item.status === "waiting_for_input" ? { prompt: "Ready to deploy?" } : null });
      }
      if (path.startsWith("/v1/operator/executions/" + execution + "/timeline?")) {
        if (fail) return json({}, 404);
        const cursor = new URL(path, location.origin).searchParams.get("cursor");
        return snapshot({ item: withBrief(retryPayload || finalizationStalled
          ? finalizationRow() : readingLayout ? waitingRow() : row), attempt: null, prerequisites: [],
          question: readingLayout ? { prompt: approval, options: [approval], proposed_default: approval } : null,
          previous_execution_id: previous, next_execution_id: null,
          events: readingLayout ? [1, 2, 3].map(minutes => ({ created_at: minutesAgo(minutes), stage: "development",
            status: "waiting_for_input", event: "question", reason: "Asked the owner" }))
            : [{ created_at: now, stage: "report_storage", status: "completed", event: "result" }],
          next_cursor: cursor ? null : "history_cursor" });
      }
      if (path.startsWith("/v1/operator/executions?")) {
        const params = new URL(path, location.origin).searchParams;
        const cursor = params.get("cursor");
        if (params.get("closed_view") === "awaiting_merge") return snapshot({ items: [], next_cursor: null });
        return snapshot({ items: params.get("q") === "no matches" && !cursor ? [] : params.get("kind") === "closed" ?
          (readingLayout ? readingAges.map((minutes, index) => {
            const id = String(index + 1).repeat(32);
            const cancellation = readingCancellations.get(id);
            return { ...row, id, closed_at: minutesAgo(minutes),
              ...(index === 0 ? {
                stage: "delivery", outcome: "checked_in", output: { kind: "pr", url: "https://github.com/a/b/pull/42" },
                item_created_at: minutesAgo(minutes + 8100), item_active_started_at: minutesAgo(minutes + 600),
                delivery: { ...row.delivery, merged_at: minutesAgo(minutes + 1) }
              } : {}),
              ...(cancellation ? cancelledItem(id, cancellation) : {}),
              ...(index === 2 ? { target: "ready_for_check_in", outcome: "failed", status: "failed" } : {})
            };
          }) : [row]) : [
          retryPayload || finalizationStalled ? finalizationRow() : readingLayout ? waitingRow()
            : { ...row, status: "running", outcome: null, output: null,
            stage: "development", next_action: "A worker is running the development stage" }
        ], next_cursor: cursor ? null : "next_cursor" });
      }
      if (path.endsWith("/report")) return new win.Response(report, { headers: { "content-type": "text/plain" } });
      throw new Error("Unexpected request: " + path);
    }
    doc.write(shell.replace("<head>", "<head><script>history.replaceState(null, '', " +
      JSON.stringify(path) + ");</script>"));
    doc.close();
    await until(() => doc.querySelector(".board-navigation"));
    await new Promise(resolve => win.requestAnimationFrame(resolve));
    assertDockedActions(doc);
    const sectionName = path.startsWith("/operator/queue") ? "sec-queued"
      : path.startsWith("/operator/history") ? "sec-closed"
        : /^\/operator\/(items|executions)\//.test(path) ? "sec-detail" : null;
    if (sectionName) assert(createdNodes.filter(node => node.matches(".sec"))
      .every(node => node.classList.contains(sectionName)), "Only visible sections are constructed on " + path);
    assert(!renderListeners.length, "Row/pager/scout/disclosure handlers are mounted once, not on render");
    return { win, doc, intervals };
  }

  try {
    shell = await (await fetch("../server/assets/operator-board.html")).text();
    shell = shell.replaceAll("/operator/assets/", new URL("../server/assets/", location.href).href);
    shell = shell.replace("<head>", '<head><meta http-equiv="Content-Security-Policy" content="form-action \'none\'">');
    let app = await load("/operator/items/" + id);
    await until(() => app.doc.querySelector(".detail-links"));
    assert(calls.includes("/v1/operator/items/" + id), "Item route resolves the current execution");
    assert(app.doc.querySelector(".goal").textContent === row.goal, "Item route reuses full existing detail");
    const activeSince = [...app.doc.querySelectorAll(".facts dt")]
      .find(node => node.textContent === "Active since");
    assert(activeSince?.nextElementSibling.querySelector("time")?.dateTime === now,
      "Real HTTP adapter preserves authoritative activation for detail age");
    const assertBrief = () => {
      const blocks = [...app.doc.querySelectorAll(".work-brief")];
      assert(blocks.length === 2, "Both labeled brief blocks render");
      assert(blocks[0].querySelector("summary").textContent === "Acceptance criteria (2)",
        "Long criteria use native keyboard-accessible disclosure");
      assert(blocks[0].querySelector("li").textContent === criteria[0] &&
        !blocks[0].querySelector("img,script"), "User-supplied criteria remain literal text");
      assert(blocks[1].querySelectorAll("a").length === 1 &&
        blocks[1].querySelector("a").href === context[2], "Only explicit safe URLs become links");
      assert(blocks[1].textContent.includes(context[0]) && blocks[1].textContent.includes(context[1]),
        "Plain notes and paths remain readable text");
      blocks[0].querySelector("summary").focus();
      assert(app.doc.activeElement === blocks[0].querySelector("summary"), "Disclosure is keyboard focusable");
      blocks[0].open = true;
      assert(blocks[0].querySelectorAll("li")[1].textContent === criteria[1], "Long content is complete, not truncated");
      assert([...app.doc.querySelectorAll(".block h4")].some(node => node.textContent === "Observed usage"),
        "Observed usage remains alongside the brief");
    };
    assertBrief();
    assert(app.doc.querySelector('.facts a[href="' + writerUrl + '"]')?.title.includes("unverified"),
      "Real HTTP adapter preserves a native session and honest availability on item details");
    assert(app.doc.querySelector('a[href="/operator/executions/' + previous + '"]'), "Previous execution is one click away");
    assert(!app.doc.querySelector(".sec-queued"), "Detail route does not fetch or display backlog");
    assert(![...calls, ...listReads()].some(path => path.includes("limit=100")), "Detail reads are bounded independently of list pages");
    app.doc.querySelector('button[aria-label="Next history page"]').click();
    await until(() => calls.some(path => path.includes("cursor=history_cursor")));

    routedRow = waitingRow();
    app = await load("/operator/items/" + id);
    await until(() => app.doc.querySelector(".detail .cmd")?.textContent.includes("--version 3"));
    routedRow = { ...row, version: 4 };
    holdRoutedTimeline = true;
    app.doc.querySelector('[data-action="refresh"]').click();
    await until(() => releaseRoutedTimeline && app.doc.querySelector(".health strong").textContent === "Stale");
    assert(!app.doc.querySelector(".detail .cmd") && app.doc.querySelector(".detail").textContent.includes("Previous question"),
      "A newer current execution hides the old reply before the timeline responds");
    releaseRoutedTimeline();
    await until(() => app.doc.querySelector(".health strong").textContent === "Live" && !app.doc.querySelector(".detail").textContent.includes("Previous question"));
    releaseRoutedTimeline = null;
    routedRow = { ...row, id: replacement, version: 4 };
    app.doc.querySelector('[data-action="refresh"]').click();
    await until(() => releaseRoutedTimeline && app.doc.querySelector(".health strong").textContent === "Stale");
    assert(!app.doc.querySelector(".work-brief, .detail-links"),
      "A replacement execution does not display the old timeline or work brief");
    releaseRoutedTimeline();
    await until(() => app.doc.querySelector('.detail-links a[href="/operator/executions/' + replacement + '"]'));
    routedRow = null;
    holdRoutedTimeline = false;

    app = await load("/operator/?signin=ok");
    assert(!app.doc.querySelector(".toolbar-applied") &&
      app.doc.querySelector('[data-action="search"]').getAttribute("aria-label") === "Search all work" &&
      !app.doc.querySelector("#operator-session-status").textContent &&
      !app.win.location.search.includes("signin"),
    "A successful sign-in outcome is neither echoed as status nor shown as an applied filter");

    app = await load("/operator/executions/" + execution);
    await until(() => app.doc.querySelector(".detail-links"));
    assertBrief();
    for (const width of [1280, 390, 320]) {
      frame.style.width = width + "px";
      for (const block of app.doc.querySelectorAll(".work-brief")) block.open = true;
      await new Promise(resolve => app.win.requestAnimationFrame(resolve));
      assert(app.doc.documentElement.scrollWidth <= width, "Full briefs wrap at " + width + "px");
    }
    emptyBrief = true;
    for (const path of ["/operator/items/" + id, "/operator/executions/" + execution]) {
      app = await load(path);
      await until(() => app.doc.querySelector(".detail-links"));
      assert([...app.doc.querySelectorAll(".work-brief p")].every(node => node.textContent === "None provided.") &&
        app.doc.querySelectorAll(".work-brief p").length === 2, "Absent criteria and context are explicit on " + path);
    }
    emptyBrief = false;
    assert(app.doc.querySelector('.facts a[href="' + writerUrl + '"]'), "Closed execution permalink retains writer link");
    assert(!calls.some(path => path.startsWith("/v1/operator/items/")), "Execution route preserves exact execution");
    app.doc.querySelector("[data-report]").focus();
    app.doc.querySelector("[data-report]").click();
    await until(() => app.doc.querySelector("#operator-report-content h1"));
    const content = app.doc.querySelector("#operator-report-content");
    const copy = app.doc.querySelector("#operator-report-copy");
    const copyStatus = app.doc.querySelector("#operator-report-copy-status");
    let copied;
    let rejectCopy = false;
    let finishCopy;
    Object.defineProperty(app.win.navigator, "clipboard", { configurable: true, value: {
      async writeText(text) {
        copied = text;
        if (rejectCopy) throw new Error("Clipboard denied");
      }
    } });
    assert(copy.getAttribute("aria-label") === "Copy full field report" && !copy.disabled &&
      copy.querySelector('svg[aria-hidden="true"]'), "Copy has an accessible name and decorative icon");
    copy.click();
    await until(() => copyStatus.textContent === "Full report copied.");
    assert(copied === report, "Copies complete original Markdown including long tail, tables, code and line breaks");
    rejectCopy = true;
    copy.click();
    await until(() => !copy.disabled);
    assert(copyStatus.textContent.includes("Could not copy") && !copyStatus.textContent.includes("copied."),
      "Clipboard rejection reports failure, never success, and permits retry");
    rejectCopy = false;
    Object.defineProperty(app.win.navigator, "clipboard", { configurable: true, value: undefined });
    copy.click();
    await until(() => !copy.disabled);
    assert(copyStatus.textContent.includes("Could not copy"), "Unavailable clipboard fails truthfully");
    Object.defineProperty(app.win.navigator, "clipboard", { configurable: true, value: {
      writeText: () => new Promise(resolve => { finishCopy = resolve; })
    } });
    assert(content.querySelector("strong") && content.querySelector("em") && content.querySelector("ul li") &&
      content.querySelector("ol li") && content.querySelector("blockquote") && content.querySelector("table td"), "Markdown renders semantic blocks");
    assert(content.querySelector("pre code").textContent.includes("<img"), "Fenced code is literal text");
    assert(!content.querySelector("script, img, svg, iframe, style") && !app.win.reportExecuted, "Report HTML never becomes DOM");
    assert(!content.querySelector('a[href^="javascript:"]') && content.querySelector("a").protocol === "https:",
      "Only safe generated links survive");
    const reportLinks = [...content.querySelectorAll("a")];
    assert(reportLinks.find(link => link.textContent === "Relative")?.href === location.origin + "/relative-report" &&
      reportLinks.find(link => link.textContent === "Empty")?.href === app.doc.baseURI &&
      !reportLinks.some(link => link.textContent === "Credentials"),
    "Shared link validation preserves relative and empty Markdown targets and rejects credentials");
    for (const width of [1280, 390, 320]) {
      frame.style.width = width + "px";
      frame.style.height = "600px";
      await new Promise(resolve => app.win.requestAnimationFrame(resolve));
      const dialog = app.doc.querySelector("#operator-report");
      const body = app.doc.querySelector("#operator-report-body");
      const close = dialog.querySelector("#operator-report-close");
      const initial = close.getBoundingClientRect();
      assert(close.getAttribute("aria-label") === "Close field report" && close.textContent.trim() === "×",
        "Report has an explicitly labeled X button");
      const size = width <= 760 || app.win.matchMedia("(pointer: coarse)").matches ? 44 : 36;
      assert(initial.width === size && initial.height === size &&
        copy.getBoundingClientRect().width === size && copy.getBoundingClientRect().height === size,
      "Copy and Close are compact with accessible pointer targets at " + width);
      assert(app.win.getComputedStyle(close).padding === "0px", "Close has no unnecessary internal padding");
      assert(body.scrollHeight > body.clientHeight * 3, "Actual report is long enough to scroll");
      for (const fraction of [0, .5, 1]) {
        body.scrollTop = (body.scrollHeight - body.clientHeight) * fraction;
        await new Promise(resolve => app.win.requestAnimationFrame(resolve));
        const bounds = close.getBoundingClientRect();
        const modal = dialog.getBoundingClientRect();
        assert(Math.abs(bounds.top - initial.top) < 1 && Math.abs(bounds.right - initial.right) < 1,
          "Report close stays anchored at " + width + "px, scroll " + fraction);
        assert(bounds.top >= modal.top && bounds.right <= modal.right && bounds.bottom <= body.getBoundingClientRect().top,
          "Close is visible above report text and scrollbar");
        assert(body.scrollWidth <= body.clientWidth && app.doc.documentElement.scrollWidth <= width,
          "Report does not overflow horizontally at " + width);
        assert(app.doc.elementFromPoint(bounds.left + bounds.width / 2, bounds.top + bounds.height / 2)?.closest("button") === close,
          "Close remains clickable above the scrolling report");
      }
      close.focus();
      assert(app.doc.activeElement === close && [...app.doc.styleSheets].some(sheet =>
        [...sheet.cssRules].some(rule => rule.selectorText === "#operator-report :focus-visible" &&
          rule.style.outline.includes("solid"))), "Close retains focus and a visible keyboard focus outline");
    }
    const opener = app.doc.querySelector("[data-report]");
    if (preview === "report") {
      result.textContent = "Report layout checks passed; preview retained.";
      result.dataset.status = "passed";
      return;
    }
    copy.click();
    assert(copy.disabled && copyStatus.textContent === "Copying report…", "Pending copy does not announce success");
    app.doc.querySelector("#operator-report-close").click();
    await until(() => !app.doc.querySelector("#operator-report").open);
    assert(app.doc.activeElement === opener, "Closing report returns focus to opener");
    opener.click();
    await until(() => app.doc.querySelector("#operator-report-content h1"));
    finishCopy();
    await new Promise(resolve => app.win.setTimeout(resolve, 0));
    assert(copyStatus.textContent === "" && !copy.disabled, "Old copy completion cannot affect a reopened report");
    assert(app.doc.querySelector("#operator-report-body").scrollTop === 0, "Reopened report starts at the beginning");
    app.doc.querySelector("#operator-report").close();
    frame.style.width = "100%";
    frame.style.height = "900px";

    app = await load("/operator/queue?repository=example&label=PH-29c&stage=development&status=running&q=search&cursor=saved_cursor");
    await until(() => app.doc.querySelector("[data-item]"));
    let listCalls = calls.filter(path => path.startsWith("/v1/operator/executions?") && !path.includes("limit=1&"));
    assert(listCalls.some(path => ["repository=example", "label=PH-29c", "stage=development", "status=running", "q=search",
      "cursor=saved_cursor"].every(value => path.includes(value))), "Queue URL filters and keyset cursor reach server");
    assert(!listCalls.some(path => path.includes("kind=closed")), "Queue does not load history");
    assert(app.doc.querySelector(".sec-queued [data-item]") && !app.doc.querySelector(".sec-active"),
      "Full queue includes running work, without home sections");
    assert(app.doc.querySelector('input[name="repository"]').value === "example", "URL filters populate controls");
    const formation = app.doc.querySelector(".mark-run");
    const spears = [...formation.querySelectorAll(".spear")];
    const reduced = app.win.matchMedia("(prefers-reduced-motion: reduce)").matches;
    assert(spears.length === 3, "Running dashboard item renders the selected three-spear formation");
    for (const width of [1280, 390, 320]) {
      frame.style.width = width + "px";
      for (const theme of ["light", "dark"]) {
        app.doc.documentElement.dataset.theme = theme;
        await new Promise(resolve => app.win.requestAnimationFrame(resolve));
        const bounds = formation.getBoundingClientRect();
        assert(Math.abs(bounds.width - 12) < .1 && Math.abs(bounds.height - 16) < .1,
          "Formation remains legible at actual row-icon size: " + width + "px " + theme);
        assert(app.doc.documentElement.scrollWidth <= width, "Formation adds no horizontal overflow");
        const animations = spears.map(spear => spear.getAnimations()[0]);
        if (reduced) {
          assert(animations.every(animation => !animation), "Reduced motion leaves all three spears static");
        } else {
          assert(animations.every(animation => animation?.effect.getTiming().duration === 2200),
            "Each spear has a 2.2-second wave");
          const delays = animations.map(animation => animation.effect.getTiming().delay);
          assert(Math.abs(delays[2] - delays[0] - 220) < 1 &&
            Math.abs(delays[1] - delays[0] - 440) < 1, "Wave starts left, center, right at .22-second intervals");
          const line = formation.closest(".line");
          const title = line.querySelector(".title");
          const stationary = [formation, line, title].map(node => node.getBoundingClientRect().top);
          for (let index = 0; index < spears.length; index++) {
            const animation = animations[index];
            const delay = animation.effect.getTiming().delay;
            animation.pause();
            animation.currentTime = delay + 2200;
            const rest = spears[index].getBoundingClientRect();
            animation.currentTime = delay + 2860;
            const peak = spears[index].getBoundingClientRect();
            assert(Math.abs(rest.top - peak.top - 2) < .1 && Math.abs(rest.left - peak.left) < .1,
              "Spear travels 2 rendered pixels vertically, without the old horizontal march");
            assert(peak.top >= bounds.top && rest.bottom <= bounds.bottom,
              "The complete wave stays inside the icon frame without clipping");
            assert([formation, line, title].every((node, at) =>
              Math.abs(node.getBoundingClientRect().top - stationary[at]) < .1),
            "Icon frame, row and neighboring title stay stationary");
            animation.play();
          }
        }
        assert([...app.doc.querySelectorAll(".mark-captain, .mark-idle, .mark-wait")].every(icon =>
          icon.getAnimations().length === 0), "Non-work icons do not inherit the work animation");
      }
    }
    frame.style.width = "100%";
    if (preview === "formation") {
      result.textContent = "Formation checks passed (" + (reduced ? "reduced motion" : "animated") + "); preview retained.";
      result.dataset.status = "passed";
      return;
    }
    const filterTrigger = app.doc.querySelector('[data-action="filters"]');
    const searchTrigger = app.doc.querySelector('[data-action="search"]');
    const filterPanel = app.doc.getElementById(filterTrigger.getAttribute("aria-controls"));
    const searchPanel = app.doc.getElementById(searchTrigger.getAttribute("aria-controls"));
    assert(filterPanel.hidden && searchPanel.hidden &&
      filterTrigger.getAttribute("aria-expanded") === "false", "Secondary controls start collapsed");
    assert(filterTrigger.getAttribute("aria-label") === "Work filters (4 applied)" &&
      searchTrigger.getAttribute("aria-label") === "Search all work (1 applied)" &&
      app.doc.querySelector(".toolbar-applied").textContent.includes("PH-29c"),
    "Collapsed toolbar exposes applied filters and search, independent of pending edits");
    assert(app.doc.querySelector('.board-navigation a[aria-current="page"]').textContent === "Queue",
      "Navigation marks the current page");
    filterTrigger.click();
    assert(!filterPanel.hidden && filterTrigger.getAttribute("aria-expanded") === "true" &&
      app.doc.activeElement === filterPanel.querySelector("summary"), "Filters disclosure moves focus into controls");
    const dropdowns = [...app.doc.querySelectorAll(".filter-dropdown")];
    assert(dropdowns.length === 4 && dropdowns.every(dropdown => !dropdown.open),
      "Queue filters start collapsed");
    assert(dropdowns[0].querySelector("summary").textContent === "repository: example",
      "Collapsed filter keeps its readable label and selected URL value");
    dropdowns[0].querySelector("summary").click();
    await until(() => dropdowns[0].open);
    dropdowns[1].querySelector("summary").click();
    await until(() => dropdowns[1].open && !dropdowns[0].open);
    const labelInput = dropdowns[1].querySelector("input");
    labelInput.value = "draft filter";
    labelInput.dispatchEvent(new app.win.Event("input", { bubbles: true }));
    assert(dropdowns[1].querySelector("summary").textContent === "label: draft filter",
      "Dropdown reflects pending selected state");
    labelInput.focus();
    labelInput.dispatchEvent(new app.win.KeyboardEvent("keydown", { key: "Escape", bubbles: true }));
    assert(!dropdowns[1].open && app.doc.activeElement === dropdowns[1].querySelector("summary"),
      "Escape closes dropdown and returns keyboard focus");
    dropdowns[1].querySelector("summary").dispatchEvent(
      new app.win.KeyboardEvent("keydown", { key: "Escape", bubbles: true }));
    assert(filterPanel.hidden && app.doc.activeElement === filterTrigger &&
      filterTrigger.getAttribute("aria-expanded") === "false", "Second Escape closes filters and restores its trigger");
    filterTrigger.click();
    searchTrigger.click();
    assert(filterPanel.hidden && !searchPanel.hidden && app.doc.activeElement === searchPanel.querySelector("input"),
      "Opening search closes filters and focuses search");
    searchPanel.querySelector("input").dispatchEvent(
      new app.win.KeyboardEvent("keydown", { key: "Escape", bubbles: true }));
    assert(searchPanel.hidden && app.doc.activeElement === searchTrigger, "Escape returns from search to its trigger");
    assert(app.win.getComputedStyle(searchTrigger, "::after").display === "none",
      "Escape also dismisses the focus description without moving focus");
    filterTrigger.click();
    assert(labelInput.value === "draft filter", "Disclosure changes preserve unapplied filter edits");
    assert(app.doc.querySelector(".board-filters > a").getAttribute("href") === "/operator/queue",
      "Clear resets queue filters and search");
    app.doc.querySelector(".pager button").click();
    await until(() => !app.win.location.search.includes("cursor="));
    const filterForm = app.doc.querySelector(".board-filters");
    filterForm.elements.label.value = "PH-29c-updated";
    filterForm.requestSubmit();
    await until(() => app.win.location.search.includes("label=PH-29c-updated"));
    assert(!app.win.location.search.includes("cursor=") && app.win.location.search.includes("q=search"),
      "Filter submission works under strict CSP, keeps query and resets cursor");

    app = await load("/operator/queue?q=no+matches");
    await until(() => app.doc.querySelector('button[aria-label="Next open work page"]'));
    assert(!app.doc.querySelector("[data-item]"), "A bounded filtered page may be empty");
    app.doc.querySelector('button[aria-label="Next open work page"]').click();
    await until(() => app.doc.querySelector("[data-item]"));
    assert(app.win.location.search.includes("cursor=next_cursor") && app.win.location.search.includes("q=no+matches"),
      "Empty filtered continuation pages remain navigable and preserve URL query");

    app = await load("/operator/history?outcome=report_stored&closed_after=2026-01-01&q=%237&cursor=saved_cursor");
    await until(() => app.doc.querySelector("[data-item]"));
    assert(calls.some(path => path.includes("kind=closed") && path.includes("outcome=report_stored") &&
      path.includes("closed_after=2026-01-01") && path.includes("q=%237") && path.includes("cursor=saved_cursor")),
    "History restores filters and cursor from URL");
    assert(!app.doc.querySelector(".sec-queued"), "History is a dedicated closed page");
    assert(!app.doc.querySelector(".closed .line .writer"), "History rows omit ended writer sessions");
    app.doc.querySelector('[data-action="refresh"]').click();
    await until(() => calls.filter(path => path.includes("cursor=saved_cursor")).length >= 2);

    app = await load("/operator/");
    await until(() => app.doc.querySelector("[data-item]"));
    await until(() => app.doc.querySelector(".sec-captains")?.textContent.includes("compactions 4"));
    await until(() => app.doc.querySelector(".h-live"));
    assert(app.doc.querySelector(".counts").textContent.includes("200 running") &&
      app.doc.querySelector(".counts").textContent.includes("9790 queued and waiting"),
    "Real adapter reads global totals from overview");
    assert(app.doc.querySelector(".sec-active .reason").textContent === "A worker is running the development stage",
      "Real adapter retains next_action on list rows");
    const unchangedPoll = async (expectedReads, renderExpected = false) => {
      await new Promise(resolve => app.win.requestAnimationFrame(() => app.win.requestAnimationFrame(resolve)));
      const mutations = [];
      const observer = new app.win.MutationObserver(records => mutations.push(...records));
      observer.observe(app.doc.querySelector("#operator-board"), {
        subtree: true, childList: true, attributes: true, characterData: true
      });
      const before = conditionalReads;
      allNotModified = true;
      app.doc.dispatchEvent(new app.win.Event("visibilitychange"));
      await until(() => conditionalReads >= before + expectedReads);
      await new Promise(resolve => app.win.requestAnimationFrame(() => app.win.requestAnimationFrame(resolve)));
      mutations.push(...observer.takeRecords());
      observer.disconnect();
      allNotModified = false;
      assert(conditionalReads === before + expectedReads, "Every poll read returns a bodyless 304");
      assert(renderExpected ? mutations.length > 0 : mutations.length === 0,
        renderExpected ? "A cached poll reconciles changed local read state" :
          "All-304 poll makes no DOM mutations, including health and summary");
    };
    await unchangedPoll(6);
    app.doc.querySelector(".sec-active [data-item]").click();
    await until(() => app.doc.querySelector(".detail-links"));
    const retainedBrief = app.doc.querySelector(".work-brief");
    retainedBrief.open = true;
    await unchangedPoll(7);
    assert(retainedBrief.isConnected && retainedBrief.open,
      "Unchanged polling preserves brief disclosure DOM and user state");
    const ages = [...app.doc.querySelectorAll(".sections time[datetime]")].map(node => ({
      node, text: node.textContent, title: node.title, context: node.dataset.ageContext
    }));
    const ageTick = app.intervals.find(timer => timer.delay === 5000).callback;
    ageOffset = 2;
    ageTick();
    assert(ages.length > 0 && ages.every(({ node, text, title, context }) =>
      node.isConnected && node.textContent !== text && node.title === title &&
      node.getAttribute("aria-label").includes(node.textContent) &&
      (!context || node.getAttribute("aria-label").startsWith(context + " · "))),
    "Ticker updates unchanged stage, closed, merged, flag and Captain ages in place across a span boundary");
    const ageMutations = [];
    const ageObserver = new app.win.MutationObserver(records => ageMutations.push(...records));
    ageObserver.observe(app.doc.querySelector(".sections"), {
      subtree: true, childList: true, attributes: true, characterData: true
    });
    ageTick();
    ageMutations.push(...ageObserver.takeRecords());
    ageObserver.disconnect();
    assert(ageMutations.length === 0, "Ticker leaves row DOM untouched while displayed age spans are unchanged");
    ageOffset = 0;
    ageTick();
    await unchangedPoll(7);
    app.doc.querySelector(".sec-active [data-item]").click();
    pollFailure = true;
    app.doc.querySelector('[data-action="refresh"]').click();
    await until(() => app.doc.querySelector(".h-down"));
    pollFailure = false;
    await unchangedPoll(6, true);
    assert(app.doc.querySelector(".h-live") && !app.doc.querySelector(".sections .warn"),
      "Cached snapshots recover from failed reads without requiring a changed server body");
    app.doc.querySelector(".new-item").click();
    const createForm = app.doc.querySelector("#operator-create-form");
    await until(() => !createForm.hidden);
    createForm.elements.goal.value = "Optimistic intake outside the current cached page";
    createForm.requestSubmit();
    await until(() => app.doc.querySelector('[data-item="' + "d".repeat(32) + '"]'));
    await unchangedPoll(6, true);
    assert(!app.doc.querySelector('[data-item="' + "d".repeat(32) + '"]'),
      "Create does not mutate cached list projections; the next all-304 poll removes the optimistic row");
    const beforeConditional = conditionalReads;
    app.doc.querySelector('[data-action="refresh"]').click();
    await until(() => conditionalReads >= beforeConditional + 3);
    assert(app.doc.querySelector(".sec-active .reason").textContent === "A worker is running the development stage" &&
      app.doc.querySelector(".counts").textContent.includes("9790 queued and waiting"),
    "Polling sends If-None-Match and retains snapshots after bodyless 304 responses");
    const captainRows = app.doc.querySelector(".sec-captains");
    const captainLinks = captainRows.querySelectorAll('a[href="' + captainUrl + '"]');
    assert(captainLinks.length === 2 && [...captainLinks].every(link => link.tabIndex === 0) &&
      captainLinks[0].querySelector(".mark-captain"), "HTTP adapter links both Captain helmet and name to the recorded app");
    assert(!captainRows.querySelector(".captains .row:not(.t-run)").textContent.includes("compactions") &&
      captainRows.textContent.includes("compactions 4") && captainRows.textContent.includes("compactions 0") &&
      !captainRows.textContent.includes("opaque-hash"), "HTTP adapter displays known counters and hides unknown telemetry");
    const heights = [];
    for (const width of [280, 480, 481, 500, 550, 600, 760, 761, 840, 841, 900, 920, 921, 1100, 1101]) {
      frame.style.width = width + "px";
      await new Promise(resolve => app.win.requestAnimationFrame(resolve));
      assertDockedActions(app.doc);
    }
    for (const [width, maxHeight] of [[1280, 100], [600, 200], [390, 210], [320, 210]]) {
      frame.style.width = width + "px";
      await new Promise(resolve => app.win.requestAnimationFrame(resolve));
      if (width <= 600) {
        assert([...app.doc.querySelectorAll("button.title, .writer[href], .captains a, .pager button, .flag-line :is(a, button)")]
          .filter(node => node.getClientRects().length).every(node => {
            const box = node.getBoundingClientRect();
            return box.width >= 44 && box.height >= 44;
          }), "Phone row, session, disclosure and pager touch targets are at least 44px");
      }
      const headerHeight = app.doc.querySelector(".sections").getBoundingClientRect().top -
        app.doc.querySelector("#operator-board").getBoundingClientRect().top;
      heights.push({ width, height: headerHeight });
      assert(headerHeight <= maxHeight, "Complete default header/control area stays compact at " + width + "px: " +
        JSON.stringify({ headerHeight, viewport: app.doc.documentElement.clientWidth,
          groups: [".bar-main", ".brand", ".board-navigation", ".bar-end", ".health", ".actions", ".bar-meta", ".counts"]
            .map(selector => {
              const box = app.doc.querySelector(selector).getBoundingClientRect();
              return { selector, top: box.top, height: box.height };
            }) }));
      const lockup = app.doc.querySelector(".brand-lockup");
      lockup.focus({ preventScroll: true });
      await new Promise(resolve => setTimeout(resolve, 650));
      // Canonical tip-outline: 10px stroke, with 12-by-29 chevron legs in a 64px viewBox.
      const tipOverhang = 5 * Math.hypot(12, 29) / 12 *
        lockup.querySelector(".brand-shield").getBoundingClientRect().width / 64;
      const tipTop = lockup.querySelector(".brand-tip-outline").getBoundingClientRect().top;
      assert(tipTop >= tipOverhang, "Focused rim-break stroke stays inside the viewport at " + width + "px: " +
        JSON.stringify({ tipTop, tipOverhang, lockupTop: lockup.getBoundingClientRect().top }));
      lockup.blur();
      const controls = [...app.doc.querySelectorAll(".bar .brand-lockup, .bar .actions > button, .bar .actions > details > summary, .board-navigation a")]
        .filter(control => control.getBoundingClientRect().height);
      assert(controls.every(control => {
        const box = control.getBoundingClientRect();
        const size = control.classList.contains("tool-button") && width > 760 &&
          !app.win.matchMedia("(pointer: coarse)").matches ? 36 : 44;
        return box.width >= size && box.height >= size &&
          (control.getAttribute("aria-label") || control.textContent.trim());
      }), "Toolbar and navigation have named accessible pointer targets");
      const actions = app.doc.querySelector(".actions");
      assertDockedActions(app.doc);
      const tools = [...actions.querySelectorAll(".tool-button")];
      const size = width <= 760 || app.win.matchMedia("(pointer: coarse)").matches ? 44 : 36;
      assert(tools.every(tool => tool.getBoundingClientRect().height === size),
        "Control row uses compact sizing at " + width + "px");
      assert(tools.map(tool => tool.dataset.action || "settings").join(",") === "create,search,filters,settings,theme,refresh",
        "Board action order is unchanged");
      assert(controls.every((control, index) => controls.slice(index + 1).every(other => {
        const a = control.getBoundingClientRect(), b = other.getBoundingClientRect();
        return a.right <= b.left + .01 || b.right <= a.left + .01 ||
          a.bottom <= b.top + .01 || b.bottom <= a.top + .01;
      })), "Toolbar controls do not overlap at " + width + "px");
      const toggles = [...app.doc.querySelectorAll('.bar button[aria-controls]')];
      assert(toggles.every(trigger => app.doc.getElementById(trigger.getAttribute("aria-controls")).hidden),
        "Default controls do not reserve space for collapsed panels");
      app.doc.querySelector('[data-action="filters"]').click();
      assertDockedActions(app.doc);
      const filters = app.doc.querySelector(".board-filters");
      assert([...filters.querySelectorAll("summary, button, a")].every(control =>
        control.getBoundingClientRect().height >= 44), "Filter touch targets stay at least 44px");
      filters.querySelector("summary").click();
      await until(() => filters.querySelector("details").open);
      assert(filters.querySelector("input").getBoundingClientRect().height >= 44,
        "Expanded filter input keeps its touch target");
      assert(app.doc.documentElement.scrollWidth <= width, "Expanded filters do not overflow at " + width + "px");
      app.doc.querySelector('[data-action="filters"]').click();
      const searchToggle = app.doc.querySelector('[data-action="search"]');
      searchToggle.click();
      assertDockedActions(app.doc);
      assert(app.doc.querySelector('.board-search input').getBoundingClientRect().height >= 44 &&
        app.doc.documentElement.scrollWidth <= width, "Expanded search fits and retains its touch target");
      searchToggle.click();
      assert(app.doc.documentElement.scrollWidth <= width, "Filters do not cause horizontal overflow");
      const captainStats = app.doc.querySelectorAll(".sec-captains > div > .captains .stat");
      assert(captainStats.length === 5, "Current Captain rows expose heartbeat/wakes and only known compaction telemetry");
      for (const stat of captainStats) {
        assert(stat.scrollWidth <= stat.clientWidth + 1, "Captain telemetry stays readable at " + width + "px");
      }
    }
    result.dataset.headerHeights = JSON.stringify(heights);
    app.doc.querySelector('[data-action="filters"]').click();
    const longLabel = app.doc.querySelector('.board-filters input[name="label"]');
    longLabel.value = "long-label-".repeat(9);
    longLabel.dispatchEvent(new app.win.Event("input", { bubbles: true }));
    assert(app.doc.documentElement.scrollWidth <= 320 &&
      longLabel.closest("details").querySelector("summary").title.endsWith(longLabel.value),
    "Long selected values stay available without horizontal overflow");
    frame.style.width = "100%";
    app.doc.querySelector('[data-action="filters"]').click();
    const themeButton = app.doc.querySelector('[data-action="theme"]');
    const initialTheme = app.win.localStorage.getItem("phalanx-board-theme") || "auto";
    const nextTheme = { auto: "dark", dark: "light", light: "auto" };
    let expectedTheme = initialTheme;
    for (let index = 0; index < 3; index++) {
      themeButton.click();
      expectedTheme = nextTheme[expectedTheme];
      await until(() => themeButton.getAttribute("aria-label").startsWith("Theme: " + expectedTheme + "."));
      assert(app.win.localStorage.getItem("phalanx-board-theme") === expectedTheme &&
        (app.doc.documentElement.dataset.theme || "auto") === expectedTheme,
      "Theme cycles and persists without changing its semantics");
    }

    readingLayout = true;
    app = await load("/operator/");
    await until(() => app.doc.querySelector(".sec-needs [data-item]"));
    app.doc.querySelector(".sec-needs [data-item]").click();
    await until(() => app.doc.querySelector(".ask"));
    for (const width of [1280, 390, 320]) {
      frame.style.width = width + "px";
      await new Promise(resolve => app.win.requestAnimationFrame(resolve));
      const detail = app.doc.querySelector(".detail");
      const facts = detail.querySelector(".fact-groups");
      const diagnostics = detail.querySelector("details.diagnostics");
      assert(diagnostics && diagnostics.parentElement === detail && !diagnostics.open,
        "Raw wait diagnostics start collapsed");
      diagnostics.open = true;
      for (const heading of ["Wait reason", "Resumes on", "Question for the owner"]) {
        const block = [...detail.querySelectorAll(".block, .diagnostics > div")]
          .find(node => node.querySelector("h4")?.textContent === heading);
        const text = block.querySelector(".pre");
        assert(text.textContent === approval, "Complete multiline approval retained in " + heading);
        assert(block.closest(".detail > *").parentElement === detail &&
          block.getBoundingClientRect().top >= facts.getBoundingClientRect().bottom,
          heading + " is beneath compact metadata");
        assert(text.getBoundingClientRect().width >= facts.getBoundingClientRect().width * .85,
          heading + " uses available detail width at " + width);
        assert(app.win.getComputedStyle(text).whiteSpace === "pre-wrap", "Paragraphs and lists retain line breaks");
      }
      diagnostics.open = false;
      const next = detail.querySelector(".next-step");
      assert(next && next.textContent.includes("The writer asked the owner a question") &&
        next.textContent.includes("You (owner)") && next.querySelector("time") &&
        next.textContent.includes("The owner answers the open question") && next.textContent.includes("Pickup order: 2 of 5"),
      "Next step names the summary, actor, wait age, action and pickup order");
      const chain = [...next.querySelectorAll(".chain a")].map(link => link.getAttribute("href"));
      assert(chain.join() === ["/operator/items/" + "a".repeat(32), "/operator/items/" + hb1,
        "https://github.com/example/heartbeat/pull/429"].join() && next.textContent.includes("HB3 adoption → HB1 heartbeat"),
      "Blocker chain links every prerequisite title to its root and pull request");
      assert(detail.querySelector(".cmd").textContent.endsWith("--version 3 --key reply-" + execution.slice(0, 8) + "-v3"),
        "Reply command is ready to run with a stable key");
      const repeated = detail.querySelector(".timeline .repeats");
      assert(detail.querySelectorAll(".timeline tbody tr").length === 1 && repeated?.querySelector("summary").textContent === "×3" &&
        repeated.querySelectorAll("li time").length === 3, "Consecutive duplicate history collapses with every time kept");
      assert(detail.querySelector(".cmd")?.textContent.includes('"ANSWER"'), "Existing reply command retained");
      assert(!detail.querySelector("img") && app.doc.documentElement.scrollWidth <= width,
        "Long approval options, URLs and text fit at " + width);
    }
    frame.style.width = "1280px";
    await new Promise(resolve => app.win.requestAnimationFrame(resolve));
    prerequisiteActor = true;
    app = await load("/operator/");
    const blockedRow = () => app.doc.querySelector('[data-item="' + execution + '"]');
    await until(blockedRow);
    assert(!blockedRow().closest(".sec-needs"), "Work waiting on a prerequisite does not need the owner");
    blockedRow().click();
    await until(() => app.doc.querySelector(".next-step"));
    const who = [...app.doc.querySelectorAll(".next-step a")].find(link => link.textContent === "HB1 heartbeat" &&
      !link.closest(".chain"));
    assert(who?.getAttribute("href") === "/operator/items/" + hb1, "Prerequisite actor links to its slug-suffixed item");
    prerequisiteActor = false;
    const closedStarts = () => [...app.doc.querySelectorAll(".closed .age")].map(cell => {
      const range = app.doc.createRange();
      range.selectNodeContents(cell);
      return range.getBoundingClientRect().left;
    });
    const before = closedStarts();
    assert(before.length === readingAges.length && Math.max(...before) - Math.min(...before) < 1,
      "Closed label starts align for single/double-digit minutes, hours and days");
    assert([...app.doc.querySelectorAll(".closed .age time")].every(time => time.title && time.getAttribute("aria-label")),
      "Closed ages retain absolute-time accessibility");
    ageOffset = 1;
    app.doc.querySelector('[data-action="refresh"]').click();
    await until(() => app.doc.querySelector(".closed .age").textContent.includes("10m"));
    const after = closedStarts();
    assert(after.every((left, index) => Math.abs(left - before[index]) < 1),
      "Closed start alignment survives live relative-time refresh");
    if (preview === "needs") {
      result.textContent = "Needs-you and timestamp layout checks passed; preview retained.";
      result.dataset.status = "passed";
      return;
    }
    frame.style.width = "800px";
    app = await load("/operator/history");
    await until(() => app.doc.querySelector(".closed [data-item]"));
    const history = app.doc.querySelector(".closed");
    const titles = [...history.querySelectorAll(".row:not(.cancelled) .line button.title")];
    assert(history.querySelector('.reason[title="wanted: ready for check in"]') &&
      titles.length === 2 && titles.every(button => button.clientWidth >= 85),
    "Long shortfall leaves other History titles visible at 800px");
    const [replaced, other, legacyFirst, legacySecond, categorized, targeted] = [...readingCancellations.keys()]
      .map(id => history.querySelector(`.cancelled[data-id="${id}"]`));
    assert(!history.querySelector(".cancel-group") && legacyFirst && legacySecond,
      "Adjacent reason-only supersessions remain individual rows");
    for (const width of [1280, 800, 761, 481, 390, 320]) {
      frame.style.width = width + "px";
      await new Promise(resolve => app.win.requestAnimationFrame(resolve));
      for (const [cancelledRow, text] of [[replaced, "Superseded"], [legacyFirst, "Superseded"],
        [legacySecond, "Superseded"], [other, withdrawn.reason.split("\n")[0]],
        [categorized, legacy.reason.split("\n")[0]], [targeted, legacy.reason.split("\n")[0]]]) {
        const line = cancelledRow.querySelector(".line");
        const reason = line.lastElementChild;
        const repo = line.querySelector(".repo");
        const bounds = reason?.getBoundingClientRect();
        const style = reason && app.win.getComputedStyle(reason);
        assert(reason?.textContent === text && bounds.width > 0 && repo.clientWidth > 0 &&
          (width <= 760 || bounds.left >= repo.getBoundingClientRect().right) &&
          style.whiteSpace === "nowrap" && style.textOverflow === "ellipsis" &&
          !line.querySelector(".stage").textContent && !line.querySelector(".name").textContent.includes(text) &&
          cancelledRow.querySelector(".pr").textContent === "why",
        "Cancellation replaces the generic label in the final cell and keeps its why control at " + width + "px");
      }
      const reason = other.querySelector(".reason-summary");
      assert(reason.title === withdrawn.reason && reason.scrollWidth > reason.clientWidth &&
        app.doc.documentElement.scrollWidth <= width,
        "Long cancellation reasons truncate without widening the board at " + width + "px");
      const structuredHeight = replaced.querySelector(".line").getBoundingClientRect().height;
      for (const supersededRow of [replaced, legacyFirst, legacySecond]) {
        const shortLabel = supersededRow.querySelector(".reason-summary");
        assert(shortLabel.scrollWidth <= shortLabel.clientWidth + 1 &&
          supersededRow.querySelector(".title").clientWidth > 0 &&
          supersededRow.querySelector(".item-captain").clientWidth > 0 &&
          supersededRow.querySelector(".line").getBoundingClientRect().height === structuredHeight,
        "The whole Superseded label stays visible without adding a line at " + width + "px: " +
          [shortLabel.scrollWidth, shortLabel.clientWidth, supersededRow.querySelector(".title").clientWidth,
            supersededRow.querySelector(".item-captain").clientWidth, structuredHeight,
            supersededRow.querySelector(".line").getBoundingClientRect().height].join(", "));
      }
    }
    frame.style.width = "800px";
    await new Promise(resolve => app.win.requestAnimationFrame(resolve));
    const combined = history.querySelector(".worked-time")?.closest(".dur");
    assert(combined?.textContent === "Worked 9h 59m (Queued 125h)" &&
      combined.scrollWidth <= combined.clientWidth &&
      combined.getBoundingClientRect().right <= history.getBoundingClientRect().right,
    "Long combined timing is untruncated in History at 800px");
    for (const [cancelledRow, reason, target, linkText] of [[replaced, superseded.reason, id, "Plan v2"],
      [legacyFirst, legacy.reason, legacyTarget, legacyTarget], [targeted, legacy.reason, id, "Recorded replacement"]]) {
      const executionId = cancelledRow.dataset.id;
      app.doc.querySelector(`[data-item="${executionId}"]`).click();
      const detail = "#detail-" + executionId;
      const replacementLink = detail + ' a[data-focus^="replacement:"]';
      await until(() => app.doc.querySelector(replacementLink));
      const replacement = app.doc.querySelector(replacementLink);
      assert(replacement.getAttribute("href") === "/operator/items/" + target && replacement.textContent === linkText &&
        [...app.doc.querySelectorAll(detail + " .facts dd")].some(node => node.textContent === reason),
      "Existing item details show the full stored reason and link to the correct replacement");
    }
    readingLayout = false;
    frame.style.width = "100%";

    for (const query of [id, execution, "#42", "https://github.com/a/b/pull/42", "title words"]) {
      app = await load("/operator/?q=" + encodeURIComponent(query));
      await until(() => app.doc.querySelector(".sec-closed [data-item]"));
      for (const kind of ["open", "closed"]) {
        assert(listReads().some(path =>
          new URL(path, location.origin).searchParams.get("q") === query && path.includes("kind=" + kind)),
        "Global search spans both lists for " + query);
      }
      assert(app.doc.querySelector('form[role="search"]').getAttribute("action") === "/operator/", "Search always targets all work");
    }
    const searchForm = app.doc.querySelector('form[role="search"]');
    searchForm.elements.q.value = "#99";
    searchForm.requestSubmit();
    await until(() => app.win.location.search === "?q=%2399");
    assert(app.win.location.pathname === "/operator/", "Global search navigates under strict CSP");

    for (const [status, kind] of [["running", "open"], ["completed", "closed"]]) {
      app = await load("/operator/?status=" + status);
      await until(() => app.doc.querySelector("[data-item]"));
      const lists = listReads().map(path => new URL(path, location.origin).searchParams).filter(params => params.has("kind"));
      const views = kind === "closed" ? ["awaiting_merge", "recent"] : [null];
      assert(lists.length === views.length &&
        lists.every(params => params.get("kind") === kind && params.get("status") === status) &&
        views.every(view => lists.some(params => params.get("closed_view") === view)),
      "Home status filter applies to every eligible list and skips the opposite list");
    }

    finalizationStalled = true;
    app = await load("/operator/");
    await until(() => app.doc.querySelector(".sec-needs button[data-item]"));
    app.doc.querySelector(".sec-needs button[data-item]").click();
    await until(() => app.doc.querySelector('[data-focus^="retry-finalization:"]'));
    app.doc.querySelector('[data-focus^="retry-finalization:"]').click();
    await until(() => app.doc.querySelector(".sec-queued button[data-item]") &&
      !app.doc.querySelector('[data-focus^="retry-finalization:"]'));
    assert(retryPayload.expected_version === 7 && calls.filter(path => path === retryRoute).length === 1,
      "Only stalled report finalization appears in Needs you and posts one exact-version owner retry");
    retryPayload = undefined;

    fail = true;
    app = await load("/operator/executions/" + execution);
    await until(() => app.doc.querySelector(".sec-detail .warn"));
    assert(app.doc.querySelector(".sec-detail").textContent.includes("may not exist"), "Missing detail has a visible failure");
    for (const width of [1280, 600, 500, 390, 320]) {
      frame.style.width = width + "px";
      loadingPath = "settings preview at " + width + "px";
      await navigateFrame("operator-board-fixture.html?preview=1&header-only=1");
      await until(() => ["passed", "failed"].includes(
        frame.contentDocument.querySelector("#result")?.dataset.status), 30000);
      const doc = frame.contentDocument;
      assert(doc.querySelector("#result").dataset.status === "passed", "Canonical settings board fixture passes");
      doc.querySelector("#operator-settings summary").click();
      await until(() => doc.querySelector("#operator-settings").open);
      const panel = doc.querySelector(".toolbar-settings-panel").getBoundingClientRect();
      assert(panel.left >= 0 && panel.right <= doc.documentElement.clientWidth &&
        panel.top >= doc.querySelector(".bar").getBoundingClientRect().bottom,
      "Settings panel fits below the complete toolbar at " + width + "px");
      assert([...doc.querySelectorAll(".toolbar-settings-panel input, .toolbar-settings-panel button")].every(control => {
        const box = control.getBoundingClientRect();
        return box.width >= 44 && box.height >= 44;
      }), "Canonical settings retains 44px input/save targets");
    }
    result.textContent = "PASS";
    result.dataset.status = "passed";
  } catch (error) {
    const doc = frame.contentDocument;
    result.textContent = "FAIL - " + error.message + " Requests: " + JSON.stringify(calls) +
      " Errors: " + JSON.stringify(errors) + " Route: " + loadingPath + " URL: " + doc?.URL +
      " Session status: " + (doc?.querySelector("#operator-session-status")?.textContent ?? "(unavailable)") +
      " Page: " + doc?.body?.textContent.slice(0, 200);
    result.dataset.status = "failed";
  } finally {
    if (result.dataset.status === "passed" && !["formation", "needs", "report"].includes(preview)) frame.remove();
  }
})();
