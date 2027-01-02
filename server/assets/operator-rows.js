(() => {
  "use strict";

  const { h, safeUrl } = window.PhalanxOperatorHelpers;
  const { label, short, firstLine, epoch, stamp, ago, closedTiming, sessionTarget, sessionNode,
    prNumber, outcomeKey, legacySupersedingItem, shortfall, tone, runtimeIcon, glyph, flagGlyph, captainEnvironment,
    captainHelmet, machineMarker } = window.PhalanxOperatorFormat;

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
      h("span", { text: label(flag.kind) })));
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
    return h("span", { class: "item-captain", title: id },
      captainHelmet(id, captain, "item-captain:" + item.id),
      runtimeIcon(captain?.runtime || item.writer?.runtime));
  }

  function needsLabel(item) {
    if (item.status === "waiting_for_input") return "Review and reply";
    if (item.finalizationStalled) return "Review stalled finalization";
    if (item.status === "failed") return "Review failure";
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
    const cells = needsAction ? [h("span", { class: "owner-action", id: actionId, text: needsLabel(item) })] : closed ? [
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

  function flagGroups(flags, titles, now, expandedGroups, captains) {
    const groups = new Map();
    for (const flag of flags) {
      if (!groups.has(flag.kind)) groups.set(flag.kind, []);
      groups.get(flag.kind).push(flag);
    }
    const ordered = [...groups.entries()].sort((a, b) =>
      Number(b[1].some(flag => flag.notifyOwner)) - Number(a[1].some(flag => flag.notifyOwner)) ||
      Number(a[0] === "queue_backlogged") - Number(b[0] === "queue_backlogged") || b[1].length - a[1].length);
    return ordered.map(([kind, members]) => flagGroup(kind, members, titles, now, expandedGroups, captains));
  }

  function flagGroup(kind, members, titles, now, expandedGroups, captains, heading = {}) {
    const notify = heading.notifyOwner ?? members.some(flag => flag.notifyOwner);
    const informational = kind === "queue_backlogged" && !notify;
    const oldest = heading.showAge === false ? null : Math.min(...members.map(flag => epoch(flag.firstSeen) ?? now));
    const group = h("details", { class: "fgroup t-" + (notify ? "attn" : informational ? "info" : kind === "deployed" ? "ok" : "wait"), "data-kind": kind });
    if (expandedGroups.has(kind)) group.open = true;
    const reasons = [...new Set(members.map(flag => flag.reason))];
    group.append(h("summary", { class: "line", "data-focus": "flag:" + kind },
      flagGlyph(notify, informational),
      h("span", { class: "name" }, h("strong", { text: heading.title ?? label(kind) }),
        h("span", { class: "faint", text: " " + (heading.count ?? "×" + members.length) })),
      h("span", { class: "reason", title: reasons.join("\n"),
        text: heading.reason ?? (reasons.length === 1 ? reasons[0] : reasons.length + " distinct reasons") }),
      h("span", { class: "age" }, oldest === null ? "" : ago(oldest, now, { title: "Oldest first seen " + stamp(oldest) }))));
    group.append(h("ul", { class: "flist" }, members.map(flag => {
      const subject = titles.get(flag.executionId) || titles.get(flag.itemId) ||
        (flag.itemId ? "item " + short(flag.itemId) : flag.captainId ? "Captain " + short(flag.captainId) : "system");
      return h("li", { class: "line" }, h("span", {}),
        h("span", { class: "name", title: subject }, flag.captainId ? captainReference(flag.captainId, captains) :
          flag.executionId || flag.itemId ? h("a", {
            href: "/operator/" + (flag.executionId ? "executions/" + encodeURIComponent(flag.executionId) :
              "items/" + encodeURIComponent(flag.itemId)), text: subject
          }) : subject),
        h("span", { class: "reason", title: flag.reason + "\nRecovery: " + flag.recovery,
          text: flag.reason + " → " + flag.recovery }),
        ago(flag.firstSeen, now, { class: "age" }));
    })));
    return group;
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
    itemCaptain, itemRow, closedRows, pager, section, list, flagGroup, flagGroups, captainRow };
})();
