(() => {
  "use strict";

  const { h, safeUrl } = window.PhalanxOperatorHelpers;
  const { label, short, firstLine, epoch, stamp, ago, closedTiming, sessionTarget, sessionNode,
    prNumber, outcomeKey, legacySupersedingItem, shortfall, tone, runtimeIcon, glyph, flagGlyph, captainEnvironment,
    captainHelmet, machineMarker, localTime, flagKind, flagName, flagActor } = window.PhalanxOperatorFormat;

  // Flags keyed by execution so rows can carry them as chips.
  function flagIndex(flags) {
    const index = new Map();
    for (const flag of flags) {
      const key = flag.executionId || flag.itemId;
      if (!key) continue;
      if (!index.has(key)) index.set(key, []);
      index.get(key).push(flag);
    }
    return index;
  }

  function flagsFor(index, item) {
    return [...(index.get(item.id) || []), ...(item.itemId ? index.get(item.itemId) || [] : [])];
  }

  function rowReason(item, flags) {
    return firstLine(item.nextStep?.summary) || firstLine(item.waitReason) ||
      firstLine(item.nextAction) || firstLine(item.writer?.progressNote) || firstLine(flags[0]?.reason) ||
      firstLine(item.resumeTrigger) || label(item.status);
  }

  // Dependency waits name each prerequisite by title, linked to its item page, when the shown
  // reason is exactly the readable sentence built from those prerequisites.
  function reasonCell(item, flags) {
    const text = rowReason(item, flags);
    const className = "reason" + (item.status === "queued" || item.status === "waiting_for_external" || item.waitReason
      ? " reason-summary" : "");
    const dependencies = item.waitDependencies || [];
    if (!dependencies.length || text !==
      "Waiting for " + dependencies.map(dependency => dependency.title + " " + dependency.phrase).join("; ")) {
      return h("span", { class: className, title: text, text });
    }
    const detail = dependencies.map(dependency => dependency.title + " (item " + dependency.itemId + ") · " +
      label(dependency.milestone || "milestone") + " · " + dependency.reason);
    return h("span", { class: className, title: "Waiting for:\n" + detail.join("\n") },
      h("span", { class: "reason-label", text }),
      h("span", { class: "reason-links" }, "Waiting for ", dependencies.flatMap((dependency, i) => [i ? "; " : "",
        h("a", { class: "dependency", href: "/operator/items/" + encodeURIComponent(dependency.itemId),
          "data-focus": "dependency:" + item.id + ":" + i, text: dependency.title }),
        " " + dependency.phrase])));
  }

  function writerCell(item) {
    const writer = item.writer;
    if (!writer) return h("span", { class: "writer faint", text: "no writer" });
    const target = sessionTarget(writer);
    const text = (writer.state === "launching" ? "unconfirmed" :
      writer.state === "ended" ? "session" : label(writer.state)) +
      (target.url ? "" : " · " + target.reason);
    const attrs = { class: "writer w-" + (writer.state || "unknown"),
      title: "Writer " + label(writer.state) + " · " + (writer.runtime || "runtime unknown") +
        (writer.captainId ? " · Captain " + short(writer.captainId) : "") };
    return sessionNode(writer, { ...attrs, "aria-label": "Writer session for " + item.title,
      "data-focus": "writer:" + item.id }, text);
  }

  // The stored final report, when present, opens from its own control.
  function reportLink(item, recordReport) {
    if (item.output?.kind !== "report") return null;
    const cancelled = outcomeKey(item) === "cancelled";
    const text = cancelled ? "why" : "report";
    const name = cancelled ? "Cancellation report for " + item.title
      : outcomeKey(item) === "failed" ? "Failure report for " + item.title : null;
    if (recordReport) {
      const button = h("button", { type: "button", class: "link", text,
        "aria-label": name, "data-report": item.id, "data-focus": "report:" + item.id });
      recordReport(button, item.output);
      return button;
    }
    const report = safeUrl(item.output.url);
    return report ? h("a", { href: report, text, "aria-label": name,
      "data-focus": "report:" + item.id }) : null;
  }

  function prLink(item) {
    const url = safeUrl(item.primaryPrUrl || (item.output?.kind === "pr" ? item.output.url : null));
    return url ? h("a", { href: url, text: prNumber(url),
      title: item.prState ? "GitHub PR " + item.prState : null, "data-focus": "pr:" + item.id }) : null;
  }

  // A stored report and the PR are separate links: a partial PR never hides the report.
  function prCell(item, recordReport) {
    const report = reportLink(item, recordReport);
    const pr = prLink(item);
    if (report && pr) return h("span", { class: "pr outputs" }, report, " ", pr);
    const only = report || pr;
    if (only) {
      only.classList.add("pr");
      return only;
    }
    return h("span", { class: "pr faint", text: "—" });
  }

  function chips(flags) {
    return flags.map(flag => h("span", { class: "chip " +
      (flag.kind === "deployed" ? "c-good" : flag.notifyOwner ? "c-attn" :
        flag.kind === "queue_backlogged" ? "c-info" : "c-warn"),
      title: flag.reason + " · " + flag.recovery }, flagGlyph(flag.notifyOwner, flag.kind === "queue_backlogged"), " ",
      h("span", { text: flagName(flag) })));
  }

  function captainReference(id, captains) {
    const captain = captains.find(row => row.id === id);
    const word = captain?.live ? "live" : captain?.stale ? "stale" : captain?.state === "ended" ? "ended" : "status unavailable";
    return h("span", { class: "captain-ref" + (word === "ended" ? " captain-ended" : "") },
      captainHelmet(id, captain),
      sessionNode(captain, { "aria-label": "Open Captain " + short(id) },
        " Captain " + short(id) + " · " + word),
      !sessionTarget(captain).url && h("span", { class: "faint", text: " · session unavailable" }));
  }

  function itemCaptain(item, captains, detailed = false) {
    const id = item.writer?.state === "ended" && !item.outcome ? null : item.writer?.captainId;
    if (!id) return h("span", { class: "item-captain sr-only", title: "Captain unassigned",
      text: "Captain unassigned" });
    if (detailed) return captainReference(id, captains);
    const captain = captains.find(row => row.id === id);
    const helmet = captainHelmet(id, captain, "item-captain:" + item.id);
    if (!sessionTarget(captain).url) {
      // The row shows no Captain ID, so a helmet without a link still takes focus to reveal it.
      helmet.tabIndex = 0;
      helmet.setAttribute("role", "link");
    }
    return h("span", { class: "item-captain", title: id }, helmet,
      runtimeIcon(captain?.runtime || item.writer?.runtime));
  }

  function needsLabel(item, flags) {
    if (item.status === "waiting_for_input") return "Review and reply";
    if (item.finalizationStalled) return "Review stalled finalization";
    if (item.status === "failed") return "Review failure";
    if (flags.some(flag => flag.kind === "host_merge_authorization")) return "Allow host merge";
    return "Review alert";
  }

  function itemRow(item, kind, flags, now, { expanded, changedAt, captains, recordReport }) {
    const awaiting = kind === "awaiting";
    const closed = kind === "closed" || awaiting;
    const needsAction = kind === "needs" && !expanded;
    const queueSummary = kind === "open" && !expanded;
    const outcome = outcomeKey(item);
    const cancelled = closed && outcome === "cancelled";
    const itemTone = tone(item);
    const title = h("button", { type: "button", class: "title", "data-item": item.id, "data-focus": "item:" + item.id,
      "aria-expanded": String(expanded), "aria-controls": "detail-" + item.id, title: item.title, text: item.title });
    const stateText = closed ? label(outcome) : label(item.status);
    const prStatus = outcome === "ready_for_check_in" && item.prState !== "open" ? ({
      closed: "PR closed unmerged", merged: "Merge not verified"
    }[item.prState] ?? "PR state unknown") : null;
    const timingLabel = awaiting ? "handed off" : "closed";
    const cancellation = cancelled ? item.cancellation : null;
    const superseded = cancellation?.reason_category === "superseded" || legacySupersedingItem(cancellation);
    const cancellationSummary = superseded ? "Superseded" : firstLine(cancellation?.reason);
    const wanted = closed ? shortfall(item) : "";
    const actionId = "action-" + item.id;
    if (needsAction) title.setAttribute("aria-describedby", actionId);
    const reason = !closed && !needsAction && reasonCell(item, flags);
    const cells = needsAction ? [h("span", { class: "owner-action", id: actionId, text: needsLabel(item, flags) })] : closed ? [
      h("span", { class: "stage", title: prStatus ? stateText : null, text: cancellationSummary ? "" : prStatus || stateText }),
      h("span", { class: "age" }, h("span", { class: "closed-prefix", text: timingLabel + " " }),
        ago(item.closedAt, now, { "aria-label": awaiting ? "Handed off" : "Closed" })),
      prCell(item, recordReport),
      closedTiming(item),
      h("span", { class: cancellationSummary ? "reason reason-summary" : "reason faint",
        title: cancellation?.reason || cancellationSummary || wanted || null, text: cancellationSummary || wanted })
    ] : [
      h("span", { class: "stage", title: "Stage " + label(item.stage) + " · " + label(item.status),
        text: label(item.stage) + (item.publicationMode === "draft" ? " · draft only" : "") }),
      h("span", { class: "age" }, item.activeStartedAt ? "active " : "queued ",
        ago(item.activeStartedAt || item.createdAt, now,
          { "aria-label": item.activeStartedAt ? "Active since" : "Queued since" })),
      prCell(item, recordReport),
      writerCell(item),
      queueSummary ? h("span", { class: "row-notes" },
        reason, flags.length ? h("span", { class: "row-flags" }, chips(flags)) : null) : reason
    ];
    const line = h("div", { class: "line" + (needsAction ? " needs-line" : queueSummary ? " queue-line" : "") },
      glyph(itemTone, stateText),
      h("span", { class: "name" }, !needsAction && itemCaptain(item, captains), title,
        !needsAction && !queueSummary && chips(flags)),
      !needsAction && h("span", { class: "repo", title: item.repo, text: item.repo }),
      cells);
    const row = h("li", { class: "row t-" + itemTone + (cancelled ? " cancelled" : "") + (expanded ? " open" : "") +
      (changedAt != null ? " changed" : ""), "data-id": item.id }, line);
    // A rebuilt row resumes its change highlight instead of restarting it.
    if (changedAt != null) row.style.setProperty("--since", changedAt - now + "ms");
    return row;
  }

  function closedRows(rows, expandedCancellations, renderRow) {
    const reason = item => outcomeKey(item) === "cancelled" && item.cancellation?.reason_category === "superseded"
      ? item.cancellation.group_reason || item.cancellation.reason : null;
    const rendered = [];
    for (let start = 0; start < rows.length;) {
      const why = reason(rows[start]);
      let end = start + 1;
      while (why && end < rows.length && reason(rows[end]) === why) end++;
      if (end === start + 1) {
        rendered.push(renderRow(rows[start], true));
      } else {
        const id = rows[start].id;
        const group = rows.slice(start, end);
        const open = expandedCancellations.has(id);
        const details = h("details", { class: "cancel-group", "data-group": id },
          h("summary", { title: why, "data-focus": "cancels:" + id },
            group.length + " superseded items \u00b7 " + firstLine(why)),
          list(group.map(item => renderRow(item, open)), "", "items closed"));
        details.open = open;
        rendered.push(h("li", { class: "cancel-group-row" }, details));
      }
      start = end;
    }
    return rendered;
  }

  function pager(kind, target, name) {
    const nav = h("nav", { class: "pager", "aria-label": name + " pages" });
    if (target.cursors[0] !== null) {
      const first = h("button", { type: "button", class: "ghost", text: "First page",
        "data-focus": "first:" + kind, "data-page": kind, "data-direction": "first" });
      nav.append(first);
    }
    if (target.cursors.length > 1) {
      const newer = h("button", { type: "button", class: "ghost", "data-focus": "newer:" + kind,
        "aria-label": "Previous " + name + " page", text: "‹ Newer",
        "data-page": kind, "data-direction": "newer" });
      nav.append(newer);
    }
    if (target.cursors.length > 1 || target.next) nav.append(h("span", { class: "faint", text: "page " + target.cursors.length }));
    if (target.next) {
      const older = h("button", { type: "button", class: "ghost", "data-focus": "older:" + kind,
        "aria-label": "Next " + name + " page", text: "More ›",
        "data-page": kind, "data-direction": "older" });
      nav.append(older);
    }
    return nav.childElementCount ? nav : null;
  }

  function section(id, title, count, toneName, content, extra) {
    const heading = h("h2", { id: "h-" + id },
      h("span", { text: title }), h("span", { class: "count" + (toneName ? " t-" + toneName : ""), text: String(count) }), extra);
    return h("section", { class: "sec sec-" + id, "aria-labelledby": "h-" + id }, heading, content);
  }

  function list(rows, empty, columns) {
    if (!rows.length) return h("p", { class: "empty", text: empty });
    return h("ul", { class: "rows " + columns }, rows);
  }

  const ACTORS = ["you", "captain", "writer", "nobody"];
  const NEXT = { you: "You act next", captain: "A Captain acts next", writer: "A writer acts next",
    nobody: "Nobody needs to act" };
  const FLAG_ROWS = 20;
  // Titles and session, runner and test names can embed IDs; the expanded row keeps the exact text.
  const withoutIds = text => text.replace(/[0-9a-f]{8}(-[0-9a-f]{4}){3}-[0-9a-f]{12}|[0-9a-f]{12,}/gi, "…");

  // What a flag without a work item is about: [singular, plural].
  function flagTopic(flag) {
    const kind = flagKind(flag);
    const reason = flag.reason || "";
    if (kind === "flaky_test_suspected") {
      const [, repo, test] = /^(\S+): test (.+?) suspected flaky across /s.exec(reason) || [];
      return [test ? withoutIds(test) + " · " + repo : "A test", "tests"];
    }
    if (kind === "checks_refresh_failed") {
      const repo = /^(\S+): /.exec(reason)?.[1];
      return ["Prepared checks" + (repo ? " · " + repo : ""), "environments"];
    }
    if (kind === "orphan_session") {
      const name = /^Session \S+ \((.+)\) has no registered /s.exec(reason)?.[1];
      return [name ? "Session " + withoutIds(name) : "A session", "sessions"];
    }
    if (kind === "reconciler_stale") {
      const name = /^Reconciler (\S+) /.exec(reason)?.[1];
      return ["Reconciler" + (name ? " " + withoutIds(name) : ""), "reconcilers"];
    }
    return flag.captainId && kind !== "no_live_captain" ? ["Captain " + short(flag.captainId), "Captains"] : ["Workspace", "notices"];
  }

  const workKey = flag => flag.executionId || flag.itemId;
  const flagSubject = (flag, subjects) => subjects.get(flag.executionId) || subjects.get(flag.itemId) || {};

  const flagPr = (flag, subjects) => workKey(flag) && safeUrl(flagSubject(flag, subjects).prUrl, { httpsOnly: true });

  // One row per PR or work item. Flags without either share a row when they say the same thing.
  function flagKey(flag, subjects) {
    const prUrl = flagPr(flag, subjects);
    return prUrl ? "pr:" + prUrl : workKey(flag) ? "work:" + (flag.itemId || flag.executionId)
      : flagKind(flag) === flag.kind ? [flag.kind, flagName(flag), flagActor(flag)].join(":") : flag.kind;
  }

  function flagEntries(flags, subjects) {
    const entries = new Map();
    for (const flag of flags) {
      const actor = flagActor(flag);
      const prUrl = flagPr(flag, subjects);
      const key = flagKey(flag, subjects);
      if (!entries.has(key)) entries.set(key, { key, prUrl, actor, flags: [], firstSeen: null });
      const entry = entries.get(key);
      entry.flags.push(flag);
      if (ACTORS.indexOf(actor) < ACTORS.indexOf(entry.actor)) entry.actor = actor;
      const seen = epoch(flag.firstSeen);
      if (seen != null && (entry.firstSeen == null || seen < entry.firstSeen)) entry.firstSeen = seen;
    }
    return [...entries.values()].sort((a, b) => ACTORS.indexOf(a.actor) - ACTORS.indexOf(b.actor) ||
      (a.firstSeen ?? Infinity) - (b.firstSeen ?? Infinity));
  }

  function flagHeading(entry, subjects) {
    const work = new Map(entry.flags.filter(workKey).map(flag => [workKey(flag), flag]));
    if (!work.size) {
      const [one, many] = flagTopic(entry.flags[0]);
      const text = entry.flags.length === 1 ? one : entry.flags.length + " " + many;
      return { text, nodes: [h("strong", { text })] };
    }
    const titles = [...work.values()].map(flag =>
      withoutIds(flagSubject(flag, subjects).title || "Work item without a loaded title"));
    const links = [...work.values()].map((flag, i) => h("a", {
      href: "/operator/" + (flag.executionId ? "executions/" + encodeURIComponent(flag.executionId)
        : "items/" + encodeURIComponent(flag.itemId)),
      "data-focus": "flag-work:" + entry.key + ":" + workKey(flag), text: titles[i] }));
    const repo = flagSubject(entry.flags.find(workKey), subjects).repo;
    const reference = [repo, entry.prUrl && prNumber(entry.prUrl)].filter(Boolean).join(" ");
    return { text: titles.join(" and "), nodes: [
      h("span", { class: "flag-titles" }, links),
      entry.prUrl ? h("a", { class: "flag-ref", href: entry.prUrl, "data-focus": "flag-pr:" + entry.key, text: reference })
        : reference && h("span", { class: "flag-ref", text: reference })] };
  }

  function flagDetail(flag, prUrl, captains, focus) {
    const copyable = (name, value) => h("button", { type: "button", class: "ghost", "data-copy": value,
      "data-focus": focus + ":" + name, "aria-label": "Copy " + name.toLowerCase(), text: "Copy" });
    const text = (name, value) => value && h("div", { class: "block" },
      h("h4", {}, name + " ", copyable(name, value)), h("p", { class: "pre", text: value }));
    const seen = epoch(flag.firstSeen);
    const facts = [["Flag", flag.kind], ["First seen", seen == null ? flag.firstSeen : new Date(seen).toISOString(), stamp(seen)],
      ["PR", prUrl], ["Item ID", flag.itemId], ["Execution ID", flag.executionId], ["Captain ID", flag.captainId],
      ["Session ID", flag.sessionId]].filter(([, value]) => value);
    return h("li", {}, h("h3", { text: flagName(flag) }),
      text("Evidence", flag.reason), text("Recovery", flag.recovery),
      h("dl", { class: "flag-facts" }, facts.map(([name, value, shown]) => h("div", {},
        h("dt", { text: name }), h("dd", {}, h("code", { text: shown || value }), copyable(name, value))))),
      flag.captainId && captainReference(flag.captainId, captains));
  }

  function flagRow(entry, subjects, now, expandedFlags, captains) {
    const expanded = expandedFlags.has(entry.key);
    const heading = flagHeading(entry, subjects);
    const id = "flag-detail-" + entry.key.replace(/[^\w-]/g, "_");
    const tones = { you: "attn", nobody: entry.flags.every(flag => flag.kind === "deployed") ? "ok" : "info" };
    return h("li", { class: "flag-row t-" + (tones[entry.actor] || "wait") + (expanded ? " open" : ""), "data-flag": entry.key },
      h("div", { class: "flag-line" },
        flagGlyph(entry.actor === "you", entry.actor === "nobody" && tones.nobody === "info"),
        h("div", { class: "flag-subject" }, heading.nodes),
        h("div", { class: "flag-what" }, [...new Set(entry.flags.map(flagName))].map(text => h("span", { text: text + "." }))),
        h("span", { class: "flag-next", text: NEXT[entry.actor] }),
        ago(entry.firstSeen, now, { class: "flag-age", "data-age": "short", "aria-label": "First seen",
          title: entry.firstSeen == null ? null : localTime(entry.firstSeen) }),
        h("button", { type: "button", class: "ghost", "data-flag-toggle": entry.key, "data-focus": "flag:" + entry.key,
          "aria-expanded": String(expanded), "aria-controls": expanded ? id : null,
          "aria-label": "Details for " + heading.text, text: expanded ? "Hide" : "Details" })),
      expanded && h("ul", { id, class: "flag-details" }, entry.flags.map((flag, i) =>
        flagDetail(flag, entry.prUrl, captains, "flag-copy:" + entry.key + ":" + i))));
  }

  // Rows past the first page fold together so a deep backlog can't bury the rest of the board.
  // The list key keeps expansion, ids and focus apart when the same work appears in two lists.
  function flagRows(flags, subjects, now, expandedFlags, captains, listKey) {
    const rows = flagEntries(flags, subjects).map(entry =>
      flagRow({ ...entry, key: listKey + ":" + entry.key }, subjects, now, expandedFlags, captains));
    const visible = h("ul", { class: "rows flags" }, rows.slice(0, FLAG_ROWS));
    if (rows.length <= FLAG_ROWS) return [visible];
    return [visible, h("div", { class: "rows flags" }, flagGroup(listKey, (rows.length - FLAG_ROWS) + " more", "",
      expandedFlags, h("ul", { class: "rows flags" }, rows.slice(FLAG_ROWS))))];
  }

  function flagGroup(key, title, reason, expandedFlags, ...content) {
    return h("details", { class: "fgroup", "data-kind": key, open: expandedFlags.has(key) },
      h("summary", { class: "line", "data-focus": "flag:" + key },
        h("span", { class: "name" }, h("strong", { text: title })), h("span", { class: "reason", text: reason })), ...content);
  }

  function captainRow(captain, titles, now, control) {
    const health = captain.live ? "run" : captain.stale ? "attn" : "muted";
    const word = captain.live ? "live" : captain.stale ? "stale" : label(captain.state);
    const focus = (captain.focus || []).map(id => titles.get(id) || short(id));
    return h("li", { class: "row t-" + health + (captain.state === "ended" ? " captain-ended" : "") }, h("div", { class: "line" },
      captainHelmet(captain.id, captain, "captain-helmet:" + captain.id),
      h("span", { class: "name captain-name" },
        h("span", { class: "captain-environment", title: captainEnvironment(captain) },
          runtimeIcon(captain.runtime), machineMarker(captain.machineName)),
        sessionNode(captain, { "aria-label": "Open Captain " + short(captain.id),
          "data-focus": "captain:" + captain.id }, h("strong", { text: "Captain " + short(captain.id) })),
        h("span", { class: "faint", text: word }), control),
      h("span", { class: "stat" }, h("span", { class: captain.live ? "beat" : "", "aria-hidden": "true", text: "♥" }),
        " heartbeat ", ago(captain.heartbeatAt, now)),
      h("span", { class: "stat", text: "wakes " + (captain.wakeCount ?? 0) }),
      Number.isSafeInteger(captain.compactionCount) && captain.compactionCount >= 0
        ? h("span", { class: "stat", text: "compactions " + captain.compactionCount }) : h("span", {}),
      h("span", { class: "reason", title: [captain.launchBlocker, focus.join(", "), captain.handoffNote].filter(Boolean).join("\n"),
        text: captain.launchBlocker || (captain.handoffNote ? "handoff: " + firstLine(captain.handoffNote)
          : focus.length ? "focus: " + focus.join(", ") : "no focus") })));
  }

  window.PhalanxOperatorRows = { flagIndex, flagsFor, reportLink, prCell, chips, captainReference,
    itemCaptain, itemRow, closedRows, pager, section, list, flagGroup, flagKey, flagRows, captainRow };
})();
