'use strict';

// Scrape ONE post on demand: the ▶ button on a row that isn't scraped yet.
// A click starts a job that RACES several usable proxies (verified by earlier
// use, not cooling down) on the post at once: RACE_LANES visits run in
// parallel, each on a different proxy, and the first relay wins and ends the
// rest. Proxies that have actually returned relays go first. Each proxy gets
// one visit, and a visit ends as soon as the reply request fails
// (failFastReply) instead of waiting out the reply wait. Proxy verdicts follow
// the main engine: reached the page = success, captcha = cooled, network or
// reply failure = a failure (dropped after 10 in a row).
// The job ends when the relay is caught, the post is gone, or it runs out of
// usable proxies / the per-post budget. Independent of the main scrape and the
// relay refresh; all jobs share one browser, closed when the last one ends.
//
// Captcha: when a visit's reply is gated by hCaptcha, the captcha solver
// (captchaSolve.js) solves it on that same page and proxy instead of moving
// on. One solve at a time across all jobs; a visit that hits a captcha while
// another solve runs is cooled and replaced as before.

const { launchBrowser } = require('./launch');
const config = require('../config');
const contacts = require('../contacts');
const posts = require('../posts');
const proxies = require('../proxies');
const settings = require('../settings');
const solver = require('./solver');
const { httpGet, UA } = require('./httpGet');
const { workPost, NET_ERR } = require('./workPost');
const captchaSolve = require('./captchaSolve');

const MAX_JOBS = 5; // posts being scraped at once
const RACE_LANES = 4; // proxies tried in parallel on one post
const RESULT_TTL_MS = 10 * 60 * 1000; // finished jobs stay in the status this long

const jobs = new Map(); // url -> job
let browser = null;
let launching = null;
let cdpPort = 0; // the shared browser's DevTools port, for the captcha solver
let emit = () => {};

const sleep = (ms) => new Promise((r) => setTimeout(r, ms));
const hasContact = (r) => (r.emails && r.emails.length) || (r.phones && r.phones.length) || r.relay;
const active = () => [...jobs.values()].filter((j) => !j.finishedAt);

// Run parameters: the ones saved from the UI's setup panel.
function params() {
  const p = (settings.get().prefs || {}).params || {};
  return {
    replyWaitMs: Math.max(4000, Math.min((Number(p.replyWait) || 25) * 1000, 120000)),
    // The saved page timeout, held between 30 and 60 s: free exits are slow,
    // and cutting them at 25 s charged working proxies with a failure.
    pageTimeoutMs: Math.min(60000, Math.max(30000, p.pageTimeout === undefined || p.pageTimeout === '' ? 60000 : (Number(p.pageTimeout) || 60) * 1000)),
    maxProxies: Math.max(10, Math.min(Number(p.maxProxiesPerPost) || 100, 2000)),
    blockCooldownMs: 600000,
    // No display (server/VM): a visible browser cannot open.
    headless: config.headless || !!p.headless || (process.platform === 'linux' && !process.env.DISPLAY),
  };
}

async function liveBrowser(headless) {
  if (browser && browser.isConnected()) return browser;
  if (!launching) {
    launching = (async () => {
      // DevTools on localhost only, so the captcha solver can attach to a visit's tab.
      const port = await captchaSolve.freePort();
      const b = await launchBrowser({ headless, args: captchaSolve.cdpArgs(port) });
      cdpPort = port;
      return b;
    })().finally(() => {
      launching = null;
    });
  }
  browser = await launching;
  return browser;
}

async function closeBrowserIfIdle() {
  if (active().length || !browser) return;
  const b = browser;
  browser = null;
  await b.close().catch(() => {});
}

// Best usable proxy this job hasn't tried. Proxies on a failing streak (3+
// failures in a row) wait until the healthy ones are used up. Among the rest:
// the one that caught a relay most recently, then the most relays, then the
// shortest failing streak, then the most recent success. Re-read every time:
// the main scrape and the refresh change the pool's verdicts meanwhile.
const FAILING_STREAK = 3;
const ts = (iso) => Date.parse(iso || '') || 0;
function better(a, b) {
  return (
    ts(a.lastRelay) - ts(b.lastRelay) ||
    (a.relays || 0) - (b.relays || 0) ||
    (b.consecutiveFails || 0) - (a.consecutiveFails || 0) ||
    ts(a.lastSuccess) - ts(b.lastSuccess)
  ) > 0;
}
function nextUsable(tried) {
  let best = null;
  let fallback = null;
  for (const p of proxies.usable()) {
    if (tried.has(p.server)) continue;
    if ((p.consecutiveFails || 0) >= FAILING_STREAK) {
      if (!fallback || better(p, fallback)) fallback = p;
    } else if (!best || better(p, best)) best = p;
  }
  const pick = best || fallback;
  return pick ? pick.server : null;
}

// A proxy can answer 404 itself, so "gone" is only final once a direct fetch agrees.
async function confirmedGone(url) {
  try {
    const { status } = await httpGet(url, { timeout: 30000 });
    return status === 404 || status === 410;
  } catch {
    return false;
  }
}

// "12 proxies: 5 captcha, 4 reply blocked, 2 network error, 1 no relay"
function visitSummary(job) {
  const v = job.visits;
  const parts = [
    [v.captcha, 'captcha'],
    [v.replyBlocked, 'reply blocked'],
    [v.netError, 'network error'],
    [v.noRelay, 'page loaded, no relay'],
  ].filter(([n]) => n).map(([n, w]) => `${n} ${w}`);
  const solves = job.solves.length ? ` Captcha solver: ${job.solves.filter((x) => x.signal === 'success').length} of ${job.solves.length} passed.` : '';
  return (parts.length ? ` Visits: ${parts.join(', ')}.` : '') + solves;
}

function finish(job, outcome, message) {
  if (job.finishedAt) return;
  if (outcome !== 'scraped' && outcome !== 'gone') message += visitSummary(job);
  Object.assign(job, { outcome, message, finishedAt: Date.now(), racing: 0 });
  if (job.abort) job.abort(); // end the other lanes' visits at once
  emit({ type: 'post-scrape', phase: 'result', url: job.url, outcome, message, tried: job.tried });
}

async function work(job) {
  const p = params();
  const tried = new Set();
  const open = new Set(); // contexts of visits in flight, closed when the job ends
  job.abort = () => {
    for (const kill of job.solveKills) kill();
    for (const c of open) c.close().catch(() => {});
  };
  let stored = false; // a contact (ad-text phone/email) was saved along the way
  let contextFails = 0;

  const lane = async () => {
    while (!job.finishedAt) {
      const current = contacts.findByUrl(job.url);
      if (current && current.sent) return finish(job, 'skipped', 'Marked sent meanwhile.');
      if (current && current.relay) return finish(job, 'scraped', 'Relay already caught (by the main scrape).');
      if (tried.size >= p.maxProxies) return;
      const server = nextUsable(tried);
      if (!server) return;
      tried.add(server);
      job.tried = tried.size;

      let context;
      try {
        const b = await liveBrowser(p.headless); // relaunched if it crashed
        context = await b.newContext({ userAgent: UA, proxy: { server } });
        context.hcaptchaVia = captchaSolve.enabled() ? await captchaSolve.routeCaptchaDirect(context) : null;
        contextFails = 0;
      } catch (err) {
        // A browser problem, not the proxy's fault: don't spend the proxy.
        tried.delete(server);
        job.tried = tried.size;
        if (++contextFails >= 3) return finish(job, 'failed', 'Browser error: ' + err.message);
        await sleep(1000);
        continue;
      }
      if (job.finishedAt) return context.close().catch(() => {});
      open.add(context);
      job.racing = open.size;
      let row = null;
      try {
        row = await workPost(context, job.url, {
          solver,
          replyWaitMs: p.replyWaitMs,
          pageTimeoutMs: p.pageTimeoutMs,
          failFastReply: true,
          onCaptcha: (page, gate, reply) => solveHere(job, page, server, gate, reply),
        });
      } catch {
        /* context closed under it */
      } finally {
        open.delete(context);
        job.racing = open.size;
        await context.close().catch(() => {});
      }
      if (row && row.solver) logSolvedVisit(job, server, row, context.hcaptchaVia);
      if (job.finishedAt || !row) continue; // another lane won, or stopped

      const note = row.note || '';
      if (/http (404|410)/i.test(note)) {
        if (await confirmedGone(job.url)) {
          proxies.markSuccess(server);
          posts.update(job.url, { gone: true });
          return finish(job, 'gone', 'The listing is gone (deleted or expired).');
        }
        proxies.markFail(server);
        continue;
      }
      const gated = row.captchaBlocked || /an error occurred/i.test(note);
      if (gated) proxies.markGated(server, p.blockCooldownMs);
      else if (NET_ERR.test(note)) proxies.markFail(server);
      else proxies.markSuccess(server);
      if (row.relay) proxies.markRelay(server);
      // The page loaded cleanly and has no reply button: no proxy will find a relay.
      const noReply = row.noReply && !gated && !NET_ERR.test(note) && !!row.title;
      const v = job.visits;
      if (row.relay) v.relay++;
      else if (gated) v.captcha++;
      else if (/^reply blocked/.test(note)) v.replyBlocked++;
      else if (NET_ERR.test(note)) v.netError++;
      else v.noRelay++;

      // Store what the visit found, as the main scrape does, even without the relay.
      if (hasContact(row) && !job.finishedAt) {
        const post = posts.find(job.url) || current || {};
        row.area = post.area || '';
        row.category = post.category || '';
        if (!row.title) row.title = post.title || '';
        const saved = contacts.upsert(row);
        if (!saved) return finish(job, 'duplicate', 'Skipped: its phone already belongs to another contact.');
        stored = true;
        emit({ type: 'post', row: saved });
        if (saved.relay) return finish(job, 'scraped', `Relay caught after ${tried.size} ${tried.size === 1 ? 'proxy' : 'proxies'}.`);
      }
      if (noReply && !job.finishedAt) {
        if (row.repliesOff) posts.update(job.url, { repliesOff: true });
        const why = row.repliesOff ? 'The poster turned replies off (Craigslist offers no email, call, text or chat)' : 'This post has no reply button';
        return finish(job, stored ? 'partial' : 'no-reply', `${why}, so it has no relay email to catch.${stored ? ' The phone or email in its text was saved.' : ''}`);
      }
    }
  };

  try {
    await Promise.all(Array.from({ length: RACE_LANES }, lane));
    if (!job.finishedAt) {
      if (!tried.size) finish(job, 'failed', 'No usable proxies right now. Start a scrape with proxies on to verify some.');
      else if (tried.size >= p.maxProxies) finish(job, stored ? 'partial' : 'failed', `Tried ${tried.size} usable proxies (the per-post limit) without catching the relay.`);
      else finish(job, stored ? 'partial' : 'failed', `All usable proxies tried (${tried.size}) without catching the relay.`);
    }
  } catch (err) {
    finish(job, 'failed', err.message);
  } finally {
    job.abort();
    await closeBrowserIfIdle();
  }
}

function logSolvedVisit(job, server, row, via) {
  const rec = captchaSolve.recordSolvedVisit({ source: 'post-scrape', url: job.url, proxy: server, row, via });
  const entry = [...job.solves].reverse().find((x) => x.proxy === server && !x.replyLog);
  if (entry) Object.assign(entry, { relay: rec.relay, hcaptchaVia: rec.hcaptchaVia, replyLog: rec.replyLog });
  emit({ type: 'post-scrape', phase: 'captcha', url: job.url, proxy: server, message: rec.summary });
}

// A visit's reply is gated by hCaptcha: solve it on this page and proxy.
// Resolves to { signal, seconds } once the solver is done, or null when no
// solve could start (the visit then ends as gated, as before).
async function solveHere(job, page, server, gate, reply) {
  if (job.finishedAt) return null;
  const s = cdpPort ? await captchaSolve.solveOnPage(page, cdpPort, job.url, server, gate, reply) : { started: false, why: 'browser has no DevTools port' };
  if (!s.started) {
    // say why, so the log shows the solver was considered
    emit({ type: 'post-scrape', phase: 'captcha', url: job.url, proxy: server, message: `captcha shown, solver not started: ${s.why}` });
    return null;
  }
  job.solving++;
  job.solveKills.add(s.kill);
  emit({ type: 'post-scrape', phase: 'captcha', url: job.url, proxy: server, message: 'captcha shown, solving it on this proxy' });
  const res = await s.done;
  job.solving--;
  job.solveKills.delete(s.kill);
  job.solves.push({ proxy: server, signal: res.signal, seconds: res.seconds });
  const passed = res.signal === 'success';
  emit({ type: 'post-scrape', phase: 'captcha', url: job.url, proxy: server, signal: res.signal, seconds: res.seconds, message: passed ? `captcha solved in ${res.seconds} s, waiting for the relay` : res.signal === 'passed-by-itself' ? 'captcha passed by itself, waiting for the relay' : `captcha not solved (${res.message || res.signal})` });
  return { signal: res.signal, seconds: res.seconds, message: res.message || '', rounds: res.rounds || [], trace: res.trace || [] };
}

// Start a temporary worker for one post. Returns { ok } or { error, status }.
function start(url, onEvent) {
  if (onEvent) emit = onEvent;
  url = String(url || '');
  const known = posts.find(url) || contacts.findByUrl(url);
  if (!known) return { error: 'Unknown post.', status: 404 };
  const row = contacts.findByUrl(url);
  if (row && row.sent) return { error: 'This post is marked sent.', status: 409 };
  const prev = jobs.get(url);
  if (prev && !prev.finishedAt) return { error: 'This post is already being scraped.', status: 409 };
  if (active().length >= MAX_JOBS) return { error: `${MAX_JOBS} posts are already being scraped. Wait for one to finish.`, status: 429 };
  if (!proxies.usable().length) return { error: 'No usable proxies right now. Start a scrape with proxies on to verify some.', status: 409 };

  const job = { url, startedAt: Date.now(), tried: 0, racing: 0, visits: { relay: 0, captcha: 0, replyBlocked: 0, netError: 0, noRelay: 0 }, solving: 0, solves: [], solveKills: new Set(), stopped: false, finishedAt: null, outcome: null, message: '' };
  jobs.set(url, job);
  emit({ type: 'post-scrape', phase: 'start', url });
  work(job);
  return { ok: true };
}

function stop(url) {
  const job = jobs.get(String(url || ''));
  if (!job || job.finishedAt) return false;
  job.stopped = true;
  finish(job, 'stopped', 'Stopped.');
  return true;
}

function snapshot() {
  const now = Date.now();
  for (const [url, j] of jobs) if (j.finishedAt && now - j.finishedAt > RESULT_TTL_MS) jobs.delete(url);
  const list = [...jobs.values()].map(({ stopped, abort, solveKills, ...j }) => j);
  return { max: MAX_JOBS, active: list.filter((j) => !j.finishedAt).length, jobs: list };
}

module.exports = { start, stop, snapshot, MAX_JOBS };
