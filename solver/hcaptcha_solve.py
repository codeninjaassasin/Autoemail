"""Solve the hCaptcha on a Craigslist reply page (captcha solve test).

The Node server opens the post in Chromium with a local CDP port and runs
this script BEFORE it clicks reply. The script attaches to that browser over
CDP, finds the post's tab and sets up hcaptcha-challenger on it (it must
watch hCaptcha's getcaptcha response to learn the challenge type), then
prints {"event": "ready"} so Node clicks reply.

Craigslist uses invisible hCaptcha: the challenge usually opens by itself
once the reply gate renders. If a visible checkbox shows instead, it is
clicked once. The challenge is solved with Gemini (GEMINI_API_KEY). The
browser is never closed: Node reads the relay afterwards.

Last stdout line, JSON:
  {"signal": "success" | "failure" | "challenge_execution_timeout" | "timeout"
             | "no-challenge" | "no-key" | "no-page" | "error",
   "seconds": n, "message": "..."}
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
import time
from pathlib import Path


def out(**obj):
    print(json.dumps(obj), flush=True)


async def frame_visible(page, kind: str, selector: str) -> bool:
    """True when an hCaptcha frame of this kind shows `selector` on screen."""
    for f in page.frames:
        if "hcaptcha" in f.url and f"frame={kind}" in f.url:
            try:
                loc = f.locator(selector).first
                if await loc.is_visible():
                    box = await loc.bounding_box()
                    if box and box["width"] > 10 and box["height"] > 10:
                        return True
            except Exception:
                pass
    return False


def set_thinking(level: str) -> None:
    """hcaptcha-challenger lets Gemini think as long as it likes on newer
    models; a challenge expires after about two minutes, so cap the thinking
    level (HCC_THINKING: minimal, low, medium, high; default low)."""
    from google.genai import types
    from hcaptcha_challenger.tools.internal.providers import gemini

    lvl = getattr(types.ThinkingLevel, level.upper(), types.ThinkingLevel.LOW)

    def _set_thinking_config(self, config):
        config.thinking_config = types.ThinkingConfig(include_thoughts=False, thinking_level=lvl)

    gemini.GeminiProvider._set_thinking_config = _set_thinking_config


def inline_images() -> None:
    """Send challenge images inside the request instead of uploading them.

    hcaptcha-challenger uploads every image through the Gemini Files API and
    then makes the real call, which costs an extra round trip per image (about
    4 s for 74 KB on a slow link). Screenshots are well under the 20 MB inline
    limit, so the bytes go straight into the request."""
    import mimetypes

    from google.genai import types
    from hcaptcha_challenger.tools.internal.providers import gemini

    async def _upload_files(self, files):
        return [Path(f) for f in files if f and Path(f).exists()]

    def _files_to_parts(files):
        return [
            types.Part.from_bytes(data=Path(f).read_bytes(), mime_type=mimetypes.guess_type(str(f))[0] or "image/png")
            for f in files
        ]

    gemini.GeminiProvider._upload_files = _upload_files
    gemini.GeminiProvider._files_to_parts = staticmethod(_files_to_parts)


def patient_frame_lookup(wait_s: float = 6.0) -> None:
    """Wait for the hCaptcha challenge frame instead of giving up at once.

    hcaptcha-challenger looks the frame up once and returns None if its
    challenge view is not visible at that instant (between rounds, or while
    hCaptcha swaps the frame). Its callers then call None.locator(...), which
    crashed the solve with "'NoneType' object has no attribute 'locator'".
    Polling for a few seconds covers those gaps; if the frame is really gone,
    solve() reads hCaptcha's verdict instead (verdict_after_frame_loss)."""
    from hcaptcha_challenger.agent.challenger import RoboticArm

    inner = RoboticArm.get_challenge_frame_locator

    async def patient(self):
        until = time.time() + wait_s
        while True:
            frame = await inner(self)
            if frame is not None or time.time() >= until:
                return frame
            await asyncio.sleep(0.5)

    RoboticArm.get_challenge_frame_locator = patient


CALLS = []  # one entry per Gemini answer: seconds taken, ok or error
LOCAL = None  # the LocalSolver when --engine local (its rounds go into the result line)
TRACE = []  # what happened, in order: new puzzles, answers sent and hCaptcha's verdicts, drags
T0 = time.time()


def note(event: str, **facts) -> None:
    if len(TRACE) < 60:
        TRACE.append({"t": round(time.time() - T0, 1), "e": event, **facts})


def watch_verdicts(page) -> None:
    """Note each puzzle hCaptcha deals (getcaptcha) and each answer sent with
    its verdict (checkcaptcha). A solve that ends with puzzles but no answer
    sent never submitted one (a drag that moved nothing leaves "Skip")."""

    async def on_response(response):
        url = response.url
        if "/getcaptcha/" in url:
            note("puzzle dealt", status=response.status)
        elif "/checkcaptcha/" in url:
            verdict = None
            try:
                verdict = bool((await response.json()).get("pass"))
            except Exception:
                pass
            note("answer checked", status=response.status, passed=verdict)

    page.on("response", on_response)


def count_calls() -> None:
    """Record every Gemini request (with its retries) for the result line."""
    from hcaptcha_challenger.tools.internal.providers import gemini

    inner = gemini.GeminiProvider.generate_with_images

    async def counted(self, *a, **kw):
        t0 = time.time()
        try:
            res = await inner(self, *a, **kw)
            usage = getattr(self.last_response, "usage_metadata", None)
            CALLS.append({"s": round(time.time() - t0, 1), "ok": True, "thoughts": getattr(usage, "thoughts_token_count", None)})
            return res
        except Exception as err:
            CALLS.append({"s": round(time.time() - t0, 1), "ok": False, "err": str(err)[:160]})
            raise

    gemini.GeminiProvider.generate_with_images = counted


async def solve(args) -> dict:
    # Imported here so a missing install is reported as JSON, not a traceback.
    from playwright.async_api import async_playwright
    from hcaptcha_challenger import AgentConfig, AgentV

    patient_frame_lookup()
    local = None
    if args.engine == "local":
        # Eye + brain on this machine instead of Gemini (solver/local).
        sys.path.insert(0, str(Path(__file__).resolve().parent / "local"))
        from solve import LocalSolver, RemoteSolver

        global LOCAL
        if args.eye_server:
            # the models stay loaded in solver/local/eye_server.py, shared by every solve
            local = LOCAL = RemoteSolver(args.eye_server)
        else:
            local = LOCAL = LocalSolver(eye=args.eye, log_dir=Path(args.cache) / "local")
        local.warm()
    else:
        set_thinking(args.thinking)
        inline_images()
        count_calls()

    cache = Path(args.cache)
    cache.mkdir(parents=True, exist_ok=True)
    config = AgentConfig(
        GEMINI_API_KEY=os.environ.get("GEMINI_API_KEY") or "local",  # required field; unused locally
        cache_dir=cache / "cache",
        challenge_dir=cache / "challenge",
        captcha_response_dir=cache / "captcha",
        CHALLENGE_CLASSIFIER_MODEL=args.fast_model,
        IMAGE_CLASSIFIER_MODEL=args.model,
        SPATIAL_POINT_REASONER_MODEL=args.model,
        SPATIAL_PATH_REASONER_MODEL=args.model,
        EXECUTION_TIMEOUT=args.timeout,
        RESPONSE_TIMEOUT=30,
        enable_skills_update=False,  # no rule downloads from GitHub at run time
    )

    async with async_playwright() as p:
        browser = await p.chromium.connect_over_cdp(args.cdp, timeout=90000)  # the scrape browser can be busy with 30 workers
        pages = [pg for ctx in browser.contexts for pg in ctx.pages]
        page = None
        if args.marker:
            # Several tabs can show the same post (the ▶ button races proxies):
            # the caller tags its tab with window.name.
            for pg in pages:
                try:
                    if await pg.evaluate("window.name") == args.marker:
                        page = pg
                        break
                except Exception:
                    pass
        else:
            page = next((pg for pg in pages if pg.url.startswith(args.url)), None)
            page = page or next((pg for pg in pages if "craigslist.org" in pg.url), None)
        if page is None:
            return {"signal": "no-page", "message": "The post's tab was not found over CDP."}

        agent = AgentV(page=page, agent_config=config)
        watch_verdicts(page)
        if local is not None:
            from solve import install

            install(agent, local, note=note)
        out(event="ready")

        # Wait for the challenge to open (invisible mode) or a checkbox to show.
        clicked = False
        executed = ""
        own = ""  # "drawn" once we drew the hCaptcha widget ourselves (see draw_own_widget)
        gate = cl_gate()
        t_wait = time.time()
        until = t_wait + args.wait
        while time.time() < until:
            if await frame_visible(page, "challenge", "div.challenge-view"):
                break
            if own == "drawn" and (await own_state(page)).get("state") == "token":
                break  # hCaptcha passed our widget without a puzzle
            if not clicked and await frame_visible(page, "checkbox", "#checkbox"):
                clicked = True
                await agent.robotic_arm.click_checkbox()
            if not clicked and not executed and time.time() - t_wait > 10:
                # Seen 2026-11-28: Craigslist's page gives up on its widget.
                # Its reply code injects hCaptcha's script and waits only 5 s
                # for it; through a slow proxy the 727 KB script takes longer,
                # so Craigslist shows "An error has occurred" (dismissed) and
                # empties the reply area. Ask hCaptcha ourselves; with no
                # widget to ask, draw our own with the site key and nonce
                # from Craigslist's init answer and finish the reply steps
                # ourselves afterwards (finish_own_flow).
                executed = await execute_hcaptcha(page)
                if executed != "called" and gate and not own:
                    own = await draw_own_widget(page, gate)
                    if own == "drawn":
                        until = max(until, time.time() + 45)
            await asyncio.sleep(0.7)
        else:
            extra = f" hcaptcha.execute(): {executed}." if executed else ""
            extra += f" Own widget: {own}." if own else ""
            return {"signal": "no-challenge", "message": f"No hCaptcha challenge opened.{extra}"}

        if own == "drawn" and (await own_state(page)).get("state") == "token":
            return await finish_own_flow(page, gate, {"signal": "success", "message": "passed without a puzzle"})

        # Wait until the puzzle's images are really there (up to --load-wait s):
        # through a slow proxy the tiles arrive late, and a screenshot taken
        # before that is blank (no objects; and with 0 tiles the agent even
        # takes a 3x3 grid for a click-on-picture puzzle).
        await challenge_loaded(page, args.load_wait)

        if args.refresh_first:
            # Attached after the challenge loaded (the ▶ button calls the solver
            # only once a captcha shows): ask hCaptcha for a new challenge so
            # the agent sees its payload and starts from its first round.
            await agent.robotic_arm.refresh_challenge()
            await asyncio.sleep(1.5)
            await challenge_loaded(page, args.load_wait)

        try:
            signal = await asyncio.wait_for(agent.wait_for_challenge(), timeout=args.timeout + 40)
            res = {"signal": getattr(signal, "value", str(signal))}
        except AttributeError as err:
            # The challenge frame was gone even after waiting (see
            # patient_frame_lookup). hCaptcha closes it once an answer is
            # accepted, so read hCaptcha's own verdict instead of failing.
            res = await verdict_after_frame_loss(agent, err)
        if own == "drawn":
            res = await finish_own_flow(page, gate, res)
        return res


def cl_gate() -> dict | None:
    """Craigslist's reply gate from its init answer, passed by the Node server
    (captchaSolve.js) through the environment."""
    g = {"service": os.environ.get("CL_REPLY_SERVICE", ""), "nonce": os.environ.get("CL_REPLY_NONCE", ""),
         "siteKey": os.environ.get("CL_SITE_KEY", "")}
    return g if all(g.values()) else None


DRAW_JS = r"""async ({ siteKey }) => {
  if (!window.hcaptcha) {
    if (![...document.scripts].some((s) => /js\.hcaptcha\.com\/1\/api\.js/.test(s.src))) {
      const s = document.createElement('script');
      s.src = 'https://js.hcaptcha.com/1/api.js';
      s.async = true;
      document.head.appendChild(s);
    }
    const t0 = Date.now();
    while (!window.hcaptcha && Date.now() - t0 < 40000) await new Promise((r) => setTimeout(r, 250));
    if (!window.hcaptcha) return 'hCaptcha script did not load in 40 s';
  }
  let box = document.getElementById('autoemail-captcha');
  if (!box) {
    box = document.createElement('div');
    box.id = 'autoemail-captcha';
    document.body.appendChild(box);
  }
  window.__aeCaptcha = { state: 'pending' };
  try {
    const id = window.hcaptcha.render(box, { sitekey: siteKey, size: 'invisible' });
    window.hcaptcha.execute(id, { async: true }).then(
      (d) => { window.__aeCaptcha = d && d.response ? { state: 'token', token: d.response } : { state: 'error', error: 'empty response' }; },
      (e) => { window.__aeCaptcha = { state: 'error', error: String(e) }; }
    );
    return 'drawn';
  } catch (e) {
    return 'render failed: ' + (e && e.message ? e.message : e);
  }
}"""


async def draw_own_widget(page, gate: dict) -> str:
    """Draw an invisible hCaptcha widget with Craigslist's site key and ask it
    for a challenge, as Craigslist's own reply code does. Returns "drawn" or
    why not."""
    try:
        return await page.evaluate(DRAW_JS, {"siteKey": gate["siteKey"]})
    except Exception as err:
        return f"failed: {type(err).__name__}: {str(err)[:80]}"


async def own_state(page) -> dict:
    try:
        return await page.evaluate("() => window.__aeCaptcha || {}") or {}
    except Exception:
        return {}


# Craigslist's reply steps after a passed captcha, as its own page sends them
# (browsePostings bundle, 2026-11: POST <service>/captcha {h-captcha-response, n}
# -> {nonce}; POST /popup {n}; POST /mailto {n}), form-encoded with sorted keys.
# They go out from the page itself (same proxy, same cookies), so the scraper
# reads the relay from the mailto answer as usual.
REPLY_STEPS_JS = r"""async ({ service, nonce, token }) => {
  const post = (step, data) => new Promise((resolve) => {
    const x = new XMLHttpRequest();
    x.open('POST', service.replace('__SERVICE_ID__', step));
    x.setRequestHeader('Content-type', 'application/x-www-form-urlencoded; charset=UTF-8');
    x.timeout = 30000;
    x.onload = () => { let j = null; try { j = JSON.parse(x.responseText); } catch (e) {} resolve({ status: x.status, json: j }); };
    x.onerror = () => resolve({ status: 0, json: null });
    x.ontimeout = () => resolve({ status: -1, json: null });
    const enc = (k, v) => `${encodeURIComponent(k)}=${encodeURIComponent(v).replace(/%20/g, '+')}`;
    x.send(Object.keys(data).map((k) => enc(k, data[k])).sort().join('&'));
  });
  const steps = [];
  const note = (step, r) => steps.push(`${step} ${r.status}${r.json && r.json.error ? ' error: ' + r.json.error : ''}`);
  let r = await post('captcha', { 'h-captcha-response': token, n: nonce });
  note('captcha', r);
  if (!r.json || r.json.error || !r.json.nonce) return { ok: false, steps };
  const n2 = r.json.nonce;
  r = await post('popup', { n: n2 });
  note('popup', r);
  if (!r.json || r.json.error) return { ok: false, steps };
  r = await post('mailto', { n: n2 });
  note('mailto', r);
  const relay = /@res\.craigslist\.org/i.test(JSON.stringify(r.json || {}));
  return { ok: true, relay, steps };
}"""


async def finish_own_flow(page, gate: dict, res: dict) -> dict:
    """After a solve on our own widget: take hCaptcha's token and send
    Craigslist's captcha, popup and mailto steps with it."""
    st = {}
    for _ in range(40):  # the token arrives a moment after the last round
        st = await own_state(page)
        if st.get("state") in ("token", "error"):
            break
        await asyncio.sleep(0.5)
    if st.get("state") != "token":
        res["message"] = (res.get("message", "") + f" Own widget gave no token ({st.get('error') or st.get('state') or 'no state'}).").strip()
        return res
    try:
        out = await page.evaluate(REPLY_STEPS_JS, {"service": gate["service"], "nonce": gate["nonce"], "token": st["token"]})
    except Exception as err:
        out = {"ok": False, "steps": [f"failed: {type(err).__name__}"]}
    res["signal"] = "success"  # hCaptcha gave a token: the captcha passed
    res["message"] = (f"Own widget passed; Craigslist steps: {', '.join(out.get('steps') or [])}"
                      f"{'; relay in the answer' if out.get('relay') else ''}.")
    return res


EXECUTE_JS = r"""() => {
  const h = window.hcaptcha;
  if (!h || typeof h.execute !== 'function') {
    // what the page has of hCaptcha, to see why it never started
    const scripts = [...document.scripts].map((s) => s.src).filter((u) => /hcaptcha/i.test(u)).map((u) => u.split('?')[0] + (u.includes('?') ? '?' + u.split('?')[1].slice(0, 60) : ''));
    const frames = [...document.querySelectorAll('iframe')].map((f) => (f.src || '').split('#')[0].slice(0, 60)).filter((u) => /hcaptcha/i.test(u));
    const box = document.querySelector('#captcha-goes-here-1, [id^=captcha-goes-here]');
    const reply = document.querySelector('.reply-button, button.reply-button, .reply-flap, .cl-reply-flap');
    const flap = document.querySelector('.reply-flap, .cl-reply-flap, .reply-info');
    return `no hcaptcha on the page (scripts: ${scripts.join(' ') || 'none'}; frames: ${frames.length}; captcha box: ${box ? 'yes' : 'no'}; ` +
      `page: ${location.pathname.slice(0, 50)}; all scripts: ${document.scripts.length}; iframes: ${document.querySelectorAll('iframe').length}; ` +
      `reply ui: ${reply ? reply.className.slice(0, 30) : 'none'}; flap text: ${flap ? flap.innerText.replace(/\s+/g, ' ').slice(0, 80) : '-'})`;
  }
  try {
    const r = h.execute();
    if (r && typeof r.catch === 'function') r.catch(() => {});
    return 'called';
  } catch (e) {
    // no widget rendered: what does the reply area show instead?
    const caps = [...document.querySelectorAll('[id*=captcha i], [class*=captcha i]')].map((el) => `${el.tagName.toLowerCase()}#${el.id}.${String(el.className).slice(0, 30)}(${el.children.length})`).slice(0, 5);
    const buttons = [...document.querySelectorAll('button, a.button, [role=button]')].filter((b) => b.offsetParent && /reply|email|show|contact|robot|verify|continue/i.test(b.innerText)).map((b) => b.innerText.trim().slice(0, 25)).slice(0, 6);
    const flap = document.querySelector('.reply-flap, .cl-reply-flap, .reply-info, .reply-content');
    return 'failed: ' + (e && e.message ? e.message : e) + ` (captcha elements: ${caps.join(' ') || 'none'}; buttons: ${buttons.join(' | ') || 'none'}; ` +
      `reply area: ${flap ? flap.innerText.replace(/\s+/g, ' ').slice(0, 100) : 'none'})`;
  }
}"""


async def execute_hcaptcha(page) -> str:
    """Call hcaptcha.execute() in the page (or a frame holding the widget's
    script) so hCaptcha opens a challenge. Returns what happened."""
    main = "no answer from the page"
    for frame in [page.main_frame] + [f for f in page.frames if f is not page.main_frame and "hcaptcha" not in (f.url or "")]:
        try:
            out = await frame.evaluate(EXECUTE_JS)
        except Exception as err:
            out = f"failed: {type(err).__name__}"
        if out == "called":
            return out if frame is page.main_frame else f"called in frame {(frame.url or '')[:60]}"
        if frame is page.main_frame:
            main = out  # report what the post's own page has
    return main


LOADED_JS = """() => {
  const tiles = [...document.querySelectorAll('.task-image .image')];
  if (tiles.length) {
    // every tile has its picture URL set...
    const urls = tiles.map((t) => (getComputedStyle(t).backgroundImage.match(/url\\(["']?([^"')]+)/) || [])[1]);
    if (!urls.every(Boolean)) return false;
    // ...and the browser has finished downloading each one
    const done = new Set(performance.getEntriesByType('resource').filter((e) => e.responseEnd > 0).map((e) => e.name));
    return urls.every((u) => done.has(u) || u.startsWith('data:'));
  }
  const canvas = document.querySelector('.challenge-view canvas');
  if (!canvas || !canvas.width) return false;
  try {
    const ctx = canvas.getContext('2d');
    const d = ctx.getImageData(0, 0, canvas.width, canvas.height).data;
    let painted = 0;
    for (let i = 3; i < d.length; i += 4 * 97) if (d[i] > 0) painted++;
    return painted > 50;
  } catch (e) {
    return true; // cannot read it back: assume drawn
  }
}"""


async def challenge_loaded(page, timeout: float) -> bool:
    """True once the challenge frame shows its images (3x3 tiles or canvas)."""
    until = time.time() + timeout
    while time.time() < until:
        for f in page.frames:
            if "hcaptcha" in f.url and "frame=challenge" in f.url:
                try:
                    if await f.evaluate(LOADED_JS):
                        await asyncio.sleep(1.0)  # let the last paint settle
                        return True
                except Exception:
                    pass
        await asyncio.sleep(1.0)
    return False


async def verdict_after_frame_loss(agent, err) -> dict:
    """hCaptcha's verdict once the challenge frame has disappeared mid-solve.

    The agent queues hCaptcha's checkcaptcha response as it arrives, so a
    passed challenge is still on the queue even though the solve loop crashed."""
    try:
        cr = await asyncio.wait_for(agent._captcha_response_queue.get(), timeout=20)
    except asyncio.TimeoutError:
        return {"signal": "error", "message": f"The hCaptcha challenge closed and no verdict came back ({err})."}
    if cr and cr.is_pass:
        return {"signal": "success", "message": "Passed (the challenge closed before the solver finished its loop)."}
    return {"signal": "failure", "message": "hCaptcha rejected the answers (the challenge closed mid-solve)."}


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--cdp", required=True)
    ap.add_argument("--url", required=True)
    ap.add_argument("--cache", required=True)
    ap.add_argument("--model", default=os.environ.get("HCC_MODEL") or "gemini-3.5-flash")
    ap.add_argument("--fast-model", default=os.environ.get("HCC_FAST_MODEL") or "gemini-3.5-flash")
    ap.add_argument("--thinking", default=os.environ.get("HCC_THINKING") or "low")
    ap.add_argument("--timeout", type=float, default=150, help="seconds to solve once the challenge opens")
    ap.add_argument("--wait", type=float, default=120, help="seconds to wait for the challenge to open")
    ap.add_argument("--marker", default="", help="window.name of the tab to solve (instead of matching --url)")
    ap.add_argument("--refresh-first", action="store_true", help="load a new challenge first (solver attached late)")
    ap.add_argument("--load-wait", type=float, default=60, help="seconds to wait for the puzzle images to load")
    ap.add_argument("--engine", choices=["gemini", "local"], default=os.environ.get("HCC_ENGINE") or "gemini")
    ap.add_argument("--eye", choices=["siglip", "dinov2", "qwen-vl"], default=os.environ.get("LOCAL_EYE") or "siglip")
    ap.add_argument("--eye-server", default=os.environ.get("LOCAL_EYE_SERVER") or "", help="URL of solver/local/eye_server.py (instead of loading the models here)")
    args = ap.parse_args()

    if args.engine == "gemini" and not os.environ.get("GEMINI_API_KEY"):
        out(signal="no-key", seconds=0, message="GEMINI_API_KEY is not set.")
        return
    t0 = time.time()
    try:
        res = asyncio.run(solve(args))
    except asyncio.TimeoutError:
        res = {"signal": "timeout", "message": "The solver ran out of time."}
    except Exception as err:  # report, never crash without JSON
        res = {"signal": "error", "message": f"{type(err).__name__}: {err}"[:500]}
    res["seconds"] = round(time.time() - t0, 1)
    res["gemini"] = CALLS
    res["trace"] = TRACE
    # each round's screenshot, objects and answer, for the solve log
    res["rounds"] = [{k: r[k] for k in ("image", "prompt", "objects", "pick", "reason", "seconds", "path") if k in r} for r in (LOCAL.rounds if LOCAL else [])]
    out(**res)


if __name__ == "__main__":
    main()
