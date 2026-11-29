'use strict';

// Captcha solve test (optional, off by default): can hcaptcha-challenger
// solve Craigslist's reply hCaptcha?
//
// One post at a time, in a browser with NO proxy (this machine's own
// connection). The solving is done by hcaptcha-challenger, an open-source
// Python package (solver/, installed with `npm run solver:install`) that reads
// each challenge and asks Google's Gemini for the answer. It needs
// GEMINI_API_KEY in .env; a key from Google AI Studio's free tier works.
//
// How a test runs: Node opens the post in Chromium with a local CDP port and
// starts solver/hcaptcha_solve.py, which attaches to the same browser over
// CDP and watches the page. Then Node clicks reply. Craigslist's hCaptcha is
// invisible: once the gate renders, the challenge opens by itself and the
// solver answers its rounds (it clicks the checkbox if one shows instead). Craigslist's own page
// then submits the token and asks for the reply again; the relay is read from
// that response, as the scraper does. The result and the challenge prompts
// are kept in data/solve-test.json so they can be judged afterwards.

const fs = require('fs');
const net = require('net');
const path = require('path');
const { spawn } = require('child_process');
const { launchBrowser } = require('./launch');
const config = require('../config');
const contacts = require('../contacts');
const posts = require('../posts');
const settings = require('../settings');
const { UA } = require('./httpGet');
const { emailsFrom, postedFromHtml } = require('./extract');
const { readReplyPanel } = require('./workPost');

const ROOT = path.join(__dirname, '..', '..');
const PYTHON = path.join(ROOT, 'solver', '.venv', 'bin', 'python');
const SCRIPT = path.join(ROOT, 'solver', 'hcaptcha_solve.py');
const CACHE = path.join(ROOT, 'data', 'solver-cache');
const DAILY_CAP = Number(process.env.SOLVE_TEST_DAILY_CAP) || 30; // tests per 24 h; each Gemini test makes several Gemini calls
const DAY_MS = 24 * 60 * 60 * 1000;
const JOB_MS = 8 * 60 * 1000; // one test gives up after this
const SOLVE_S = process.env.HCC_ENGINE === 'local' ? 240 : 150; // the solver's time limit once the challenge opens (local models are slower)
const WAIT_S = 200; // how long the solver waits for the challenge to open
const RENDER_MS = 30000; // gate shown but hCaptcha never drew: reopen the reply
const MAX_REOPENS = 3;
const LATE_RELAY_MS = 15000; // after a solver failure, still watch this long for the relay
const KEEP_RECENT = 30;

const FILE = path.join(__dirname, '..', '..', 'data', 'solve-test.json');
let state = load();
let job = null; // the running test
let emit = () => {};

const sleep = (ms) => new Promise((r) => setTimeout(r, ms));

function load() {
  try {
    const s = JSON.parse(fs.readFileSync(FILE, 'utf8'));
    return { enabled: !!s.enabled, uses: Array.isArray(s.uses) ? s.uses : [], recent: Array.isArray(s.recent) ? s.recent : [] };
  } catch {
    return { enabled: false, uses: [], recent: [] };
  }
}
function save() {
  try {
    fs.mkdirSync(path.dirname(FILE), { recursive: true });
    fs.writeFileSync(FILE, JSON.stringify(state, null, 2));
  } catch {
    /* best effort */
  }
}
function usedToday() {
  const since = Date.now() - DAY_MS;
  state.uses = state.uses.filter((t) => t > since);
  return state.uses.length;
}

// ---------- The Python solver ----------
// Ready when the venv exists and a Gemini key is set.
// HCC_ENGINE=local runs the eye + brain on this machine (solver/local) and
// needs no Gemini key.
const LOCAL = process.env.HCC_ENGINE === 'local';
function solverState() {
  if (!fs.existsSync(PYTHON)) return { ready: false, error: 'Solver not installed: run npm run solver:install.' };
  if (!LOCAL && !process.env.GEMINI_API_KEY) return { ready: false, error: 'Add GEMINI_API_KEY to .env (free key from Google AI Studio), then restart.' };
  return { ready: true, error: '' };
}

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

// Starts hcaptcha_solve.py against the open browser. Only the variables the
// solver needs are passed on (never the rest of .env). Returns two promises:
// `ready` (the solver is watching the page; resolves false if it quit first)
// and `done` (its result).
function startSolver(port, url) {
  fs.mkdirSync(CACHE, { recursive: true });
  const env = { PATH: process.env.PATH, HOME: process.env.HOME, GEMINI_API_KEY: process.env.GEMINI_API_KEY };
  if (process.env.HCC_MODEL) env.HCC_MODEL = process.env.HCC_MODEL;
  if (process.env.HCC_FAST_MODEL) env.HCC_FAST_MODEL = process.env.HCC_FAST_MODEL;
  if (process.env.HCC_THINKING) env.HCC_THINKING = process.env.HCC_THINKING;
  for (const k of ['HCC_ENGINE', 'LOCAL_EYE', 'LLM_GATEWAY_URL', 'LLM_GATEWAY_URL_V6', 'LLM_GATEWAY_TOKEN', 'LLM_GATEWAY_MODEL']) if (process.env[k]) env[k] = process.env[k];
  const child = spawn(PYTHON, [SCRIPT, '--cdp', `http://127.0.0.1:${port}`, '--url', url, '--cache', CACHE, '--timeout', String(SOLVE_S), '--wait', String(WAIT_S)], { cwd: CACHE, env });
  job.child = child;
  let stdout = '';
  let stderr = '';
  let onReady;
  const ready = new Promise((r) => (onReady = r));
  child.stdout.on('data', (d) => {
    stdout += d;
    if (/"event":\s*"ready"/.test(stdout)) onReady(true);
  });
  child.stderr.on('data', (d) => (stderr = (stderr + d).slice(-4000)));
  const kill = setTimeout(() => child.kill('SIGKILL'), (WAIT_S + SOLVE_S + 90) * 1000);
  const done = new Promise((resolve) => {
    child.on('close', (code) => {
      clearTimeout(kill);
      onReady(false);
      if (job && job.child === child) job.child = null;
      const line = stdout.trim().split('\n').filter((l) => !/"event"/.test(l)).pop() || '';
      let res;
      try {
        res = JSON.parse(line);
      } catch {
        res = { signal: 'error', message: `Solver exited (${code}) without a result.` };
      }
      res.log = stderr.split('\n').filter(Boolean).slice(-12);
      resolve(res);
    });
  });
  return { ready, done };
}

// The challenges the solver saw during this test, from its cache folders
// (challenge/<type>/<prompt>/<time>).
function roundsSince(t0) {
  const rounds = [];
  const base = path.join(CACHE, 'challenge');
  for (const type of safeDir(base)) {
    for (const prompt of safeDir(path.join(base, type))) {
      for (const at of safeDir(path.join(base, type, prompt))) {
        const st = safeStat(path.join(base, type, prompt, at));
        if (st && st.mtimeMs >= t0) rounds.push({ at: st.mtimeMs, type, prompt });
      }
    }
  }
  return rounds.sort((a, b) => a.at - b.at);
}
const safeDir = (d) => {
  try {
    return fs.readdirSync(d).filter((n) => !n.startsWith('.'));
  } catch {
    return [];
  }
};
const safeStat = (p) => {
  try {
    return fs.statSync(p);
  } catch {
    return null;
  }
};

const SIGNAL_TEXT = {
  failure: 'hCaptcha rejected the answers.',
  challenge_execution_timeout: 'The solver ran out of time on the challenge.',
  timeout: 'The solver ran out of time.',
  'no-key': 'GEMINI_API_KEY is not set.',
  'no-page': 'The solver could not find the post tab.',
  'no-challenge': 'The reply was gated, but no hCaptcha challenge opened.',
};

// ---------- One test ----------
async function run() {
  const p = (settings.get().prefs || {}).params || {};
  const headless = config.headless || !!p.headless || (process.platform === 'linux' && !process.env.DISPLAY);
  let browser;
  let relay = null;
  let gated = false;
  let gatedAt = 0; // when the last gated reply came back
  try {
    const port = await freePort();
    browser = await launchBrowser({ headless, args: [`--remote-debugging-port=${port}`, '--remote-debugging-address=127.0.0.1'] });
    const context = await browser.newContext({ userAgent: UA }); // no proxy: this machine's own address
    const page = await context.newPage();
    page.on('response', async (res) => {
      if (!/\/reply\//i.test(res.url())) return;
      const body = await res.text().catch(() => '');
      // what Craigslist answered on each reply step, to see why a relay is missing
      if (job) job.replyLog.push({ t: Math.round((Date.now() - job.startedAt) / 1000), step: res.url().split('/').pop().split('?')[0], status: res.status(), body: body.slice(0, 160) });
      if (/siteKey_hCaptcha/i.test(body)) {
        gated = true;
        gatedAt = Date.now();
      }
      const em = emailsFrom(body).filter((e) => /craigslist\.org$/i.test(e));
      if (em.length) relay = relay || em[0];
    });

    job.stage = 'opening the post';
    const resp = await page.goto(job.url, { waitUntil: 'domcontentloaded', timeout: 90000 });
    const status = resp ? resp.status() : 0;
    if (status === 404 || status === 410) return finish('gone', 'The listing is gone.');
    const html = await page.content().catch(() => '');
    if (status === 403 || status === 429 || /been blocked|unusual traffic/i.test(html)) return finish('blocked', `Craigslist blocked this connection (${status || 'block page'}).`);
    job.title = (await page.title()).replace(/\s*-\s*craigslist.*$/i, '').trim();
    job.postedAt = postedFromHtml(html);

    const replyBtn = page.locator('button.reply-button, .reply-button').first();
    if (!(await replyBtn.count())) return finish('no-reply', 'The post has no reply button.');
    job.stage = 'waiting for the page to load';
    await page.waitForLoadState('load', { timeout: 60000 }).catch(() => {});
    await page.locator('#curtain').waitFor({ state: 'hidden', timeout: 15000 }).catch(() => {});
    await sleep(800);

    // The solver must watch the page before the reply gate renders: hCaptcha
    // here is invisible and fetches its challenge as soon as it loads.
    job.stage = 'starting the solver';
    const solver = startSolver(port, job.url);
    let solved = null; // the solver's result, once it ends
    let after = 0; // when it ended
    solver.done.then((r) => {
      solved = r;
      after = Date.now();
    });
    const ready = await Promise.race([solver.ready, sleep(LOCAL ? 180000 : 60000).then(() => false)]); // local models take a while to load
    if (!ready) {
      const r = await Promise.race([solver.done, sleep(5000).then(() => null)]);
      return finish('error', r ? `Solver failed to start: ${r.message || r.signal}` : `Solver did not start within ${LOCAL ? 180 : 60} s.`);
    }

    await replyBtn.click({ timeout: 15000 }).catch(() => replyBtn.click({ force: true, timeout: 4000 }).catch(() => {}));
    job.stage = 'reply clicked, waiting for the reply panel';

    const deadline = job.startedAt + JOB_MS;
    let reported = false;
    let reopens = 0;
    const row = { emails: [], phones: [], relay: null };
    while (Date.now() < deadline && !job.stopped) {
      await readReplyPanel(page, row).catch(() => {});
      if (relay || row.relay) break;
      // Open the option headers once the gate passes (email first is enough).
      const header = page.locator('.reply-option-header').first();
      if (await header.isVisible().catch(() => false)) {
        await header.click({ timeout: 5000 }).catch(() => {});
        await page.waitForResponse((r) => /\/reply\//i.test(r.url()), { timeout: 10000 }).catch(() => {});
        await sleep(800);
        continue;
      }
      // Craigslist sometimes renders hCaptcha before its script is ready and
      // the widget never draws (no hcaptcha.html frame). Reopen the reply.
      if (gated && !solved && gatedAt && Date.now() - gatedAt > RENDER_MS && !page.frames().some((f) => /hcaptcha\.com\/captcha\/.*hcaptcha\.html/i.test(f.url()))) {
        if (reopens >= MAX_REOPENS) return finish('failed', `hCaptcha never drew on the reply panel (reopened ${reopens} times).`);
        reopens++;
        gatedAt = 0;
        job.stage = `hCaptcha did not draw, reopening the reply (${reopens}/${MAX_REOPENS})`;
        await page.reload({ waitUntil: 'load', timeout: 60000 }).catch(() => {});
        await page.locator('#curtain').waitFor({ state: 'hidden', timeout: 15000 }).catch(() => {});
        await sleep(1500);
        await replyBtn.click({ timeout: 15000 }).catch(() => replyBtn.click({ force: true, timeout: 4000 }).catch(() => {}));
        continue;
      }
      if (gated && !solved) {
        if (!job.sawChallenge) emit({ type: 'solve-test', phase: 'round', url: job.url, round: 1, kind: 'solver', prompt: 'reply gated, hcaptcha-challenger solving', ms: 0, answer: null });
        job.sawChallenge = true;
        job.stage = 'solving the hCaptcha';
      }
      if (solved && !reported) {
        reported = true;
        job.solver = solved;
        job.rounds = roundsSince(job.startedAt);
        for (const [i, r] of job.rounds.entries()) emit({ type: 'solve-test', phase: 'round', url: job.url, round: i + 1, kind: r.type, prompt: r.prompt, ms: 0, answer: null });
        if (solved.signal === 'no-challenge' && !gated) {
          // No gate on this exit: keep reading the panel for the relay.
        } else if (solved.signal !== 'success') {
          // Keep reading the panel briefly: the solver can stop on its own
          // error after hCaptcha already accepted an answer.
          job.stage = 'solver stopped, checking for a late relay';
        } else {
          job.stage = 'solved, waiting for Craigslist to return the relay';
        }
      }
      if (solved && solved.signal !== 'success' && !(solved.signal === 'no-challenge' && !gated) && Date.now() - after > LATE_RELAY_MS) {
        return finish(solved.signal === 'error' ? 'error' : 'failed', solved.message || SIGNAL_TEXT[solved.signal] || `Solver: ${solved.signal}`);
      }
      // After the solver ends, give Craigslist up to 30 s to return the relay.
      if (solved && Date.now() - after > 30000) break;
      await sleep(700);
    }
    if (solved && !job.solver) {
      job.solver = solved;
      job.rounds = roundsSince(job.startedAt);
    }
    const caught = relay || row.relay;
    if (job.stopped) return finish('stopped', 'Stopped.');
    if (!caught) {
      if (Date.now() >= deadline) return finish('failed', `Ran out of time (${JOB_MS / 60000} min) while ${job.stage || 'starting'}.`);
      if (!job.sawChallenge && !gated) return finish('no-captcha', 'No hCaptcha appeared and no relay came back.');
      if (solved) return finish('failed', 'The solver passed hCaptcha, but Craigslist did not return the relay.');
      return finish('failed', 'The hCaptcha challenge never opened.');
    }
    // Store it like the scraper does.
    const post = posts.find(job.url) || contacts.findByUrl(job.url) || {};
    const saved = contacts.upsert({
      url: job.url,
      title: job.title || post.title || '',
      postedAt: job.postedAt || post.postedAt || null,
      area: post.area || '',
      category: post.category || '',
      emails: [caught],
      phones: row.phones || [],
      relay: caught,
      captchaBlocked: false,
      note: '',
    });
    if (saved) emit({ type: 'post', row: saved });
    const how = job.sawChallenge ? `after hcaptcha-challenger solved ${job.rounds.length || 'the'} challenge(s) in ${solved ? solved.seconds : '?'} s` : 'without any challenge (this connection was not gated)';
    return finish(job.sawChallenge ? 'solved' : 'no-captcha', `Relay caught ${how}: ${caught}`);
  } catch (err) {
    return finish('error', err.message);
  } finally {
    if (job && job.child) job.child.kill('SIGKILL');
    if (browser) await browser.close().catch(() => {});
    if (job && !job.finishedAt) finish('error', 'Ended unexpectedly.');
    job = null;
  }
}

function finish(outcome, message) {
  if (!job || job.finishedAt) return;
  job.finishedAt = Date.now();
  job.outcome = outcome;
  job.message = message;
  const entry = {
    url: job.url,
    title: job.title || '',
    startedAt: job.startedAt,
    seconds: Math.round((job.finishedAt - job.startedAt) / 1000),
    outcome,
    message,
    rounds: job.rounds,
    solver: job.solver || null,
    replyLog: job.replyLog.slice(-12),
  };
  state.recent = [entry, ...state.recent].slice(0, KEEP_RECENT);
  if (job.solver) {
    // review PNG (~/Desktop/Captchatest): rounds, answers, passed, relay
    require('./captchaSolve').renderReport({ source: 'solve-test', url: job.url, proxy: '', signal: job.solver.signal, seconds: job.solver.seconds, relay: /Relay caught/.test(message), rounds: job.solver.rounds, steps: (job.replyLog || []).map((r) => `${r.t}s ${r.step} ${r.status}`).join(', ') });
  }
  save();
  emit({ type: 'solve-test', phase: 'result', url: job.url, outcome, message, rounds: job.rounds.length });
}

// ---------- API ----------
function setEnabled(on) {
  state.enabled = !!on;
  save();
  return snapshot();
}

function start(url, onEvent) {
  if (onEvent) emit = onEvent;
  url = String(url || '');
  if (!state.enabled) return { error: 'Turn on the captcha solve test first (Run setup).', status: 409 };
  if (job) return { error: 'A solve test is already running. Wait for it to finish.', status: 429 };
  if (!(posts.find(url) || contacts.findByUrl(url))) return { error: 'Unknown post.', status: 404 };
  const c = contacts.findByUrl(url);
  if (c && c.sent) return { error: 'This post is marked sent.', status: 409 };
  if (c && c.relay) return { error: 'This post already has its relay.', status: 409 };
  const sv = solverState();
  if (!sv.ready) return { error: sv.error, status: 409 };
  if (usedToday() >= DAILY_CAP) return { error: `Test limit reached: ${DAILY_CAP} tests in the last 24 hours.`, status: 429 };
  state.uses.push(Date.now());
  save();
  job = { url, startedAt: Date.now(), replyLog: [], rounds: [], stopped: false, finishedAt: null, sawChallenge: false, child: null, solver: null };
  emit({ type: 'solve-test', phase: 'start', url });
  run();
  return { ok: true };
}

function stop() {
  if (!job) return false;
  job.stopped = true;
  if (job.child) job.child.kill('SIGKILL');
  return true;
}

function snapshot() {
  const used = usedToday();
  return {
    enabled: state.enabled,
    cap: DAILY_CAP,
    used,
    left: Math.max(0, DAILY_CAP - used),
    solver: solverState(),
    job: job ? { url: job.url, startedAt: job.startedAt, rounds: job.rounds.length } : null,
    recent: state.recent.slice(0, 10).map(({ rounds, ...r }) => ({ ...r, rounds: rounds.length })),
  };
}

// Full history with every round, for judging the test.
function history() {
  return state.recent;
}

module.exports = { start, stop, snapshot, history, setEnabled, DAILY_CAP };
