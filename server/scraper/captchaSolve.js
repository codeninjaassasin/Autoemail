'use strict';

// Solve an hCaptcha on a page that is already open (scrape and ▶ visits).
//
// The solver is its own service (solver/service/server.js, systemd unit
// autoemail-solver, http://127.0.0.1:4990/solver; SOLVER_URL overrides).
// The visit's browser runs with a local CDP port. When the reply gate shows a
// captcha, this tags the visit's tab (window.name) and asks the service to
// solve it: the service attaches to that browser, asks hCaptcha for a fresh
// challenge and solves it on the SAME tab and proxy. Craigslist's page then
// sends the token itself and the reply options appear; the visit reads the
// relay as usual.

const fs = require('fs');
const net = require('net');
const path = require('path');

const ROOT = path.join(__dirname, '..', '..');
const SOLVER_URL = (process.env.SOLVER_URL || 'http://127.0.0.1:4990').replace(/\/+$/, '');

const running = new Map(); // job id -> { url, proxy, startedAt } (this server's own solves)
let health = null; // the service's GET /solver answer, refreshed every few seconds
let healthWhy = 'solver service not reached yet';

async function call(method, p, body, timeoutMs = 10000) {
  const res = await fetch(SOLVER_URL + p, {
    method,
    headers: body ? { 'content-type': 'application/json' } : {},
    body: body ? JSON.stringify(body) : undefined,
    signal: AbortSignal.timeout(timeoutMs),
  });
  const json = await res.json().catch(() => ({}));
  return { status: res.status, json };
}

async function refreshHealth() {
  try {
    const { json } = await call('GET', '/solver', null, 5000);
    health = json;
    healthWhy = '';
  } catch (err) {
    health = null;
    healthWhy = `solver service unreachable at ${SOLVER_URL} (${err.cause ? err.cause.code || err.cause.message : err.message})`;
  }
}
refreshHealth();
setInterval(refreshHealth, 5000).unref();

// The service can solve at all (reached, installed, an engine set up). Before
// its first answer this is true, so hCaptcha's calls are routed as for a solve.
function enabled() {
  return health ? health.enabled !== false : true;
}

function available() {
  if (!health) return { ok: false, why: healthWhy };
  if (!health.ready || health.free === 0) return { ok: false, why: health.why || 'all solvers are busy' };
  return { ok: true };
}

// Solve the captcha on `page` (its browser must have CDP on `cdpPort`).
// Returns { started, ready, done, kill } where done resolves to
// { signal: 'success' | 'failure' | 'timeout' | 'no-challenge' | 'error' | ..., message, seconds }.
// started is false (with a reason) when no solve could start.
// `gate` ({ service, nonce, siteKey } from Craigslist's init answer): see
// SOLVER_OWN_WIDGET in solver/service/core.js.
// Craigslist's reply window: a captcha passed later than this after its init
// step is refused, so the solve is stopped at REPLY_WINDOW_MS (and not started
// with less than MIN_LEFT_MS of it left). `reply.initAt()` gives the time of
// the latest init, which moves when the page reopens the reply.
const REPLY_WINDOW_MS = 295 * 1000;
const MIN_LEFT_MS = 45 * 1000;

async function solveOnPage(page, cdpPort, url, proxy = '', gate = null, reply = null) {
  const can = available();
  if (!can.ok) return { started: false, why: can.why };
  const windowLeft = () => {
    const at = reply && reply.initAt ? reply.initAt() : 0;
    return at ? at + REPLY_WINDOW_MS - Date.now() : Infinity;
  };
  if (windowLeft() < MIN_LEFT_MS) return { started: false, why: `Craigslist's 5-minute reply window is nearly over (${Math.max(0, Math.round(windowLeft() / 1000))} s left)` };
  const marker = `solve-${Date.now()}-${Math.random().toString(36).slice(2, 8)}`;
  try {
    await page.evaluate((m) => {
      window.name = m;
    }, marker);
  } catch (err) {
    return { started: false, why: `could not tag the tab (${err.message})` };
  }
  let id;
  try {
    const { status, json } = await call('POST', '/solver/solve', { cdp: `http://127.0.0.1:${cdpPort}`, url, marker, refreshFirst: true, gate });
    if (status !== 202 || !json.id) return { started: false, why: json.why || `solver service answered ${status}` };
    id = json.id;
  } catch (err) {
    return { started: false, why: `solver service unreachable (${err.message})` };
  }
  if (health && health.free > 0) health.free--; // until the next health check
  const slot = { url, proxy, startedAt: Date.now() };
  running.set(id, slot);
  const kill = (why) => call('DELETE', `/solver/jobs/${id}?why=${encodeURIComponent(why || 'stopped by the scraper')}`).catch(() => {});
  let onReady;
  const ready = new Promise((r) => (onReady = r));
  let stopped = ''; // why this side stopped the solve
  const done = (async () => {
    let fails = 0;
    for (;;) {
      let j;
      try {
        ({ json: j } = await call('GET', `/solver/jobs/${id}?wait=1`, null, 15000));
        fails = 0;
      } catch {
        if (++fails >= 30) return { signal: 'error', message: 'Lost the solver service during the solve.' };
        await new Promise((r) => setTimeout(r, 1000));
        continue;
      }
      if (!j || !j.ok) return { signal: 'error', message: `Solver job lost (${(j && j.why) || 'no answer'}).` };
      if (j.phase === 'solving' || j.phase === 'done') onReady(true);
      if (j.status === 'done') return j.result;
      if (stopped) continue;
      // Craigslist moved on before the solver saw any puzzle: its own invisible
      // hCaptcha passed. The solver would wait about 70 s more for a puzzle that
      // never comes, holding its slot and the relay (seen 2026-11-29: 62 relays).
      if (!j.puzzle && reply && reply.passed && reply.passed()) {
        stopped = 'passed-by-itself';
        kill("Craigslist's own hCaptcha passed");
      } else if (windowLeft() <= 0) {
        stopped = 'window';
        kill("Craigslist's reply window ran out");
      }
    }
  })().then((res) => {
    onReady(false);
    running.delete(id);
    res = res || { signal: 'error', message: 'empty solver result' };
    if (stopped === 'passed-by-itself') res = { signal: 'passed-by-itself', message: "Craigslist's own hCaptcha passed without a puzzle; solver stopped." };
    else if (stopped === 'window' && res.signal === 'stopped') res = { signal: 'timeout', message: "Stopped: Craigslist's 5-minute reply window ran out, so a pass would be refused." };
    res.seconds = Math.round((Date.now() - slot.startedAt) / 1000);
    return res;
  });
  return { started: true, ready, done, kill: () => kill() };
}

// hCaptcha's own requests (*.hcaptcha.com): through the visit's proxy first,
// so hCaptcha and Craigslist see the same address; directly from this machine
// only when the proxy fails to fetch them. Free proxies often fail to load
// js.hcaptcha.com (seen 2026-11-27: Craigslist asked for hCaptcha but
// window.hcaptcha stayed undefined, so no puzzle ever drew), and an address
// mismatch may make Craigslist refuse a passed token. `stats` counts which
// way each request went, for the reply log.
// hCaptcha's static files (its 727 KB api.js and the versioned assets it
// loads next), kept in memory and handed to the browser at once. Craigslist's
// reply code waits only 5 s for api.js; through a slow free proxy it takes
// longer, Craigslist gives up ("An error has occurred.") and never asks
// hCaptcha for a puzzle (most "no puzzle opened" runs, 2026-11-28). These
// files are the same for everyone, so fetching them directly is harmless.
const STATIC_RE = /^https:\/\/(js|newassets)\.hcaptcha\.com\//i;
const API_JS = 'https://js.hcaptcha.com/1/api.js';
const staticCache = new Map(); // url (api.js without its query) -> { at, status, headers, body }
const STATIC_TTL = { api: 10 * 60 * 1000, asset: 6 * 60 * 60 * 1000 };
const STATIC_MAX = 40 * 1024 * 1024;
let staticBytes = 0;

async function fetchStatic(url, headers = {}) {
  const key = url.startsWith(API_JS) ? API_JS : url;
  const hit = staticCache.get(key);
  const ttl = key === API_JS ? STATIC_TTL.api : STATIC_TTL.asset;
  if (hit && Date.now() - hit.at < ttl) return hit;
  if (hit && hit.pending) return hit.pending;
  const pending = (async () => {
    const res = await fetch(key === API_JS ? API_JS : url, { headers, signal: AbortSignal.timeout(30000) });
    const body = Buffer.from(await res.arrayBuffer());
    const out = {};
    res.headers.forEach((v, k) => {
      if (!['content-encoding', 'content-length', 'transfer-encoding', 'set-cookie'].includes(k)) out[k] = v;
    });
    const entry = { at: Date.now(), status: res.status, headers: out, body };
    if (res.ok) {
      const old = staticCache.get(key);
      if (old && old.body) staticBytes -= old.body.length;
      if (staticBytes + body.length > STATIC_MAX) {
        staticCache.clear();
        staticBytes = 0;
      }
      staticCache.set(key, entry);
      staticBytes += body.length;
    } else if (hit) staticCache.set(key, hit);
    return entry;
  })();
  staticCache.set(key, { ...(hit || {}), pending });
  try {
    return await pending;
  } catch (err) {
    if (hit && hit.body) staticCache.set(key, hit);
    else staticCache.delete(key);
    throw err;
  }
}
setImmediate(() => fetchStatic(API_JS).catch(() => {})); // warm it before the first visit

async function routeCaptchaDirect(context, stats = { proxy: 0, direct: 0, pictures: 0, failed: 0 }) {
  await context.route(/^https:\/\/([a-z0-9-]+\.)*hcaptcha\.com\//i, async (route) => {
    const reqUrl = route.request().url();
    if (route.request().method() === 'GET' && STATIC_RE.test(reqUrl)) {
      try {
        const hit = await fetchStatic(reqUrl, { 'user-agent': route.request().headers()['user-agent'] || '' });
        stats.cached = (stats.cached || 0) + 1;
        return await route.fulfill({ status: hit.status, headers: hit.headers, body: hit.body });
      } catch {
        /* fall through to the usual way */
      }
    }
    // The puzzle pictures (imgs*.hcaptcha.com) always load directly: they are
    // plain images on a CDN, and through a free proxy they arrived so late
    // that the solver screenshotted a blank puzzle. hCaptcha's own calls
    // (getcaptcha, checkcaptcha, ...) still go through the proxy first.
    const pictures = /^https:\/\/imgs\d*\.hcaptcha\.com\//i.test(route.request().url());
    if (!pictures && (stats.urls || (stats.urls = [])).length < 14) stats.urls.push(route.request().url().split('?')[0].replace(/^https:\/\//, '').slice(0, 70)); // which hCaptcha calls a visit made
    if (!pictures) {
      // hCaptcha's own calls (checksiteconfig, getcaptcha, checkcaptcha, ...)
      // only through the visit's proxy. Seen 2026-11-29: every pass whose
      // hCaptcha calls had gone direct was refused by Craigslist's captcha step
      // ("An error has occurred."), the token is tied to the solver's address.
      // So: proxy, one retry with more time, else fail the call (hCaptcha
      // retries on its own) rather than solve a puzzle Craigslist will refuse.
      for (const timeout of [8000, 15000]) {
        try {
          const res = await route.fetch({ timeout, maxRedirects: 0 });
          stats.proxy++;
          return await route.fulfill({ response: res });
        } catch {
          /* retry once */
        }
      }
      stats.failed++;
      return route.abort().catch(() => {});
    }
    const req = route.request();
    try {
      const headers = { ...req.headers() };
      delete headers['content-length'];
      const res = await fetch(req.url(), {
        method: req.method(),
        headers,
        body: ['GET', 'HEAD'].includes(req.method()) ? undefined : req.postDataBuffer() || undefined,
        redirect: 'manual',
        signal: AbortSignal.timeout(30000),
      });
      const out = {};
      res.headers.forEach((v, k) => {
        if (!['content-encoding', 'content-length', 'transfer-encoding'].includes(k)) out[k] = v;
      });
      if (pictures) stats.pictures++;
      else stats.direct++;
      await route.fulfill({ status: res.status, headers: out, body: Buffer.from(await res.arrayBuffer()) });
    } catch {
      stats.failed++;
      await route.abort().catch(() => {});
    }
  });
  return stats;
}

// A free localhost port, and the Chromium flags that open DevTools on it, so
// the solver can attach to a scrape's browser.
function freePort() {
  return new Promise((resolve, reject) => {
    const srv = net.createServer();
    srv.unref();
    srv.on('error', reject);
    srv.listen(0, '127.0.0.1', () => {
      const { port } = srv.address();
      srv.close(() => resolve(port));
    });
  });
}
const cdpArgs = (port) => [`--remote-debugging-port=${port}`, '--remote-debugging-address=127.0.0.1'];

// After a visit where the solver ran: what Craigslist answered on each reply
// step and how hCaptcha was loaded. Appended to
// data/solver-cache/local/proxy-solves.jsonl; returns a one-line summary for
// the dashboard log.
const SOLVE_LOG = path.join(ROOT, 'data', 'solver-cache', 'local', 'proxy-solves.jsonl');

// Totals over the logged solves (scrape and ▶ visits), for the dashboard:
// attempts, hCaptcha passes, and passes that brought the relay back. Only
// solves from the time in totals-since.json count ({"since": ISO time});
// each scrape start writes a new time there (resetTotals), so the counters
// start over with every run and survive a server restart within it.
// The solve log itself is never trimmed.
const SINCE_FILE = path.join(ROOT, 'data', 'solver-cache', 'local', 'totals-since.json');
let countFrom = (() => {
  try {
    return JSON.parse(fs.readFileSync(SINCE_FILE, 'utf8')).since || null;
  } catch {
    return null;
  }
})();
const totals = { solves: 0, passed: 0, relays: 0, noPuzzle: 0, since: countFrom };
// visits where hCaptcha never showed a puzzle: no answer was asked of the
// solver, so they stay out of the pass rate (counted apart, for the hover)
const NO_PUZZLE = new Set(['no-challenge', 'no-key', 'no-page']);
try {
  for (const line of fs.readFileSync(SOLVE_LOG, 'utf8').split('\n')) {
    if (!line.trim()) continue;
    try {
      countSolve(JSON.parse(line));
    } catch {
      /* skip a broken line */
    }
  }
} catch {
  /* no log yet */
}
function countSolve(rec) {
  if (countFrom && rec.at && Date.parse(rec.at) < Date.parse(countFrom)) return;
  if (rec.signal === 'passed-by-itself') return; // no puzzle: not a solver attempt
  if (NO_PUZZLE.has(rec.signal)) {
    totals.noPuzzle++;
    return;
  }
  totals.solves++;
  if (rec.signal === 'success') {
    totals.passed++;
    if (rec.relay) totals.relays++;
  }
  if (!totals.since && rec.at) totals.since = rec.at;
}

function resetTotals() {
  countFrom = new Date().toISOString();
  Object.assign(totals, { solves: 0, passed: 0, relays: 0, noPuzzle: 0, since: countFrom });
  try {
    fs.mkdirSync(path.dirname(SINCE_FILE), { recursive: true });
    fs.writeFileSync(SINCE_FILE, JSON.stringify({ since: countFrom }));
  } catch {
    /* the counters still start over until the next server restart */
  }
}

function recordSolvedVisit({ source, url, proxy, row, via }) {
  const rec = { at: new Date().toISOString(), source, url, proxy, signal: row.solver.signal, message: row.solver.message || '', seconds: row.solver.seconds, relay: !!row.relay, note: row.note || '', hcaptchaVia: via || null, replyLog: (row.replyLog || []).slice(-12) };
  // the solver's own account: puzzles dealt, answers checked (with hCaptcha's
  // verdict), drags and whether they moved a piece; and the rounds it answered
  if (Array.isArray(row.solver.trace)) rec.trace = row.solver.trace.slice(0, 60);
  if (Array.isArray(row.solver.rounds)) rec.rounds = row.solver.rounds.slice(0, 20).map((r) => `${path.basename(String(r.image || ''))} | ${String(r.reason || '').slice(0, 80)}`);
  try {
    fs.mkdirSync(path.dirname(SOLVE_LOG), { recursive: true });
    fs.appendFileSync(SOLVE_LOG, JSON.stringify(rec) + '\n');
  } catch {
    /* best effort */
  }
  countSolve(rec);
  const steps = rec.replyLog.map((r) => `${r.t}s ${r.step} ${r.status}`).join(', ');
  rec.summary = `${rec.message ? `solver said: ${rec.message}; ` : ''}after the solve: ${rec.relay ? 'relay caught' : 'no relay'}; Craigslist reply steps: ${steps || 'none'}; hCaptcha loaded ${via ? `via proxy ${via.proxy}, direct ${via.direct}, pictures direct ${via.pictures}, failed ${via.failed}` : '-'}`;
  return rec;
}
// For /api/status (the dashboard's top bar): the service's health, with this
// server's own solves as `active`. `current` is the longest-running one (older
// dashboards show only that one).
function snapshot() {
  const avail = available();
  const now = Date.now();
  const active = [...running.values()].sort((a, b) => a.startedAt - b.startedAt).map((c) => ({ url: c.url, proxy: c.proxy, phase: 'solving', seconds: Math.round((now - c.startedAt) / 1000) }));
  const h = health || {};
  return {
    service: SOLVER_URL,
    engine: h.engine || null,
    eye: h.eye || null,
    slots: h.slots || 0,
    eyeServer: h.eyeServer || null,
    ready: avail.ok || running.size > 0,
    why: avail.ok || running.size ? '' : avail.why,
    current: active[0] || null,
    active,
    last: h.last || null,
    gateway: h.gateway || null,
    totals: { ...totals },
  };
}

function isBusy() {
  return running.size > 0;
}

module.exports = { resetTotals, solveOnPage, available, enabled, isBusy, routeCaptchaDirect, snapshot, freePort, cdpArgs, recordSolvedVisit };
