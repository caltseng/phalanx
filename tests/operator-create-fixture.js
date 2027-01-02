/* Serve the repo root with an HTTP static server and open tests/operator-create-fixture.html.
 * Uses the real shell, board and HTTP client; only API transport is faked. No dependencies.
 * ?live instead uses /operator/ and real API requests on an isolated local-board test server
 * with a registered repository. It creates one report item; never run it on a live muster.
 */
(async () => {
  const result = document.querySelector("#result");
  const frame = document.querySelector("#app");
  const ownerMode = new URLSearchParams(location.search).has("owner");
  const assert = (value, message) => { if (!value) throw new Error(message); };
  const until = async predicate => {
    const deadline = Date.now() + 5000;
    while (!predicate()) {
      if (Date.now() > deadline) throw new Error("Timed out: " + predicate);
      await new Promise(resolve => setTimeout(resolve, 10));
    }
  };
  try {
    if (new URLSearchParams(location.search).has("live")) {
      // The production shell disallows framing; use its actual markup/assets without
      // weakening that CSP or replacing any API transport.
      const shell = await (await fetch("/operator/")).text();
      frame.contentDocument.open();
      frame.contentDocument.write(shell);
      frame.contentDocument.close();
      await until(() => frame.contentDocument?.querySelector(".new-item"));
      const doc = frame.contentDocument;
      const win = frame.contentWindow;
      const requests = [];
      const realFetch = win.fetch.bind(win);
      win.fetch = (path, options = {}) => {
        requests.push({ path, authorized: Boolean(options.headers?.Authorization) });
        return realFetch(path, options);
      };
      const button = doc.querySelector(".new-item");
      button.click();
      const form = doc.querySelector("#operator-create-form");
      await until(() => !form.hidden && form.elements.repository_id.options.length);
      assert(!doc.querySelector("#operator-create-token"), "No local creation token input");
      assert(doc.activeElement === form.elements.repository_id, "Repository receives focus");
      form.elements.goal.value = " ";
      form.requestSubmit();
      await until(() => form.elements.goal.getAttribute("aria-invalid") === "true");
      const goal = "Real localhost browser creation " + crypto.randomUUID();
      form.elements.goal.value = goal;
      form.elements.target.value = "report";
      form.requestSubmit();
      await until(() => !doc.querySelector("#operator-create").open);
      await until(() => doc.activeElement === button);
      assert(doc.querySelector("#operator-board").textContent.includes(goal), "Queued row inserted");
      const page = await (await realFetch("/v1/operator/executions")).json();
      const saved = page.items.find(row => row.goal === goal);
      assert(saved?.status === "queued" && saved.target === "report", "Real server persisted report target");
      assert((await realFetch("/v1/owner/status")).status === 401, "Unrelated owner API stays closed");
      assert((await realFetch("/v1/items", {
        method: "POST", headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ repository_id: saved.repository_id, goal: "Must not create" })
      })).status === 401, "Tokenless /v1 intake stays closed");
      const settings = doc.querySelector("#operator-settings");
      assert(!doc.querySelector("#operator-settings-token"), "No local settings token input");
      settings.open = true;
      const maximum = doc.querySelector("#operator-max-writers");
      const building = doc.querySelector("#operator-max-building-writers");
      await until(() => maximum.value !== "");
      const before = await (await realFetch("/v1/dispatch/settings")).json();
      maximum.value = String(before.max_writers + 1);
      building.value = String(before.max_building_writers + 1);
      doc.querySelector("#operator-settings-form").requestSubmit();
      await until(() => doc.querySelector("#operator-settings-status").textContent === "Concurrency saved.");
      const after = await (await realFetch("/v1/dispatch/settings")).json();
      assert(after.max_writers === before.max_writers + 1 &&
        after.max_building_writers === before.max_building_writers + 1 &&
        after.paused === before.paused && after.aging_seconds === before.aging_seconds,
      "Settings save uses canonical state without overwriting pause/aging");
      assert((await realFetch("/v1/dispatch/settings", {
        method: "PUT", headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ max_writers: 1 })
      })).status === 401, "Tokenless /v1 settings writes stay closed");
      assert(requests.some(row => row.path === "/operator/api/repositories") &&
        requests.filter(row => row.path === "/operator/api/items").length === 2 &&
        requests.every(row => !row.authorized), "Real option loading and writes sent no bearer token");
      result.textContent = "PASS: real tokenless localhost options, validation, creation, persisted target, focus, canonical settings and /v1 boundaries";
      document.documentElement.dataset.result = "passed";
      return;
    }
    let shell = await (await fetch("../server/assets/operator-board.html")).text();
    shell = shell.replaceAll("/operator/assets/", new URL("../server/assets/", location.href).href);
    const win = frame.contentWindow;
    const doc = win.document;
    const posts = [];
    const settingsWrites = [];
    const scoutWrites = [];
    const mergeWrites = [];
    let authorizations = [];
    let rejectScoutSave = true;
    let scoutSettings = { revision: 3, enabled: true, cadence_minutes: 60,
      author_login: "configured-owner", author_id: 42, repositories: ["second-repo", "example"],
      due_at: "2026-01-01T00:00:00Z" };
    let rejectSettingsSave = true;
    let maximum = 5;
    let buildingMaximum = 2;
    let dispatchPaused = true;
    let buildingReservations = [];
    let lostResponse;
    let revoked = false;
    const rememberedKey = "phalanx-scribe-owner-token";
    if (ownerMode) win.localStorage.removeItem(rememberedKey);
    let saved;
    const handoffs = [];
    const captains = ["live source", "live destination"].map((focus, index) => ({
      id: String(index + 1).repeat(32), state: "active", live: true, stale: false, focus: [],
      runtime: index ? "codex" : "claude-code", machine_name: "host-" + index, wake_count: 1,
      heartbeat_at: new Date().toISOString(), started_at: new Date().toISOString()
    }));
    const loadedRevision = "a".repeat(64);
    let boardRevision = loadedRevision;
    const now = new Date().toISOString();
    const rows = Array.from({ length: 60 }, (_, index) => ({
      id: index.toString(16).padStart(32, "0"), item_id: (index + 100).toString(16).padStart(32, "0"),
      title: "Existing queued item " + index, repository_id: "example", stage: "development",
      status: "queued", created_at: now, last_advanced_at: now
    }));
    doc.open();
    win.fetch = async (path, options = {}) => {
      const json = (body, status = 200) => new Response(JSON.stringify(body), {
        status, headers: { "content-type": "application/json", "X-Scribe-Revision": boardRevision }
      });
      if (revoked && options.headers?.Authorization) return json({ detail: "Token revoked" }, 401);
      if (path === "/v1/owner/status") {
        if (options.headers.Authorization === "Bearer " + "l".repeat(32)) return json({ role: "local" });
        return options.headers.Authorization === "Bearer " + "o".repeat(32)
          ? json({ role: "owner" }) : json({ detail: "Owner token required" }, 403);
      }
      if (path === "/operator/api/repositories") return json([{ id: "example" }, { id: "second-repo" }]);
      if (path === "/v1/issue-scout") return json({ settings: scoutSettings });
      if (path === "/operator/api/issue-scout/settings") {
        scoutWrites.push(options);
        if (ownerMode && options.headers.Authorization !== "Bearer " + "o".repeat(32)) return json({}, 403);
        if (rejectScoutSave) {
          rejectScoutSave = false;
          return json({}, 409);
        }
        const request = JSON.parse(options.body);
        assert(request.expected_revision === scoutSettings.revision, "Scout save fences loaded revision");
        scoutSettings = { ...scoutSettings, cadence_minutes: request.cadence_minutes, revision: scoutSettings.revision + 1 };
        return json({ settings: scoutSettings });
      }
      if (path === "/operator/api/dispatch/settings") {
        if (options.method === "PUT") {
          settingsWrites.push(options);
          if (ownerMode && options.headers.Authorization !== "Bearer " + "o".repeat(32)) return json({}, 403);
          if (rejectSettingsSave) {
            rejectSettingsSave = false;
            return json({}, 503);
          }
          maximum = JSON.parse(options.body).max_writers;
          buildingMaximum = JSON.parse(options.body).max_building_writers;
        }
        return json({ paused: dispatchPaused, aging_seconds: 99, max_writers: maximum, active_writers: 3,
          max_building_writers: buildingMaximum, building_writers: 2, delivering_writers: 1,
          building_reservations: buildingReservations,
          paused_scopes: dispatchPaused ? [
            { runtime: "codex", account: "", reason: "Quota exhausted", paused_at: "2026-01-01T00:00:00Z" }
          ] : [],
          quota_pause_percent: 10, quotas: [
            { runtime: "codex", account: "funded", age_seconds: 120, stale: false, applied_pause: "Quota: codex.primary low",
              snapshot: { status: "observed", buckets: [{ id: "codex.primary", remaining_percent: 8 },
                { id: "codex.secondary", remaining_percent: null }] } },
            { runtime: "copilot-app", account: "", age_seconds: 7200, stale: true,
              snapshot: { status: "unavailable", reason: "No supported source", buckets: [] } }] });
      }
      if (path === "/v1/operator/overview") return json({
        sections: { needs_you: 0, running: 0, queued: rows.length, blocked: 0, waiting_on_checks: 0 }
      });
      if (path.startsWith("/v1/operator/execution-pages?")) return json({}, 404);
      if (path.startsWith("/v1/operator/executions/" + rows[2].id + "/timeline?")) return json({
        item: rows[2], usage: null, attempt: null, question: null, events: [], next_cursor: null
      });
      if (path.startsWith("/v1/operator/executions?")) {
        if (ownerMode && !options.headers.Authorization) return json({ detail: "Bearer token required" }, 401);
        const limit = Number(new URL(path, location.origin).searchParams.get("limit"));
        return json({ items: path.includes("kind=open") ? rows.slice(0, limit) : [], next_cursor: null });
      }
      if (path.startsWith("/v1/merge-authorizations")) {
        assert(options.headers.Authorization === "Bearer " + "o".repeat(32), "Only an owner token reaches host merges");
        if (!options.method) return json({ authorizations, requests: [] });
        const body = JSON.parse(options.body);
        mergeWrites.push([path, body]);
        if (body.repository_id === "absent") return json({ detail: "Repository not registered" }, 404);
        if (path.endsWith("/withdraw")) {
          authorizations = authorizations.map(row => row.id === body.id ? { ...row, withdrawn_at: now } : row);
        } else {
          const [[name, subject]] = Object.entries(body);
          authorizations = [...authorizations, { id: "grant-" + authorizations.length, granted_by: "owner",
            granted_at: now, withdrawn_at: null, subject,
            scope: { item_id: "pull_request", repository_id: "repository", runtime: "runtime" }[name] }];
        }
        return json(authorizations.at(-1));
      }
      if (path === "/v1/flags") return json({ flags: authorizations.some(row => !row.withdrawn_at) ? [] : [{
        kind: "host_merge_authorization", source: "server", item_id: rows[0].item_id, execution_id: rows[0].id,
        reason: "Your permission is needed to merge <img src=x>", recovery: "Run `phx merge allow --item example`",
        first_seen: now, notify_owner: true
      }] });
      if (path.startsWith("/v1/captains?")) return json({ captains });
      if (path === "/v1/handoffs") {
        handoffs.push(options);
        if (handoffs.length === 1) return json({}, 503);
        if (handoffs.length === 3) return json({ detail: "Captain is not live and active" }, 409);
        return json({ items: [{ item_id: rows[0].item_id, limits: ["It cannot inspect the other session"] }],
          destination_captain_id: captains[1].id });
      }
      if (path === "/operator/api/items") {
        posts.push(options);
        const body = JSON.parse(options.body);
        if (body.label === "bad label") return json({
          detail: [{ loc: ["body", "label"], msg: "Label must match the intake pattern" }]
        }, 422);
        saved ??= {
          id: "a".repeat(32), ...body, execution: {
            id: "b".repeat(32), version: 1, created_at: now, updated_at: now,
            state: { target: body.target, publication_mode: body.publication_mode,
              stage: "development", status: "queued" }
          }
        };
        if (posts.length === 2) return new Promise((_, reject) => {
          lostResponse = () => reject(new TypeError("Connection lost after commit"));
        });
        return json(saved, 201);
      }
      throw new Error("Unexpected request: " + path);
    };
    doc.write(shell.replace('name="scribe-revision" content=""', `name="scribe-revision" content="${loadedRevision}"`));
    doc.close();
    const endpointShown = connected => {
      const expected = win.PhalanxOperatorHelpers.endpoint(win.location.href);
      const card = doc.querySelector("#operator-endpoint");
      if (!connected) {
        return card && card.getClientRects().length > 0 &&
          card.textContent === (expected.kind ? expected.kind + " · " : "") + win.location.origin;
      }
      const chip = doc.querySelector(".bar .health");
      return chip?.querySelector(".health-endpoint")?.textContent === (expected.kind || win.location.host) &&
        chip.title.includes("Endpoint: ") && chip.title.includes(win.location.origin) &&
        !card.getClientRects().length && !doc.querySelector(".bar").textContent.includes("Endpoint:");
    };
    if (ownerMode) {
      await until(() => doc.querySelector("#operator-connect")?.hidden === false);
      assert(endpointShown(false), "Connect card shows the API endpoint");
      doc.querySelector("#operator-token").value = "not a token";
      doc.querySelector("#operator-connect").requestSubmit();
      assert(doc.querySelector("#operator-session-status").textContent === "Enter a valid Phalanx access token.",
        "Invalid token is refused before any request");
      const card = doc.querySelector(".connect-card").getBoundingClientRect();
      for (const node of ["#operator-session-status", "#operator-token", "#operator-connect button[type=submit]"]) {
        const box = doc.querySelector(node).getBoundingClientRect();
        assert(box.left >= card.left && box.right <= card.right && box.top >= card.top && box.bottom <= card.bottom,
          node + " sits inside the sign-in card");
      }
      doc.querySelector("#operator-token").value = "l".repeat(32);
      doc.querySelector("#operator-connect").requestSubmit();
      await until(() => doc.querySelector("#operator-session-status").textContent.startsWith("Could not verify access"));
      assert(doc.querySelector("#operator-session-status").textContent.includes("role (local) cannot operate Scribe") &&
        doc.querySelector("#operator-connect").hidden === false, "A non-owner token role is named, not called an owner token");
      assert(doc.querySelector("#operator-session-status").textContent ===
        "Could not verify access: This token's role (local) cannot operate Scribe. Check the token and server, then try again.",
      "The sign-in error presents the reason and retry guidance without wrapping the reason in parentheses");
      doc.querySelector("#operator-token").value = "o".repeat(32);
      doc.querySelector("#operator-connect").requestSubmit();
    }
    await until(() => doc.querySelector(".new-item"));
    await until(() => endpointShown(true));
    const account = doc.querySelector("#operator-account");
    assert(ownerMode ? doc.querySelector(".actions > #operator-account") === account && !account.hidden &&
      doc.querySelector("#operator-account-name").textContent === "Access token" &&
      doc.querySelector("#operator-account-role").textContent === "Role: Owner" &&
      account.querySelector("summary").getAttribute("aria-label") === "Account" &&
      account.contains(doc.querySelector("#operator-disconnect"))
      : account.hidden && !doc.querySelector(".actions #operator-account"),
    "Token sessions show identity and role with Sign out; the tokenless local board has none");
    const button = doc.querySelector(".new-item");
    const modal = doc.querySelector("#operator-create");
    const form = doc.querySelector("#operator-create-form");
    const status = doc.querySelector("#operator-create-status");
    const fields = doc.querySelector("#operator-create-fields");
    const submit = doc.querySelector("#operator-create-submit");
    const close = () => doc.querySelector("#operator-create-close").click();
    const loaded = () => until(() => !form.hidden);
    assert(button.getAttribute("aria-label") === "New work item", "Header control has accessible name");
    button.click();
    await loaded();
    assert(!doc.querySelector("#operator-create-token") && !doc.querySelector("#operator-create-auth"),
      "Creation has no separate token gate");
    assert(doc.activeElement === form.elements.repository_id, "Creation focuses the usable form");
    assert(form.elements.repository_id.options.length === 2, "Repositories come from registration read");
    assert(form.elements.target.value === "checked_in" &&
      form.elements.target.selectedOptions[0].textContent === "Merged", "Intake default uses display mapping");
    if (!ownerMode) {
      const target = form.elements.target;
      target.selectedIndex = (target.selectedIndex + 1) % target.options.length;
      target.dispatchEvent(new win.Event("change", { bubbles: true }));
      const editedTarget = target.value;
      close();
      await until(() => !modal.open);
      const notice = doc.querySelector("#operator-update");
      boardRevision = "b".repeat(64);
      doc.dispatchEvent(new win.Event("visibilitychange"));
      await until(() => !notice.hidden);
      assert(!win.history.state?.scribeReload && target.value === editedTarget,
        "A closed select-only draft blocks automatic reload");
      boardRevision = loadedRevision;
      doc.dispatchEvent(new win.Event("visibilitychange"));
      await until(() => notice.hidden);
      button.click();
      await loaded();
      assert(target.value === editedTarget, "Reopening after a revision change retains the draft");
      target.value = "checked_in";
    }
    form.elements.goal.value = "**Browser-created work**";
    form.elements.acceptance_criteria.value = "First criterion\nSecond criterion";
    form.elements.label.value = "bad label";
    form.requestSubmit();
    await until(() => !fields.disabled);
    assert(doc.querySelector("#operator-create-errors").textContent.includes("Label must match") &&
      form.elements.label.getAttribute("aria-invalid") === "true", "Intake validation shown inline");
    form.elements.label.value = "PH-29b";
    form.elements.dependencies.value = "upstream ready_for_check_in\nother";
    form.requestSubmit();
    await until(() => lostResponse);
    form.dispatchEvent(new win.Event("submit", { bubbles: true, cancelable: true }));
    assert(posts.length === 2 && submit.disabled, "Double submit is locked");
    lostResponse();
    await until(() => submit.textContent === "Retry queue request");
    assert(fields.disabled, "Uncertain response retains immutable payload");
    close();
    await until(() => !modal.open && doc.activeElement === button);
    button.click();
    await loaded();
    win.scrollTo(0, 300);
    const y = win.scrollY;
    const url = win.location.href;
    submit.click();
    await until(() => !modal.open);
    assert(posts.length === 3 && posts[1].body === posts[2].body &&
      posts[1].headers["Idempotency-Key"] === posts[2].headers["Idempotency-Key"],
    "Retry reuses the exact request and idempotency key");
    assert(posts.every(post => ownerMode ? post.headers.Authorization === "Bearer " + "o".repeat(32)
      : !("Authorization" in post.headers)), "Local creation never sends a bearer token");
    const payload = JSON.parse(posts[2].body);
    assert(payload.acceptance_criteria.length === 2 && payload.dependencies[1].milestone === "checked_in",
      "Criteria and dependency controls send intake shape");
    assert(doc.querySelector('button[data-item="' + saved.execution.id + '"]'), "Successful create adds queued row");
    assert(win.location.href === url && win.scrollY === y, "Creation preserves URL and scroll");
    await until(() => doc.activeElement === button);
    button.click();
    await loaded();
    assert(form.elements.goal.value === "" && !fields.disabled, "Success prepares a fresh form");
    close();
    const handOff = Array.from(doc.querySelectorAll("button")).filter(node => node.textContent === "Hand off…");
    assert(handOff.length === (ownerMode ? 2 : 0), "Only a signed-in owner can hand a Captain's shift on");
    if (ownerMode) {
      rows[0].writer = { state: "busy", runtime: "claude-code", captain_id: captains[0].id };
      // A writer that ended leaves its item with nobody, or with the Captain the owner handed it to.
      const ended = { state: "ended", runtime: "claude-code", captain_id: captains[0].id };
      rows[1].writer = ended;
      rows[2].writer = ended;
      rows[2].handoff = { destination_captain_id: captains[1].id, handed_off_at: now };
      const dialog = doc.querySelector("#operator-handoff");
      const handoffForm = doc.querySelector("#operator-handoff-form");
      const handoffStatus = doc.querySelector("#operator-handoff-status");
      const sourceButton = doc.querySelector(`[data-focus="handoff:${captains[0].id}"]`);
      const openHandoff = async () => {
        doc.querySelector(`[data-focus="handoff:${captains[0].id}"]`).click();
        await until(() => !handoffForm.hidden);
      };
      assert(handOff.every(node => node.getBoundingClientRect().right <= node.parentElement.getBoundingClientRect().right),
        "The handoff button is not clipped by the Captain's row");
      const boxes = handOff.map(node => [node.getBoundingClientRect(), node.closest(".row").getBoundingClientRect()]);
      assert(boxes.every(([box, row]) => box.top - row.top >= 3 && row.bottom - box.bottom >= 3 &&
        box.left === boxes[0][0].left), "Handoff buttons line up and keep clear space inside their rows");
      for (const [index, node] of handOff.entries()) {
        node.style.display = "none";
        assert(Math.abs(node.closest(".row").getBoundingClientRect().height - boxes[index][1].height) < .5,
          "The handoff button does not make its row taller");
        node.style.display = "";
      }
      sourceButton.focus();
      await openHandoff();
      const { destination, shift, reason } = handoffForm.elements;
      assert(Array.from(destination.options, option => option.value).join() === captains[1].id,
        "The dialog offers only other live Captains");
      assert(shift.checked && doc.querySelector("#handoff-items").disabled, "A Captain's handoff defaults to its whole shift");
      const listed = () => Array.from(doc.querySelectorAll("#handoff-items input"), box => box.value).join();
      assert(listed() === rows[0].item_id, "A whole shift lists only the items it will move");
      reason.value = "Out of quota";
      handoffForm.requestSubmit();
      await until(() => doc.querySelector("#operator-handoff-submit").textContent === "Retry handoff");
      doc.querySelector("#operator-handoff-close").click();
      await openHandoff();
      handoffForm.requestSubmit();
      await until(() => handoffStatus.textContent.includes("It cannot inspect the other session"));
      assert(handoffs.length === 2 && handoffs[0].body === handoffs[1].body &&
        handoffs[0].headers["Idempotency-Key"] === handoffs[1].headers["Idempotency-Key"],
      "An uncertain handoff retries the same request and key");
      assert(JSON.stringify(JSON.parse(handoffs[1].body)) === JSON.stringify({
        destination_captain_id: captains[1].id, source_captain_id: captains[0].id, reason: "Out of quota" }),
      "A whole-shift handoff names both Captains");
      assert(handoffStatus.textContent.includes("Existing queued item 0"), "Limits are listed by item title");
      doc.querySelector("#operator-handoff-close").click();
      await openHandoff();
      shift.click();
      handoffForm.requestSubmit();
      assert(handoffs.length === 2 && handoffStatus.textContent === "Choose at least one item.", "An empty choice is not sent");
      doc.querySelector("#handoff-items input").click();
      handoffForm.requestSubmit();
      await until(() => handoffStatus.textContent.includes("Nothing was handed off. Captain is not live and active"));
      assert(JSON.parse(handoffs[2].body).item_ids.join() === rows[0].item_id, "Chosen items are sent by item ID");
      const box = dialog.getBoundingClientRect();
      assert(box.left >= 0 && box.right <= win.innerWidth && dialog.scrollWidth <= dialog.clientWidth,
        "The handoff dialog fits its viewport");
      doc.querySelector("#operator-handoff-close").click();
      // Closing returns focus to the handoff button, even after the board rebuilt its rows.
      await until(() => !dialog.open && doc.activeElement?.dataset.focus === "handoff:" + captains[0].id);
      doc.querySelector(`[data-focus="handoff:${captains[1].id}"]`).click();
      await until(() => !handoffForm.hidden);
      assert(listed() === rows[2].item_id, "A shift includes an item handed to it, even after the writer ended");
      doc.querySelector("#operator-handoff-close").click();
      await until(() => !dialog.open);
      // The owner returns that item to the Captain it came from.
      doc.querySelector(`button.title[data-item="${rows[2].id}"]`).click();
      const itemButton = () => doc.querySelector(`[data-focus="handoff:${rows[2].id}"]`);
      await until(itemButton);
      itemButton().click();
      await until(() => !handoffForm.hidden);
      assert(Array.from(destination.options, option => option.value).join() === captains[0].id,
        "An item whose writer ended can return to the Captain that launched it");
      handoffForm.requestSubmit();
      await until(() => handoffs.length === 4 && handoffForm.hidden);
      assert(JSON.stringify(JSON.parse(handoffs[3].body)) === JSON.stringify({
        destination_captain_id: captains[0].id, item_ids: [rows[2].item_id] }), "Only the chosen item is returned");
      doc.querySelector("#operator-handoff-close").click();
      await until(() => !dialog.open);
    }
    const settings = doc.querySelector("#operator-settings");
    const capacity = doc.querySelector("#operator-capacity");
    const quota = doc.querySelector("#operator-quota");
    const capacityStatus = doc.querySelector("#operator-settings-status");
    const capacityForm = doc.querySelector("#operator-settings-form");
    const capacityInput = doc.querySelector("#operator-max-writers");
    const buildingInput = doc.querySelector("#operator-max-building-writers");
    const refreshCapacity = doc.querySelector("#operator-settings-refresh");
    const listRows = list => Array.from(list.querySelectorAll(":scope > li"), row => row.textContent);
    settings.open = true;
    await until(() => listRows(capacity)[0] === "Building 2/2");
    assert(capacity.tagName === "UL" && quota.tagName === "UL" &&
      JSON.stringify(listRows(capacity)) === JSON.stringify([
        "Building 2/2", "Delivering 1", "Total 3/5", "Global dispatch: paused", "Paused scopes: codex"
      ]), "Capacity and global/scoped pauses have separate list items");
    const [threshold, observed, unavailable] = listRows(quota);
    assert(threshold === "Quota pause at 10% remaining" && observed === "codex (funded): codex.primary 8% left, " +
      "codex.secondary remaining not reported; observed 2 minutes ago; quota pause applied", "Observed quota shows age");
    assert(unavailable === "copilot-app: no supported quota source (No supported source); observed 2 hours ago, stale",
      "Unavailable quota is marked, never estimated");
    const mutations = [];
    const observer = new win.MutationObserver(records => mutations.push(...records));
    for (const region of [capacity, quota, capacityStatus]) {
      observer.observe(region, { childList: true, characterData: true, subtree: true });
    }
    refreshCapacity.click();
    await until(() => !capacityInput.disabled);
    assert(mutations.length === 0, "An unchanged refresh leaves capacity and quota live regions untouched");
    dispatchPaused = false;
    refreshCapacity.click();
    await until(() => !capacityInput.disabled);
    observer.disconnect();
    assert(listRows(capacity).slice(3).join(", ") === "Global dispatch: not paused, Paused scopes: none" &&
      mutations.map(record => record.target.textContent).join(", ") === "Global dispatch: not paused, Paused scopes: none",
      "Cleared pauses update only their live list rows");
    assert(doc.querySelector('label[for="operator-max-writers"]'), "Concurrency input is labelled");
    assert(doc.querySelector('label[for="operator-max-building-writers"]'), "Building input is labelled");
    buildingInput.value = "6";
    capacityForm.requestSubmit();
    await until(() => capacityStatus.textContent.includes("Building no greater than Total"));
    assert(settingsWrites.length === 0, "Incoherent pair rejected without writing");
    capacityInput.value = "2";
    buildingInput.value = "1";
    assert(!doc.querySelector("#operator-settings-token"), "Settings has no separate token gate");
    capacityForm.requestSubmit();
    await until(() => capacityStatus.textContent.includes("HTTP 503"));
    assert(maximum === 5 && capacityStatus.textContent.includes("Refresh capacity"),
      "Settings save failure is explicit and preserves server state");
    refreshCapacity.click();
    await until(() => capacityInput.value === "5");
    capacityInput.value = "2";
    buildingInput.value = "1";
    capacityForm.requestSubmit();
    await until(() => capacityStatus.textContent === "Concurrency saved.");
    assert(maximum === 2 && buildingMaximum === 1 &&
      listRows(capacity).slice(0, 3).join(", ") === "Building 2/1, Delivering 1, Total 3/2",
      "Trusted dashboard can lower below current usage and sees authoritative result");
    assert(settingsWrites.every(write => ownerMode
      ? write.headers.Authorization === "Bearer " + "o".repeat(32)
      : !("Authorization" in write.headers)), "Local settings never sends a bearer token");
    const changed = JSON.parse(settingsWrites.at(-1).body);
    assert(Object.keys(changed).sort().join() === "max_building_writers,max_writers",
      "Saving sends exactly the atomic pair, not pause or aging");
    maximum = 7;
    refreshCapacity.click();
    await until(() => capacityInput.value === "7");
    assert(listRows(capacity)[2] === "Total 3/7",
      "Refresh reads persisted effective capacity");
    buildingMaximum = 4;
    buildingReservations = [{ writer_id: "rework-writer", age_seconds: 45, slots: 1 }];
    refreshCapacity.click();
    await until(() => listRows(capacity)[1]?.includes("rework-writer"));
    assert(listRows(capacity)[1] === "Building reserved: rework-writer, 1 slot, requested 45 seconds ago",
      "Capacity settings show the reserved writer, slot count and request age");
    const scoutForm = doc.querySelector("#operator-scout-form");
    const scoutCadence = doc.querySelector("#operator-scout-cadence");
    const scoutStatus = doc.querySelector("#operator-scout-status");
    await until(() => !scoutCadence.disabled);
    assert(scoutStatus.textContent.startsWith("Scan due since") &&
      scoutStatus.textContent.includes("ago") && !scoutStatus.textContent.includes(scoutSettings.due_at),
    "Scout settings show local/relative eligibility instead of raw ISO timing");
    assert(doc.querySelector('label[for="operator-scout-cadence"]') &&
      scoutCadence.getAttribute("aria-describedby") === "operator-scout-help", "Scout frequency is labelled with help");
    assert(Array.from(scoutCadence.options, option => option.value).join() === "15,30,60,180,360,720,1440",
      "Scout choices match authoritative supported cadences");
    scoutCadence.value = "180";
    scoutForm.requestSubmit();
    scoutForm.dispatchEvent(new win.Event("submit", { bubbles: true, cancelable: true }));
    await until(() => scoutStatus.textContent.includes("HTTP 409"));
    assert(scoutWrites.length === 1 && scoutCadence.disabled &&
      scoutStatus.textContent.includes("Refresh scout settings"), "Conflict locks stale state until reload");
    scoutSettings = { ...scoutSettings, revision: 4, enabled: false };
    doc.querySelector("#operator-scout-refresh").click();
    await until(() => !scoutCadence.disabled && scoutCadence.value === "60");
    scoutCadence.value = "180";
    scoutForm.requestSubmit();
    await until(() => scoutStatus.textContent.startsWith("Scout frequency saved."));
    assert(scoutStatus.textContent.includes("Scouting is disabled. No scan is scheduled."),
      "Saved disabled frequency never advertises a future scan");
    const scoutRequest = JSON.parse(scoutWrites.at(-1).body);
    assert(JSON.stringify(scoutRequest) === JSON.stringify({ expected_revision: 4, enabled: false, cadence_minutes: 180,
      author_login: "configured-owner", author_id: 42, repositories: ["second-repo", "example"] }),
    "Frequency save preserves refreshed enablement, identity and scope");
    scoutSettings = { ...scoutSettings, revision: 5, repositories: null };
    doc.querySelector("#operator-scout-refresh").click();
    await until(() => !scoutCadence.disabled && scoutStatus.textContent.startsWith("Scouting is disabled"));
    scoutCadence.value = "60";
    scoutForm.requestSubmit();
    await until(() => scoutStatus.textContent.startsWith("Scout frequency saved."));
    assert(JSON.parse(scoutWrites.at(-1).body).repositories === null,
      "Frequency save keeps the registry-default scope");
    assert(scoutWrites.every(write => ownerMode ? write.headers.Authorization === "Bearer " + "o".repeat(32)
      : !("Authorization" in write.headers)), "Scout settings share owner/local transport");
    scoutSettings = { ...scoutSettings, author_login: null, author_id: null, repositories: [] };
    doc.querySelector("#operator-scout-refresh").click();
    await until(() => scoutStatus.textContent.includes("Configure the scout author"));
    assert(scoutCadence.disabled, "Unconfigured scout cannot invent identity or scope");
    const needs = () => doc.querySelector(".sec-needs");
    assert(needs().querySelector(".owner-action").textContent === "Allow host merge" &&
      needs().querySelector(".block p").textContent === "Your permission is needed to merge <img src=x>",
      "Needs you explains the one host merge action as text");
    const allow = () => [...needs().querySelectorAll("button")].find(node => node.textContent.startsWith("Allow host merge"));
    const merges = doc.querySelector("#operator-merges");
    if (!ownerMode) {
      assert(!allow() && needs().textContent.includes("phx merge allow") && merges.hidden,
        "A board without an owner sign-in shows the command and offers no grant");
    } else {
      const grants = doc.querySelector("#operator-merge-list");
      const mergeStatus = doc.querySelector("#operator-merge-status");
      await until(() => grants.textContent.includes("Nothing is allowed"));
      allow().click();
      await until(() => !allow());
      assert(JSON.stringify(mergeWrites) === JSON.stringify([["/v1/merge-authorizations", { item_id: rows[0].item_id }]]),
        "Allowing sends only this item's PR, once");
      const scope = doc.querySelector("#operator-merge-scope");
      const subject = doc.querySelector("#operator-merge-subject");
      const mergeForm = doc.querySelector("#operator-merge-form");
      subject.value = "absent";
      mergeForm.requestSubmit();
      await until(() => mergeStatus.textContent.includes("Repository not registered"));
      assert(subject.value === "absent", "A refused standing choice keeps the input");
      scope.value = "runtime";
      subject.value = "codex";
      mergeForm.requestSubmit();
      await until(() => grants.textContent.includes("Runtime codex"));
      assert(grants.children.length === 2 && grants.textContent.includes("allowed by owner"),
        "Every active permission is listed with who allowed it");
      grants.querySelector('button[aria-label="Withdraw Runtime codex"]').click();
      await until(() => grants.children.length === 1);
      assert(mergeWrites.at(-1)[1].id === "grant-1", "Withdrawal names the exact permission");
      grants.querySelector("button").click();
      await until(() => grants.textContent.includes("Nothing is allowed"));
      doc.querySelector('[data-action="refresh"]').click();
      await until(() => allow() && !allow().disabled);
    }
    if (ownerMode) {
      // The board closed settings when the merge button outside it was clicked; only an open panel loads.
      settings.open = true;
      doc.querySelector("#operator-board").append(settings);
      doc.querySelector("#operator-disconnect").click();
      assert(settings.parentElement.id === "operator-session" && settings.hidden,
        "Unmount returns a toolbar-reparented control to its home");
      doc.querySelector("#operator-token").value = "o".repeat(32);
      doc.querySelector("#operator-connect").requestSubmit();
      await until(() => !settings.hidden && capacityInput.value === "7");
      assert(doc.querySelector("#operator-settings") === settings,
        "Reconnect reuses the same authoritative settings form");
      const sessionStatus = doc.querySelector("#operator-session-status");
      assert(win.localStorage.getItem(rememberedKey) === null, "Token is not remembered without opt-in");
      doc.querySelector("#operator-disconnect").click();
      assert(sessionStatus.textContent === "Signed out.", "Sign out without memory is plain");
      doc.querySelector("#operator-remember").checked = true;
      doc.querySelector("#operator-token").value = "o".repeat(32);
      doc.querySelector("#operator-connect").requestSubmit();
      await until(() => !settings.hidden);
      assert(win.localStorage.getItem(rememberedKey) === "o".repeat(32), "Opt-in remembers the verified token");
      doc.querySelector("#operator-disconnect").click();
      assert(win.localStorage.getItem(rememberedKey) === null &&
        sessionStatus.textContent.includes("no longer remembers"), "Sign out forgets the remembered token");
      doc.querySelector("#operator-remember").checked = true;
      doc.querySelector("#operator-token").value = "o".repeat(32);
      doc.querySelector("#operator-connect").requestSubmit();
      await until(() => !settings.hidden && win.localStorage.getItem(rememberedKey));
      revoked = true;
      doc.querySelector("#operator-settings-refresh").click();
      await until(() => doc.querySelector("#operator-connect").hidden === false);
      assert(win.localStorage.getItem(rememberedKey) === null &&
        sessionStatus.textContent.includes("rejected the access token"), "A 401 forgets the remembered token");
      revoked = false;
    }
    result.textContent = "PASS: owner authorization, inline validation, double submit, lost-response retry, queued row, focus and scroll";
    document.documentElement.dataset.result = "passed";
  } catch (error) {
    result.textContent = "FAIL: " + error.stack + "\nShell status: " +
      (frame.contentDocument?.querySelector("#operator-session-status")?.textContent || "not loaded");
    document.documentElement.dataset.result = "failed";
  }
})();
