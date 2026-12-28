'use strict';
// Set or reset the admin sign-in (password stored hashed in data/admin.json).
// Usage: npm run admin-password                 (asks for the password twice, input hidden)
//        npm run admin-password -- --user NAME  (also sets the username)
//    or: printf '%s\n' 'new password' | npm run admin-password -- --user NAME
const readline = require('readline');
const adminPassword = require('../server/adminPassword');

function ask(prompt) {
  if (!process.stdin.isTTY) return null;
  return new Promise((resolve) => {
    const rl = readline.createInterface({ input: process.stdin, output: process.stdout, terminal: true });
    rl._writeToOutput = (s) => { if (s.includes(prompt)) process.stdout.write(s); };
    rl.question(prompt, (answer) => { rl.close(); process.stdout.write('\n'); resolve(answer); });
  });
}

async function fromPipe() {
  let data = '';
  for await (const chunk of process.stdin) data += chunk;
  return data.replace(/\r?\n$/, '');
}

const ui = process.argv.indexOf('--user');
const username = ui > 0 ? process.argv[ui + 1] : undefined;
if (ui > 0 && !username) {
  console.error('--user needs a name.');
  process.exit(1);
}

(async () => {
  let pw;
  if (process.stdin.isTTY) {
    pw = await ask('New admin password: ');
    if ((await ask('Again: ')) !== pw) throw new Error('The two entries differ.');
  } else {
    pw = await fromPipe();
  }
  await adminPassword.set(pw, username);
  const user = adminPassword.username();
  console.log(`Admin sign-in saved in data/admin.json (password hashed${user ? `, username ${user}` : ', no username'}). Existing admin sessions stay signed in.`);
})().catch((err) => {
  console.error(err.message);
  process.exit(1);
});
