'use strict';

// Solve an hCaptcha on a page that is already open (the ▶ button's visits).
//
// The visit's browser runs with a local CDP port. When the reply gate shows a
// captcha, solver/hcaptcha_solve.py attaches to that browser, finds the
// visit's tab by window.name, asks hCaptcha for a fresh challenge (it attached
// late, after the first one loaded) and solves it on the SAME tab and proxy.
// Craigslist's page then sends the token itself and the reply options appear;
// the visit reads the relay as usual.
//
// Engine: HCC_ENGINE=local (SigLIP + Qwen on the LLM gateway) or Gemini, as for
// the solve test.
//
// Several solves at once (local engine): the models (about 3 GB) are loaded
// once, in solver/local/eye_server.py, and every solve process only drives its
// tab and sends the rounds there. SOLVER_SLOTS (default 2) solves run in
// parallel; a visit that hits a captcha while all slots are busy is handled
// as before (proxy cooled, next proxy). Gemini keeps one slot (its quota).
// SOLVER_EYE_SERVER=0 goes back to loading the models in each solve, one at a time.

const fs = require('fs');
const net = require('net');
const path = require('path');
const { spawn } = require('child_process');

const ROOT = path.join(__dirname, '..', '..');
const PYTHON = path.join(ROOT, 'solver', '.venv', 'bin', 'python');
const SCRIPT = path.join(ROOT, 'solver', 'hcaptcha_solve.py');
const EYE_SERVER = path.join(ROOT, 'solver', 'local', 'eye_server.py');
const CACHE = path.join(ROOT, 'data', 'solver-cache');
const GATEWAY_STATE = path.join(CACHE, 'local', 'gateway-state.json');
const LOCAL = process.env.HCC_ENGINE === 'local';
const SHARED = LOCAL && process.env.SOLVER_EYE_SERVER !== '0';
const SLOTS = SHARED ? Math.max(1, Number(process.env.SOLVER_SLOTS) || 2) : 1;
const SOLVE_S = LOCAL ? 480 : 210; // time limit once the challenge is up: up to 60 s for its images, and per round
// up to 2 brain calls plus the fallback
const READY_MS = LOCAL ? 180000 : 60000; // local models take a while to load

const running = new Map(); // child process -> { url, proxy, startedAt, phase: 'loading' | 'solving' } (top bar)
let last = null; // { url, proxy, signal, seconds, at } of the latest finished solve

// --- the shared eye server -------------------------------------------------
const eye = { child: null, url: '', state: 'off', why: '', restarts: 0 };

function startEyeServer() {
  if (!SHARED || eye.child || !fs.existsSync(PYTHON) || !fs.existsSync(EYE_SERVER)) return;
  eye.state = 'loading';
  eye.url = '';
  const child = spawn(PYTHON, [EYE_SERVER, '--port', '0', '--eye', process.env.LOCAL_EYE || 'siglip', '--log-dir', path.join(CACHE, 'local')], { cwd: ROOT, env: solverEnv(), stdio: ['pipe', 'pipe', 'pipe'] });
  eye.child = child;
  let out = '';
  let err = '';
  child.stdout.on('data', (d) => {
    out += d;
    const m = out.match(/"event":\s*"ready",\s*"port":\s*(\d+)/);
    if (m && eye.state !== 'ready') {
      eye.url = `http://127.0.0.1:${m[1]}`;
      eye.state = 'ready';
      eye.why = '';
    }
  });
  child.stderr.on('data', (d) => (err = (err + d).slice(-2000)));
  child.on('close', (code) => {
    if (eye.child !== child) return;
    eye.child = null;
    eye.url = '';
    eye.state = 'off';
    eye.why = `eye server exited (${code}): ${err.split('\n').filter(Boolean).pop() || ''}`.slice(0, 200);
    console.error('[captcha solver]', eye.why);
    eye.restarts++;
    setTimeout(startEyeServer, Math.min(60000, 5000 * eye.restarts)).unref();
  });
}
// The eye server reads its stdin and quits when it closes, so it never outlives this server.
process.on('exit', () => eye.child && eye.child.kill());
if (SHARED) setImmediate(startEyeServer);

// The LLM gateway's health as the solvers last saw it (solver/local/brain.py
// writes it after every call). For the dashboard's "check your endpoint" alert.
function gatewayState() {
  if (!LOCAL) return null;
  try {
    const s = JSON.parse(fs.readFileSync(GATEWAY_STATE, 'utf8'));
    const down = (s.down_until || 0) * 1000 > Date.now() || (s.down_at || 0) > (s.up_at || 0);
    return { up: !down, why: s.why || '', downAt: s.down_at ? Math.round(s.down_at * 1000) : null, upAt: s.up_at ? Math.round(s.up_at * 1000) : null };
  } catch {
    return { up: null, why: 'not checked yet', downAt: null, upAt: null };
  }
}

// The solver can run on this server at all (installed and an engine set up),
// whether or not a slot is free right now.
function enabled() {
  return fs.existsSync(PYTHON) && (LOCAL || !!process.env.GEMINI_API_KEY);
}

function available() {
  if (!fs.existsSync(PYTHON)) return { ok: false, why: 'solver not installed (npm run solver:install)' };
  if (!LOCAL && !process.env.GEMINI_API_KEY) return { ok: false, why: 'no GEMINI_API_KEY and HCC_ENGINE is not local' };
  if (SHARED && eye.state !== 'ready') return { ok: false, why: eye.state === 'loading' ? 'loading the solver models' : eye.why || 'solver models not loaded' };
  if (running.size >= SLOTS) return { ok: false, why: SLOTS > 1 ? `all ${SLOTS} solvers are busy` : 'another captcha is being solved' };
  return { ok: true };
}

// Only the variables the solver needs are passed on (never the rest of .env).
function solverEnv() {
  const env = { PATH: process.env.PATH, HOME: process.env.HOME };
  const keys = ['GEMINI_API_KEY', 'HCC_MODEL', 'HCC_FAST_MODEL', 'HCC_THINKING', 'HCC_ENGINE', 'LOCAL_EYE', 'LLM_GATEWAY_URL', 'LLM_GATEWAY_URL_V6', 'LLM_GATEWAY_TOKEN', 'LLM_GATEWAY_MODEL'];
  for (const k of keys) if (process.env[k]) env[k] = process.env[k];
  return env;
}

// Solve the captcha on `page` (its browser must have CDP on `cdpPort`).
// Returns { started, kill, done } where done resolves to
// { signal: 'success' | 'failure' | 'timeout' | 'no-challenge' | 'error' | ..., message, seconds }.
// started is false (with a reason) when no solve could start.
// `gate` ({ service, nonce, siteKey } from Craigslist's init answer) lets the
// solver draw the hCaptcha widget itself and send Craigslist's captcha, popup
// and mailto steps when Craigslist's page gave up on its own widget.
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
  // claim the slot before the first await, so two visits cannot both take the last one
  const slot = { url, proxy, startedAt: Date.now(), phase: 'loading' };
  const claim = {};
  running.set(claim, slot);
  try {
    await page.evaluate((m) => {
      window.name = m;
    }, marker);
  } catch (err) {
    running.delete(claim);
    return { started: false, why: `could not tag the tab (${err.message})` };
  }
  fs.mkdirSync(CACHE, { recursive: true });
  const args = [SCRIPT, '--cdp', `http://127.0.0.1:${cdpPort}`, '--url', url, '--marker', marker, '--refresh-first', '--cache', CACHE, '--timeout', String(SOLVE_S), '--wait', '60', '--load-wait', '60'];
  if (SHARED) args.push('--eye-server', eye.url);
  const env = solverEnv();
  // Off by default: Craigslist answered our own captcha step with 404 in the
  // one live test (2026-11-29); the hCaptcha script cache below is the fix in use.
  if (process.env.SOLVER_OWN_WIDGET === '1' && gate && gate.service && gate.nonce && gate.siteKey) {
    // through the environment, not the command line (the nonce is a session secret)
    env.CL_REPLY_SERVICE = gate.service;
    env.CL_REPLY_NONCE = gate.nonce;
    env.CL_SITE_KEY = gate.siteKey;
  }
  const child = spawn(PYTHON, args, { cwd: CACHE, env });
  running.delete(claim);
  running.set(child, slot);
  const t0 = slot.startedAt;
  let stdout = '';
  let stderr = '';
  let onReady;
  const ready = new Promise((r) => (onReady = r));
  child.stdout.on('data', (d) => {
    stdout += d;
    if (/"event":\s*"puzzle"/.test(stdout)) slot.puzzle = true;
    if (/"event":\s*"ready"/.test(stdout)) {
      slot.phase = 'solving';
      onReady(true);
    }
  });
  child.stderr.on('data', (d) => (stderr = (stderr + d).slice(-4000)));
  const guard = setTimeout(() => child.kill('SIGKILL'), READY_MS + (90 + SOLVE_S + 60) * 1000);
  let windowOver = false;
  let passedByItself = false;
  const windowCheck = setInterval(() => {
    // Craigslist moved on before the solver saw any puzzle: its own invisible
    // hCaptcha passed. The solver would wait about 70 s more for a puzzle that
    // never comes, holding its slot and the relay (seen 2026-11-29: 62 relays).
    if (!slot.puzzle && reply && reply.passed && reply.passed()) {
      passedByItself = true;
      child.kill('SIGKILL');
      return;
    }
    if (windowLeft() > 0) return;
    windowOver = true;
    child.kill('SIGKILL');
  }, 1000);
  const done = new Promise((resolve) => {
    child.on('close', (code) => {
      clearTimeout(guard);
      clearInterval(windowCheck);
      onReady(false);
      running.delete(child);
      const line = stdout.trim().split('\n').filter((l) => l && !/"event"/.test(l)).pop() || '';
      let res;
      try {
        res = JSON.parse(line);
      } catch {
        res = passedByItself
          ? { signal: 'passed-by-itself', message: "Craigslist's own hCaptcha passed without a puzzle; solver stopped." }
          : windowOver
          ? { signal: 'timeout', message: "Stopped: Craigslist's 5-minute reply window ran out, so a pass would be refused." }
          : { signal: 'error', message: `Solver exited (${code}) without a result. ${stderr.split('\n').filter(Boolean).slice(-2).join(' ')}`.trim() };
      }
      res.seconds = Math.round((Date.now() - t0) / 1000);
      last = { url, proxy, signal: res.signal, message: res.message || '', seconds: res.seconds, at: Date.now() };
      resolve(res);
    });
  });
  return { started: true, ready, done, kill: () => child.kill('SIGKILL') };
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
if (enabledAtLoad()) setImmediate(() => fetchStatic(API_JS).catch(() => {})); // warm it before the first visit

function enabledAtLoad() {
  return fs.existsSync(PYTHON) && (LOCAL || !!process.env.GEMINI_API_KEY);
}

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
  try {
    fs.mkdirSync(path.dirname(SOLVE_LOG), { recursive: true });
    fs.appendFileSync(SOLVE_LOG, JSON.stringify(rec) + '\n');
  } catch {
    /* best effort */
  }
  countSolve(rec);
  const steps = rec.replyLog.map((r) => `${r.t}s ${r.step} ${r.status}`).join(', ');
  if (rec.signal !== 'passed-by-itself') renderReport({ source, url, proxy, signal: rec.signal, message: rec.message, seconds: rec.seconds, relay: rec.relay, rounds: row.solver.rounds, steps });
  rec.summary = `${rec.message ? `solver said: ${rec.message}; ` : ''}after the solve: ${rec.relay ? 'relay caught' : 'no relay'}; Craigslist reply steps: ${steps || 'none'}; hCaptcha loaded ${via ? `via proxy ${via.proxy}, direct ${via.direct}, pictures direct ${via.pictures}, failed ${via.failed}` : '-'}`;
  return rec;
}

// Review image of a solve: every puzzle round with the solver's answer drawn
// on it, and the result (passed true/false, relay caught or not). Written by
// solver/local/report.py to CAPTCHA_REPORT_DIR (default ~/Desktop/Captchatest).
// Fire and forget; returns a promise of the file path ('' on failure).
const REPORT = path.join(ROOT, 'solver', 'local', 'report.py');
function renderReport({ source, url, proxy, signal, message, seconds, relay, rounds, steps }) {
  return new Promise((resolve) => {
    if (!fs.existsSync(PYTHON) || !fs.existsSync(REPORT)) return resolve('');
    const outDir = process.env.CAPTCHA_REPORT_DIR || path.join(process.env.HOME || '', 'Desktop', 'Captchatest');
    const child = spawn(PYTHON, [REPORT], { cwd: ROOT, env: { PATH: process.env.PATH, HOME: process.env.HOME } });
    let out = '';
    let err = '';
    child.stdout.on('data', (d) => (out += d));
    child.stderr.on('data', (d) => (err = (err + d).slice(-500)));
    child.on('close', (code) => {
      if (code !== 0) console.error('[captcha report]', err.trim().split('\n').pop());
      resolve(code === 0 ? out.trim() : '');
    });
    child.on('error', () => resolve(''));
    child.stdin.end(JSON.stringify({ out_dir: outDir, source, url, proxy, signal, message: message || '', seconds, relay: !!relay, rounds: rounds || [], steps: steps || '' }));
  });
}

// For /api/status (the dashboard's top bar). `current` is the longest-running
// solve (older dashboards show only that one); `active` lists all of them.
function snapshot() {
  const avail = available();
  const now = Date.now();
  const active = [...running.values()].sort((a, b) => a.startedAt - b.startedAt).map((c) => ({ url: c.url, proxy: c.proxy, phase: c.phase, seconds: Math.round((now - c.startedAt) / 1000) }));
  return {
    engine: LOCAL ? 'local' : 'gemini',
    eye: LOCAL ? process.env.LOCAL_EYE || 'siglip' : null,
    slots: SLOTS,
    eyeServer: SHARED ? eye.state : null,
    ready: avail.ok || running.size > 0,
    why: avail.ok || running.size ? '' : avail.why,
    current: active[0] || null,
    active,
    last,
    gateway: gatewayState(),
    totals: { ...totals },
  };
}

function isBusy() {
  return running.size > 0;
}

module.exports = { resetTotals, solveOnPage, available, enabled, isBusy, routeCaptchaDirect, snapshot, freePort, cdpArgs, recordSolvedVisit, renderReport };
