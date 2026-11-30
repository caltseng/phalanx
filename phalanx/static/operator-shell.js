(() => {
  "use strict";

  const ID = /^[0-9a-f]{32}$/;
  const CURSOR = /^[A-Za-z0-9_-]{1,512}$/;
  const EXECUTIONS = "/v1/operator/executions";
  const { safeUrl, readSignal } = window.PhalanxOperatorHelpers;

  const filters = new URLSearchParams(location.search);
  const FILTERS = ["repository", "label", "status", "stage", "outcome", "q", "closed_after"];
  const route = /^\/operator\/(items|executions)\/([0-9a-f]{32})$/.exec(location.pathname);
  const page = route ? "detail" : location.pathname === "/operator/queue" ? "queue"
    : location.pathname === "/operator/history" ? "history" : "home";

  function client(token) {
    const transport = window.PhalanxOperatorHttp.client(token);
    const { read } = transport;
    const projections = new WeakMap();
    async function projected(path, signal, project) {
      const body = await read(path, signal);
      if (!projections.has(body)) projections.set(body, project(body));
      return projections.get(body);
    }

    function query(limit, cursor) {
      if (!Number.isInteger(limit) || limit < 1 || limit > 100 ||
          (cursor !== null && !CURSOR.test(cursor))) {
        throw new Error("Invalid page request.");
      }
      const params = new URLSearchParams({ limit: String(limit) });
      if (cursor !== null) params.set("cursor", cursor);
      return params;
    }

    function nextCursor(value) {
      if (value === null || (typeof value === "string" && CURSOR.test(value))) return value;
      throw new Error("Invalid page cursor returned by the server.");
    }

    function pageRows(rows, limit) {
      if (!Array.isArray(rows) || rows.length > limit) throw new Error("Invalid page size.");
      return rows;
    }

    function epochMs(value) {
      return Number.isSafeInteger(value) && value > 0 ? value : null;
    }

    function identifier(value) {
      if (typeof value !== "string" || !ID.test(value)) throw new Error("Invalid execution reference.");
      return value;
    }

    function item(row) {
      const id = identifier(row.id);
      const itemId = identifier(row.item_id);
      let output;
      if (row.output?.kind === "report") {
        output = { kind: "report", itemId, id };
      } else if (row.output?.kind === "pr") {
        const url = safeUrl(row.output.url, { httpsOnly: true });
        if (url) output = { kind: "pr", url };
      }
      const merge = row.delivery?.merged ? row.delivery : null;
      const delivery = merge && typeof merge.merge_commit === "string" ? {
        mergeCommit: merge.merge_commit,
        method: typeof merge.merge_method === "string" ? merge.merge_method : null,
        mergedAt: typeof merge.merged_at === "string" ? merge.merged_at : null
      } : undefined;
      return {
        id, itemId, output, delivery,
        version: row.version,
        title: row.title,
        goal: row.goal,
        acceptanceCriteria: row.acceptance_criteria,
        contextLinks: row.context_links,
        target: row.target,
        publicationMode: row.publication_mode,
        repo: row.repository_id,
        stage: row.stage,
        status: row.status,
        createdAt: row.created_at,
        activeStartedAt: row.active_started_at,
        stageStartedAt: row.stage_started_at,
        lastAdvancedAt: row.last_advanced_at,
        lastProgressAt: row.last_progress_at,
        waitSince: row.wait_since,
        waitReason: row.wait_reason,
        nextAction: row.next_action,
        resumeTrigger: row.resume_trigger,
        retryAt: epochMs(row.retry_at_ms),
        primaryPrUrl: safeUrl(row.primary_pr_url, { httpsOnly: true }),
        prState: row.pr?.state,
        closedAt: row.closed_at,
        outcome: row.outcome,
        writer: row.writer ? {
          state: row.writer.state,
          runtime: row.writer.runtime,
          captainId: row.writer.captain_id,
          sessionLink: row.writer.session_link,
          lastProgressAt: row.writer.last_progress_at,
          progressNote: row.writer.progress_note
        } : null
      };
    }

    function captain(row) {
      return {
        id: row.id, state: row.state, live: row.live === true,
        sessionLink: row.session_link,
        stale: row.stale === true, heartbeatAt: row.heartbeat_at, wakeCount: row.wake_count,
        compactionCount: Number.isSafeInteger(row.compaction_count) && row.compaction_count >= 0
          ? row.compaction_count : null,
        charterRevision: typeof row.charter_revision === "string" ? row.charter_revision : null,
        focus: Array.isArray(row.focus) ? row.focus : [], handoffNote: row.handoff_note
      };
    }

    function flag(row) {
      return {
        kind: row.kind, itemId: row.item_id, executionId: row.execution_id, captainId: row.captain_id,
        reason: row.reason, recovery: row.recovery, firstSeen: row.first_seen,
        notifyOwner: row.notify_owner === true
      };
    }

    return {
      owner: signal => read("/v1/owner/status", signal),
      async overview({ signal }) {
        const result = await read("/v1/operator/overview", signal);
        if (!["needs_you", "running", "queued", "blocked", "waiting_on_checks"].every(name =>
          Number.isSafeInteger(result.sections?.[name]) && result.sections[name] >= 0)) {
          throw new Error("The server returned invalid global queue counts.");
        }
        return result;
      },
      async decideScout(issue, decision) {
        const path = "/operator/api/issue-scout/" + encodeURIComponent(issue.repository_id)
          + "/" + issue.number + "/decision";
        const response = await transport.write(path, {
          method: "POST",
          body: JSON.stringify({ expected_fingerprint: issue.fingerprint, decision })
        });
        if (!response.ok) throw new Error("Decision rejected (HTTP " + response.status + "). Refresh before retrying.");
        return response.json();
      },
      boardAccess: signal => read(EXECUTIONS + "?limit=1", signal),
      scoutSettings: signal => read("/v1/issue-scout", signal),
      async saveScoutSettings(settings, cadence) {
        const response = await transport.write("/operator/api/issue-scout/settings", {
          method: "PUT", body: JSON.stringify({
            expected_revision: settings.revision, enabled: settings.enabled, cadence_minutes: cadence,
            author_login: settings.author_login, author_id: settings.author_id, repositories: settings.repositories
          })
        });
        if (!response.ok) throw new Error("Save rejected (HTTP " + response.status + ").");
        return response.json();
      },
      capacity: signal => read("/operator/api/dispatch/settings", signal),
      async saveCapacity(building, maximum) {
        const response = await transport.write("/operator/api/dispatch/settings", {
          method: "PUT", body: JSON.stringify({ max_building_writers: building, max_writers: maximum })
        });
        if (!response.ok) throw new Error("Save rejected (HTTP " + response.status + ").");
        return response.json();
      },
      repositories: signal => read("/operator/api/repositories", signal),
      async create(payload, key) {
        const response = await transport.write("/operator/api/items", {
          method: "POST", headers: { "Idempotency-Key": key }, body: payload
        });
        if (!response.ok) {
          const error = new Error("The server returned HTTP " + response.status + ".");
          // A definitive rejection lets the user correct the form. Unknown outcomes
          // retain the exact payload and key, including when a response cannot be read.
          if ([400, 401, 403, 404, 409, 422].includes(response.status)) {
            const body = await response.json();
            error.rejected = true;
            error.detail = body.detail;
          }
          throw error;
        }
        const row = await response.json();
        return {
          id: row.execution.id, itemId: row.id, title: row.goal.split("\n")[0], goal: row.goal,
          repo: row.repository_id, target: row.execution.state.target,
          publicationMode: row.execution.state.publication_mode, version: row.execution.version,
          status: row.execution.state.status, stage: row.execution.state.stage,
          createdAt: row.execution.created_at, lastAdvancedAt: row.execution.updated_at
        };
      },
      async list({ kind, cursor, limit, signal }) {
        if (kind !== "open" && kind !== "closed") throw new Error("Invalid work list.");
        const params = query(limit, cursor);
        params.set("kind", kind);
        for (const name of FILTERS) {
          const value = filters.get(name);
          if (!value) continue;
          params.set(name, value);
        }
        return projected(EXECUTIONS + "?" + params, signal, result => ({
          items: pageRows(result.items, limit).map(item), nextCursor: nextCursor(result.next_cursor)
        }));
      },
      async currentItem(id, signal) {
        return projected("/v1/operator/items/" + identifier(id), signal, result => item(result.item));
      },
      async detail({ id, cursor, limit, signal }) {
        const params = query(limit, cursor);
        return projected(EXECUTIONS + "/" + identifier(id) + "/timeline?" + params, signal, page => ({
          item: item(page.item),
          usage: page.usage,
          nextAction: page.item.next_action,
          previousExecutionId: page.previous_execution_id ? identifier(page.previous_execution_id) : null,
          nextExecutionId: page.next_execution_id ? identifier(page.next_execution_id) : null,
          attempt: page.attempt,
          question: page.question ? {
            prompt: page.question.prompt,
            options: Array.isArray(page.question.options) ? page.question.options : [],
            proposedDefault: page.question.proposed_default
          } : null,
          dependencies: pageRows(page.prerequisites ?? [], 100).map(dependency => ({
            title: dependency.title || identifier(dependency.item_id),
            milestone: dependency.milestone,
            status: "waiting",
            reason: dependency.reason
          })),
          events: pageRows(page.events, limit).map(event => ({
            at: event.created_at, event: event.event, fromStage: event.from_stage,
            stage: event.stage, status: event.status, reason: event.reason
          })),
          nextCursor: nextCursor(page.next_cursor)
        }));
      },
      report({ itemId, id }, signal) {
        const path = "/v1/items/" + identifier(itemId) + "/executions/" + identifier(id) + "/report";
        return read(path, signal, "text/plain");
      },
      async captains({ signal }) {
        return projected("/v1/captains?limit=25", signal, page => ({
          captains: pageRows(page.captains, 25).map(captain), nextCursor: null
        }));
      },
      async flags({ signal }) {
        return projected("/v1/flags", signal, page => ({
          flags: Array.isArray(page.flags) ? page.flags.map(flag) : [], nextCursor: null
        }));
      }
    };
  }

  const form = document.querySelector("#operator-connect");
  const input = document.querySelector("#operator-token");
  const connect = form.querySelector("button");
  const disconnect = document.querySelector("#operator-disconnect");
  const status = document.querySelector("#operator-session-status");
  const board = document.querySelector("#operator-board");
  const dialog = document.querySelector("#operator-report");
  const reportStatus = document.querySelector("#operator-report-status");
  const reportContent = document.querySelector("#operator-report-content");
  let unmount;
  let clearCreate;
  let clearSettings;
  let reportRead;

  function scoutFrequency(source, panel) {
    const form = document.querySelector("#operator-scout-form");
    const cadence = document.querySelector("#operator-scout-cadence");
    const status = document.querySelector("#operator-scout-status");
    const refresh = document.querySelector("#operator-scout-refresh");
    const submit = form.querySelector('button[type="submit"]');
    const supported = [15, 30, 60, 180, 360, 720, 1440];
    let settings;
    let disposed = false;
    let busy = false;
    let generation = 0;
    function display(value) {
      settings = value.settings;
      if (!supported.includes(settings.cadence_minutes) || !Number.isSafeInteger(settings.revision)) {
        throw new Error("The server returned invalid scout settings.");
      }
      cadence.value = String(settings.cadence_minutes);
      const configured = typeof settings.author_login === "string" &&
        Number.isSafeInteger(settings.author_id) && settings.author_id > 0 && settings.repositories?.length > 0;
      cadence.disabled = submit.disabled = !configured;
      status.textContent = configured
        ? "Scouting is " + (settings.enabled ? "enabled" : "disabled") + ". Next due: " +
          (settings.due_at || "not scheduled") + "."
        : "Configure the scout author identity and repository scope through the owner API before saving frequency.";
    }
    async function load() {
      if (busy) return;
      const current = ++generation;
      settings = null;
      cadence.disabled = submit.disabled = true;
      status.textContent = "Loading scout settings...";
      try {
        const value = await source.scoutSettings(readSignal());
        if (disposed || generation !== current) return;
        display(value);
      } catch (error) {
        if (!disposed && generation === current) {
          settings = null;
          cadence.disabled = submit.disabled = true;
          status.textContent = "Could not load scout settings. " + error.message;
        }
      }
    }
    async function save(event) {
      event.preventDefault();
      if (busy || !settings || cadence.disabled) return;
      const value = Number(cadence.value);
      if (!supported.includes(value)) {
        status.textContent = "Choose a supported scout frequency.";
        cadence.focus();
        return;
      }
      busy = true;
      generation++;
      cadence.disabled = submit.disabled = refresh.disabled = true;
      status.textContent = "Saving scout frequency...";
      try {
        const result = await source.saveScoutSettings(settings, value);
        if (disposed) return;
        display(result);
        status.textContent = "Scout frequency saved. " + status.textContent;
      } catch (error) {
        if (!disposed) {
          settings = null;
          cadence.disabled = submit.disabled = true;
          status.textContent = "Could not confirm the save. " + error.message +
            " Refresh scout settings before retrying.";
        }
      } finally {
        busy = false;
        refresh.disabled = false;
      }
    }
    const toggle = () => { if (panel.open) load(); };
    panel.addEventListener("toggle", toggle);
    refresh.addEventListener("click", load);
    form.addEventListener("submit", save);
    if (panel.open) load();
    return () => {
      disposed = true;
      generation++;
      settings = null;
      cadence.disabled = submit.disabled = true;
      status.textContent = "";
      panel.removeEventListener("toggle", toggle);
      refresh.removeEventListener("click", load);
      form.removeEventListener("submit", save);
    };
  }

  function concurrency(source) {
    const panel = document.querySelector("#operator-settings");
    const home = panel.parentElement;
    const form = document.querySelector("#operator-settings-form");
    const maximum = document.querySelector("#operator-max-writers");
    const building = document.querySelector("#operator-max-building-writers");
    const capacity = document.querySelector("#operator-capacity");
    const status = document.querySelector("#operator-settings-status");
    const refresh = document.querySelector("#operator-settings-refresh");
    const submit = form.querySelector("button");
    let disposed = false;
    let busy = false;
    let generation = 0;
    panel.hidden = false;
    function display(value) {
      capacity.textContent = "Building " + value.building_writers + "/" + value.max_building_writers +
        " | Delivering " + value.delivering_writers + " | Total " + value.active_writers + "/" + value.max_writers;
      maximum.value = String(value.max_writers);
      building.value = String(value.max_building_writers);
    }
    async function load() {
      if (busy) return;
      const current = ++generation;
      status.textContent = "Loading capacity...";
      try {
        const value = await source.capacity(readSignal());
        if (disposed || generation !== current) return;
        display(value);
        status.textContent = "";
      } catch (error) {
        if (!disposed && generation === current) status.textContent = "Could not load capacity. " + error.message;
      }
    }
    const toggle = () => { if (panel.open) load(); };
    async function save(event) {
      event.preventDefault();
      if (busy) return;
      const value = Number(maximum.value);
      const buildValue = Number(building.value);
      if (![value, buildValue].every(limit => Number.isSafeInteger(limit) && limit >= 1 && limit <= 2147483647) ||
          buildValue > value) {
        status.textContent = "Enter whole numbers from 1 to 2147483647, with Building no greater than Total.";
        building.focus();
        return;
      }
      busy = true;
      generation++;
      submit.disabled = true;
      refresh.disabled = true;
      status.textContent = "Saving concurrency...";
      try {
        const result = await source.saveCapacity(buildValue, value);
        if (disposed) return;
        display(result);
        status.textContent = "Concurrency saved.";
      } catch (error) {
        if (!disposed) status.textContent = "Could not confirm the save. " + error.message +
          " Refresh capacity before retrying.";
      } finally {
        busy = false;
        submit.disabled = false;
        refresh.disabled = false;
      }
    }
    panel.addEventListener("toggle", toggle);
    refresh.addEventListener("click", load);
    form.addEventListener("submit", save);
    source.concurrencyControl = panel;
    const clearScout = scoutFrequency(source, panel);
    if (panel.open) load();
    return () => {
      disposed = true;
      clearScout();
      generation++;
      panel.hidden = true;
      maximum.value = "";
      building.value = "";
      panel.removeEventListener("toggle", toggle);
      refresh.removeEventListener("click", load);
      form.removeEventListener("submit", save);
      delete source.concurrencyControl;
      home.append(panel);
    };
  }

  function newItem(source) {
    const modal = document.querySelector("#operator-create");
    const form = document.querySelector("#operator-create-form");
    const fields = document.querySelector("#operator-create-fields");
    const submit = document.querySelector("#operator-create-submit");
    const close = document.querySelector("#operator-create-close");
    const status = document.querySelector("#operator-create-status");
    const errors = document.querySelector("#operator-create-errors");
    const repository = form.elements.repository_id;
    const target = form.elements.target;
    const label = window.PhalanxOperatorBoard.label;
    target.replaceChildren(...["checked_in", "ready_for_check_in", "report"].map(value => {
      const option = document.createElement("option");
      option.value = value;
      option.textContent = label(value);
      return option;
    }));
    let pending = null;
    let busy = false;
    let generation = 0;
    let trigger;
    let acknowledge;
    let disposed = false;

    function clearErrors() {
      errors.replaceChildren();
      for (const field of fields.elements) {
        field.removeAttribute("aria-invalid");
        if (field.getAttribute("aria-describedby") === errors.id) field.removeAttribute("aria-describedby");
      }
    }

    function showErrors(detail) {
      clearErrors();
      const messages = Array.isArray(detail) ? detail : [{ msg: String(detail) }];
      for (const error of messages) {
        const name = error.loc?.[0] === "body" ? error.loc[1] : null;
        const field = name && form.elements.namedItem(name);
        const message = document.createElement("p");
        const caption = field && form.querySelector('label[for="' + field.id + '"]');
        message.textContent = (caption ? caption.textContent + ": " : "") + error.msg;
        errors.append(message);
        if (field) {
          field.setAttribute("aria-invalid", "true");
          if (!field.hasAttribute("aria-describedby")) field.setAttribute("aria-describedby", errors.id);
        }
      }
      if (modal.open) errors.focus({ preventScroll: true });
    }

    async function loadRepositories() {
      const current = ++generation;
      status.textContent = "Loading registered repositories...";
      try {
        const rows = await source.repositories(readSignal());
        if (disposed || generation !== current || !modal.open) return;
        const selected = repository.value;
        repository.replaceChildren(...rows.map(row => {
          const option = document.createElement("option");
          option.value = row.id;
          option.textContent = row.id;
          return option;
        }));
        if (rows.some(row => row.id === selected)) repository.value = selected;
        form.hidden = false;
        fields.disabled = Boolean(pending);
        submit.disabled = busy || !rows.length;
        status.textContent = pending ? "The previous outcome is unknown. Retry the unchanged request safely."
          : rows.length ? "" : "No registered repositories. Register one through the owner API or CLI first.";
        if (!busy) (pending ? submit : repository).focus({ preventScroll: true });
      } catch (error) {
        if (disposed || generation !== current || !modal.open) return;
        form.hidden = true;
        status.textContent = "Could not load creation options. " + error.message + " Close and try again.";
      }
    }

    function open(button, onCreated) {
      trigger = button;
      acknowledge = onCreated;
      clearErrors();
      status.textContent = "";
      form.hidden = true;
      modal.showModal();
      loadRepositories();
    }

    async function onSubmit(event) {
      event.preventDefault();
      if (busy) return;
      clearErrors();
      if (!pending) {
        const lines = value => value.split(/\r?\n/).map(line => line.trim()).filter(Boolean);
        const data = Object.fromEntries(new FormData(form));
        const payload = {
          repository_id: data.repository_id, goal: data.goal,
          acceptance_criteria: lines(data.acceptance_criteria),
          target: data.target, priority: data.priority, publication_mode: data.publication_mode,
          dependencies: lines(data.dependencies).map(line => {
            const [upstream_id, ...milestone] = line.split(/\s+/);
            return { upstream_id, milestone: milestone.join(" ") || "checked_in" };
          })
        };
        if (data.label.trim()) payload.label = data.label.trim();
        pending = { payload: JSON.stringify(payload), key: crypto.randomUUID() };
      }
      busy = true;
      fields.disabled = true;
      submit.disabled = true;
      status.textContent = "Queuing work item...";
      try {
        const item = await source.create(pending.payload, pending.key);
        if (disposed) return;
        pending = null;
        form.reset();
        target.value = "checked_in";
        acknowledge(item);
        status.textContent = "";
        modal.close();
      } catch (error) {
        if (disposed) return;
        if (error.rejected) {
          pending = null;
          showErrors(error.detail);
          status.textContent = "Not queued. Correct the request and try again.";
        } else {
          status.textContent = "The outcome is unknown. Retry to safely send the same request; do not file it again.";
        }
      } finally {
        busy = false;
        if (!disposed) {
          fields.disabled = Boolean(pending);
          submit.disabled = false;
          submit.textContent = pending ? "Retry queue request" : "Queue work item";
        }
      }
    }

    function onClose() {
      if (modal.open) return;
      generation++;
      trigger?.focus({ preventScroll: true });
    }
    const closeModal = () => modal.close();
    close.addEventListener("click", closeModal);
    modal.addEventListener("close", onClose);
    form.addEventListener("submit", onSubmit);
    source.openNewItem = open;
    return () => {
      disposed = true;
      generation++;
      modal.close();
      pending = null;
      form.reset();
      close.removeEventListener("click", closeModal);
      modal.removeEventListener("close", onClose);
      form.removeEventListener("submit", onSubmit);
    };
  }

  const reportCopy = document.querySelector("#operator-report-copy");
  const reportCopyStatus = document.querySelector("#operator-report-copy-status");
  let reportMarkdown = null;
  document.querySelector("#operator-report-close").addEventListener("click", () => dialog.close());
  reportCopy.addEventListener("click", async () => {
    if (reportMarkdown === null || reportCopy.disabled) return;
    const request = reportRead;
    reportCopy.disabled = true;
    reportCopyStatus.textContent = "Copying report…";
    try {
      await window.PhalanxOperatorHelpers.copyText(reportMarkdown);
      if (reportRead === request && dialog.open) reportCopyStatus.textContent = "Full report copied.";
    } catch {
      if (reportRead === request && dialog.open) {
        reportCopyStatus.textContent = "Could not copy the report. Check clipboard permissions and try again.";
      }
    } finally {
      if (reportRead === request && dialog.open) reportCopy.disabled = false;
    }
  });
  dialog.addEventListener("close", () => {
    // A queued close event can arrive after a new report opens.
    if (!dialog.open) clearReport();
  });

  function clearReport() {
    reportRead?.abort();
    reportRead = undefined;
    reportMarkdown = null;
    reportCopy.disabled = true;
    reportCopyStatus.textContent = "";
    reportStatus.textContent = "";
    reportContent.textContent = "";
  }

  async function openReport(source, output) {
    clearReport();
    const request = new AbortController();
    reportRead = request;
    reportStatus.textContent = "Loading report…";
    dialog.showModal();
    document.querySelector("#operator-report-body").scrollTop = 0;
    try {
      const signal = readSignal(request.signal);
      const markdown = await source.report(output, signal);
      if (reportRead === request && dialog.open) {
        reportStatus.textContent = "";
        reportContent.replaceChildren(window.PhalanxMarkdown.render(markdown));
        reportMarkdown = markdown;
        reportCopy.disabled = false;
      }
    } catch {
      if (reportRead === request && dialog.open) {
        reportStatus.textContent = "Could not load the report. Close it and try again.";
      }
    }
  }

  function show(source) {
    source.openReport = output => openReport(source, output);
    clearCreate = newItem(source);
    clearSettings = concurrency(source);
    const cursorName = kind => page === "home" ? kind + "_cursor" : "cursor";
    unmount = window.PhalanxOperatorBoard.mount(board, source, {
      page,
      itemId: route?.[1] === "items" ? route[2] : null,
      executionId: route?.[1] === "executions" ? route[2] : null,
      filters: Object.fromEntries(filters),
      cursors: Object.fromEntries(["open", "closed"].map(kind => [kind,
        page === "home" || (page === "queue" ? kind === "open" : kind === "closed") ? filters.get(cursorName(kind)) : null])),
      pageChanged(kind, cursor) {
        const url = new URL(location.href);
        if (cursor) url.searchParams.set(cursorName(kind), cursor);
        else url.searchParams.delete(cursorName(kind));
        history.replaceState(null, "", url);
      }
    });
    form.hidden = true;
    board.hidden = false;
    status.textContent = "";
    const heading = board.querySelector("h1");
    heading.tabIndex = -1;
    heading.focus();
  }

  form.addEventListener("submit", async event => {
    event.preventDefault();
    if (connect.disabled) return;
    const token = input.value.trim();
    input.value = "";
    if (!window.PhalanxOperatorHttp.validToken(token)) {
      status.textContent = "Enter a valid Phalanx owner token.";
      input.focus();
      return;
    }
    connect.disabled = true;
    input.disabled = true;
    status.textContent = "Checking owner access…";
    try {
      const source = client(token);
      const access = await source.owner(readSignal());
      if (access.role !== "owner") throw new Error("Owner access required.");
      show(source);
      disconnect.hidden = false;
    } catch {
      status.textContent = "Could not verify owner access. Check the token and server, then try again.";
    } finally {
      connect.disabled = false;
      input.disabled = false;
      if (!form.hidden) input.focus();
    }
  });

  (async () => {
    // A local board opens without a token; otherwise the server returns 401 and the form appears.
    const source = client(null);
    try {
      await source.boardAccess(readSignal());
      show(source);
    } catch (error) {
      form.hidden = false;
      status.textContent = error.message === "The server requires an owner token."
        ? "" : "Could not load the board without a token: " + error.message;
      input.focus();
    }
  })();

  disconnect.addEventListener("click", () => {
    if (dialog.open) dialog.close();
    clearReport();
    clearCreate?.();
    clearSettings?.();
    unmount?.();
    unmount = undefined;
    board.hidden = true;
    disconnect.hidden = true;
    form.hidden = false;
    status.textContent = "Disconnected.";
    input.focus();
  });
})();
