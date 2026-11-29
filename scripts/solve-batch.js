#!/usr/bin/env node
'use strict';

// Run the captcha solve test on many real posts in a row and report the
// success rate. Runs the solve-test module directly, so STOP THE SERVER first
// (both write data/contacts.json).
//
//   HCC_ENGINE=local LOCAL_EYE=siglip node scripts/solve-batch.js 100
//
// Picks the newest unsent posts without a relay that were never tested.
// Results: data/solve-batch-<time>.jsonl (one line per post) plus a summary.

process.env.SOLVE_TEST_DAILY_CAP = process.env.SOLVE_TEST_DAILY_CAP || '1000';
require('dotenv').config();

const fs = require('fs');
const path = require('path');
const solveTest = require('../server/scraper/solveTest');
const posts = require('../server/posts');
const contacts = require('../server/contacts');

const N = Number(process.argv[2]) || 100;
const OUT = path.join(__dirname, '..', 'data', `solve-batch-${new Date().toISOString().replace(/[:.]/g, '-')}.jsonl`);
const sleep = (ms) => new Promise((r) => setTimeout(r, ms));

function candidates() {
  const tested = new Set(solveTest.history().map((h) => h.url));
  const list = [];
  for (const p of posts.all()) {
    if (!p || !p.url || tested.has(p.url)) continue;
    const c = contacts.findByUrl(p.url);
    if (c && (c.sent || c.relay)) continue;
    list.push(p);
  }
  return list.sort((a, b) => String(b.postedAt || b.firstSeenAt || '').localeCompare(String(a.postedAt || a.firstSeenAt || '')));
}

async function main() {
  const pool = candidates();
  console.log(`engine=${process.env.HCC_ENGINE || 'gemini'} eye=${process.env.LOCAL_EYE || '-'} candidates=${pool.length} running=${N}`);
  solveTest.setEnabled(true);
  const rows = [];
  let blockedRun = 0;
  for (let i = 0; i < N && i < pool.length; i++) {
    const url = pool[i].url;
    const r = solveTest.start(url, () => {});
    if (r.error) {
      console.log(`#${i + 1} refused: ${r.error}`);
      continue;
    }
    while (solveTest.snapshot().job) await sleep(2000);
    const h = solveTest.history().find((x) => x.url === url) || {};
    const row = { n: i + 1, url, outcome: h.outcome, seconds: h.seconds, message: h.message, signal: h.solver && h.solver.signal, rounds: (h.rounds || []).length };
    rows.push(row);
    fs.appendFileSync(OUT, JSON.stringify(row) + '\n');
    console.log(`#${row.n} ${row.outcome} ${row.seconds}s ${row.signal || ''} :: ${(row.message || '').slice(0, 110)}`);
    blockedRun = row.outcome === 'blocked' ? blockedRun + 1 : 0;
    if (blockedRun >= 3) {
      console.log('Craigslist blocked 3 posts in a row: pausing 10 min.');
      await sleep(10 * 60 * 1000);
      blockedRun = 0;
    }
  }
  summary(rows);
}

function summary(rows) {
  const count = (f) => rows.filter(f).length;
  const solved = count((r) => r.outcome === 'solved');
  const free = count((r) => r.outcome === 'no-captcha' && /Relay caught/.test(r.message || ''));
  // the solver saw a challenge and tried it (anything but 'no challenge opened')
  const challenged = count((r) => r.outcome === 'solved' || (r.signal && r.signal !== 'no-challenge'));
  const by = {};
  for (const r of rows) by[r.outcome] = (by[r.outcome] || 0) + 1;
  console.log('\n==== summary ====');
  console.log(`posts run: ${rows.length}`);
  console.log(`outcomes: ${JSON.stringify(by)}`);
  console.log(`relay caught: ${solved + free} (${solved} after solving hCaptcha, ${free} with no captcha)`);
  console.log(`hCaptcha solved / challenges that opened: ${solved}/${challenged}`);
  console.log(`results: ${OUT}`);
}

main().catch((err) => {
  console.error(err);
  process.exit(1);
});
