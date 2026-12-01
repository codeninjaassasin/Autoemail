'use strict';

const { emailsFrom, phonesFrom, relayFrom, postedFromHtml } = require('./extract');

// A row.note matching this means the exit failed, not the post.
const NET_ERR = /blocked|403|429|Timeout|net::|listing failed|fetch failed|http [45]/i;

// Relay addresses / nonces contain long hex runs that a phone regex could
// misread; remove them before phone extraction.
function stripHashes(s) {
  return String(s || '').replace(/[0-9a-f]{16,}/gi, ' ').replace(/[A-Za-z0-9_-]{40,}/g, ' ');
}

// The poster's contact name as Craigslist gives it ("Ken"), or '' when unusable.
function cleanName(s) {
  const name = String(s || '').replace(/^\s*contact name:\s*/i, '').replace(/\s+/g, ' ').trim();
  return name.length <= 80 ? name : '';
}

// Reads contact out of the opened reply panel: mailto/tel links the panel
// reveals plus any email/phone in its text, and the contact name it shows.
// Captures the relay email when the gate is open on this exit.
async function readReplyPanel(page, row) {
  const mailtos = await page
    .locator('a[href^="mailto:"]')
    .evaluateAll((els) => els.map((e) => (e.getAttribute('href') || '').replace(/^mailto:/i, '').split('?')[0]))
    .catch(() => []);
  const tels = await page
    .locator('a[href^="tel:"]')
    .evaluateAll((els) => els.map((e) => (e.getAttribute('href') || '').replace(/^tel:/i, '')))
    .catch(() => []);
  const panelText = await page
    .locator('.reply-content, .reply-info, #replyContent, [class*="reply"]')
    .allInnerTexts()
    .then((a) => a.join(' '))
    .catch(() => '');

  const em = emailsFrom([...(mailtos || []), panelText].join(' '));
  const ph = phonesFrom([(tels || []).join(' '), stripHashes(panelText)].join(' '));
  if (em.length) {
    row.emails = [...new Set([...row.emails, ...em])];
    row.relay = relayFrom(row.emails) || row.relay || em[0];
  }
  if (ph.length) row.phones = [...new Set([...row.phones, ...ph])];
  if (!row.contactName) {
    const shown = await page.locator('.reply-contact-name').first().innerText({ timeout: 500 }).catch(() => '');
    const name = cleanName(shown);
    if (name) row.contactName = name;
  }
}

// "show contact info": Craigslist hides phones and emails written in the ad
// text behind this link. Clicking it posts to the reply service's "body" step
// with the reply's nonce, and the page swaps in the full ad text. The nonce
// only exists once the reply gate passed (`passed`); clicking before that
// would start a second captcha, so the link is left alone then.
async function showContactInfo(page, row, passed) {
  if (!passed) return;
  const links = page.locator('#postingbody a.show-contact');
  if (!(await links.count().catch(() => 0))) return;
  // The open reply panel lies over the ad text, so a pointer click lands on
  // the panel (seen on the server 2026-12-01: two posts with the link, no
  // body step). Fire the link's own click handler instead.
  await links.first().evaluate((a) => a.click()).catch(() => {});
  await page.waitForResponse((r) => /\/reply\/.*\/body(\?|$)/i.test(r.url()), { timeout: 12000 }).catch(() => {});
  await page.waitForFunction(() => !document.querySelector('#postingbody a.show-contact'), null, { timeout: 5000 }).catch(() => {});
  const text = await page.locator('#postingbody').first().innerText().catch(() => '');
  if (!text || /show contact info/i.test(text)) return; // not revealed
  const em = emailsFrom(text);
  const ph = phonesFrom(text);
  if (em.length) row.emails = [...new Set([...row.emails, ...em])];
  if (ph.length) row.phones = [...new Set([...row.phones, ...ph])];
}

// Fetches a listing in a browser context (which carries the worker's proxy),
// extracts ad-body emails/phones, then opens the reply panel to capture the
// per-listing relay email + any phone the poster shares only through reply.
// Craigslist gates the reply endpoint with hCaptcha on most exits, but some
// proxy exits are served the contact directly — that is why the caller retries
// across proxies. Outcome flags:
//   row.relay          relay email captured (success)
//   row.captchaBlocked reply was hCaptcha-gated on this exit (rotate + retry)
//   row.note           block / network error marker
//   row.solver         { signal, seconds } when opts.onCaptcha ran a captcha solve
//   row.replyLog       Craigslist's answer to each reply step, with seconds since the visit began
//   row.contactName    the poster's contact name, when Craigslist gives one (popup step)
async function workPost(context, url, opts = {}) {
  const solver = opts.solver;
  const replyWaitMs = Math.max(4000, Math.min(Number(opts.replyWaitMs) || 25000, 120000));
  // Page-load timeout: 0 = no limit. Default 60s (slow links legitimately take >12s).
  const pageTimeoutMs = opts.pageTimeoutMs === 0 ? 0 : Math.max(5000, Number(opts.pageTimeoutMs) || 60000);
  const row = {
    url,
    title: '',
    postedAt: null,
    emails: [],
    phones: [],
    relay: null,
    captchaBlocked: false,
    note: '',
    replyLog: [],
  };
  const t0 = Date.now();

  const page = await context.newPage();
  // Dismiss dialogs ourselves. Without a listener Playwright dismisses them on
  // its own, and when the captcha solver (attached over CDP) dismissed the
  // same dialog first, Playwright's attempt failed with "No dialog is
  // showing" as an unhandled rejection that crashed the server (2026-11-27).
  page.on('dialog', (d) => d.dismiss().catch(() => {}));
  let replyGated = false;
  // Craigslist's popup step listed no way to reply (emailOk, phoneOk, textOk
  // and chatOk all false): the poster turned replies off, so no proxy or
  // captcha pass will ever bring a relay. Seen 2026-11-29 on 23 posts, each
  // passed up to 9 times without a relay.
  let repliesOff = false;
  // When Craigslist last opened the reply (its init step). A passed captcha
  // must reach Craigslist's captcha step within about 5 minutes of it: of 473
  // logged captcha steps none was accepted later than 299 s, and most later
  // ones were refused ("An error has occurred.").
  let initAt = 0;
  // When Craigslist moved past the captcha (its popup step answered after the
  // latest init). Its own invisible hCaptcha often passes by itself a few
  // seconds after init, while a solve started for it is still waiting.
  let popupAt = 0;
  let replyEmail = null;
  let siteKey = null;
  // The latest reply gate as Craigslist sent it (raw, never logged): the
  // captcha solver can finish the reply flow itself with it when Craigslist's
  // own page gave up on its hCaptcha widget (see solver/hcaptcha_solve.py).
  const gate = { service: '', nonce: '', siteKey: '' };
  const replyPhones = [];
  // failFastReply: stop the visit as soon as a reply request fails, instead of
  // waiting out replyWaitMs. Many exits load the page but can't reach the reply
  // endpoint (tunnel refused, 4xx/5xx); without this each such visit costs the
  // full reply wait. The note says "blocked", so callers treat it as a proxy failure.
  let replyFailed = '';
  if (opts.failFastReply) {
    page.on('requestfailed', (req) => {
      if (!/\/reply\//i.test(req.url())) return;
      const err = (req.failure() && req.failure().errorText) || 'failed';
      if (!/ERR_ABORTED/i.test(err)) replyFailed = replyFailed || err;
    });
  }
  // Reply flow: POST /init -> {nonce} (or + siteKey_hCaptcha) ; POST /popup ->
  // {options:{emailOk,phoneOk,textOk,chatOk}} ; clicking an option header then
  // calls e.g. POST /mailto -> {"email":"<hash>@res.craigslist.org",...}.
  page.on('response', async (res) => {
    const u = res.url();
    if (!/\/reply\//i.test(u)) return;
    if (opts.failFastReply && res.status() >= 400) replyFailed = replyFailed || `status ${res.status()}`;
    try {
      const body = await res.text();
      // Craigslist's answer to each reply step (init, popup, mailto, ...), so
      // a lost relay after a passed captcha can be traced.
      const entry = { t: Math.round((Date.now() - t0) / 1000), step: u.split('?')[0].split('/').pop(), status: res.status(), body: body.replace(/[0-9a-f]{20,}|[A-Za-z0-9_-]{40,}/g, '…').slice(0, 140) };
      try {
        const parsed = JSON.parse(body);
        // The popup step names the poster when they gave a contact name
        // (about 3 posts in 10). It comes with the reply options, so it is
        // known even when the relay is not caught on this visit.
        if (parsed && typeof parsed.contactName === 'string' && cleanName(parsed.contactName)) row.contactName = cleanName(parsed.contactName);
        const options = parsed && parsed.options;
        if (options && typeof options === 'object') {
          entry.options = options; // the body above is cut short, often before the options
          if (entry.step === 'popup' && Object.keys(options).length && !Object.values(options).some(Boolean)) repliesOff = true;
        }
      } catch {
        /* not JSON */
      }
      row.replyLog.push(entry);
      if (entry.step === 'init' && res.status() === 200) initAt = Date.now();
      if (entry.step === 'popup' && res.status() === 200 && entry.options) popupAt = Date.now();
      if (/siteKey_hCaptcha/i.test(body)) {
        replyGated = true;
        const m = body.match(/"siteKey_hCaptcha"\s*:\s*"([^"]+)"/i);
        if (m) siteKey = m[1];
        const n = body.match(/"nonce"\s*:\s*"([^"]+)"/i);
        if (/\/init(\?|$)/.test(u.split('?')[0] + '?') && n && m) {
          gate.service = u.split('?')[0].replace(/\/init$/, '/__SERVICE_ID__');
          gate.nonce = n[1];
          gate.siteKey = m[1];
        }
      }
      const em = emailsFrom(body).filter((e) => /craigslist\.org$/i.test(e));
      if (em.length) replyEmail = em[0];
      // Any option endpoint may carry a phone (we don't guess its name). Skip
      // init/popup/mailto (nonces + hex hashes), and strip hex hashes first.
      const last = u.split('?')[0].split('/').pop().toLowerCase();
      if (!['init', 'popup', 'mailto'].includes(last)) {
        for (const p of phonesFrom(stripHashes(body))) replyPhones.push(p);
      }
    } catch {
      /* ignore */
    }
  });

  try {
    const resp = await page.goto(url, { waitUntil: 'domcontentloaded', timeout: pageTimeoutMs });
    const status = resp ? resp.status() : 0;
    const pageHtml = await page.content().catch(() => '');
    if (status === 403 || status === 429 || /request has been blocked|been blocked|unusual traffic/i.test(pageHtml)) {
      row.note = `blocked (${status || 'rate-limit'})`;
      return row;
    }
    if (status && (status === 404 || status === 410 || status === 401 || status === 404)) {
      row.note = `http ${status}`; // listing gone — terminal, do not retry
      return row;
    }

    row.title = (await page.title()).replace(/\s*-\s*craigslist.*$/i, '').trim();
    row.postedAt = postedFromHtml(pageHtml);

    const bodyText = await page
      .locator('#postingbody, section#postingbody, .postingbody')
      .first()
      .innerText()
      .catch(() => '');
    row.emails = emailsFrom(bodyText);
    row.phones = phonesFrom(bodyText);

    // Open the reply panel. A full-page "#curtain" loading overlay intercepts
    // the click until it hides, so wait for it (then force-click as a fallback).
    const replyBtn = page.locator('button.reply-button, .reply-button').first();
    if (await replyBtn.count()) {
      // Wait for the full page load so the reply JS bundle is initialised before
      // clicking — clicking on bare DOM can make CL's reply panel show
      // "An error occurred". Then let the #curtain overlay clear.
      await page.waitForLoadState('load', { timeout: pageTimeoutMs }).catch(() => {});
      await page.locator('#curtain').waitFor({ state: 'hidden', timeout: 15000 }).catch(() => {});
      await page.waitForTimeout(800);
      await replyBtn.click({ timeout: 15000 }).catch(() =>
        replyBtn.click({ force: true, timeout: 4000 }).catch(() => {})
      );
      // The reply modal can take several seconds to finish loading and render
      // the email/phone. Poll the panel until a contact appears (or a captcha is
      // shown, or the budget runs out) instead of reading it once, too early.
      let deadline = Date.now() + replyWaitMs;
      const opened = new Set();
      let captchaSince = 0;
      let solveTried = false;
      while (Date.now() < deadline) {
        if (replyFailed) {
          row.note = `reply blocked (${replyFailed})`;
          break;
        }
        if (repliesOff) {
          row.noReply = true; // as with no reply button: nothing to catch on any proxy
          row.repliesOff = true;
          break;
        }
        // Once the gate passes, the panel lists option headers (email / call /
        // text / chat). The contact is only revealed after clicking each one.
        // Click EVERY option button, whatever its title (email, call, text,
        // chat, …). Tracked by position so untitled/new options are clicked too.
        // Option headers only (not inner buttons like "copy"), so expanding one
        // section never shifts another header's position.
        const headers = page.locator('.reply-option-header');
        const n = await headers.count().catch(() => 0);
        for (let i = 0; i < n; i++) {
          if (opened.has(i)) continue;
          opened.add(i);
          const h = headers.nth(i);
          if (!(await h.isVisible().catch(() => false))) continue;
          await h.click({ timeout: 8000 }).catch(() => {});
          await page.waitForResponse((r) => /\/reply\//i.test(r.url()), { timeout: 12000 }).catch(() => {});
          await page.waitForTimeout(1200);
        }
        await readReplyPanel(page, row);
        if (n > 0 && opened.size >= n && (replyEmail || row.relay || replyPhones.length)) break;
        if (replyEmail || row.relay) break;
        // hCaptcha iframe present: an invisible one may still pass and reveal the
        // options a moment later — only give up if it persists 8s with no options.
        const captchaShown = await page
          .locator('#captcha-goes-here-1 iframe, iframe[src*="hcaptcha"]')
          .count()
          .catch(() => 0);
        if (opts.debug) opts.debug({ t: Date.now(), headers: n, captchaShown, replyGated, replyFailed, solveTried });
        // Gated: the hCaptcha frame is on the page, or Craigslist's reply
        // answer carried an hCaptcha site key.
        if ((captchaShown || replyGated) && n === 0) {
          if (!captchaSince) captchaSince = Date.now();
          else if (opts.onCaptcha && !solveTried && Date.now() - captchaSince > 3000) {
            // Still gated after 3 s: solve the captcha on this page, same proxy
            // (opts.onCaptcha resolves when the solver is done, or null when no
            // solve could start). Then give Craigslist up to 90 s to show the options.
            solveTried = true;
            const solved = await opts.onCaptcha(page, gate.nonce ? { ...gate } : null, { initAt: () => initAt, passed: () => popupAt > initAt }).catch(() => null);
            if (solved) {
              row.solver = solved;
              deadline = Date.now() + 90000; // Craigslist can be slow to show the options after a pass
              captchaSince = 0;
              continue;
            }
          } else if (Date.now() - captchaSince > 8000) break;
        }
        // CL's own failure message in the reply panel — record it and stop.
        const errText = await page
          .locator('.cl-reply-flap, .reply-flap, .reply-info')
          .first()
          .innerText()
          .catch(() => '');
        if (/an error occurred/i.test(errText)) {
          row.note = 'reply: an error occurred';
          break;
        }
        await page.waitForTimeout(700);
      }
      await showContactInfo(page, row, initAt > 0 && popupAt > initAt);
    } else {
      row.noReply = true; // the post has no reply button (no relay to catch)
    }

    // Optional solver path (only if configured) to crack the gate for the relay.
    if (!replyEmail && replyGated && siteKey && solver && solver.isConfigured()) {
      try {
        const token = await solver.solveHcaptcha(siteKey, url);
        if (token) {
          await page.locator('button.reply-button, .reply-button').first().click({ timeout: 8000 }).catch(() => {});
          await page.waitForResponse((r) => /\/reply\//i.test(r.url()), { timeout: 8000 }).catch(() => {});
          await page.waitForTimeout(400);
        }
      } catch (e) {
        row.note = `solver error: ${e.message}`;
      }
    }

    if (replyPhones.length) row.phones = [...new Set([...row.phones, ...replyPhones])];
    if (replyEmail) {
      row.emails = [...new Set([...row.emails, replyEmail])];
      row.relay = relayFrom(row.emails) || replyEmail;
    } else if (replyGated && !repliesOff) {
      row.captchaBlocked = true;
    }
  } catch (err) {
    row.note = `listing failed: ${err.message}`;
  } finally {
    await page.close().catch(() => {});
  }
  return row;
}

module.exports = { workPost, readReplyPanel, NET_ERR };
