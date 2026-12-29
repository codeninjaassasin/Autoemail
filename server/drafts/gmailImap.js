'use strict';

// Gmail through IMAP with a Google app password (no OAuth client needed).
// Same functions as gmail.js's API path, so drafts, the reminder and replies
// work the same way:
// - a draft is an APPEND to the Drafts folder (flagged \Draft); nothing sends.
// - ids are Gmail's own: X-GM-MSGID and X-GM-THRID, in hex, which is how the
//   Gmail API and the web app write them, so compose links work as before.
// - a draft is tracked by its thread: Gmail gives an edited draft a new
//   message id but keeps the thread, so editing a draft is not "sent".
// - replies: the "All Mail" folder's UIDNEXT is the history cursor.
//
// An app password needs 2-Step Verification on the Google account:
// https://myaccount.google.com/apppasswords. IMAP is on for every Gmail
// account since 2025.

const { ImapFlow } = require('imapflow');

const HOST = 'imap.gmail.com';
const DRAFT_PREFIX = 'thread:';

const hex = (dec) => (dec ? BigInt(dec).toString(16) : null);
const dec = (h) => BigInt('0x' + String(h)).toString();

function client(account) {
  return new ImapFlow({
    host: HOST,
    port: 993,
    secure: true,
    auth: { user: account.emailAddress, pass: account.appPassword },
    logger: false,
    socketTimeout: 60000,
  });
}

// Run fn(imap, boxes) on one connection; boxes = { drafts, all } paths.
async function withImap(account, fn) {
  const imap = client(account);
  imap.on('error', () => {}); // a dropped socket rejects the pending call instead
  try {
    await imap.connect();
  } catch (err) {
    imap.close(); // a refused login leaves the socket open otherwise
    throw err;
  }
  try {
    const list = await imap.list();
    const boxes = {
      drafts: (list.find((m) => m.specialUse === '\\Drafts') || {}).path || '[Gmail]/Drafts',
      all: (list.find((m) => m.specialUse === '\\All') || {}).path || '[Gmail]/All Mail',
    };
    return await fn(imap, boxes);
  } finally {
    await imap.logout().catch(() => imap.close());
  }
}

async function inBox(imap, path, fn) {
  const lock = await imap.getMailboxLock(path);
  try {
    return await fn(imap.mailbox);
  } finally {
    lock.release();
  }
}

// Log in and find the Drafts folder: the check made when the account is connected.
async function verify(account) {
  return withImap(account, async (imap, boxes) => ({ drafts: boxes.drafts, all: boxes.all }));
}

// The raw message (RFC 822) from gmail.buildRaw's base64url form.
function rawBuffer(raw) {
  return Buffer.from(String(raw).replace(/-/g, '+').replace(/_/g, '/'), 'base64');
}

async function createDraft(account, raw) {
  return withImap(account, async (imap, boxes) => {
    const res = await imap.append(boxes.drafts, rawBuffer(raw), ['\\Draft', '\\Seen']);
    const msg = await inBox(imap, boxes.drafts, () => imap.fetchOne(String(res.uid), { emailId: true, threadId: true }, { uid: true }));
    const messageId = hex(msg && msg.emailId);
    const threadId = hex(msg && msg.threadId);
    if (!threadId) throw new Error('Gmail stored the draft but did not return its id.');
    return { draftId: DRAFT_PREFIX + threadId, messageId, threadId };
  });
}

// Every draft in Drafts: Map draftId -> { messageId }.
async function listDrafts(account) {
  return withImap(account, (imap, boxes) =>
    inBox(imap, boxes.drafts, async (box) => {
      const present = new Map();
      if (!box.exists) return present;
      for await (const m of imap.fetch('1:*', { emailId: true, threadId: true })) {
        if (m.threadId) present.set(DRAFT_PREFIX + hex(m.threadId), { messageId: hex(m.emailId) });
      }
      return present;
    })
  );
}

function shape(m) {
  const labels = [...(m.labels || [])];
  const labelIds = [];
  if (labels.includes('\\Sent')) labelIds.push('SENT');
  if (labels.includes('\\Draft') || (m.flags && m.flags.has('\\Draft'))) labelIds.push('DRAFT');
  if (labels.includes('\\Inbox')) labelIds.push('INBOX');
  const f = (m.envelope && m.envelope.from && m.envelope.from[0]) || {};
  return {
    id: hex(m.emailId),
    threadId: hex(m.threadId),
    labelIds,
    from: f.name ? `${f.name} <${f.address}>` : f.address || '',
    subject: (m.envelope && m.envelope.subject) || '',
    at: m.internalDate ? new Date(m.internalDate).toISOString() : null,
    snippet: '',
  };
}
const FIELDS = { uid: true, emailId: true, threadId: true, labels: true, flags: true, envelope: true, internalDate: true };

async function fetchShaped(imap, query) {
  const uids = await imap.search(query, { uid: true });
  if (!uids || !uids.length) return [];
  const out = [];
  for await (const m of imap.fetch(uids.join(','), FIELDS, { uid: true })) out.push(shape(m));
  return out;
}

// The history cursor: "<uidValidity>:<uidNext>" of All Mail.
async function historyId(account) {
  return withImap(account, (imap, boxes) => inBox(imap, boxes.all, (box) => `${box.uidValidity}:${box.uidNext}`));
}

// Messages added to All Mail since the cursor. A changed UIDVALIDITY means the
// cursor no longer applies: thrown as code 404, as the API does, so the caller
// starts over.
async function historySince(account, start) {
  const [validity, next] = String(start).split(':');
  return withImap(account, (imap, boxes) =>
    inBox(imap, boxes.all, async (box) => {
      if (String(box.uidValidity) !== validity || !Number(next)) {
        const err = new Error('The mailbox history was reset.');
        err.code = 404;
        throw err;
      }
      const added = [];
      if (box.uidNext > Number(next)) {
        for await (const m of imap.fetch(`${next}:*`, { uid: true, emailId: true, threadId: true }, { uid: true })) {
          if (m.uid >= Number(next)) added.push({ id: hex(m.emailId), threadId: hex(m.threadId) });
        }
      }
      return { historyId: `${box.uidValidity}:${box.uidNext}`, added };
    })
  );
}

async function getMessage(account, id) {
  return withImap(account, (imap, boxes) =>
    inBox(imap, boxes.all, async () => {
      const [msg] = await fetchShaped(imap, { emailId: dec(id) });
      if (!msg) {
        const err = new Error('Message not found.');
        err.code = 404;
        throw err;
      }
      return msg;
    })
  );
}

async function threadMessages(account, threadId) {
  return withImap(account, (imap, boxes) => inBox(imap, boxes.all, () => fetchShaped(imap, { threadId: dec(threadId) })));
}

// Gmail's answer to a refused login, in words the page can show.
function explain(err) {
  const text = `${(err && err.responseText) || ''} ${(err && err.message) || ''}`;
  if ((err && err.authenticationFailed) || /AUTHENTICATIONFAILED|Invalid credentials|Application-specific password required/i.test(text))
    return 'Gmail refused the sign-in: check the address and the app password (Google account > Security > 2-Step Verification > App passwords).';
  if (/ENOTFOUND|ECONNREFUSED|ETIMEDOUT|EAI_AGAIN/i.test(text)) return `Could not reach ${HOST} (${text.trim().slice(0, 80)}).`;
  return text.trim().slice(0, 200) || 'IMAP error';
}

module.exports = { verify, createDraft, listDrafts, historyId, historySince, getMessage, threadMessages, explain };
