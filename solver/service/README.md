# Captcha solver service

The hCaptcha solver runs as its own service, `autoemail-solver` (systemd user unit,
`deploy/autoemail-solver.service`). It listens on `http://<vm>:5321/solver` on all
interfaces, with no key, so keep it on the LAN. Set `SOLVER_PORT` and `SOLVER_HOST`
in its environment to change where it listens.

The email scraper is one of its callers (`server/scraper/captchaSolve.js`, `SOLVER_URL`,
default `http://127.0.0.1:5321`). Any other program can call it the same way.

## How it works

The solver does the whole job inside **your** browser tab: it takes the screenshots,
works out the answers (SigLIP + Qwen, or Gemini), and makes the clicks and drags. When
hCaptcha passes, it hands the token to your page as it would for a person, so your code
just carries on in the same tab.

hCaptcha ties a pass to the browser and IP that solved it. So the solver does not open
its own browser: it attaches to yours over the Chrome DevTools Protocol (CDP).

1. Start Chromium with a DevTools port, for example Playwright
   `chromium.launch({ args: ['--remote-debugging-port=9333'] })`.
2. Open your page, and tag the tab: `await page.evaluate(() => window.name = 'job-123')`.
3. Ask for a solve:

```
POST http://<vm>:5321/solver/solve
{ "cdp": "http://127.0.0.1:9333", "marker": "job-123", "refreshFirst": true }
-> 202 { "id": "...", "status": "running", "phase": "loading" }
-> 503 { "why": "all 2 solvers are busy" }
```

4. Wait for the result, then continue in your tab:

```
GET http://<vm>:5321/solver/jobs/<id>?wait=30
-> { "status": "running" | "done", "phase": "loading" | "solving" | "done",
     "puzzle": true, "seconds": 41,
     "result": { "signal": "success", "message": "...", "trace": [...], "rounds": [...] } }
```

`signal` is `success`, `failure`, `challenge_execution_timeout`, `timeout`,
`no-challenge` (no hCaptcha opened), `no-page` (tab not found), `stopped` or `error`.

You can also send `"wait": true` with the solve to get the finished result in one
call (it can take several minutes). If you hang up, the solve is stopped.

Other calls:

- `DELETE /solver/jobs/<id>`: stop a solve.
- `GET /solver`: health: engine, slots and free slots, model state, LLM gateway, last solve.

Fields of the solve request:

| Field | |
|---|---|
| `cdp` | required: your browser's DevTools URL, as the solver can reach it |
| `marker` | the tab's `window.name` (recommended) |
| `url` | instead of `marker`: the start of the tab's address |
| `refreshFirst` | default `true`: ask hCaptcha for a new puzzle first. Use it when the puzzle was already open before you called. |
| `wait` | default `false`: answer only when the solve is over |

Results are kept for 30 minutes.

## Calling from another machine

Chromium only listens for DevTools on its own machine, so the solver on the VM can't
reach a browser on your laptop directly. Forward the port with an SSH tunnel to the VM:

```
ssh -N -R 9333:127.0.0.1:9333 mac@<vm>
```

Then send `"cdp": "http://127.0.0.1:9333"`. On the VM that address now reaches your
laptop's browser. Your page loads through your own connection, and the pass belongs to
your IP, so your project continues as normal.

## Run it by hand

```
node solver/service/server.js          # reads the repo's .env (HCC_ENGINE, LLM_GATEWAY_*)
curl http://127.0.0.1:5321/solver
```
