(() => {
  "use strict";

  const TOKEN = /^[A-Za-z0-9_-]{32,}$/;
  const REMEMBERED = "phalanx-scribe-owner-token";
  const { readSignal } = window.PhalanxOperatorHelpers;

  // Opt-in device memory for the owner token. Scribe renders untrusted content only as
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

  // rejected() runs when the server does not accept this client's token or Google session (401).
  // A 403 means valid access was refused by policy (for example a same-origin write check).
  // Bearer requests omit cookies; tokenless requests send the same-origin session cookie.
  function client(token, { rejected, session = false } = {}) {
    const snapshots = new Map();

    async function request(path, { headers = {}, ...options } = {}) {
      const response = await fetch(path, {
        redirect: "error", cache: "no-store", credentials: token ? "omit" : "same-origin",
        ...options,
        headers: { ...headers, ...(token ? { Authorization: "Bearer " + token } : {}) }
      });
      if ((token || session) && response.status === 401) rejected?.();
      return response;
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
          throw new Error(token ? "The server rejected the owner token."
            : session ? "The server rejected the Google session." : "The server requires an owner token.");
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
      const etag = response.headers.get("etag");
      if (etag) {
        snapshots.delete(path);
        snapshots.set(path, { etag, body });
        if (snapshots.size > 64) snapshots.delete(snapshots.keys().next().value);
      } else snapshots.delete(path);
      return body;
    }

    function write(path, { headers = {}, ...options }) {
      return request(path, {
        signal: readSignal(),
        ...options,
        headers: { Accept: "application/json", "Content-Type": "application/json", ...headers }
      });
    }

    return { read, write };
  }

  window.PhalanxOperatorHttp = { client, credentials, validToken: token => TOKEN.test(token) };
})();
