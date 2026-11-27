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

    set_thinking(args.thinking)
    inline_images()
    patient_frame_lookup()
    count_calls()

    cache = Path(args.cache)
    cache.mkdir(parents=True, exist_ok=True)
    config = AgentConfig(
        GEMINI_API_KEY=os.environ["GEMINI_API_KEY"],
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
        browser = await p.chromium.connect_over_cdp(args.cdp)
        pages = [pg for ctx in browser.contexts for pg in ctx.pages]
        page = next((pg for pg in pages if pg.url.startswith(args.url)), None)
        page = page or next((pg for pg in pages if "craigslist.org" in pg.url), None)
        if page is None:
            return {"signal": "no-page", "message": "The post's tab was not found over CDP."}

        agent = AgentV(page=page, agent_config=config)
        out(event="ready")

        # Wait for the challenge to open (invisible mode) or a checkbox to show.
        clicked = False
        until = time.time() + args.wait
        while time.time() < until:
            if await frame_visible(page, "challenge", "div.challenge-view"):
                break
            if not clicked and await frame_visible(page, "checkbox", "#checkbox"):
                clicked = True
                await agent.robotic_arm.click_checkbox()
            await asyncio.sleep(0.7)
        else:
            return {"signal": "no-challenge", "message": "No hCaptcha challenge opened."}

        try:
            signal = await asyncio.wait_for(agent.wait_for_challenge(), timeout=args.timeout + 40)
        except AttributeError as err:
            # The challenge frame was gone even after waiting (see
            # patient_frame_lookup). hCaptcha closes it once an answer is
            # accepted, so read hCaptcha's own verdict instead of failing.
            return await verdict_after_frame_loss(agent, err)
        return {"signal": getattr(signal, "value", str(signal))}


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
    args = ap.parse_args()

    if not os.environ.get("GEMINI_API_KEY"):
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
    out(**res)


if __name__ == "__main__":
    main()
