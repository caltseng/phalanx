(() => {
  "use strict";

  const { h, safeUrl, duration } = window.PhalanxOperatorHelpers;
  const { label, short, epoch, stamp, ago, sessionTarget, sessionNode, prNumber, outcomeKey, legacySupersedingItem } =
    window.PhalanxOperatorFormat;
  const { reportLink, chips, captainReference, itemCaptain, pager } = window.PhalanxOperatorRows;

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

  function facts(pairs) {
    const list = h("dl", { class: "facts" });
    for (const [key, value] of pairs) {
      if (value == null || value === "" || value === false) continue;
      list.append(h("div", {}, h("dt", { text: key }), h("dd", {}, value)));
    }
    return list;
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

  function observedUsage(usage, executionId) {
    const box = h("div", { class: "block" }, h("h4", { text: "Observed usage" }));
    if (!usage) {
      box.append(h("p", { text: "Writer usage unavailable; native observation not supplied. Credits and money unavailable." }));
      return box;
    }
    const tokens = value => Object.entries(value.tokens).map(([name, count]) =>
      name.replaceAll("_", " ") + " tokens: " + (count == null ? "unavailable" : String(count)) +
      " (" + value.field_sessions[name] + "/" + value.bound_sessions + " sessions)").join("; ");
    const quantity = value => value.amount + " " + value.unit + " (" + value.basis + "; " + value.source + ")";
    for (const [title, value] of [["Current execution writer subtotal", usage.execution],
      ["All executions item writer subtotal", usage.item]]) {
      box.append(h("p", { text: title + " · " + label(value.status) + " · " +
        value.covered_sessions + "/" + value.bound_sessions + " bound sessions covered. " + tokens(value) +
        " · Credits: " + (value.credits ? quantity(value.credits) : "unavailable") }));
    }
    box.append(h("p", { text: "Credits and money are unavailable unless explicitly reported below; never token-derived. " + usage.overhead }));
    for (const session of usage.sessions) {
      const snapshot = session.snapshot || session.acquisition_error;
      const text = [
        session.execution_id === executionId ? "Current execution" : "Other execution " + short(session.execution_id),
        session.runtime, session.session_id || "native session unconfirmed",
        label(session.status), session.reason,
        session.ended_at && "Ownership ended " + session.ended_at,
        snapshot && (snapshot.provider + " · model " + (snapshot.model || "unavailable") +
          " · " + snapshot.source + " " + snapshot.source_version + " · " + snapshot.origin),
        snapshot && ("Window " + snapshot.window_start + " to " + snapshot.cutoff +
          "; observed " + snapshot.observed_at + "; " + snapshot.scope.replaceAll("_", " ")),
        snapshot && Object.entries(snapshot.tokens).map(([name, count]) =>
          name.replaceAll("_", " ") + " tokens: " + (count == null ? "unavailable" : String(count))).join("; "),
        ...["credits", "money"].map(name => {
          const value = snapshot?.[name];
          return name + ": " + (value ? quantity(value) : "unavailable");
        }),
        session.acquisition_error && ("Latest acquisition unavailable at " +
          session.acquisition_error.observed_at + ": " + session.acquisition_error.reason)
      ].filter(Boolean).join(" · ");
      box.append(h("p", { class: "pre", text }));
    }
    box.append(h("p", { class: "faint", text: Object.entries(usage.capabilities)
      .map(([runtime, reason]) => runtime + ": " + reason).join(" · ") }));
    return box;
  }

  function renderDetail(item, flags, now, { detail, versionMismatch, expandedAt, captains, recordReport, retryControl }) {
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
      : "Details are out of sync with the work list. Refresh to retry." }));
    const brief = versionMismatch ? item : data.item;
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
      ["Acceptance criteria", brief.acceptanceCriteria ?? item.acceptanceCriteria, false],
      ["Supporting context", brief.contextLinks ?? item.contextLinks, true]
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
    box.append(observedUsage(data.usage, item.id));
    box.append(facts([
      ["Status", item.outcome ? label(outcomeKey(item)) : label(item.status)],
      ["Cancellation reason", cancellation?.reason && h("span", { class: "pre", text: cancellation.reason })],
      [cancellation?.reason_category === "duplicate" ? "Duplicate of" : "Superseded by",
        replacements.length > 0 && h("span", { class: "pre" }, replacements.flatMap(({ item_id: id, title }, i) => [
          i ? ", " : "", h("a", { href: "/operator/items/" + encodeURIComponent(id),
            "data-focus": "replacement:" + item.id + ":" + id, text: title || id })
        ]))],
      ["Stage", h("span", {}, label(item.stage),
        item.stageStartedAt ? h("span", {}, " · ", ago(item.stageStartedAt, now)) : null)],
      ["Target", item.target && label(item.target)],
      ["Publication", item.publicationMode === "draft" ? "Draft only; no promotion or merge" : "Ready"],
      ["Version", item.version != null && "v" + item.version],
      ["Execution created", ago(item.createdAt, now)],
      ["Active since", item.activeStartedAt && ago(item.activeStartedAt, now)],
      ["Last progress", epoch(item.lastProgressAt) && ago(item.lastProgressAt, now)],
      ["Waiting", epoch(item.waitSince) && ago(item.waitSince, now)],
      ["Retry", item.retryAt && stamp(item.retryAt)],
      ["Attempt", data.attempt && h("code", { text: short(data.attempt), title: data.attempt })],
      ["Managing Captain", !item.closedAt && itemCaptain(item, captains, true)],
      ["Writer", writer && h("span", {}, label(writer.state), " · ", writer.runtime || "runtime unknown",
        writer.captainId && (item.closedAt || writer.state === "ended")
          ? h("span", {}, " · ", captainReference(writer.captainId, captains)) : "",
        writer.sessionId ? h("code", { text: " " + short(writer.sessionId), title: writer.sessionId }) : "",
        h("span", {}, " · ", sessionNode(writer, { "aria-label": "Open writer session" },
          sessionTarget(writer).url ? "session" : sessionTarget(writer).reason)))],
      ["PR", pr && h("span", {}, h("a", { href: pr, text: prNumber(pr) + " ↗" }),
        item.prState === "merged" && !item.delivery &&
          h("span", { class: "faint", text: " · merged on GitHub; not a verified delivery" }))],
      ["Delivery", delivery(item, now)],
      ["Output", reportLink(item, recordReport)],
      ["IDs", h("code", { title: "item " + (item.itemId || "?") + " · execution " + item.id,
        text: short(item.itemId) + " / " + short(item.id) })]
    ]));
    for (const [heading, text] of [
      ["Wait reason", !item.finalizationStalled && item.waitReason], ["Resumes on", item.resumeTrigger],
      ["Next action", !stale && data.nextAction], ["Writer note", writer?.progressNote]
    ]) {
      if (text) box.append(h("div", { class: "block" },
        h("h4", { text: heading }), h("p", { class: "pre", text })));
    }
    if (flags.length) {
      const list = h("ul", { class: "plain" });
      for (const flag of flags) {
        list.append(h("li", {}, ...chips([flag]),
          " " + flag.reason + " ", h("span", { class: "faint", text: "→ " + flag.recovery + " · " }), ago(flag.firstSeen, now)));
      }
      box.append(h("div", { class: "block" }, h("h4", { text: "Flags" }), list));
    }
    if (data.question) {
      const question = h("div", { class: "block ask" },
        h("h4", { text: stale ? "Previous question (not current)" : "Question for the owner" }),
        h("p", { class: "pre", text: data.question.prompt }));
      if (data.question.options?.length) {
        question.append(h("ul", { class: "options" }, data.question.options.map(option =>
          h("li", { class: option === data.question.proposedDefault ? "default" : "", text: option }))));
      }
      if (data.question.proposedDefault) question.append(h("p", { class: "faint pre", text: "Proposed default: " + data.question.proposedDefault }));
      if (!stale && item.itemId && item.version) {
        question.append(h("p", {}, h("code", { class: "cmd", text: "python -m phalanx reply " + item.itemId + " " + item.id +
          " \"ANSWER\" --version " + item.version + " --key KEY" })));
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
    for (const event of data.events) {
      const back = backward(event.fromStage, event.stage);
      rows.append(h("tr", { class: back ? "back" : "" },
        h("td", {}, ago(event.at, now)),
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
