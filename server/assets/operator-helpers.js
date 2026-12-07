(() => {
  "use strict";

  function h(tag, props = {}, ...children) {
    const node = document.createElement(tag);
    for (const [key, value] of Object.entries(props)) {
      if (value == null || value === false) continue;
      if (key === "text") node.textContent = value;
      else if (key === "class") node.className = value;
      else node.setAttribute(key, value === true ? "" : value);
    }
    for (const child of children.flat()) {
      if (child != null && child !== false) node.append(child);
    }
    return node;
  }

  function safeUrl(value, { httpsOnly = false } = {}) {
    if (!value) return null;
    try {
      const url = httpsOnly ? new URL(value) : new URL(value, document.baseURI);
      if ((httpsOnly ? url.protocol === "https:" : ["http:", "https:"].includes(url.protocol)) &&
          !url.username && !url.password) return url.href;
    } catch {
      // Missing or invalid link.
    }
    return null;
  }

  function svg(tag, props = {}, ...children) {
    const node = document.createElementNS("http://www.w3.org/2000/svg", tag);
    for (const [key, value] of Object.entries(props)) node.setAttribute(key, value);
    node.append(...children);
    return node;
  }

  const REQUEST_TIMEOUT_MS = 12000;
  const readSignal = signal => signal
    ? AbortSignal.any([signal, AbortSignal.timeout(REQUEST_TIMEOUT_MS)])
    : AbortSignal.timeout(REQUEST_TIMEOUT_MS);

  async function copyText(text) {
    if (!navigator.clipboard?.writeText) throw new Error("Clipboard unavailable");
    await navigator.clipboard.writeText(text);
  }

  const scoutLocalTime = new Intl.DateTimeFormat(undefined, {
    dateStyle: "medium", timeStyle: "long"
  });
  const scoutRelativeTime = new Intl.RelativeTimeFormat(undefined, { numeric: "always" });

  function scoutTiming(scout, now = Date.now()) {
    const settings = scout.settings;
    if (!settings.enabled) return "Scouting is disabled. No scan is scheduled.";
    const pass = scout.last_pass;
    const pending = pass && !pass.completed_at;
    const cadence = settings.cadence_minutes;
    const next = Number.isFinite(cadence) && cadence > 0
      ? "The next scan is scheduled " + cadence + " minutes after this scan finishes."
      : "The next scan is scheduled after this scan finishes.";
    const when = value => {
      const time = Date.parse(value);
      if (!Number.isFinite(time)) return null;
      const delta = time - now;
      const unit = Math.abs(delta) < 60000 ? "second" : Math.abs(delta) < 3600000 ? "minute"
        : Math.abs(delta) < 86400000 ? "hour" : "day";
      const divisor = { second: 1000, minute: 60000, hour: 3600000, day: 86400000 }[unit];
      return { due: delta <= 0, text: scoutLocalTime.format(time) + " (" +
        scoutRelativeTime.format(Math.round(delta / divisor), unit) + ")" };
    };
    if (pending && scout.state === "running") {
      return "Scan in progress. Pages advance on Captain wakes. " + next;
    }
    if (pending) {
      const retry = when(pass.retry_at);
      if (!retry) return "Scan interrupted. " + (scout.resume_trigger || "Recovery is required before it can continue.");
      return (retry.due ? "Retry eligible since " : "Retry no earlier than ") + retry.text +
        ". Waiting for a Captain wake to resume the same scan. " + next;
    }
    const due = when(settings.due_at);
    if (!due) return "Next scan time is unavailable. Refresh scout settings to check the schedule.";
    return (due.due ? "Scan due since " : "Next scan due at ") + due.text +
      ". Starts on the next Captain wake after it is due.";
  }

  // Scribe calls its API with root-relative paths, so the page origin is the endpoint in use.
  function endpoint(href) {
    const url = new URL(href);
    const host = url.hostname.replace(/^\[|\]$/g, "").toLowerCase();
    const kind = host === "localhost" || host.endsWith(".localhost") || host === "::1" ||
      /^127\.\d{1,3}\.\d{1,3}\.\d{1,3}$/.test(host) ? "Local"
      : host.endsWith(".run.app") ? "Cloud" : null;
    return { origin: url.origin, host: url.host, kind };
  }

  // A Google viewer session may only read the board: drop every write and owner-only read
  // from the board source so the shell and board hide their controls.
  function readOnly(source) {
    for (const name of ["create", "repositories", "capacity", "saveCapacity", "saveScoutSettings", "decideScout"]) {
      delete source[name];
    }
    source.readOnly = true;
    return source;
  }

  // Provider-reported quota per Captain scope with its observation age; never an estimate.
  function quotaSummary(settings) {
    const threshold = Number.isSafeInteger(settings.quota_pause_percent) && settings.quota_pause_percent > 0
      ? "Quota pause at " + settings.quota_pause_percent + "% remaining" : "Quota pause off";
    const rows = (settings.quotas || []).map(entry => {
      const snapshot = entry.snapshot || {};
      const buckets = (snapshot.buckets || []).map(bucket => bucket.id + " " + (bucket.unlimited ? "unlimited"
        : bucket.remaining_percent == null ? "remaining not reported" : bucket.remaining_percent + "% left"));
      const detail = snapshot.status === "observed" ? buckets.join(", ")
        : "no supported quota source (" + (snapshot.reason || "unavailable") + ")";
      const seconds = entry.age_seconds;
      const unit = !Number.isFinite(seconds) ? null : seconds < 60 ? "second" : seconds < 3600 ? "minute"
        : seconds < 86400 ? "hour" : "day";
      const age = unit ? "observed " + scoutRelativeTime.format(
        -Math.round(seconds / { second: 1, minute: 60, hour: 3600, day: 86400 }[unit]), unit) : "observation age unknown";
      return entry.runtime + (entry.account ? " (" + entry.account + ")" : "") + ": " + detail + "; " + age +
        (entry.stale ? ", stale" : "") + (entry.applied_pause ? "; quota pause applied" : "");
    });
    return [threshold, ...(rows.length ? rows : ["No provider quota reported"])].join(" | ");
  }

  window.PhalanxOperatorHelpers = { h, svg, safeUrl, readSignal, copyText, scoutTiming, quotaSummary, endpoint, readOnly };
})();
