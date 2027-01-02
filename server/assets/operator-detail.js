(() => {
  "use strict";

  const { h, safeUrl, duration } = window.PhalanxOperatorHelpers;
  const { label, short, epoch, stamp, ago, sessionTarget, sessionNode, prNumber, outcomeKey, legacySupersedingItem,
    flagName, needsOwner, asksOwner } =
    window.PhalanxOperatorFormat;
  const { reportLink, captainReference, itemCaptain, pager } = window.PhalanxOperatorRows;

  const STAGES = ["development", "self_review", "publication", "delivery",
    "report_drafting", "report_review", "report_storage"];

  function backward(from, to) {
    return Boolean(from) && (STAGES.indexOf(to) < STAGES.indexOf(from));
  }

  function delivery(item, now) {
    const merge = item.delivery;
    if (!merge) return null;
    const parts = ["Merged on GitHub"];
    if (epoch(merge.mergedAt)) parts.push(ago(merge.mergedAt, now));
    if (merge.method) parts.push(label(merge.method));
    parts.push(h("code", { text: merge.mergeCommit.slice(0, 12), title: merge.mergeCommit }));
    return h("span", {}, ...parts.flatMap((part, index) => index ? [" · ", part] : [part]));
  }

  // The post-merge result stays on the closed item; only a failed or overdue one is also a problem for a Captain.
  function deployment(item) {
    const result = { deployed: "passed", failed: "failed", pending: "has not finished" }[item.deployment?.state];
    if (!result) return null;
    const { check, commit, recoveredBy } = item.deployment;
    return h("span", {}, check + " " + result + (recoveredBy ? " on later commit " : " on merge commit "),
      h("code", { text: (recoveredBy || commit).slice(0, 12), title: recoveredBy || commit }));
  }

  function facts(pairs) {
    const list = h("dl", { class: "facts" });
    for (const [key, value] of pairs) {
      if (value == null || value === "" || value === false) continue;
      list.append(h("div", {}, h("dt", { text: key }), h("dd", {}, value)));
    }
    return list;
  }

  // Facts are grouped under short headings; empty entries and empty groups are omitted.
  function factGroups(groups) {
    const box = h("div", { class: "fact-groups" });
    for (const [heading, pairs] of groups) {
      const list = facts(pairs);
      if (list.childElementCount) box.append(h("section", { class: "fact-group" }, h("h4", { text: heading }), list));
    }
    return box;
  }

  function actorNode(actor, captains) {
    switch (actor.kind) {
      case "writer":
        return sessionNode({ sessionLink: actor.sessionLink }, { "aria-label": "Open writer session " + actor.name },
          "Writer " + (actor.name || "session"));
      case "captain":
        return actor.captainId ? captainReference(actor.captainId, captains) : h("span", { text: "A Captain" });
      case "github":
      case "prerequisite":
        return actor.url ? h("a", { href: actor.url, text: actor.name + (actor.kind === "github" ? " ↗" : "") })
          : h("span", { text: actor.name });
      case "owner":
        return h("span", { text: "You (owner)" });
      default:
        return h("span", { text: actor.name || label(actor.kind) });
    }
  }

  // Root blocker chain for each prerequisite: this item → direct prerequisite → … → first unfinished root.
  function blockerChains(item) {
    return (item.waitDependencies || []).filter(dependency => dependency.chain?.length).map(dependency =>
      h("li", {}, dependency.chain.flatMap((link, i) => [i ? " → " : "",
        h("a", { href: "/operator/items/" + encodeURIComponent(link.itemId), text: link.title }),
        link.prUrl ? h("span", {}, " (", h("a", { href: link.prUrl, text: prNumber(link.prUrl) + " ↗" }), ")") : ""])));
  }

  function nextStepBlock(item, now, captains) {
    const step = item.nextStep;
    const box = h("div", { class: "block next-step" }, h("h4", { text: "Next step" }),
      h("p", { class: "pre", text: step.summary }),
      h("p", { class: "next-actor" }, h("span", { class: "faint", text: "Who: " }), actorNode(step.actor, captains),
        step.since ? h("span", {}, " · waiting ", ago(step.since, now)) : ""),
      h("p", {}, h("span", { class: "faint", text: "Then: " }), step.action));
    if (item.dispatch) {
      box.append(h("p", { text: "Pickup order: " + item.dispatch.position + " of " + item.dispatch.of }));
    }
    const chains = blockerChains(item);
    if (chains.length) box.append(h("p", { class: "faint", text: "Blocked by" }), h("ul", { class: "plain chain" }, chains));
    return box;
  }

  // Consecutive identical transitions collapse into one row with a count; every time stays listed.
  function historyGroups(events) {
    const groups = [];
    for (const event of events) {
      const last = groups.at(-1);
      if (last && ["event", "fromStage", "stage", "status", "reason"].every(key => (last.event[key] || "") === (event[key] || ""))) {
        last.times.push(event.at);
      } else {
        groups.push({ event, times: [event.at] });
      }
    }
    return groups;
  }

  function stagePath(events, item, now) {
    const ordered = [...events].reverse();
    const segments = [];
    for (const event of ordered) {
      const last = segments.at(-1);
      if (last?.stage === event.stage) continue;
      segments.push({ stage: event.stage, start: epoch(event.at), back: backward(last?.stage, event.stage) });
    }
    if (!segments.length) return null;
    const end = epoch(item.closedAt) ?? now;
    const rail = h("ol", { class: "rail", "aria-label": "Stage path in this page of history" });
    segments.forEach((segment, position) => {
      const until = segments[position + 1]?.start ?? end;
      rail.append(h("li", { class: segment.back ? "back" : position === segments.length - 1 ? "now" : "" },
        segment.back ? h("span", { class: "loop", title: "Returned to an earlier stage", text: "↺ " }) : null,
        label(segment.stage), " ",
        h("span", { class: "faint", text: segment.start != null ? duration(until - segment.start) : "" })));
    });
    const returns = segments.filter(segment => segment.back).length;
    return h("div", { class: "block" }, h("h4", { text: "Stage path" + (returns ? " · " + returns + " returns" : "") }), rail);
  }

  function observedUsage(usage, executionId, now) {
    const box = h("div", { class: "block observed-usage" }, h("h4", { text: "Observed usage" }));
    const sessions = usage?.sessions.filter(session => session.session_id) ?? [];
    if (!sessions.length) {
      box.append(h("p", { text: "No writer usage yet" }));
      return box;
    }
    const current = sessions.filter(session => session.execution_id === executionId);
    const formatCount = value => value == null ? "Not reported" :
      BigInt(value).toLocaleString();
    const quantity = value => value.amount + " " + value.unit;
    const quantityDetails = value => value ? h("span", { text: quantity(value) + (value.basis === "estimated" ? " (estimated)" : ""),
      title: label(value.basis) + " · " + value.source }) : "Not reported";
    const tokenFacts = (tokens, subtotal, coverage) => [
      ["input", "Input tokens"], ["output", "Output tokens"], ["cache_read", "Cache read tokens"],
      ["cache_write", "Cache write tokens"], ["reasoning", "Reasoning tokens"], ["total", "Total tokens"]
    ].map(([key, title]) => {
      const count = tokens[key];
      const measured = coverage?.[key];
      if (measured && measured.measured < measured.events) {
        return [title, `Incomplete coverage (${measured.measured}/${measured.events} events)`];
      }
      const partial = subtotal && subtotal.field_sessions[key] < subtotal.covered_sessions;
      if (subtotal?.incomplete_token_sessions?.[key] && (count == null || key === "total")) {
        return [title, "Incomplete coverage"];
      }
      return [title, count == null || key === "total" && partial ? "Not reported" :
        formatCount(count) + (partial ? " (partial)" : "")];
    });
    const elapsed = snapshot => {
      const start = epoch(snapshot.window_start);
      const end = epoch(snapshot.cutoff);
      return start == null || end == null || end < start ? null : end - start;
    };
    const usageTime = (value, context) => {
      const time = epoch(value);
      if (time == null) return null;
      const exact = new Date(time).toISOString().slice(0, 19) + (value.match(/\.\d+/)?.[0] ?? "") + "Z";
      return ago(value, now, { "aria-label": context, title: stamp(value).split(" · ")[0] + " · " + exact });
    };
    for (const [title, subtotal, rows] of [
      ["Execution subtotal", usage.execution, current],
      ...(current.length === sessions.length ? [] : [["Item subtotal", usage.item, sessions]])
    ]) {
      const included = rows.filter(session => session.included);
      const models = [...new Set(included.map(session => session.snapshot.model).filter(Boolean))];
      const windows = included.map(session => elapsed(session.snapshot));
      box.append(h("h5", { text: title }), facts([
        ["Status", label(subtotal.status) + ` · ${subtotal.covered_sessions}/${rows.length} sessions covered`],
        ["Credits", subtotal.credits ? h("span", {}, quantityDetails(subtotal.credits),
          " · " + label(subtotal.credits_status || (subtotal.status === "observed" ? "final" : "provisional"))) : "Not reported"],
        ...tokenFacts(subtotal.tokens, subtotal),
        ["Model", models.join(", ") || "Not reported"],
        ["Observed duration", windows.length && windows.every(value => value != null) ?
          duration(windows.reduce((sum, value) => sum + value, 0)) : "Not reported"]
      ]));
    }
    for (const session of sessions) {
      const snapshot = session.snapshot || session.acquisition_error;
      const heading = [
        session.execution_id === executionId ? "Current execution" : "Other execution " + short(session.execution_id),
        session.runtime, short(session.session_id), label(session.status)
      ].join(" · ");
      const observed = snapshot && elapsed(snapshot);
      box.append(h("details", { class: "work-brief" }, h("summary", { text: heading }),
        h("p", { class: "pre", text: session.reason }),
        facts([
          ["Session", session.session_id],
          ["Model", snapshot?.model || "Not reported"],
          ["Source", snapshot && [snapshot.provider, snapshot.source, snapshot.source_version, snapshot.origin].join(" · ")],
          ["Scope", snapshot && label(snapshot.scope)],
          ["Window start", usageTime(snapshot?.window_start, "Window start")],
          ["Cutoff", usageTime(snapshot?.cutoff, "Cutoff")],
          ["Observed", usageTime(snapshot?.observed_at, "Observed")],
          ["Ownership ended", usageTime(session.ended_at, "Ownership ended")],
          ["Observed duration", observed == null ? null : duration(observed)],
          ...tokenFacts(snapshot?.tokens ?? {}, null, snapshot?.token_coverage),
          ["Credits", quantityDetails(snapshot?.credits)],
          ["Earlier credits", session.prior_credits && h("span", {}, quantityDetails(session.prior_credits.quantity),
            " · through ", usageTime(session.prior_credits.through, "Earlier credit cutoff"))],
          ["Money", quantityDetails(snapshot?.money)],
          ["Latest acquisition unavailable", usageTime(session.acquisition_error?.observed_at, "Latest acquisition unavailable")],
          ["Final usage reconciled", usageTime(session.reconciliation?.recorded_at, "Final usage reconciled")]
        ]),
        usage.capabilities[session.runtime] && h("p", { class: "faint", text: usage.capabilities[session.runtime] })));
    }
    box.append(h("p", { class: "faint", text: usage.overhead }));
    return box;
  }

  function renderDetail(item, flags, now, { detail, versionMismatch, expandedAt, captains, recordReport, retryControl,
    handoffControl }) {
    const box = h("div", { class: "detail", id: "detail-" + item.id, role: "region", "aria-label": "Details: " + item.title });
    box.style.setProperty("--since", expandedAt - now + "ms");
    const data = detail?.data;
    if (!data) {
      box.append(h("p", { class: detail?.failed ? "warn" : "faint",
        text: detail?.failed ? "Could not load details. Refresh to retry." : "Loading details…" }));
      return box;
    }
    const stale = detail.failed || versionMismatch;
    if (stale) box.append(h("p", { class: "warn", text: detail.failed
      ? "Detail update failed. Previous details may be stale."
      : "Details are out of sync. Refresh to retry." }));
    const writer = item.writer;
    const cancellation = item.cancellation;
    const legacyReplacement = outcomeKey(item) === "cancelled" && legacySupersedingItem(cancellation);
    const replacements = cancellation?.superseded_by || (legacyReplacement ? [{ item_id: legacyReplacement }] : []);
    const pr = safeUrl(item.primaryPrUrl || (item.output?.kind === "pr" ? item.output.url : null));
    const links = h("nav", { class: "detail-links", "aria-label": "Detail links" },
      item.itemId && h("a", { href: "/operator/items/" + encodeURIComponent(item.itemId), text: "Current item" }),
      h("a", { href: "/operator/executions/" + encodeURIComponent(item.id), text: "Execution permalink" }));
    for (const [id, text] of [[data.previousExecutionId, "Previous execution"], [data.nextExecutionId, "Next execution"]]) {
      if (id) links.append(h("a", { href: "/operator/executions/" + encodeURIComponent(id), text }));
    }
    box.append(links);
    box.append(h("div", { class: "goal", text: item.goal || item.title }));
    if (item.finalizationStalled) {
      box.append(h("div", { class: "block ask" }, h("h4", { text: "Report finalization needs you" }),
        h("p", { class: "pre", text: item.waitReason }), !stale && retryControl(item)));
    }
    for (const [heading, entries, linkEntries] of [
      ["Acceptance criteria", item.acceptanceCriteria ?? data.item.acceptanceCriteria, false],
      ["Supporting context", item.contextLinks ?? data.item.contextLinks, true]
    ]) {
      const content = entries?.length ? h("ul", { class: "brief-list" }, entries.map(text => {
        const url = linkEntries && /^https?:\/\//i.test(text) && safeUrl(text);
        return h("li", { class: "pre" }, url ? h("a", { href: url, text }) : text);
      })) : h("p", { class: "faint", text: "None provided." });
      const lengthy = entries?.length > 5 || entries?.join("\n").length > 1200;
      box.append(lengthy
        ? h("details", { class: "block work-brief" }, h("summary", { text: heading + " (" + entries.length + ")" }), content)
        : h("div", { class: "block work-brief" }, h("h4", { text: heading }), content));
    }
    box.append(observedUsage(data.usage, item.id, now));
    if (item.nextStep && !item.closedAt && !stale) box.append(nextStepBlock(item, now, captains));
    const writerTarget = writer && sessionTarget(writer);
    box.append(factGroups([
      ["Work", [
        ["Status", item.outcome ? label(outcomeKey(item)) : label(item.status)],
        ["Stage", h("span", {}, label(item.stage),
          item.stageStartedAt ? h("span", {}, " · ", ago(item.stageStartedAt, now)) : null)],
        ["Target", item.target && label(item.target)],
        ["Publication", item.publicationMode === "draft" ? "Draft only; no promotion or merge" : "Ready"],
        ["PR", pr && h("span", {}, h("a", { href: pr, text: prNumber(pr) + " ↗" }),
          item.prState === "merged" && !item.delivery &&
            h("span", { class: "faint", text: " · merged on GitHub; not a verified delivery" }))],
        ["Delivery", delivery(item, now)],
        ["Deployment", deployment(item)],
        ["Output", reportLink(item, recordReport)],
        ["Cancellation reason", cancellation?.reason && h("span", { class: "pre", text: cancellation.reason })],
        [cancellation?.reason_category === "duplicate" ? "Duplicate of" : "Superseded by",
          replacements.length > 0 && h("span", { class: "pre" }, replacements.flatMap(({ item_id: id, title }, i) => [
            i ? ", " : "", h("a", { href: "/operator/items/" + encodeURIComponent(id),
              "data-focus": "replacement:" + item.id + ":" + id, text: title || id })
          ]))]
      ]],
      ["People", [
        ["Managing Captain", !item.closedAt && itemCaptain(item, captains, true)],
        ["Handed off", item.handoff && h("span", {}, "by the owner to ", captainReference(item.handoff.captainId, captains),
          " · ", ago(item.handoff.at, now))],
        ["Takeover", !stale && handoffControl?.({ item })],
        ["Writer", writer && h("span", {},
          sessionNode(writer, { "aria-label": "Open writer session" }, writer.name || "session"),
          writer.state === "launching" ? h("span", { class: "faint", text: " · unverified" })
            : " · " + label(writer.state),
          " · ", writer.runtime || "runtime unknown",
          writerTarget.url ? "" : h("span", { class: "faint", text: " · " + writerTarget.reason }),
          writer.captainId && (item.closedAt || writer.state === "ended")
            ? h("span", {}, " · ", captainReference(writer.captainId, captains)) : "")]
      ]],
      ["Timing", [
        ["Execution created", ago(item.createdAt, now)],
        ["Item active since", !item.closedAt && item.itemActiveStartedAt && ago(item.itemActiveStartedAt, now)],
        ["Active since", item.activeStartedAt && ago(item.activeStartedAt, now)],
        ["Last progress", epoch(item.lastProgressAt) && ago(item.lastProgressAt, now)],
        ["Waiting", epoch(item.waitSince) && ago(item.waitSince, now)],
        ["Retry", item.retryAt && stamp(item.retryAt)]
      ]],
      ["Record", [
        ["Version", item.version != null && "v" + item.version],
        ["Attempt", data.attempt && h("code", { text: short(data.attempt), title: data.attempt })],
        ["IDs", h("code", { title: "item " + (item.itemId || "?") + " · execution " + item.id,
          text: short(item.itemId) + " / " + short(item.id) })]
      ]]
    ]));
    if (!item.nextStep && !stale && item.nextAction) {
      box.append(h("div", { class: "block" }, h("h4", { text: "Next action" }), h("p", { class: "pre", text: item.nextAction })));
    }
    if (writer?.progressNote) {
      box.append(h("div", { class: "block" }, h("h4", { text: "Writer note" }), h("p", { class: "pre", text: writer.progressNote })));
    }
    // Raw Captain-facing wait fields stay available, but out of the operator's way.
    const diagnostics = [
      ["Wait reason", !item.finalizationStalled && item.waitReason], ["Resumes on", item.resumeTrigger],
      ...flags.filter(flag => !needsOwner(flag)).map(flag => [flagName(flag), flag.reason + "\n" + flag.recovery]),
      ["Pickup", item.pickup && [item.pickup.code, item.pickup.reason, item.pickup.trigger].filter(Boolean).join(" · ")]
    ].filter(([, text]) => text);
    if (diagnostics.length) {
      box.append(h("details", { class: "block diagnostics" }, h("summary", { text: "Diagnostics" }),
        diagnostics.map(([heading, text]) => h("div", {}, h("h4", { text: heading }), h("p", { class: "pre", text })))));
    }
    for (const flag of flags.filter(needsOwner)) {
      box.append(h("div", { class: "block ask" }, h("h4", { text: "Needs you" }),
        h("p", { class: "pre", text: flag.recovery }), h("p", { class: "faint pre", text: flag.reason })));
    }
    if (data.question) {
      const forOwner = asksOwner(item);
      const question = h("div", { class: forOwner ? "block ask" : "block" },
        h("h4", { text: stale ? "Previous question (not current)"
          : forOwner ? "Question for the owner" : "Question for a Captain" }),
        h("p", { class: "pre", text: data.question.prompt }));
      if (data.question.options?.length) {
        question.append(h("ul", { class: "options" }, data.question.options.map(option =>
          h("li", { class: option === data.question.proposedDefault ? "default" : "", text: option }))));
      }
      if (data.question.proposedDefault) question.append(h("p", { class: "faint pre", text: "Proposed default: " + data.question.proposedDefault }));
      if (!stale && forOwner && item.itemId && item.version) {
        question.append(h("p", {}, h("code", { class: "cmd", text: "python -m phalanx reply " + item.itemId + " " + item.id +
          " \"ANSWER\" --version " + item.version + " --key reply-" + short(item.id) + "-v" + item.version })));
      }
      box.append(question);
    }
    if (data.dependencies?.length) {
      box.append(h("div", { class: "block" }, h("h4", { text: "Prerequisites" }), h("ul", { class: "plain" },
        data.dependencies.map(dependency => h("li", {}, dependency.itemId ? h("a", {
          href: "/operator/items/" + encodeURIComponent(dependency.itemId), text: dependency.title
        }) : dependency.title, " · " + label(dependency.milestone) +
          " · " + (dependency.reason || label(dependency.status)))))));
    }
    const path = stagePath(data.events, item, now);
    if (path) box.append(path);
    const table = h("table", { class: "timeline" },
      h("thead", {}, h("tr", {}, ["When", "Event", "Stage", "Status", "Reason"].map(name => h("th", { scope: "col", text: name })))));
    const rows = h("tbody");
    for (const { event, times } of historyGroups(data.events)) {
      const back = backward(event.fromStage, event.stage);
      const when = times.length > 1 ? h("td", {}, ago(event.at, now),
        h("details", { class: "repeats" }, h("summary", { text: "×" + times.length }),
          h("ul", { class: "plain" }, times.map(at => h("li", {}, ago(at, now))))))
        : h("td", {}, ago(event.at, now));
      rows.append(h("tr", { class: back ? "back" : "" },
        when,
        h("td", { text: label(event.event || "transition") }),
        h("td", {}, event.fromStage ? h("span", { class: "faint", text: label(event.fromStage) + " → " }) : null,
          back ? h("span", { class: "loop", text: "↺ " }) : null, label(event.stage)),
        h("td", { text: label(event.status) }),
        h("td", { class: "pre", text: event.reason || "" })));
    }
    if (!data.events.length) rows.append(h("tr", {}, h("td", { colspan: "5", class: "faint", text: "No transitions on this page." })));
    table.append(rows);
    box.append(h("div", { class: "block" }, h("h4", { text: "History" }), h("div", { class: "scroll" }, table)));
    const historyPager = pager("detail", detail, "history");
    if (historyPager) box.append(historyPager);
    return box;
  }

  window.PhalanxOperatorDetail = { renderDetail };
})();
