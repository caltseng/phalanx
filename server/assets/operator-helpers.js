(() => {
  "use strict";

  // Deferred scripts run in order, so this first one sees any later script that fails to load.
  window.addEventListener?.("error", event => {
    if (event.target?.tagName !== "SCRIPT") return;
    const notice = document.querySelector("#operator-load-error");
    if (notice) notice.hidden = false;
  }, true);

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
  const relativeTime = new Intl.RelativeTimeFormat(undefined, { numeric: "always" });
  const SECOND = 1000, MINUTE = 60 * SECOND, HOUR = 60 * MINUTE, DAY = 24 * HOUR;

  function duration(delta) {
    const elapsed = Math.max(0, Math.round(delta / SECOND)) * SECOND;
    if (elapsed < MINUTE) return elapsed / SECOND + "s";
    const minutes = Math.floor(elapsed / MINUTE);
    if (elapsed < HOUR) return minutes + "m";
    const hours = Math.floor(elapsed / HOUR);
    if (hours < 10 && minutes % 60) return hours + "h " + (minutes % 60) + "m";
    if (elapsed < 2 * DAY) return hours + "h";
    return Math.floor(elapsed / DAY) + "d";
  }

  function relativeAge(delta, style = "scheduled") {
    if (style === "compact") return duration(-delta) + " ago";
    if (style === "short") {
      const age = Math.max(0, -delta);
      return age < MINUTE ? "<1m" : age < HOUR ? Math.floor(age / MINUTE) + "m"
        : age < 2 * DAY ? Math.floor(age / HOUR) + "h" : Math.floor(age / DAY) + "d";
    }
    const elapsed = style === "elapsed";
    const distance = elapsed ? -delta : Math.abs(delta);
    const [unit, divisor] = distance < MINUTE ? ["second", SECOND] : distance < HOUR ? ["minute", MINUTE]
      : distance < DAY ? ["hour", HOUR] : ["day", DAY];
    return relativeTime.format(elapsed ? -Math.round(distance / divisor) : Math.round(delta / divisor), unit);
  }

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
      return { due: delta <= 0, text: scoutLocalTime.format(time) + " (" + relativeAge(delta) + ")" };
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
    for (const name of ["create", "repositories", "capacity", "saveCapacity", "saveScoutSettings", "decideScout", "retryFinalization",
      "mergeAuthorizations", "authorizeMerge", "withdrawMerge", "handoff"]) {
      delete source[name];
    }
    source.readOnly = true;
    return source;
  }

  // Provider-reported quota per Captain scope with its observation age; never an estimate.
  function quotaRows(settings) {
    const threshold = Number.isSafeInteger(settings.quota_pause_percent) && settings.quota_pause_percent > 0
      ? "Quota pause at " + settings.quota_pause_percent + "% remaining" : "Quota pause off";
    const rows = (settings.quotas || []).map(entry => {
      const snapshot = entry.snapshot || {};
      const buckets = (snapshot.buckets || []).map(bucket => bucket.id + " " + (bucket.unlimited ? "unlimited"
        : bucket.remaining_percent == null ? "remaining not reported" : bucket.remaining_percent + "% left"));
      const detail = snapshot.status === "observed" ? buckets.join(", ")
        : "no supported quota source (" + (snapshot.reason || "unavailable") + ")";
      const seconds = entry.age_seconds;
      const age = Number.isFinite(seconds) ? "observed " + relativeAge(-seconds * SECOND, "elapsed")
        : "observation age unknown";
      return entry.runtime + (entry.account ? " (" + entry.account + ")" : "") + ": " + detail + "; " + age +
        (entry.stale ? ", stale" : "") + (entry.applied_pause ? "; quota pause applied" : "");
    });
    return [threshold, ...(rows.length ? rows : ["No provider quota reported"])];
  }

  window.PhalanxOperatorHelpers = {
    h, svg, safeUrl, readSignal, copyText, duration, relativeAge, scoutTiming, quotaRows, endpoint, readOnly
  };
})();
