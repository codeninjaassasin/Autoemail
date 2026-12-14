'use strict';

// The hCaptcha solver engine, used by the solver service (server.js).
//
// A caller's browser runs with a DevTools (CDP) port. solve() starts
// solver/hcaptcha_solve.py, which attaches to that browser, finds the tab
// (by window.name `marker`, else by `url`), optionally asks hCaptcha for a
// fresh challenge, and solves it in place: screenshots, the eye + brain (or
// Gemini), clicks and drags. The page then carries on by itself (hCaptcha
// hands the token to the page), so the caller simply continues.
//
// Engine: HCC_ENGINE=local (SigLIP + Qwen on the LLM gateway) or Gemini.
// Several solves at once (local engine): the models (about 3 GB) are loaded
// once, in solver/local/eye_server.py, and every solve process only drives its
// tab and sends the rounds there. SOLVER_SLOTS (default 2) solves run in
// parallel; Gemini keeps one slot (its quota). SOLVER_EYE_SERVER=0 goes back to
// loading the models in each solve, one at a time.

const fs = require('fs');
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

const running = new Map(); // key -> { id, url, startedAt, phase: 'loading' | 'solving', puzzle }
let last = null; // { url, signal, message, seconds, at } of the latest finished solve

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
// The eye server reads its stdin and quits when it closes, so it never outlives this process.
process.on('exit', () => eye.child && eye.child.kill());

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

// Installed and an engine set up, whether or not a slot is free right now.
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

// Start a solve. `cdp`: the browser's DevTools URL (http://host:port).
// `marker`: the tab's window.name (best: the caller sets it), else `url`
// (a prefix of the tab's address). `refreshFirst`: load a new challenge first
// (use it when the challenge was already open before the solve started).
// `gate` ({ service, nonce, siteKey }): Craigslist only, see SOLVER_OWN_WIDGET.
// Returns { started: false, why } or { started: true, job } where job is
// { id, phase, puzzle, done (Promise of the result), kill() }.
// The result: { signal: 'success' | 'failure' | 'challenge_execution_timeout' |
// 'timeout' | 'no-challenge' | 'no-page' | 'error' | ..., message, seconds, trace, rounds }.
function solve({ id, cdp, url = '', marker = '', refreshFirst = true, gate = null }) {
  const can = available();
  if (!can.ok) return { started: false, why: can.why };
  if (!cdp) return { started: false, why: 'cdp is required (the browser DevTools URL, e.g. http://127.0.0.1:9222)' };
  if (!marker && !url) return { started: false, why: 'give marker (the tab window.name) or url' };
  fs.mkdirSync(CACHE, { recursive: true });
  const args = [SCRIPT, '--cdp', cdp, '--url', url || 'about:', '--cache', CACHE, '--timeout', String(SOLVE_S), '--wait', '60', '--load-wait', '60'];
  if (marker) args.push('--marker', marker);
  if (refreshFirst) args.push('--refresh-first');
  if (SHARED) args.push('--eye-server', eye.url);
  const env = solverEnv();
  // Off by default: Craigslist answered our own captcha step with 404 in the
  // one live test (2026-11-29).
  if (process.env.SOLVER_OWN_WIDGET === '1' && gate && gate.service && gate.nonce && gate.siteKey) {
    // through the environment, not the command line (the nonce is a session secret)
    env.CL_REPLY_SERVICE = gate.service;
    env.CL_REPLY_NONCE = gate.nonce;
    env.CL_SITE_KEY = gate.siteKey;
  }
  const child = spawn(PYTHON, args, { cwd: CACHE, env });
  const job = { id, url: url || marker, startedAt: Date.now(), phase: 'loading', puzzle: false, killedWhy: '' };
  running.set(job, job);
  let stdout = '';
  let stderr = '';
  child.stdout.on('data', (d) => {
    stdout += d;
    if (/"event":\s*"puzzle"/.test(stdout)) job.puzzle = true;
    if (/"event":\s*"ready"/.test(stdout)) job.phase = 'solving';
  });
  child.stderr.on('data', (d) => (stderr = (stderr + d).slice(-4000)));
  const guard = setTimeout(() => job.kill('the solver ran past its time limit'), READY_MS + (90 + SOLVE_S + 60) * 1000);
  job.kill = (why = 'stopped by the caller') => {
    job.killedWhy = job.killedWhy || why;
    child.kill('SIGKILL');
  };
  job.done = new Promise((resolve) => {
    child.on('close', (code) => {
      clearTimeout(guard);
      running.delete(job);
      const line = stdout.trim().split('\n').filter((l) => l && !/"event"/.test(l)).pop() || '';
      let res;
      try {
        res = JSON.parse(line);
      } catch {
        res = job.killedWhy
          ? { signal: 'stopped', message: `Stopped: ${job.killedWhy}.` }
          : { signal: 'error', message: `Solver exited (${code}) without a result. ${stderr.split('\n').filter(Boolean).slice(-2).join(' ')}`.trim() };
      }
      res.seconds = Math.round((Date.now() - job.startedAt) / 1000);
      job.phase = 'done';
      last = { url: job.url, signal: res.signal, message: res.message || '', seconds: res.seconds, at: Date.now() };
      resolve(res);
    });
  });
  return { started: true, job };
}

function snapshot() {
  const avail = available();
  const now = Date.now();
  const active = [...running.values()].sort((a, b) => a.startedAt - b.startedAt).map((c) => ({ id: c.id, url: c.url, phase: c.phase, seconds: Math.round((now - c.startedAt) / 1000) }));
  return {
    engine: LOCAL ? 'local' : 'gemini',
    eye: LOCAL ? process.env.LOCAL_EYE || 'siglip' : null,
    enabled: enabled(),
    slots: SLOTS,
    free: Math.max(0, SLOTS - running.size),
    eyeServer: SHARED ? eye.state : null,
    ready: avail.ok || running.size > 0,
    why: avail.ok || running.size ? '' : avail.why,
    active,
    last,
    gateway: gatewayState(),
  };
}

module.exports = { startEyeServer, solve, available, enabled, snapshot, SHARED };
