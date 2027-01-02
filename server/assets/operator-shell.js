(() => {
  "use strict";

  // The load-error listener is in the helpers script, so it cannot report that script's own loss.
  if (!window.PhalanxOperatorHelpers) {
    document.querySelector("#operator-load-error").hidden = false;
    return;
  }

  const ID = /^[0-9a-f]{32}$/;
  const ITEM_ID = /^(?=.{32,74}$)[0-9a-f]{32}(?:--[a-z0-9]+(?:-[a-z0-9]+)*)?$/;
  const CURSOR = /^[A-Za-z0-9_-]{1,512}$/;
  const EXECUTIONS = "/v1/operator/executions";
  const { h, safeUrl, readSignal, quotaRows, relativeAge } = window.PhalanxOperatorHelpers;

  const filters = new URLSearchParams(location.search);
  // The board applies the saved theme once mounted; apply it earlier so sign-in matches.
  try {
    const theme = localStorage.getItem("phalanx-board-theme");
    if (theme === "dark" || theme === "light") document.documentElement.dataset.theme = theme;
  } catch { /* Storage may be unavailable. */ }
  // The Google callback outcome is not a board filter; googleSignIn() reports refusals itself.
  filters.delete("signin");
  const FILTERS = ["repository", "label", "status", "stage", "outcome", "q", "closed_after"];
  const candidateRoute = /^\/operator\/(items|executions)\/([^/]+)$/.exec(location.pathname);
  const route = candidateRoute && (candidateRoute[1] === "items" ? ITEM_ID : ID).test(candidateRoute[2])
    ? candidateRoute : null;
  const page = route ? "detail" : location.pathname === "/operator/queue" ? "queue"
    : location.pathname === "/operator/history" ? "history" : "home";
  const loadedRevision = document.querySelector('meta[name="scribe-revision"]')?.content;

  function client(token, options) {
    const revisionChanged = window.PhalanxOperatorHttp.updateWatcher?.(loadedRevision, {
      canReload: () => current === source && (!token || remembered.load() === token) &&
        !document.querySelector("dialog[open], #operator-settings[open], #operator-settings-refresh:disabled, #operator-scout-refresh:disabled") &&
        !source.hasCreateDraft?.() && !source.hasPendingHandoff?.() &&
        !Array.from(document.querySelectorAll('textarea, input:not([type="hidden"]), #operator-scout-cadence'))
          .some(input => input.tagName === "SELECT"
            ? Array.from(input.options).some(option => option.defaultSelected && !option.selected)
            : input.value !== input.defaultValue),
      notify(changed) {
        const notice = document.querySelector("#operator-update");
        if (current === source && notice && notice.hidden === changed) notice.hidden = !changed;
      }
    });
    const transport = window.PhalanxOperatorHttp.client(token, { ...options, revisionChanged });
    const { read } = transport;
    const projections = new WeakMap();
    function projectBody(body, project) {
      if (!projections.has(body)) projections.set(body, project(body));
      return projections.get(body);
    }

    async function projected(path, signal, project) {
      return projectBody(await read(path, signal), project);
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

    function identifier(value, pattern = ID) {
      if (typeof value !== "string" || !pattern.test(value)) throw new Error("Invalid work reference.");
      return value;
    }

    const ACTOR_KINDS = new Set(["writer", "captain", "owner", "server", "github", "prerequisite"]);

    // Only same-origin item paths or https links are followable; anything else is shown as text.
    function actorUrl(actor) {
      if (actor.kind === "prerequisite") {
        const path = typeof actor.url === "string" && /^\/operator\/items\/(.+)$/.exec(actor.url);
        return path && ITEM_ID.test(path[1]) ? actor.url : null;
      }
      return safeUrl(actor.url, { httpsOnly: true });
    }

    function nextStep(step) {
      if (!step || typeof step.summary !== "string" || typeof step.action !== "string" ||
          !ACTOR_KINDS.has(step.actor?.kind)) return null;
      const actor = step.actor;
      return {
        summary: step.summary, action: step.action,
        since: typeof step.since === "string" ? step.since : null,
        actor: {
          kind: actor.kind, name: typeof actor.name === "string" ? actor.name : "",
          url: actorUrl(actor),
          sessionLink: actor.session_link || null,
          captainId: typeof actor.captain_id === "string" ? actor.captain_id : null
        }
      };
    }

    function item(row) {
      const id = identifier(row.id);
      const itemId = identifier(row.item_id, ITEM_ID);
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
        deployment: row.deployment ? { state: row.deployment.state, check: row.deployment.check_name,
          commit: row.deployment.commit, recoveredBy: row.deployment.recovered_by } : null,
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
        itemCreatedAt: row.item_created_at,
        itemActiveStartedAt: row.item_active_started_at,
        activeStartedAt: row.active_started_at,
        stageStartedAt: row.stage_started_at,
        lastAdvancedAt: row.last_advanced_at,
        lastProgressAt: row.last_progress_at,
        waitSince: row.wait_since,
        waitReason: row.wait_reason,
        waitDependencies: (Array.isArray(row.dependencies) ? row.dependencies : [])
          .filter(dependency => typeof dependency?.item_id === "string" && ITEM_ID.test(dependency.item_id))
          .map(dependency => ({
            itemId: dependency.item_id, title: dependency.title, milestone: dependency.milestone,
            phrase: dependency.phrase, reason: dependency.reason,
            chain: (Array.isArray(dependency.chain) ? dependency.chain : [])
              .filter(link => typeof link?.item_id === "string" && ITEM_ID.test(link.item_id))
              .map(link => ({ itemId: link.item_id, title: link.title,
                prUrl: safeUrl(link.pr_url, { httpsOnly: true }) }))
          })),
        nextAction: row.next_action,
        nextStep: nextStep(row.next_step),
        dispatch: Number.isSafeInteger(row.dispatch?.position) && Number.isSafeInteger(row.dispatch?.of)
          ? { position: row.dispatch.position, of: row.dispatch.of } : null,
        pickup: row.pickup && typeof row.pickup.code === "string"
          ? { code: row.pickup.code, reason: row.pickup.reason, trigger: row.pickup.trigger } : null,
        resumeTrigger: row.resume_trigger,
        finalizationStalled: row.finalization_stalled === true,
        retryAt: epochMs(row.retry_at_ms),
        primaryPrUrl: safeUrl(row.primary_pr_url, { httpsOnly: true }),
        prState: row.outcome === "ready_for_check_in" && row.pr?.url !== row.primary_pr_url ? null : row.pr?.state,
        closedAt: row.closed_at,
        outcome: row.outcome,
        cancellation: row.cancellation,
        writer: row.writer ? {
          name: typeof row.writer.name === "string" ? row.writer.name : null,
          state: row.writer.state,
          runtime: row.writer.runtime,
          captainId: row.writer.captain_id,
          sessionLink: row.writer.session_link,
          lastProgressAt: row.writer.last_progress_at,
          progressNote: row.writer.progress_note
        } : null,
        handoff: row.handoff ? { captainId: row.handoff.destination_captain_id, at: row.handoff.handed_off_at } : null
      };
    }

    function captain(row) {
      return {
        id: row.id, state: row.state, live: row.live === true,
        runtime: row.runtime, machineName: row.machine_name, launchBlocker: row.launch_blocker,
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
        notifyOwner: row.notify_owner === true, source: row.source,
        sessionId: row.session_id
      };
    }

    function listQuery({ kind, closedView, cursor, limit }) {
      if (!["open", "awaiting", "closed"].includes(kind)) throw new Error("Invalid work list.");
      const params = query(limit, cursor);
      params.set("kind", kind === "awaiting" ? "closed" : kind);
      if (closedView) params.set("closed_view", closedView);
      for (const name of FILTERS) {
        const value = filters.get(name);
        if (value) params.set(name, value);
      }
      return params.toString();
    }

    const listPage = (result, limit) => ({
      items: pageRows(result.items, limit).map(item), nextCursor: nextCursor(result.next_cursor)
    });

    async function mergeWrite(path, body) {
      const response = await transport.write(path, { method: "POST", body: JSON.stringify(body) });
      if (response.ok) return response.json();
      const detail = (await response.json().catch(() => null))?.detail;
      throw new Error(typeof detail === "string" ? detail : "The server returned HTTP " + response.status + ".");
    }

    const source = {
      owner: signal => read("/v1/owner/status", signal),
      async overview({ signal }) {
        return projected("/v1/operator/overview", signal, result => {
          if (!["needs_you", "running", "queued", "blocked", "waiting_on_checks"].every(name =>
            Number.isSafeInteger(result.sections?.[name]) && result.sections[name] >= 0)) {
            throw new Error("The server returned invalid global queue counts.");
          }
          const pickup = result.captainless_pickup;
          if (pickup !== undefined && (!Number.isSafeInteger(pickup) || pickup < 0)) {
            throw new Error("The server returned an invalid Captain-less pickup count.");
          }
          return result;
        });
      },
      pickupLinks({ cursor, signal }) {
        return projected("/v1/operator/pickup-links?" + query(25, cursor), signal, result => ({
          flags: pageRows(result.flags, 25).map(flag), next: nextCursor(result.next_cursor)
        }));
      },
      async retryFinalization(item) {
        const path = "/operator/api/items/" + encodeURIComponent(item.itemId)
          + "/executions/" + encodeURIComponent(item.id) + "/retry-finalization";
        const response = await transport.write(path, {
          method: "POST", body: JSON.stringify({ expected_version: item.version })
        });
        if (!response.ok) throw new Error("Retry rejected (HTTP " + response.status + ").");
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
      async handoffItems(signal) {
        const rows = [];
        let cursor = null;
        do {
          const params = query(100, cursor);
          params.set("kind", "open");
          const page = await read(EXECUTIONS + "?" + params, signal);
          rows.push(...pageRows(page.items, 100).map(item));
          cursor = nextCursor(page.next_cursor);
        } while (cursor);
        return rows;
      },
      async handoff(payload, key) {
        const response = await transport.write("/v1/handoffs", {
          method: "POST", headers: { "Idempotency-Key": key }, body: payload
        });
        if (response.ok) return response.json();
        const error = new Error("The server returned HTTP " + response.status + ".");
        if ([400, 401, 403, 404, 409, 422].includes(response.status)) {
          const { detail } = await response.json();
          error.rejected = true;
          error.message = Array.isArray(detail) ? detail.map(issue => issue.msg).join(" ") : String(detail);
        }
        throw error;
      },
      // Only an authenticated owner may allow a merge; a local board without a token cannot.
      ...(token || options?.session ? {
        mergeAuthorizations: signal => read("/v1/merge-authorizations", signal),
        authorizeMerge: scope => mergeWrite("/v1/merge-authorizations", scope),
        withdrawMerge: id => mergeWrite("/v1/merge-authorizations/withdraw", { id })
      } : {}),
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
      async list(options) {
        return projected(EXECUTIONS + "?" + listQuery(options), options.signal,
          result => listPage(result, options.limit));
      },
      listBatch(options, signal) {
        return transport.executionPages(options.map(entry => ({ kind: entry.kind, query: listQuery(entry) })), signal)
          .map((result, index) => result.then(body => projectBody(body, page => listPage(page, options[index].limit))));
      },
      async currentItem(id, signal) {
        return projected("/v1/operator/items/" + identifier(id, ITEM_ID), signal, result => item(result.item));
      },
      async detail({ id, cursor, limit, signal }) {
        const params = query(limit, cursor);
        return projected(EXECUTIONS + "/" + identifier(id) + "/timeline?" + params, signal, page => ({
          item: item(page.item),
          usage: page.usage,
          previousExecutionId: page.previous_execution_id ? identifier(page.previous_execution_id) : null,
          nextExecutionId: page.next_execution_id ? identifier(page.next_execution_id) : null,
          attempt: page.attempt,
          question: page.question ? {
            prompt: page.question.prompt,
            options: Array.isArray(page.question.options) ? page.question.options : [],
            proposedDefault: page.question.proposed_default
          } : null,
          dependencies: pageRows(page.prerequisites ?? [], 100).map(dependency => ({
            itemId: identifier(dependency.item_id, ITEM_ID),
            title: dependency.title || dependency.item_id,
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
        const path = "/v1/items/" + identifier(itemId, ITEM_ID) + "/executions/" + identifier(id) + "/report";
        return read(path, signal, "text/plain");
      },
      async captains({ signal }) {
        return projected("/v1/captains?limit=25&view=summary", signal, page => ({
          captains: pageRows(page.captains, 25).map(captain), nextCursor: null
        }));
      },
      async flags({ signal }) {
        return projected("/v1/flags", signal, page => ({
          flags: Array.isArray(page.flags) ? page.flags.map(flag) : [], nextCursor: null,
          subjects: Object.fromEntries(Object.entries(page.subjects || {}).map(([id, subject]) => [id, {
            title: subject.title, repo: subject.repository_id, prUrl: safeUrl(subject.pr_url, { httpsOnly: true })
          }]))
        }));
      }
    };
    return source;
  }

  const form = document.querySelector("#operator-connect");
  const input = document.querySelector("#operator-token");
  const remember = document.querySelector("#operator-remember");
  const remembered = window.PhalanxOperatorHttp.credentials();
  const connect = form.querySelector("button");
  const disconnect = document.querySelector("#operator-disconnect");
  const account = document.querySelector("#operator-account");
  const accountHome = account.parentElement;
  const accountLabel = document.querySelector("#operator-account-label");
  const accountName = document.querySelector("#operator-account-name");
  const accountRole = document.querySelector("#operator-account-role");
  const roleNames = { owner: "Owner", viewer: "Viewer (read-only)" };
  const roleName = role => roleNames[role] || (typeof role === "string" && role ? role : "unknown");
  const google = document.querySelector("#operator-google");
  const status = document.querySelector("#operator-session-status");
  const board = document.querySelector("#operator-board");
  const dialog = document.querySelector("#operator-report");
  const reportStatus = document.querySelector("#operator-report-status");
  const reportContent = document.querySelector("#operator-report-content");
  const endpoint = window.PhalanxOperatorHelpers.endpoint(location.href);
  const endpointNode = document.querySelector("#operator-endpoint");
  endpointNode.textContent = (endpoint.kind ? endpoint.kind + " · " : "") + endpoint.origin;
  endpointNode.title = "Scribe endpoint";
  let unmount;
  let current;
  let googleSession = false;
  let clearCreate;
  let clearHandoff;
  let clearSettings;
  let reportRead;

  function settingsPanel({ panel, form, refresh, status, fields, noun, announceLoad = true,
    saving, saved, read, request, write, display }) {
    const submit = form.querySelector('button[type="submit"]');
    const listening = new AbortController();
    let busy = false, generation = 0;
    const enable = ready => { for (const control of [...fields, submit]) control.disabled = !ready; };
    async function run(action, task, prefix, failure) {
      const current = ++generation;
      enable(false);
      if (action) status.textContent = action + "...";
      try {
        const value = await task();
        if (generation !== current) return;
        if (status.textContent) status.textContent = "";
        enable(display(value) !== false);
        if (prefix) status.textContent = prefix + (status.textContent && " " + status.textContent);
      } catch (error) {
        if (generation === current) status.textContent = failure(error.message);
      }
    }
    const load = () => busy || run(announceLoad ? "Loading " + noun : "", () => read(readSignal()), "",
      message => "Could not load " + noun + ". " + message);
    async function save(event) {
      event.preventDefault();
      if (busy || submit.disabled) return;
      const input = request();
      if (input === undefined) return;
      busy = refresh.disabled = true;
      await run("Saving " + saving, () => write(input), saved,
        message => "Could not confirm the save. " + message + " Refresh " + noun + " before retrying.");
      busy = refresh.disabled = false;
    }
    const toggle = () => { if (panel.open) load(); };
    panel.addEventListener("toggle", toggle, { signal: listening.signal });
    refresh.addEventListener("click", load, { signal: listening.signal });
    form.addEventListener("submit", save, { signal: listening.signal });
    if (panel.open) load();
    return () => {
      generation++;
      enable(false);
      status.textContent = "";
      listening.abort();
    };
  }

  function updateList(list, rows) {
    rows.forEach((text, index) => {
      const row = list.children[index];
      if (!row) list.append(h("li", { text }));
      else if (row.textContent !== text) row.textContent = text;
    });
    while (list.children.length > rows.length) list.lastElementChild.remove();
  }

  // Standing and per-PR permissions for the host to merge, each with who granted it.
  function hostMerges(source, panel) {
    const box = document.querySelector("#operator-merges");
    if (!source.authorizeMerge) return undefined;
    const list = document.querySelector("#operator-merge-list");
    const scopeForm = document.querySelector("#operator-merge-form");
    const scope = document.querySelector("#operator-merge-scope");
    const subject = document.querySelector("#operator-merge-subject");
    const message = document.querySelector("#operator-merge-status");
    const listening = new AbortController();
    const names = { pull_request: "PR", repository: "Repository", runtime: "Runtime" };
    async function load() {
      try {
        const { authorizations } = await source.mergeAuthorizations(readSignal(listening.signal));
        const active = authorizations.filter(row => !row.withdrawn_at);
        list.replaceChildren(...(active.length ? active.map(row => {
          const text = names[row.scope] + " " + row.subject;
          const button = h("button", { type: "button", text: "Withdraw", "aria-label": "Withdraw " + text });
          button.addEventListener("click", () => run(button, () => source.withdrawMerge(row.id), "Withdrawn: " + text));
          return h("li", {}, text + " · allowed by " + row.granted_by + " on " + row.granted_at.slice(0, 10) + " ", button);
        }) : [h("li", { text: "Nothing is allowed. The host merges no PRs." })]));
      } catch (error) {
        if (!listening.signal.aborted) message.textContent = "Could not load host merges. " + error.message;
      }
    }
    async function run(button, task, done) {
      button.disabled = true;
      message.textContent = "Saving...";
      try {
        await task();
        message.textContent = done + ".";
      } catch (error) {
        message.textContent = "Could not confirm the change. " + error.message;
      }
      button.disabled = false;
      await load();
    }
    box.hidden = false;
    panel.addEventListener("toggle", () => { if (panel.open) load(); }, { signal: listening.signal });
    scopeForm.addEventListener("submit", event => {
      event.preventDefault();
      const value = subject.value.trim();
      if (!value) return;
      run(scopeForm.querySelector("button"), async () => {
        await source.authorizeMerge({ [scope.value]: value });
        subject.value = "";
      }, "Allowed: " + value);
    }, { signal: listening.signal });
    if (panel.open) load();
    return () => {
      listening.abort();
      box.hidden = true;
      list.replaceChildren();
      subject.value = message.textContent = "";
    };
  }

  function settings(source) {
    const panel = document.querySelector("#operator-settings");
    const home = panel.parentElement;
    const maximum = document.querySelector("#operator-max-writers");
    const building = document.querySelector("#operator-max-building-writers");
    const capacity = document.querySelector("#operator-capacity");
    const capacityPlaceholder = capacity.firstElementChild.textContent;
    const quota = document.querySelector("#operator-quota");
    const capacityStatus = document.querySelector("#operator-settings-status");
    const cadence = document.querySelector("#operator-scout-cadence");
    const scoutStatus = document.querySelector("#operator-scout-status");
    const supported = [15, 30, 60, 180, 360, 720, 1440];
    let scout;
    panel.hidden = false;
    const panels = [settingsPanel({
      panel, status: capacityStatus, fields: [maximum, building],
      form: document.querySelector("#operator-settings-form"),
      refresh: document.querySelector("#operator-settings-refresh"),
      noun: "capacity", announceLoad: false, saving: "concurrency", saved: "Concurrency saved.",
      read: signal => source.capacity(signal),
      write: ([buildValue, value]) => source.saveCapacity(buildValue, value),
      request() {
        const limits = [Number(building.value), Number(maximum.value)];
        if (limits.every(limit => Number.isSafeInteger(limit) && limit >= 1 && limit <= 2147483647) &&
            limits[0] <= limits[1]) return limits;
        capacityStatus.textContent = "Enter whole numbers from 1 to 2147483647, with Building no greater than Total.";
        building.focus();
      },
      display(value) {
        const pauses = (value.paused_scopes || []).map(scope =>
          scope.runtime + (scope.account ? " (" + scope.account + ")" : ""));
        const rows = [
          "Building " + value.building_writers + "/" + value.max_building_writers,
          ...(value.building_reservations || []).map(({ writer_id, age_seconds, slots }) =>
            `Building reserved: ${writer_id}, ${slots} ${slots === 1 ? "slot" : "slots"}, requested ${relativeAge(-age_seconds * 1000, "elapsed")}`),
          "Delivering " + value.delivering_writers,
          "Total " + value.active_writers + "/" + value.max_writers,
          value.paused ? "Global dispatch: paused" : "Global dispatch: not paused",
          "Paused scopes: " + (pauses.length ? pauses.join(", ") : "none")
        ];
        updateList(capacity, rows);
        updateList(quota, quotaRows(value));
        maximum.value = maximum.defaultValue = String(value.max_writers);
        building.value = building.defaultValue = String(value.max_building_writers);
      }
    }), settingsPanel({
      panel, status: scoutStatus, fields: [cadence],
      form: document.querySelector("#operator-scout-form"),
      refresh: document.querySelector("#operator-scout-refresh"),
      noun: "scout settings", saving: "scout frequency", saved: "Scout frequency saved.",
      read: signal => source.scoutSettings(signal),
      write: value => source.saveScoutSettings(scout, value),
      request() {
        const value = Number(cadence.value);
        if (supported.includes(value)) return value;
        scoutStatus.textContent = "Choose a supported scout frequency.";
        cadence.focus();
      },
      display(value) {
        scout = value.settings;
        if (!supported.includes(scout.cadence_minutes) || !Number.isSafeInteger(scout.revision)) {
          throw new Error("The server returned invalid scout settings.");
        }
        for (const option of cadence.options) option.defaultSelected = option.value === String(scout.cadence_minutes);
        cadence.value = String(scout.cadence_minutes);
        const configured = typeof scout.author_login === "string" &&
          Number.isSafeInteger(scout.author_id) && scout.author_id > 0 &&
          (scout.repositories === null || scout.repositories?.length > 0);
        scoutStatus.textContent = configured
          ? window.PhalanxOperatorHelpers.scoutTiming(value)
          : "Configure the scout author identity through the owner API before saving frequency.";
        return configured;
      }
    })];
    const clearMerges = hostMerges(source, panel);
    source.concurrencyControl = panel;
    return () => {
      clearMerges?.();
      for (const clear of panels) clear();
      panel.hidden = true;
      updateList(capacity, [capacityPlaceholder]);
      updateList(quota, []);
      maximum.value = "";
      building.value = "";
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
    let edited = false;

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
        edited = false;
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
    const markEdited = () => { edited = true; };
    close.addEventListener("click", closeModal);
    modal.addEventListener("close", onClose);
    form.addEventListener("submit", onSubmit);
    form.addEventListener("change", markEdited);
    source.openNewItem = open;
    source.hasCreateDraft = () => edited || Boolean(pending);
    return () => {
      disposed = true;
      generation++;
      modal.close();
      pending = null;
      form.reset();
      close.removeEventListener("click", closeModal);
      modal.removeEventListener("close", onClose);
      form.removeEventListener("submit", onSubmit);
      form.removeEventListener("change", markEdited);
    };
  }

  // The owner hands one item, several items or a whole shift to another live Captain.
  function handoff(source) {
    const { short } = window.PhalanxOperatorFormat;
    const modal = document.querySelector("#operator-handoff");
    const form = document.querySelector("#operator-handoff-form");
    const fields = document.querySelector("#operator-handoff-fields");
    const submit = document.querySelector("#operator-handoff-submit");
    const status = document.querySelector("#operator-handoff-status");
    const items = document.querySelector("#handoff-items");
    const { destination, shift, reason } = form.elements;
    const listening = new AbortController();
    const on = (node, type, run) => node.addEventListener(type, run, { signal: listening.signal });
    let subject, pending, trigger, finished, generation = 0;

    // As in the server's whole-shift handoff: the open writer's Captain, else the one the owner handed
    // the item to. An ended writer leaves the item with nobody.
    const coordinator = row => (row.writer && row.writer.state !== "ended" ? row.writer : row.handoff)?.captainId;

    async function open(button, chosen, done) {
      const current = ++generation;
      // An unknown outcome keeps its exact request, so reopening can only retry it.
      if (!pending) subject = chosen;
      trigger = button;
      finished = done;
      modal.showModal();
      if (pending) return;
      form.hidden = true;
      status.textContent = "Loading Captains and open items...";
      try {
        const [{ captains }, rows] = await Promise.all([
          source.captains({ signal: readSignal() }), source.handoffItems(readSignal())]);
        if (generation !== current || !modal.open) return;
        const from = subject.captain?.id ?? coordinator(subject.item);
        const live = captains.filter(row => row.live && row.state === "active" && row.id !== from);
        destination.replaceChildren(...live.map(row => h("option", { value: row.id,
          text: [short(row.id), row.runtime || "unknown runtime", row.machineName].filter(Boolean).join(" · ") })));
        const listed = subject.captain ? rows.filter(row => coordinator(row) === from)
          : rows.sort((a, b) => Number(b.itemId === subject.item.itemId) - Number(a.itemId === subject.item.itemId));
        items.replaceChildren(h("legend", { text: "Items" }), ...listed.map(row => {
          const box = h("input", { type: "checkbox", name: "item", value: row.itemId });
          box.checked = row.itemId === subject.item?.itemId;
          return h("label", {}, box, " " + row.title);
        }));
        document.querySelector("#handoff-shift-label").hidden = !subject.captain;
        shift.checked = Boolean(subject.captain);
        items.disabled = shift.checked;
        reason.value = "";
        form.hidden = !live.length;
        fields.disabled = submit.disabled = false;
        submit.textContent = "Hand off";
        status.textContent = live.length ? "" : "No other live Captain. Start one on any runtime, then try again.";
        if (live.length) destination.focus({ preventScroll: true });
      } catch (error) {
        if (generation === current) status.textContent = "Could not load handoff options. " + error.message;
      }
    }

    function report(receipt) {
      const titles = new Map([...items.querySelectorAll("input")].map(box => [box.value, box.parentElement.textContent.trim()]));
      status.replaceChildren(h("p", { text: "Handed " + receipt.items.length + " item(s) to Captain " +
        short(receipt.destination_captain_id) + ". It picks them up on its next wake." }),
      ...receipt.items.filter(row => row.limits.length).map(row => h("div", {},
        h("strong", { text: titles.get(row.item_id) || row.item_id }),
        h("ul", {}, row.limits.map(text => h("li", { text }))))));
    }

    on(form, "submit", async event => {
      event.preventDefault();
      if (submit.disabled) return;
      if (!pending) {
        const payload = { destination_captain_id: destination.value };
        if (subject.captain && shift.checked) payload.source_captain_id = subject.captain.id;
        else payload.item_ids = [...items.querySelectorAll("input:checked")].map(box => box.value);
        if (payload.item_ids?.length === 0) {
          status.textContent = "Choose at least one item.";
          return;
        }
        if (reason.value.trim()) payload.reason = reason.value.trim();
        pending = { payload: JSON.stringify(payload), key: crypto.randomUUID() };
      }
      fields.disabled = submit.disabled = true;
      status.textContent = "Handing off...";
      try {
        const receipt = await source.handoff(pending.payload, pending.key);
        if (listening.signal.aborted) return;
        pending = null;
        form.hidden = true;
        report(receipt);
        finished?.();
      } catch (error) {
        if (listening.signal.aborted) return;
        if (error.rejected) {
          pending = null;
          fields.disabled = false;
          status.textContent = "Nothing was handed off. " + error.message;
        } else {
          submit.textContent = "Retry handoff";
          status.textContent = "The outcome is unknown. Retry to safely send the same request.";
        }
        submit.disabled = false;
      }
    });
    on(shift, "change", () => { items.disabled = shift.checked; });
    on(document.querySelector("#operator-handoff-close"), "click", () => modal.close());
    on(modal, "close", () => {
      if (modal.open || !trigger) return;
      // The board rebuilds its rows while the dialog is open.
      const current = trigger.isConnected ? trigger
        : document.querySelector('[data-focus="' + CSS.escape(trigger.dataset.focus) + '"]');
      current?.focus({ preventScroll: true });
    });
    source.openHandoff = open;
    source.hasPendingHandoff = () => Boolean(pending);
    return () => {
      generation++;
      listening.abort();
      if (modal.open) modal.close();
      form.hidden = true;
      status.textContent = "";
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
    current = source;
    source.openReport = output => openReport(source, output);
    // Viewers get a read-only board without intake or settings.
    clearCreate = source.readOnly ? undefined : newItem(source);
    clearHandoff = source.handoff ? handoff(source) : undefined;
    clearSettings = source.readOnly ? undefined : settings(source);
    const cursorName = kind => page === "home" ? (kind === "closed" ? "recent" : kind) + "_cursor" : "cursor";
    unmount = window.PhalanxOperatorBoard.mount(board, source, {
      page,
      endpoint,
      itemId: route?.[1] === "items" ? route[2] : null,
      executionId: route?.[1] === "executions" ? route[2] : null,
      filters: Object.fromEntries(filters),
      cursors: Object.fromEntries(["open", "awaiting", "closed"].map(kind => [kind,
        page === "home" || (page === "queue" ? kind === "open" : kind === "closed") ? filters.get(cursorName(kind)) : null])),
      pageChanged(kind, cursor) {
        const url = new URL(location.href);
        if (cursor) url.searchParams.set(cursorName(kind), cursor);
        else url.searchParams.delete(cursorName(kind));
        history.replaceState(history.state, "", url);
      }
    });
    form.hidden = true;
    board.hidden = false;
    status.textContent = "";
    const heading = board.querySelector("h1");
    heading.tabIndex = -1;
    heading.focus();
  }

  function end(message) {
    current = undefined;
    if (dialog.open) dialog.close();
    clearReport();
    clearCreate?.();
    clearHandoff?.();
    clearSettings?.();
    unmount?.();
    unmount = undefined;
    board.hidden = true;
    account.open = false;
    account.hidden = true;
    accountHome.append(account);
    form.hidden = false;
    status.textContent = message;
    input.focus();
  }

  // A 401 for an access token forgets it if remembered and returns to the connect form.
  function tokenClient(token) {
    const source = client(token, {
      rejected() {
        if (remembered.load() === token) remembered.forget();
        if (current === source) end("The server rejected the access token. Enter a current token.");
      }
    });
    return source;
  }

  async function signIn(token) {
    const source = tokenClient(token);
    let access;
    try {
      access = await source.owner(readSignal());
    } catch (error) {
      // /v1/owner/status has no origin policy, so a 403 here means the token's role cannot operate Scribe.
      if (error.message === "The server rejected the access token." && remembered.load() === token) {
        remembered.forget();
      }
      throw error;
    }
    if (access.role !== "owner") {
      if (remembered.load() === token) remembered.forget();
      throw new Error("This token's role (" + roleName(access.role) + ") cannot operate Scribe.");
    }
    return { source, role: access.role };
  }

  // identity: { email?, role } from the verified owner status or Google session.
  function connected(source, { email, role }) {
    accountLabel.textContent = !email ? "Signed in with"
      : source.readOnly ? "Viewing read-only with Google as" : "Signed in with Google as";
    accountName.textContent = email || "Access token";
    accountRole.textContent = "Role: " + roleName(role);
    account.hidden = false;
    source.accountControl = account;
    show(source);
  }

  function signInErrorDetail(message) {
    return /[.!?]$/.test(message) ? message : message + ".";
  }

  form.addEventListener("submit", async event => {
    event.preventDefault();
    if (connect.disabled) return;
    const token = input.value.trim();
    input.value = "";
    if (!window.PhalanxOperatorHttp.validToken(token)) {
      status.textContent = "Enter a valid Phalanx access token.";
      input.focus();
      return;
    }
    const keep = remember.checked;
    connect.disabled = true;
    input.disabled = true;
    remember.disabled = true;
    status.textContent = "Checking access…";
    try {
      const identity = await signIn(token);
      const saved = keep ? remembered.save(token) : (remembered.forget(), true);
      connected(identity.source, identity);
      if (!saved) status.textContent = "Connected, but this browser could not remember the token.";
    } catch (error) {
      status.textContent = "Could not verify access: " + signInErrorDetail(error.message) +
        " Check the token and server, then try again.";
    } finally {
      connect.disabled = false;
      input.disabled = false;
      remember.disabled = false;
      if (!form.hidden) input.focus();
    }
  });

  const signInOutcomes = {
    refused: "That Google account is not allowed to operate this Phalanx server.",
    failed: "Google sign-in failed. Try again, or connect with an access token.",
    expired: "The Google sign-in expired or came from another browser. Try again.",
    cancelled: "Google sign-in was cancelled."
  };

  // A Google browser session is an HttpOnly cookie; /operator/auth/session reports it.
  async function googleSignIn() {
    const outcome = new URL(location.href).searchParams.get("signin");
    if (outcome !== null) {
      const url = new URL(location.href);
      url.searchParams.delete("signin");
      history.replaceState(null, "", url);
    }
    let state = { google: false, email: null };
    try {
      const response = await fetch("/operator/auth/session", {
        redirect: "error", cache: "no-store", credentials: "same-origin", signal: readSignal(),
        headers: { Accept: "application/json" }
      });
      if (response.ok) state = await response.json();
    } catch { /* Older servers or network errors fall back to the token form. */ }
    google.hidden = state.google !== true;
    const note = Object.hasOwn(signInOutcomes, outcome) ? signInOutcomes[outcome] : "";
    if (typeof state.email !== "string") return { note };
    const source = client(null, {
      session: true,
      rejected() {
        googleSession = false;
        if (current === source) end("Your Google session ended. Sign in again.");
      }
    });
    try {
      if (state.role === "viewer") {
        // Viewers have no owner status; confirm board read access instead.
        await source.boardAccess(readSignal());
        googleSession = true;
        return { source: window.PhalanxOperatorHelpers.readOnly(source), email: state.email, role: "viewer" };
      }
      const access = await source.owner(readSignal());
      if (access.role === "owner") {
        googleSession = true;
        return { source, email: state.email, role: access.role };
      }
    } catch { /* Fall through to the token form. */ }
    return { note: "Could not verify the Google session. Sign in again." };
  }

  (async () => {
    const session = await googleSignIn();
    if (session.source) {
      connected(session.source, session);
      return;
    }
    const saved = remembered.load();
    let note = session.note;
    if (saved) {
      status.textContent = "Connecting with the access token remembered on this device…";
      try {
        const identity = await signIn(saved);
        connected(identity.source, identity);
        return;
      } catch (error) {
        if (remembered.load() === saved) {
          // Not a rejection: keep the token so a later refresh can retry.
          form.hidden = false;
          remember.checked = true;
          status.textContent = "Could not verify the remembered access token: " + signInErrorDetail(error.message) +
            " Refresh to retry, or sign in again.";
          input.focus();
          return;
        }
        note = "The server rejected the remembered access token. Enter a current token.";
      }
    }
    // A local board opens without a token; otherwise the server returns 401 and the form appears.
    const source = client(null);
    // A tokenless local board cannot prove that the owner is asking.
    delete source.handoff;
    try {
      await source.boardAccess(readSignal());
      show(source);
    } catch (error) {
      form.hidden = false;
      status.textContent = error.message === "The server requires sign-in."
        ? note : "Could not load the board without a token: " + error.message;
      input.focus();
    }
  })();

  disconnect.addEventListener("click", async () => {
    if (googleSession) {
      googleSession = false;
      let signedOut = false;
      try {
        const response = await fetch("/operator/auth/signout", {
          method: "POST", redirect: "error", cache: "no-store", credentials: "same-origin", signal: readSignal()
        });
        signedOut = response.ok;
      } catch { /* Reported below. */ }
      end(signedOut ? "Signed out of Google." : "Could not end the Google session on the server. Refresh to retry sign-out.");
      return;
    }
    end(remembered.forget() ? "Signed out. This device no longer remembers the access token." : "Signed out.");
  });
})();
