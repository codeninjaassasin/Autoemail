'use strict';

// The hCaptcha solver as its own service: http://<host>:<SOLVER_PORT>/solver
// (default port 4990, all interfaces; no key: LAN only).
//
// A caller opens the page in its own Chromium with a DevTools port, then:
//   POST /solver/solve   { cdp, marker?, url?, refreshFirst?, wait? }
//        cdp: the browser's DevTools URL as this service can reach it
//             (same machine: http://127.0.0.1:<port>; another machine: an SSH
//             tunnel, see solver/service/README.md)
//        marker: the tab's window.name (set it on the tab first), else
//        url: a prefix of the tab's address
//        refreshFirst (default true): ask hCaptcha for a new challenge first
//        wait (default false): answer only when the solve is over
//     -> 202 { id, status } | 200 { id, status: 'done', result } (wait) | 503 { why }
//   GET    /solver/jobs/:id[?wait=<s>]  -> { id, status, phase, puzzle, seconds, result? }
//          (wait: hold the answer up to <s> seconds, at most 60, until the job ends)
//   DELETE /solver/jobs/:id             -> stop a solve
//   GET    /solver                      -> health: engine, slots, free, models, gateway
// The solver works in the caller's tab: screenshots, answers, clicks, drags.
// When it passes, hCaptcha hands the token to the page and the caller carries on.

require('dotenv').config({ path: require('path').join(__dirname, '..', '..', '.env') });
const crypto = require('crypto');
const express = require('express');
const core = require('./core');

const PORT = Number(process.env.SOLVER_PORT) || 4990;
const HOST = process.env.SOLVER_HOST || '0.0.0.0';
const KEEP_MS = 30 * 60 * 1000; // finished jobs stay readable this long

const jobs = new Map(); // id -> { job, result, endedAt }

function view(id, j) {
  const { job } = j;
  return {
    id,
    status: j.result ? 'done' : 'running',
    phase: job.phase,
    puzzle: job.puzzle,
    seconds: Math.round(((j.endedAt || Date.now()) - job.startedAt) / 1000),
    ...(j.result ? { result: j.result } : {}),
  };
}

const app = express();
app.use(express.json({ limit: '64kb' }));

app.get('/solver', (req, res) => res.json({ ok: true, ...core.snapshot() }));

app.post('/solver/solve', async (req, res) => {
  const b = req.body || {};
  const id = crypto.randomUUID();
  const s = core.solve({ id, cdp: String(b.cdp || ''), url: String(b.url || ''), marker: String(b.marker || ''), refreshFirst: b.refreshFirst !== false, gate: b.gate || null });
  if (!s.started) return res.status(503).json({ ok: false, why: s.why });
  const j = { job: s.job, result: null, endedAt: 0 };
  jobs.set(id, j);
  j.finished = s.job.done.then((r) => {
    j.result = r;
    j.endedAt = Date.now();
    setTimeout(() => jobs.delete(id), KEEP_MS).unref();
    console.log(`[solver] ${id} ${r.signal} ${r.seconds}s ${s.job.url}`);
  });
  if (b.wait) {
    // the caller hung up: stop the solve it no longer waits for
    res.on('close', () => !j.result && s.job.kill('the caller disconnected'));
    await j.finished;
    return res.json({ ok: true, ...view(id, j) });
  }
  res.status(202).json({ ok: true, ...view(id, j) });
});

app.get('/solver/jobs/:id', async (req, res) => {
  const j = jobs.get(req.params.id);
  if (!j) return res.status(404).json({ ok: false, why: 'no such job (finished jobs are kept 30 minutes)' });
  const wait = Math.min(60, Number(req.query.wait) || 0);
  if (wait && !j.result) await Promise.race([j.finished, new Promise((r) => setTimeout(r, wait * 1000))]);
  res.json({ ok: true, ...view(req.params.id, j) });
});

app.delete('/solver/jobs/:id', (req, res) => {
  const j = jobs.get(req.params.id);
  if (!j) return res.status(404).json({ ok: false, why: 'no such job' });
  if (!j.result) j.job.kill(String(req.query.why || 'stopped by the caller').slice(0, 200));
  res.json({ ok: true });
});

app.listen(PORT, HOST, () => {
  console.log(`Captcha solver at http://${HOST}:${PORT}/solver (engine ${core.snapshot().engine})`);
  core.startEyeServer();
});
