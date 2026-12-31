(() => {
  "use strict";

  const TOKEN = /^[A-Za-z0-9_-]{32,}$/;
  const REMEMBERED = "phalanx-scribe-owner-token";
  const { readSignal } = window.PhalanxOperatorHelpers;

  // Opt-in device memory for the access token. Scribe renders untrusted content only as
  // text nodes and the server sends a CSP without inline script, so storage has no XSS sink.
  function credentials(storage) {
    const store = () => {
      try { return storage ?? window.localStorage; } catch { return null; }
    };
    return {
      load() {
        try {
          const token = store()?.getItem(REMEMBERED) ?? null;
          if (token === null || TOKEN.test(token)) return token;
          store().removeItem(REMEMBERED);
        } catch { /* Storage may be unavailable. */ }
        return null;
      },
      save(token) {
        try { store()?.setItem(REMEMBERED, token); return true; } catch { return false; }
      },
      forget() {
        try {
          const saved = store()?.getItem(REMEMBERED) != null;
          store()?.removeItem(REMEMBERED);
          return saved;
        } catch { return false; }
      }
    };
  }

  function updateWatcher(loaded, { canReload, notify }) {
    let reloading = false;
    return revision => {
      if (reloading || !loaded || !/^[a-f0-9]{64}$/.test(revision)) return;
      const changed = revision !== loaded;
      notify(changed);
      if (!changed || document.hidden || !canReload()) return;
      const previous = history.state?.scribeReload;
      if (Array.isArray(previous) && previous.includes(revision) && previous.includes(loaded)) return;
      try {
        history.replaceState({ ...history.state, scribeReload: [loaded, revision] }, "");
      } catch {
        // Leave the update notice visible when browser history cannot guard a reload.
        return;
      }
      reloading = true;
      location.reload();
    };
  }

  // rejected() runs when the server does not accept this client's token or Google session (401).
  // A 403 means valid access was refused by policy (for example a same-origin write check).
  // Bearer requests omit cookies; tokenless requests send the same-origin session cookie.
  function client(token, { rejected, session = false, revisionChanged } = {}) {
    const snapshots = new Map();
    let executionPagesAvailable = true;

    async function request(path, { headers = {}, ...options } = {}) {
      const response = await fetch(path, {
        redirect: "error", cache: "no-store", credentials: token ? "omit" : "same-origin",
        ...options,
        headers: { ...headers, ...(token ? { Authorization: "Bearer " + token } : {}) }
      });
      if ((token || session) && response.status === 401) rejected?.();
      if ((response.ok || response.status === 304) && path.startsWith("/v1/operator/")) {
        const revision = response.headers.get("x-scribe-revision");
        if (revision) revisionChanged?.(revision);
      }
      return response;
    }

    function remember(path, etag, body) {
      snapshots.delete(path);
      if (etag) {
        snapshots.set(path, { etag, body });
        if (snapshots.size > 64) snapshots.delete(snapshots.keys().next().value);
      }
      return body;
    }

    async function read(path, signal, accept = "application/json") {
      const headers = { Accept: accept };
      const cached = snapshots.get(path);
      if (cached) headers["If-None-Match"] = cached.etag;
      const response = await request(path, { signal, headers });
      if (response.status === 304) {
        if (!cached) throw new Error("The server returned 304 without a saved response.");
        return cached.body;
      }
      if (!response.ok) {
        if (response.status === 401 || response.status === 403) {
          throw new Error(token ? "The server rejected the access token."
            : session ? "The server rejected the Google session." : "The server requires sign-in.");
        }
        if (response.status === 404) {
          throw new Error("This resource is unavailable on the server.");
        }
        throw new Error("The server returned HTTP " + response.status + ".");
      }
      if (response.headers.get("content-type")?.split(";")[0] !== accept) {
        throw new Error("The server returned an unexpected response type.");
      }
      const body = await (accept === "application/json" ? response.json() : response.text());
      return remember(path, response.headers.get("etag"), body);
    }

    function executionPages(entries, signal) {
      const pathFor = query => "/v1/operator/executions?" + query;
      if (!executionPagesAvailable) return entries.map(({ query }) => read(pathFor(query), signal));
      const params = new URLSearchParams();
      const pending = new Map();
      const results = entries.map(({ kind, query }) => new Promise((resolve, reject) => {
        const path = pathFor(query);
        const cached = snapshots.get(path);
        params.set(kind, query);
        if (cached) params.set(kind + "_etag", cached.etag);
        pending.set(kind, { path, cached, resolve, reject });
      }));
      async function receive() {
        const type = "application/x-ndjson";
        const response = await request("/v1/operator/execution-pages?" + params, {
          signal, headers: { Accept: type }
        });
        if (response.status === 404) {
          executionPagesAvailable = false;
          for (const { path, resolve, reject } of pending.values()) read(path, signal).then(resolve, reject);
          return;
        }
        if (!response.ok || response.headers.get("content-type")?.split(";")[0] !== type) {
          throw new Error("Could not read execution pages (HTTP " + response.status + ").");
        }
        const decoder = new TextDecoder();
        const reader = response.body.getReader();
        let buffer = "";
        try {
          while (true) {
            const { value, done } = await reader.read();
            if (done) break;
            const lines = (buffer + decoder.decode(value, { stream: true })).split("\n");
            buffer = lines.pop();
            for (const line of lines) {
              const { section, status, etag, body } = JSON.parse(line);
              const target = pending.get(section);
              if (!target) continue;
              pending.delete(section);
              if (status === 304 && target.cached && etag === target.cached.etag) {
                target.resolve(target.cached.body);
              } else if (status === 200 && typeof etag === "string" && body) {
                // A newer standalone page read may have already replaced this snapshot.
                if (snapshots.get(target.path) === target.cached) remember(target.path, etag, body);
                target.resolve(body);
              } else {
                target.reject(new Error("Could not read " + section + " executions (status " + status + ")."));
              }
            }
          }
        } finally {
          await reader.cancel();
        }
        if (pending.size) throw new Error("Execution pages response ended early.");
      }
      receive().catch(error => {
        for (const { reject } of pending.values()) reject(error);
      });
      return results;
    }

    function write(path, { headers = {}, ...options }) {
      return request(path, {
        signal: readSignal(),
        ...options,
        headers: { Accept: "application/json", "Content-Type": "application/json", ...headers }
      });
    }

    return { read, write, executionPages };
  }

  window.PhalanxOperatorHttp = { client, credentials, updateWatcher, validToken: token => TOKEN.test(token) };
})();
