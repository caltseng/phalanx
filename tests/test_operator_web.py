from datetime import UTC, datetime, timedelta
from concurrent.futures import ThreadPoolExecutor
import json
from pathlib import Path
import shutil
import subprocess
from tempfile import TemporaryDirectory
import unittest
from urllib.error import HTTPError
from urllib.request import Request, urlopen



from fixtures import OWNER, REQUEST_TIMEOUT, RUNNER, ServerFixture, write_transaction

STATIC = Path(__file__).resolve().parents[1] / "server" / "assets"


@unittest.skipUnless(shutil.which("node"), "Node.js runs the browser helper")
class EndpointIndicatorTest(unittest.TestCase):

    def test_endpoint_labels_local_cloud_run_and_unknown_hosts(self):
        cases = {
            "http://127.0.0.1:8000/operator/": ("http://127.0.0.1:8000", "Local"),
            "http://localhost:8000/operator/queue": ("http://localhost:8000", "Local"),
            "http://[::1]:8000/operator/": ("http://[::1]:8000", "Local"),
            "https://scribe-123456789.us-east1.run.app/operator/":
                ("https://scribe-123456789.us-east1.run.app", "Cloud"),
            "https://scribe-abc123xyz-ue.a.run.app/operator/history?q=x":
                ("https://scribe-abc123xyz-ue.a.run.app", "Cloud"),
            "https://scribe.example.com/operator/": ("https://scribe.example.com", None),
            "https://run.app.example.com/operator/": ("https://run.app.example.com", None),
            "http://127.0.0.1.example.com/operator/": ("http://127.0.0.1.example.com", None),
        }
        script = (
            "globalThis.window = globalThis; globalThis.document = {};"
            "require('vm').runInThisContext(require('fs').readFileSync(process.argv[1], 'utf8'));"
            "const urls = JSON.parse(process.argv[2]);"
            "console.log(JSON.stringify(urls.map(u => window.PhalanxOperatorHelpers.endpoint(u))));"
        )
        output = subprocess.run(
            ["node", "-e", script, str(STATIC / "operator-helpers.js"), json.dumps(list(cases))],
            capture_output=True, text=True, check=True, timeout=REQUEST_TIMEOUT,
        ).stdout
        for (url, (origin, kind)), result in zip(cases.items(), json.loads(output), strict=True):
            with self.subTest(url=url):
                self.assertEqual((result["origin"], result["kind"]), (origin, kind))


@unittest.skipUnless(shutil.which("node"), "Node.js runs the browser helper")
class ScriptLoadErrorTest(unittest.TestCase):

    def test_a_script_that_fails_to_load_shows_the_reload_notice(self):
        script = r"""
const assert = require('node:assert/strict');
let listener;
globalThis.window = globalThis;
globalThis.addEventListener = (type, run, capture) => {
  assert.equal(type, 'error');
  assert.equal(capture, true, 'resource errors do not bubble');
  listener = run;
};
const notice = {hidden: true};
globalThis.document = {querySelector: selector => selector === '#operator-load-error' ? notice : null};
require(process.argv[1]);
listener({target: window});
listener({target: {tagName: 'IMG'}});
assert(notice.hidden);
listener({target: {tagName: 'SCRIPT'}});
assert(!notice.hidden);
"""
        result = subprocess.run(["node", "-e", script, str(STATIC / "operator-helpers.js")],
                                capture_output=True, text=True, timeout=REQUEST_TIMEOUT)
        self.assertEqual(result.returncode, 0, result.stderr)
        scripts = [line for line in (STATIC / "operator-board.html").read_text(encoding="utf-8").splitlines()
                   if "<script" in line]
        self.assertIn("operator-helpers.js", scripts[0], "The listener must run before the scripts it watches")
        self.assertIn("operator-shell.js", scripts[-1], "The last script reports a lost helpers script")

    def test_a_lost_helpers_script_shows_the_reload_notice(self):
        script = r"""
const assert = require('node:assert/strict');
globalThis.window = globalThis;
const notice = {hidden: true};
globalThis.document = {querySelector: selector => selector === '#operator-load-error' ? notice : null};
require(process.argv[1]);
assert(!notice.hidden);
"""
        result = subprocess.run(["node", "-e", script, str(STATIC / "operator-shell.js")],
                                capture_output=True, text=True, timeout=REQUEST_TIMEOUT)
        self.assertEqual(result.returncode, 0, result.stderr)


@unittest.skipUnless(shutil.which("node"), "Node.js runs the browser helper")
class RememberedTokenTest(unittest.TestCase):

    def test_revision_waits_for_safe_reload_and_does_not_loop(self):
        script = r"""
const assert = require('node:assert/strict');
globalThis.window = globalThis;
globalThis.document = {hidden: false};
globalThis.PhalanxOperatorHelpers = {};
let reloads = 0, safe = false, notice = false, status = 200;
const old = 'a'.repeat(64), next = 'b'.repeat(64);
globalThis.location = {reload() { reloads++; }};
globalThis.history = {state: {preserved: true}, replaceState(state) { this.state = state; }};
require(process.argv[1]);
const {client, updateWatcher} = PhalanxOperatorHttp;
const watcher = loaded => updateWatcher(loaded, {canReload: () => safe, notify: value => notice = value});
let revision = next;
globalThis.fetch = async () => new Response(status === 304 ? null : '{}', {
  status, headers: {'Content-Type': 'application/json', 'X-Scribe-Revision': revision, ETag: '"snapshot"'}
});
(async () => {
  const transport = client(null, {revisionChanged: watcher(old)});
  const read = () => transport.read('/v1/operator/overview');
  await read();
  assert(notice);
  assert.equal(reloads, 0);
  status = 304;
  revision = old;
  await read();
  assert(!notice);
  safe = true;
  document.hidden = true;
  revision = next;
  await read();
  assert(notice);
  assert.equal(reloads, 0);
  document.hidden = false;
  await read();
  assert.equal(reloads, 1);
  assert(history.state.preserved);
  watcher(old)(next);
  watcher(next)(old);
  assert.equal(reloads, 1);
})().catch(error => { console.error(error); process.exitCode = 1; });
"""
        result = subprocess.run(["node", "-e", script, str(STATIC / "operator-http.js")],
                                capture_output=True, text=True, timeout=REQUEST_TIMEOUT)
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_polling_slows_only_when_idle_and_resumes_on_visibility(self):
        script = r"""
const assert = require('node:assert/strict');
globalThis.window = globalThis;
globalThis.document = new EventTarget();
document.hidden = false;
for (const name of ['Helpers', 'Format', 'Rows', 'Detail']) window['PhalanxOperator' + name] = {};
let now = 0, next = 0;
const timers = new Map(), reads = [];
globalThis.performance = {now: () => now};
globalThis.setTimeout = (run, delay) => (timers.set(++next, {run, at: now + delay}), next);
globalThis.clearTimeout = id => timers.delete(id);
function advance(to) {
  for (const [id, timer] of timers) {
    if (timer.at > to) break;
    timers.delete(id);
    now = timer.at;
    timer.run();
  }
  now = to;
}
require(process.argv[1]);
const stop = PhalanxOperatorBoard.poll(() => reads.push(now));
advance(90000);
document.dispatchEvent(new Event('keydown'));
advance(210000);
assert.equal(reads.length, 15);
advance(450000);
assert.deepEqual(reads.slice(15), [270000, 330000, 390000, 450000]);
advance(475000);
document.dispatchEvent(new Event('pointerdown'));
advance(475000);
assert.equal(reads.at(-1), 475000);
document.hidden = true;
document.dispatchEvent(new Event('visibilitychange'));
assert.equal(timers.size, 0);
advance(600000);
assert.equal(reads.at(-1), 475000);
document.hidden = false;
document.dispatchEvent(new Event('visibilitychange'));
advance(615000);
assert.deepEqual(reads.slice(-2), [600000, 615000]);
stop();
assert.equal(timers.size, 0);
"""
        result = subprocess.run(["node", "-e", script, str(STATIC / "operator-board.js")],
                                capture_output=True, text=True, timeout=REQUEST_TIMEOUT)
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_execution_refresh_streams_independent_snapshots_and_falls_back_on_older_servers(self):
        script = r"""
globalThis.window = globalThis;
window.PhalanxOperatorHelpers = {};
require('vm').runInThisContext(require('fs').readFileSync(process.argv[1], 'utf8'));
const assert = require('node:assert/strict');
const entries = [
  {kind: 'open', query: 'limit=100&kind=open'},
  {kind: 'awaiting', query: 'limit=25&kind=closed&closed_view=awaiting_merge'},
  {kind: 'closed', query: 'limit=25&kind=closed&closed_view=recent'}
];
const calls = [];
const streams = [];
let older = false;
globalThis.fetch = async (path, options) => {
  calls.push({path, options});
  if (!path.startsWith('/v1/operator/execution-pages?')) return Response.json({items: []});
  if (older) return new Response(null, {status: 404});
  return new Response(new ReadableStream({start(controller) { streams.push(controller); }}),
    {headers: {'Content-Type': 'application/x-ndjson', 'X-Scribe-Revision': 'a'.repeat(64)}});
};
const send = (stream, ...parts) => stream.enqueue(new TextEncoder().encode(parts.map(part =>
  JSON.stringify(part) + '\n').join('')));
const part = (section, status, etag, body) => ({section, status, etag, body});
const params = i => new URLSearchParams(calls[i].path.split('?')[1]);
const signal = AbortSignal.timeout(3000);
(async () => {
  const revisions = [];
  const client = window.PhalanxOperatorHttp.client(null, {revisionChanged: revision => revisions.push(revision)});
  const pages = client.executionPages(entries, signal);
  assert.equal(calls.length, 1);
  assert.equal(params(0).get('awaiting'), entries[1].query);
  const open = part('open', 200, 'open1', {items: ['first'], next_cursor: 'next'});
  send(streams[0], open);
  const snapshot = await pages[0];
  assert.deepEqual(snapshot, open.body);
  assert.deepEqual(revisions, ['a'.repeat(64)]);
  const later = '/v1/operator/executions?' + entries[0].query + '&cursor=' + snapshot.next_cursor;
  await client.read(later, signal);
  assert.equal(calls[1].path, later);
  send(streams[0], part('awaiting', 200, 'waiting1', {items: []}), part('closed', 200, 'recent1', {items: ['old']}));
  streams[0].close();
  await Promise.all(pages);

  const unchanged = client.executionPages(entries, signal);
  assert.equal(calls.length, 3);
  assert.deepEqual(entries.map(({kind}) => params(2).get(kind + '_etag')), ['open1', 'waiting1', 'recent1']);
  send(streams[1], part('open', 304, 'open1'), part('awaiting', 304, 'waiting1'), part('closed', 304, 'recent1'));
  streams[1].close();
  const originals = await Promise.all(pages);
  (await Promise.all(unchanged)).forEach((value, i) => assert.strictEqual(value, originals[i]));

  const mixed = client.executionPages(entries, signal);
  const mixedResults = Promise.allSettled(mixed);
  send(streams[2], part('open', 304, 'open1'), part('awaiting', 500),
    part('closed', 200, 'recent2', {items: ['new']}));
  streams[2].close();
  const [same, failed, changed] = await mixedResults;
  assert.strictEqual(same.value, snapshot);
  assert.equal(failed.status, 'rejected');
  assert.deepEqual(changed.value, {items: ['new']});
  assert.equal(calls.length, 4);

  const disconnected = client.executionPages(entries, signal);
  const disconnectedResults = Promise.allSettled(disconnected);
  assert.equal(params(4).get('awaiting_etag'), 'waiting1');
  assert.equal(params(4).get('closed_etag'), 'recent2');
  send(streams[3], part('open', 304, 'open1'));
  streams[3].close();
  assert.deepEqual((await disconnectedResults).map(result => result.status), ['fulfilled', 'rejected', 'rejected']);

  older = true;
  await Promise.all(client.executionPages(entries, signal));
  assert.equal(calls.length, 9);
  assert.deepEqual(calls.slice(6).map(call => call.options.headers['If-None-Match']), ['open1', 'waiting1', 'recent2']);
  await Promise.all(client.executionPages(entries, signal));
  assert.equal(calls.length, 12);
})().then(() => console.log('ok')).catch(error => { console.error(error); process.exitCode = 1; });
"""
        result = subprocess.run(["node", "-e", script, str(STATIC / "operator-http.js")],
                                capture_output=True, text=True, timeout=REQUEST_TIMEOUT)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.strip(), "ok")

    def test_remembered_token_survives_reload_and_clears_on_sign_out_or_rejection(self):
        script = r"""
globalThis.window = globalThis; globalThis.document = {};
const vm = require('vm'), fs = require('fs');
const load = () => { for (const f of process.argv.slice(1)) vm.runInThisContext(fs.readFileSync(f, 'utf8')); };
const data = new Map();
globalThis.localStorage = {
  getItem: k => data.has(k) ? data.get(k) : null,
  setItem: (k, v) => data.set(k, String(v)), removeItem: k => data.delete(k)
};
const token = 'o'.repeat(32), out = {};
load();
let store = window.PhalanxOperatorHttp.credentials();
out.empty = store.load();
out.saved = store.save(token);
load();  // a refresh reloads the scripts against the same browser storage
store = window.PhalanxOperatorHttp.credentials();
out.reloaded = store.load();
out.signOut = store.forget();
out.afterSignOut = store.load();
out.signOutAgain = store.forget();
data.set('phalanx-scribe-owner-token', 'not a token');
out.invalid = store.load();
out.invalidKept = data.has('phalanx-scribe-owner-token');
store.save(token);
let rejected = 0, sent;
const statuses = [403, 401];
globalThis.fetch = async (path, options) => {
  sent = options; return { status: statuses.shift(), ok: false, headers: new Map() };
};
const source = window.PhalanxOperatorHttp.client(token, {
  rejected() { rejected++; if (store.load() === token) store.forget(); }
});
source.write('/operator/api/dispatch/settings', {}).then(response => {
  out.policy = [response.status, rejected, store.load() === token];
  return source.read('/operator/api/board', undefined);
}).catch(e => {
  out.error = e.message; out.rejected = rejected; out.afterReject = store.load();
  out.credentials = sent.credentials; out.auth = sent.headers.Authorization === 'Bearer ' + token;
  let blocked = window.PhalanxOperatorHttp.credentials({
    getItem() { throw new Error('denied'); }, setItem() { throw new Error('denied'); },
    removeItem() { throw new Error('denied'); }
  });
  out.blocked = [blocked.load(), blocked.save(token), blocked.forget()];
  console.log(JSON.stringify(out));
});
"""
        output = subprocess.run(
            ["node", "-e", script, str(STATIC / "operator-helpers.js"), str(STATIC / "operator-http.js")],
            capture_output=True, text=True, check=True, timeout=REQUEST_TIMEOUT,
        ).stdout
        self.assertEqual(json.loads(output), {
            "empty": None, "saved": True, "reloaded": "o" * 32,
            "signOut": True, "afterSignOut": None, "signOutAgain": False,
            "invalid": None, "invalidKept": False, "policy": [403, 0, True],
            "error": "The server rejected the access token.", "rejected": 1, "afterReject": None,
            "credentials": "omit", "auth": True, "blocked": [None, False, False],
        })

    def test_google_session_client_sends_cookie_without_bearer_and_ends_on_rejection(self):
        script = r"""
globalThis.window = globalThis; globalThis.document = {};
const vm = require('vm'), fs = require('fs');
for (const f of process.argv.slice(1)) vm.runInThisContext(fs.readFileSync(f, 'utf8'));
const sent = [];
const statuses = [200, 401];
globalThis.fetch = async (path, options) => {
  sent.push(options); const status = statuses.shift();
  return { status, ok: status === 200, headers: new Map([['content-type', 'application/json']]),
           json: async () => ({ role: 'owner' }) };
};
let rejected = 0;
const source = window.PhalanxOperatorHttp.client(null, { session: true, rejected() { rejected++; } });
source.read('/v1/owner/status', undefined).then(first => source.read('/v1/flags', undefined).catch(e => {
  console.log(JSON.stringify({ first, error: e.message, rejected,
    credentials: sent.map(o => o.credentials), bearer: sent.some(o => 'Authorization' in o.headers) }));
}));
"""
        output = subprocess.run(
            ["node", "-e", script, str(STATIC / "operator-helpers.js"), str(STATIC / "operator-http.js")],
            capture_output=True, text=True, check=True, timeout=REQUEST_TIMEOUT,
        ).stdout
        self.assertEqual(json.loads(output), {
            "first": {"role": "owner"}, "error": "The server rejected the Google session.", "rejected": 1,
            "credentials": ["same-origin", "same-origin"], "bearer": False,
        })

    def test_viewer_source_keeps_board_reads_and_drops_every_write(self):
        script = r"""
globalThis.window = globalThis; globalThis.document = {};
require('vm').runInThisContext(require('fs').readFileSync(process.argv[1], 'utf8'));
const names = ['overview', 'list', 'detail', 'report', 'flags', 'captains', 'boardAccess', 'scoutSettings',
  'create', 'repositories', 'capacity', 'saveCapacity', 'saveScoutSettings', 'decideScout',
  'mergeAuthorizations', 'authorizeMerge', 'withdrawMerge'];
const source = Object.fromEntries(names.map(name => [name, () => name]));
const viewer = window.PhalanxOperatorHelpers.readOnly(source);
console.log(JSON.stringify({ same: viewer === source, readOnly: viewer.readOnly,
  kept: names.filter(name => typeof viewer[name] === 'function') }));
"""
        output = subprocess.run(
            ["node", "-e", script, str(STATIC / "operator-helpers.js")],
            capture_output=True, text=True, check=True, timeout=REQUEST_TIMEOUT,
        ).stdout
        self.assertEqual(json.loads(output), {"same": True, "readOnly": True, "kept": [
            "overview", "list", "detail", "report", "flags", "captains", "boardAccess", "scoutSettings"]})


class OperatorWebTest(ServerFixture, unittest.TestCase):

    def test_local_dashboard_settings_share_authority_and_canonical_validation(self):
        directory = self.enterContext(TemporaryDirectory())
        self.start_server(Path(directory) / "local-settings.sqlite3", PHALANX_LOCAL_BOARD="1")
        api = "/v1/dispatch/settings"
        board = "/operator/api/dispatch/settings"
        self.assertEqual(self.request(api, OWNER, {"paused": True},
                                      method="PUT")[0], 200)
        self.assertEqual(self.get(board)[1]["max_writers"], 10)
        headers = {"Origin": self.url, "Sec-Fetch-Site": "same-origin"}
        status, saved = self.request(board, body={"max_writers": 2, "max_building_writers": 1},
                                     headers=headers, method="PUT")
        self.assertEqual((status, saved["max_writers"], saved["paused"]), (200, 2, True))
        self.assertEqual(saved["max_building_writers"], 1)
        self.assertEqual(self.request(board, body={"max_building_writers": 3},
                                      headers=headers, method="PUT")[0], 409)
        for value in (0, -1, None, True, 2.5, "2"):
            self.assertEqual(self.request(board, body={"max_writers": value},
                                          headers=headers, method="PUT")[0], 422)
        self.assertEqual(self.request(board, body={"max_slots": 2},
                                      headers=headers, method="PUT")[0], 422)
        for override in (
            {"Origin": "null"}, {"Origin": "https://evil.example"},
            {"Sec-Fetch-Site": "cross-site"}, {"Sec-Fetch-Site": "same-site"},
            {"Host": "localhost.evil.example"}, {"Forwarded": "for=127.0.0.1"},
            {"X-Forwarded-For": "127.0.0.1"}, {"X-Forwarded-Host": "localhost"},
        ):
            with self.subTest(override=override):
                self.assertIn(self.request(board, body={"max_writers": 9},
                                           headers=headers | override, method="PUT")[0], (401, 403))
        self.assertEqual(self.request(board, body={"max_writers": 9}, method="PUT")[0], 403)
        self.assertEqual(self.request(api, body={"max_writers": 9},
                                      headers=headers, method="PUT")[0], 401)
        for token, status in ((RUNNER, 403), ("x" * 32, 401)):
            self.assertEqual(self.request(board, token, {"max_writers": 9},
                                          headers=headers, method="PUT")[0], status)
        self.assertEqual(self.request(board, OWNER, {"max_writers": 9},
                                      headers={"Origin": "null"}, method="PUT")[0], 403)
        self.assertEqual(self.get(api)[1], saved)

    def test_local_dashboard_create_reuses_validated_idempotent_intake(self):
        directory = self.enterContext(TemporaryDirectory())
        self.start_server(Path(directory) / "local-create.sqlite3", PHALANX_LOCAL_BOARD="1")
        self.assertEqual(self.request("/v1/repositories", OWNER, {
            "id": "example", "remote": "https://github.com/example/project.git",
        })[0], 200)
        self.assertEqual(self.get("/operator/api/repositories")[1][0]["id"], "example")
        body = {"repository_id": "example", "goal": "Tokenless localhost creation",
                "target": "ready_for_check_in", "publication_mode": "draft"}
        headers = {"Origin": self.url, "Sec-Fetch-Site": "same-origin",
                   "Idempotency-Key": "local-create"}
        status, error = self.request("/operator/api/items", body=dict(body, goal=" "), headers=headers)
        self.assertEqual(status, 422)
        self.assertEqual(error["detail"][0]["loc"], ["body", "goal"])
        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(lambda _: self.request(
                "/operator/api/items", body=body, headers=headers), range(2)))
        self.assertEqual(results[0][0], 201)
        self.assertEqual(results[0], results[1])
        state = results[0][1]["execution"]["state"]
        self.assertEqual((state["target"], state["publication_mode"]),
                         ("ready_for_check_in", "draft"))
        self.assertEqual(self.request("/operator/api/items", body=dict(body, goal="Changed"),
                                      headers=headers)[0], 409)
        for token, status in ((RUNNER, 403), ("x" * 32, 401)):
            self.assertEqual(self.request("/operator/api/items", token, body, headers)[0], status)
        for overrides in (
            {"Origin": "https://evil.example"}, {"Origin": "null"},
            {"Sec-Fetch-Site": "cross-site"}, {"Sec-Fetch-Site": "same-site"},
            {"Host": "localhost.evil.example"}, {"Host": "127.0.0.1.nip.io"},
            {"Forwarded": "for=127.0.0.1;host=localhost"},
            {"X-Forwarded-For": "127.0.0.1"}, {"X-Forwarded-Host": "localhost"},
            {"X-Forwarded-Proto": "http"}, {"X-Real-IP": "127.0.0.1"},
            {"Authorization": "Basic not-a-bearer"},
        ):
            with self.subTest(overrides=overrides):
                self.assertIn(self.request("/operator/api/items", body=body,
                                           headers=headers | overrides)[0], (401, 403))
        for read_headers in ({"Origin": "null"}, {"Sec-Fetch-Site": "cross-site"},
                             {"Host": "evil.example"}, {"X-Forwarded-For": "127.0.0.1"}):
            self.assertIn(self.request("/operator/api/repositories", headers=read_headers)[0], (401, 403))
        self.assertEqual(self.request("/operator/api/items", body=body)[0], 403)
        self.assertEqual(self.request("/v1/items", body=body)[0], 401)
        for path in ("/v1/repositories", "/v1/owner/status", "/v1/runner/status"):
            self.assertEqual(self.get(path)[0], 401)
        self.assertEqual(self.request("/v1/repositories", body={
            "id": "unauthorized", "remote": "https://github.com/example/unauthorized.git",
        })[0], 401)
        self.assertEqual(len(self.get("/v1/operator/executions")[1]["items"]), 1)

    def test_scout_frequency_uses_canonical_validation_revision_and_board_authority(self):
        directory = self.enterContext(TemporaryDirectory())
        self.start_server(Path(directory) / "scout-settings.sqlite3", PHALANX_LOCAL_BOARD="1")
        self.request("/v1/repositories", OWNER, {"id": "example", "remote": "https://github.com/example/project.git"})
        board = "/operator/api/issue-scout/settings"
        headers = {"Origin": self.url, "Sec-Fetch-Site": "same-origin"}
        body = {"expected_revision": 0, "enabled": True, "cadence_minutes": 60,
                "author_login": "configured-owner", "author_id": 42, "repositories": ["example"]}
        code, configured = self.request(board, body=body, headers=headers, method="PUT")
        self.assertEqual(code, 200, configured)
        body["expected_revision"] = configured["settings"]["revision"]
        for value in (0, 5, 16, None, True, 2.5, "30"):
            invalid = dict(body, cadence_minutes=value)
            self.assertEqual(self.request(board, body=invalid, headers=headers, method="PUT")[0], 422)
        for override in ({"Origin": "null"}, {"Origin": "https://evil.example"},
                         {"Sec-Fetch-Site": "cross-site"}, {"X-Forwarded-For": "127.0.0.1"}):
            self.assertIn(self.request(board, body=body, headers=headers | override, method="PUT")[0], (401, 403))
        self.assertEqual(self.request(board, body=body, method="PUT")[0], 403)
        self.assertEqual(self.request(board, RUNNER, body, headers, method="PUT")[0], 403)
        self.assertEqual(self.request("/v1/issue-scout/settings", body=body, headers=headers, method="PUT")[0], 401)
        for cadence in (15, 30, 60, 180, 360, 720, 1440):
            body["cadence_minutes"] = cadence
            code, saved = self.request(board, body=body, headers=headers, method="PUT")
            self.assertEqual(code, 200, saved)
            self.assertEqual(saved["settings"]["cadence_minutes"], cadence)
            self.assertEqual(saved["settings"]["due_at"], configured["settings"]["due_at"])
            self.assertEqual(self.get("/v1/issue-scout")[1], saved)
            self.assertEqual(self.request(board, body=body, headers=headers, method="PUT")[0], 409)
            body["expected_revision"] = saved["settings"]["revision"]

    def test_nonlocal_dashboard_stays_owner_authenticated(self):
        directory = self.enterContext(TemporaryDirectory())
        self.start_server(Path(directory) / "remote-create.sqlite3")
        self.assertEqual(self.request("/v1/repositories", OWNER, {
            "id": "example", "remote": "https://github.com/example/project.git",
        })[0], 200)
        body = {"repository_id": "example", "goal": "Authenticated CLI and dashboard"}
        for token, status in ((None, 401), (RUNNER, 403), (OWNER, 200)):
            self.assertEqual(self.get("/operator/api/repositories", token)[0], status)
        for token, status in ((None, 401), (RUNNER, 403), (OWNER, 201)):
            self.assertEqual(self.request("/operator/api/items", token, body)[0], status)
        for token, status in ((None, 401), (RUNNER, 403), (OWNER, 200)):
            self.assertEqual(self.get("/operator/api/dispatch/settings", token)[0], status)
            self.assertEqual(self.request("/operator/api/dispatch/settings", token,
                                          {"max_writers": 3, "max_building_writers": 2},
                                          method="PUT")[0], status)
        self.assertEqual(self.request("/operator/api/items", OWNER, body, {
            "Host": "hosted.example", "X-Forwarded-For": "203.0.113.8",
        })[0], 201)
        self.assertEqual(self.request("/operator/api/items", OWNER, body, {
            "Origin": "null", "Sec-Fetch-Site": "cross-site",
        })[0], 403)

    def test_dashboard_authority_checks_actual_peer_and_origin(self):
        directory = self.enterContext(TemporaryDirectory())
        self.start_server(Path(directory) / "authority.sqlite3", PHALANX_LOCAL_BOARD="1")
        for host, origin, site, expected in (
            ("localhost:8000", "http://localhost:8000", "same-origin", 200),
            ("[::1]:8000", "http://[::1]:8000", "same-origin", 200),
            ("evil.example", "http://evil.example", "same-origin", 401),
            ("localhost:8000", "http://localhost:8001", "same-origin", 403),
            ("localhost:8000", "null", "same-origin", 403),
            ("localhost:8000", None, "same-origin", 403),
            ("localhost:8000", "http://localhost:8000", "cross-site", 403),
        ):
            with self.subTest(host=host, origin=origin, site=site):
                headers = {"Host": host, "Sec-Fetch-Site": site}
                if origin is not None:
                    headers["Origin"] = origin
                self.assertEqual(self.request("/operator/api/dispatch/settings", body={"paused": False},
                                              headers=headers, method="PUT")[0], expected)

    def test_owner_intake_from_board_is_validated_idempotent_and_same_origin(self):
        directory = self.enterContext(TemporaryDirectory())
        self.start_server(Path(directory) / "create.sqlite3", PHALANX_LOCAL_BOARD="1")
        self.assertEqual(self.request("/v1/repositories", OWNER, {
            "id": "example", "remote": "https://github.com/example/project.git",
        })[0], 200)
        self.assertEqual(self.get("/v1/repositories", OWNER)[1][0]["id"], "example")
        body = {"repository_id": "example", "goal": "**Queued from Scribe**",
                "acceptance_criteria": ["Visible on board"], "label": "PH-29b"}
        headers = {"Origin": self.url, "Sec-Fetch-Site": "same-origin",
                   "Idempotency-Key": "scribe-create"}
        for token, status in ((None, 401), (RUNNER, 403), ("x" * 32, 401)):
            self.assertEqual(self.request("/v1/items", token, body, headers)[0], status)
        for origin, site in (("https://evil.example", "cross-site"), ("null", "same-origin"),
                             (self.url + ".evil.example", "same-origin"),
                             (self.url, "same-site"), (None, "same-origin")):
            cross = dict(headers, **{"Sec-Fetch-Site": site})
            if origin is None:
                cross.pop("Origin")
            else:
                cross["Origin"] = origin
            self.assertEqual(self.request("/v1/items", OWNER, body, cross)[0], 403)
        self.assertEqual(self.request("/v1/items", OWNER, body, {
            "Origin": "https://evil.example",
        })[0], 403)
        status, error = self.request("/v1/items", OWNER, dict(body, goal=" "), headers)
        self.assertEqual(status, 422)
        self.assertEqual(error["detail"][0]["loc"], ["body", "goal"])
        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(
                lambda _: self.request("/v1/items", OWNER, body, headers), range(2)))
        self.assertEqual(results[0][0], 201)
        self.assertEqual(results[0], results[1])
        item = results[0][1]
        self.assertEqual(item["execution"]["state"]["status"], "queued")
        self.assertEqual(item["execution"]["state"]["target"], "checked_in")
        self.assertEqual(self.request("/v1/items", OWNER, body, headers), results[0])
        page = self.get("/v1/operator/executions")[1]
        self.assertEqual([row["item_id"] for row in page["items"]], [item["id"]])

    def test_board_captain_read_uses_server_liveness(self):
        directory = self.enterContext(TemporaryDirectory())
        path = Path(directory) / "captains.sqlite3"
        self.start_server(path, PHALANX_LOCAL_BOARD="1")
        now = datetime.now(UTC)
        ids = {}
        for kind in ("live", "other", "stale", "ended"):
            code, row = self.request("/v1/captains", RUNNER, {
                "session_ref": {
                    "live": "codex://threads/12345678-1234-1234-1234-123456789abc",
                    "other": "ghapp://sessions/12345678-1234-1234-1234-123456789abc",
                }.get(kind, kind), "charter_revision": "test"})
            self.assertEqual(code, 201, row)
            ids[kind] = row["id"]
        for kind in ("live", "other"):
            route = f"/v1/captains/{ids[kind]}"
            beat = {"charter_revision": "test", "state": "active", "wake_count": 0}
            code, row = self.request(route, RUNNER, {
                **beat, "pickup": {"machine_name": "workstation"}}, method="PUT")
            self.assertEqual(code, 200, row)
            self.assertEqual(row["machine_name"], "workstation")
            code, row = self.request(route, RUNNER, {**beat, "pickup": {}}, method="PUT")
            self.assertEqual(code, 200, row)
            self.assertEqual(row["machine_name"], "workstation")
        for name in ("workstation.office.example", "a" * 64):
            code, detail = self.request(route, RUNNER, {
                **beat, "pickup": {"machine_name": name}}, method="PUT")
            self.assertEqual(code, 422, detail)
        with write_transaction(path) as db:
            db.execute("UPDATE captains SET heartbeat_at=? WHERE id=?",
                       ((now - timedelta(minutes=15) - timedelta(seconds=1)).isoformat(), ids["stale"]))
            db.execute("UPDATE captains SET state='ended' WHERE id=?", (ids["ended"],))
            expected = {ids[kind]: kind in {"live", "other"} for kind in ids}
        status, page = self.get("/v1/captains?limit=25")
        self.assertEqual(status, 200)
        rows = {row["id"]: row for row in page["captains"]}
        self.assertEqual({key: row["live"] for key, row in rows.items()}, expected)
        self.assertEqual({key: row["stale"] for key, row in rows.items()},
                         {key: key == ids["stale"] for key in rows})
        self.assertEqual(rows[ids["live"]]["session_link"]["url"],
                         "codex://threads/12345678-1234-1234-1234-123456789abc")
        self.assertEqual(rows[ids["live"]]["runtime"], "codex")
        self.assertEqual(rows[ids["other"]]["runtime"], "copilot-app")
        self.assertEqual(rows[ids["live"]]["machine_name"], rows[ids["other"]]["machine_name"])
        self.assertIsNone(rows[ids["ended"]]["session_link"]["url"])
        self.assertNotIn("machine_name", rows[ids["ended"]])

    def test_board_writer_link_uses_recorded_host_and_keeps_invalid_url_unavailable(self):
        from fixtures import claim_stage

        directory = self.enterContext(TemporaryDirectory())
        path = Path(directory) / "writer-links.sqlite3"
        self.start_server(path, PHALANX_LOCAL_BOARD="1")
        self.assertEqual(self.request("/v1/repositories", OWNER, {
            "id": "example", "remote": "https://github.com/example/project.git",
        })[0], 200)
        status, item = self.request("/v1/items", OWNER, {
            "repository_id": "example", "goal": "Recorded writer link",
        })
        self.assertEqual(status, 201)
        claim_stage(self, item["id"], "x" * 32)
        identity = "12345678-1234-1234-1234-123456789abc"
        with write_transaction(path) as db:
            db.execute("UPDATE writers SET runtime='codex', session_id=?", (identity,))
        row = self.get("/v1/operator/executions?limit=1")[1]["items"][0]
        self.assertEqual(row["writer"]["session_link"], {
            "url": "codex://threads/" + identity,
            "reason": "recorded session; existence unverified",
        })
        with write_transaction(path) as db:
            db.execute("UPDATE writers SET session_url=?", ("ghapp://sessions/" + identity,))
        row = self.get("/v1/operator/executions?limit=1")[1]["items"][0]
        self.assertIsNone(row["writer"]["session_link"]["url"])

    def test_shell_and_assets_preserve_api_authentication(self):
        directory = self.enterContext(TemporaryDirectory())
        self.start_server(Path(directory) / "operator.sqlite3")
        for route in ("/operator/", "/operator/queue?repository=example", "/operator/history",
                      f"/operator/items/{'1' * 32}", f"/operator/executions/{'2' * 32}"):
            with self.subTest(route=route), urlopen(self.url + route, timeout=REQUEST_TIMEOUT) as response:
                self.assertEqual(response.headers.get_content_type(), "text/html")
                self.assertIn("connect-src 'self'", response.headers["Content-Security-Policy"])
                self.assertIn("img-src 'self' data:;", response.headers["Content-Security-Policy"])
                self.assertEqual(response.headers["Referrer-Policy"], "no-referrer")
                shell = response.read().decode("utf-8")
        self.assertEqual(self.get("/operator/items/invalid")[0], 422)
        self.assertIn('<p id="operator-endpoint"></p>', shell)
        self.assertEqual(self.get("/operator/executions/invalid")[0], 422)
        self.assertEqual(self.get("/operator/runners")[0], 404)
        for asset, marker in (
            ("operator-board.css", ".phalanx-board"),
            ("operator-board.js", "PhalanxOperatorBoard"),
            ("operator-helpers.js", "PhalanxOperatorHelpers"),
            ("operator-markdown.js", "PhalanxMarkdown"),
            ("operator-http.js", "PhalanxOperatorHttp"),
            ("operator-shell.js", "/v1/operator/executions"),
        ):
            path = f"/operator/assets/{asset}"
            self.assertIn(path, shell)
            with urlopen(self.url + path, timeout=REQUEST_TIMEOUT) as response:
                content = response.read().decode("utf-8")
                self.assertIn(marker, content)
                self.assertNotIn(OWNER, content)
                self.assertNotIn(RUNNER, content)

        self.assertNotIn(OWNER, shell)
        self.assertNotIn(RUNNER, shell)
        self.assertEqual(self.get("/v1/owner/status")[0], 401)
        self.assertEqual(self.get("/v1/owner/status", RUNNER)[0], 403)
        self.assertEqual(self.get("/v1/owner/status", OWNER), (200, {"role": "owner"}))
        self.assertEqual(self.get("/v1/operator/executions")[0], 401)
        revision = shell.split('name="scribe-revision" content="', 1)[1].split('"', 1)[0]
        self.assertRegex(revision, r"^[a-f0-9]{64}$")
        overview = Request(self.url + "/v1/operator/overview", headers={"Authorization": f"Bearer {OWNER}"})
        with urlopen(overview, timeout=REQUEST_TIMEOUT) as response:
            self.assertEqual(response.headers["X-Scribe-Revision"], revision)
            overview.add_header("If-None-Match", response.headers["ETag"])
        with self.assertRaises(HTTPError) as error:
            urlopen(overview, timeout=REQUEST_TIMEOUT)
        with error.exception as response:
            self.assertEqual(response.code, 304)
            self.assertEqual(response.headers["X-Scribe-Revision"], revision)

    @unittest.skipUnless(shutil.which("node"), "Node.js runs the cached-shell script sequence")
    def test_cached_shell_bootstraps_without_split_script_tags(self):
        directory = self.enterContext(TemporaryDirectory())
        self.start_server(Path(directory) / "operator.sqlite3")
        # A cached pre-split shell loads only these two scripts before the board API is used.
        assets = {}
        for name in ("operator-helpers.js", "operator-board.js"):
            url = f"{self.url}/operator/assets/{name}"
            with urlopen(url, timeout=REQUEST_TIMEOUT) as response:
                assets[url] = response.read().decode("utf-8")
        script = """
const fs = require('node:fs'), vm = require('node:vm');
globalThis.window = globalThis;
globalThis.document = {};
for (const [src, code] of Object.entries(JSON.parse(fs.readFileSync(0, 'utf8')))) {
  document.currentScript = { src };
  vm.runInThisContext(code, { filename: src });
}
require('node:assert/strict').equal(typeof window.PhalanxOperatorBoard.mount, 'function');
"""
        subprocess.run(["node", "-e", script], input=json.dumps(assets), text=True, check=True,
                       timeout=REQUEST_TIMEOUT)

    def test_shared_brand_asset_is_served_and_readme_uses_static_lockup(self):
        directory = self.enterContext(TemporaryDirectory())
        self.start_server(Path(directory) / "brand.sqlite3")
        with urlopen(self.url + "/operator/assets/phalanx-brand.svg",
                     timeout=REQUEST_TIMEOUT) as response:
            self.assertEqual(response.headers.get_content_type(), "image/svg+xml")
            asset = response.read().decode("utf-8")
        from xml.etree import ElementTree
        root = ElementTree.fromstring(asset)
        ids = {node.attrib["id"] for node in root.iter() if "id" in node.attrib}
        self.assertTrue({"field", "rim", "rim-cap", "chevron", "tip-outline", "shield"} <= ids)
        for node in root.iter():
            if node.tag.endswith("use"):
                self.assertTrue(node.attrib["href"].startswith("#"))
                self.assertIn(node.attrib["href"][1:], ids)
        repo = Path(__file__).resolve().parents[1]
        readme = (repo / "README.md").read_text(encoding="utf-8")
        self.assertIn('src="server/assets/phalanx-brand.svg"', readme)
        self.assertNotIn("<script", asset)
        self.assertNotIn("<style", asset)

    def test_board_compaction_counts_survive_a_server_restart_and_legacy_heartbeat(self):
        directory = self.enterContext(TemporaryDirectory())
        path = Path(directory) / "counts.sqlite3"
        server = self.start_server(path, PHALANX_LOCAL_BOARD="1")
        status, captain = self.request("/v1/captains", RUNNER, {
            "session_ref": "native-session", "charter_revision": "charter",
        })
        self.assertEqual(status, 201)
        route = f"/v1/captains/{captain['id']}"
        beat = {"charter_revision": "charter", "wake_count": 4, "state": "active"}
        self.assertEqual(self.request(route, RUNNER, dict(beat, compaction_count=2),
                                      method="PUT")[0], 200)
        self.stop_server(server)
        self.start_server(path, PHALANX_LOCAL_BOARD="1")
        self.assertEqual(self.request(route, RUNNER, beat, method="PUT")[0], 200)
        for row in (self.get(route)[1], self.get("/v1/captains")[1]["captains"][0]):
            self.assertEqual(row["compaction_count"], 2)
            self.assertTrue(row["live"])
            self.assertEqual(row["wake_count"], 4)

    def test_local_board_reads_without_token_only_for_local_hosts(self):
        board = "/v1/operator/executions"
        report = f"/v1/items/{'0' * 32}/executions/{'1' * 32}/report"
        directory = self.enterContext(TemporaryDirectory())
        self.start_server(Path(directory) / "local.sqlite3", PHALANX_LOCAL_BOARD="1")
        port = self.url.rpartition(":")[2]
        for host in ("127.0.0.1", f"127.0.0.1:{port}", f"localhost:{port}", f"[::1]:{port}"):
            with self.subTest(host=host):
                status, page = self.request(board, headers={"Host": host})
                self.assertEqual((status, page["items"]), (200, []))
        self.assertEqual(self.get(f"{board}/{'1' * 32}/timeline")[0], 404)
        self.assertEqual(self.get(report)[0], 404)
        for host in ("evil.example", f"evil.example:{port}", "localhost.evil.example", "127.0.0.1.nip.io"):
            with self.subTest(host=host):
                self.assertEqual(self.request(board, headers={"Host": host})[0], 401)
                self.assertEqual(self.request(report, headers={"Host": host})[0], 401)
        self.assertEqual(self.get(board, "x" * 32)[0], 401)
        item_route = f"/v1/operator/items/{'0' * 32}"
        self.assertEqual(self.get(item_route)[0], 404)
        self.assertEqual(self.request(item_route, headers={"Host": "evil.example"})[0], 401)
        for path in ("/v1/owner/status", "/v1/runner/status", "/v1/repositories",
                     f"/v1/items/{'0' * 32}"):
            with self.subTest(path=path):
                self.assertEqual(self.get(path)[0], 401)
        self.assertEqual(self.request("/v1/items", body={"goal": "x"})[0], 401)
        self.assertEqual(self.request("/v1/writer/attempt", body={}, method="POST")[0], 401)
        self.assertEqual(self.get("/v1/dispatch/settings")[1]["max_writers"], 10)
        self.assertEqual(self.request("/v1/dispatch/settings",
                                      headers={"Host": "evil.example"})[0], 401)
        self.assertEqual(self.request("/v1/dispatch/settings", body={"max_writers": 9},
                                      method="PUT")[0], 401)
