"""Local solver: plugs the eye + brain (and the block-shape reader) into
hcaptcha-challenger in place of Gemini.

hcaptcha-challenger still drives the browser: it reads hCaptcha's (encrypted)
challenge payload, takes the screenshots, clicks and submits, and reports
hCaptcha's verdict. Only its model calls are replaced: every call goes
through GeminiProvider.generate_with_images(images=..., response_schema=...),
so `install(agent, solver)` swaps that method for one that answers each
schema from the local models:

  ChallengeRouterResult    prompt and type from the decrypted payload
  ImageBinaryChallenge     3x3 grid: tiles to click
  ImageAreaSelectChallenge one picture: points to click, in page pixels
  ImageDragDropChallenge   not supported: no paths (the round fails)

Every round is logged (screenshot, prompt, picks) under data/solver-cache/local
so that hCaptcha's verdicts can later serve as answer keys.
"""

from __future__ import annotations

import json
import os
import sys
import threading
import time
from pathlib import Path

import numpy as np
from PIL import Image

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

import brain  # noqa: E402
import challenge as C  # noqa: E402

# Time limit for the brain calls of one puzzle round (env LOCAL_ROUND_S). When
# it runs out the round is answered from the eye alone. On 2026-11-29 a busy
# gateway answered 18% of rounds within 25 s, 55% within 45 s and 96% within
# 90 s; rounds of 90-140 s let hCaptcha expire the puzzle.
ROUND_S = float(os.environ.get("LOCAL_ROUND_S") or 45)
MIN_CALL_S = 8  # no point starting a brain call with less time than this left


class LocalSolver:
    def __init__(self, eye: str = "siglip", log_dir: Path | None = None):
        import eyes

        self.eye_name = eye
        # "qwen-vl": no separate eye; the Qwen model looks at the numbered screenshot
        self.eye = {"siglip": eyes.SigLIPEye, "dinov2": eyes.DinoEye}.get(eye, lambda: None)()
        # the block-shape reader always uses DINOv2 patches
        self.dino = self.eye if eye == "dinov2" else eyes.DinoEye()
        self.log_dir = log_dir
        # Qwen's object names per prompt, kept on disk: prompts repeat, and
        # each list costs one slow brain call (15-50 s on the gateway).
        self.words_file = (log_dir or HERE / "bench") / "words.json"
        try:
            self.words: dict[str, list[str]] = json.loads(self.words_file.read_text())
        except (OSError, ValueError):
            self.words = {}
        self.rounds: list[dict] = []
        # the eye-server answers several solves at once; the models run one at a time
        self.gpu = threading.Lock()
        self.log_lock = threading.Lock()
        # grid tiles Qwen has judged, per prompt (memory.py); SigLIP vectors only
        self.memory = None
        if eye == "siglip":
            import memory

            self.memory = memory.GridMemory(log_dir or HERE / "bench", self.eye.model_id)
        self._learning = threading.Lock()

    def warm(self) -> None:
        """Check the gateway in the background (never blocks startup: a stuck
        gateway used to hold every solve for 150 s before it looked at the page)."""
        brain.probe_in_background()

    def pick(self, ch: C.Challenge) -> tuple[list[int], str]:
        n = len(ch.objects)
        if not n:
            return [], "no objects found"
        if "matching shapes" in ch.prompt.lower() and n >= 3:
            import blocks

            with self.gpu:
                pick, keys, _, exact = blocks.three_by_grid(ch, self.dino)
            return pick, f"block reader ({'exact' if exact else 'nearest'})"
        if self.eye is None:
            pick, reason, _ = brain.look_and_decide(ch.prompt, ch.kind, n, C.draw(ch))
            return pick, reason
        # every brain call in this round shares one time limit, so a busy
        # gateway cannot hold the puzzle open until hCaptcha expires it. The
        # startup check counts against it too (it used to be waited for first,
        # for up to 45 s more: grid rounds ran 60-90 s)
        deadline = time.time() + ROUND_S
        left = lambda: deadline - time.time()  # noqa: E731
        extra = []
        if self.eye_name == "siglip":
            if ch.prompt not in self.words and left() > MIN_CALL_S:
                brain.wait_probe(10)
                try:
                    self.words[ch.prompt] = brain.words_for(ch.prompt, timeout=left())[0]
                    self.words_file.parent.mkdir(parents=True, exist_ok=True)
                    self.words_file.write_text(json.dumps(self.words, indent=1))
                except Exception:
                    pass  # gateway down: SigLIP's built-in word list still names common things
            extra = self.words.get(ch.prompt, [])
        with self.gpu:
            rep = self.eye.look(ch, extra)
        # Grid puzzles repeat: answer from the tiles Qwen judged before
        # (memory.py) when they cover this round, without a 20-45 s Qwen call.
        emb = rep.raw.get("emb")
        mem = self.memory if ch.kind == "grid" and emb is not None and len(emb) == n else None
        guess = mem.guess(ch.prompt, emb) if mem else None
        if guess and guess.usable:
            if guess.unsure:
                self._learn_later(ch, rep, emb)
            return guess.pick, f"grid memory ({guess.why})"
        brain.wait_probe(10)
        # The gateway cuts a call off at about 120 s, and Qwen sometimes thinks
        # that long on a confusing report. Try the full report, then a short
        # one, then answer without the brain.
        errors = []
        for label, text in (("full report", rep.text), ("short report", rep.raw.get("short"))):
            if not text:
                continue
            if left() < MIN_CALL_S:
                errors.append(f"{label}: skipped, round time limit of {ROUND_S:.0f} s used up")
                break
            try:
                pick, reason, _ = brain.decide(ch.prompt, ch.kind, n, text, timeout=left())
                if mem and pick:
                    mem.learn(ch.prompt, emb, pick)
                return pick, (reason if label == "full report" else f"(retry with {label}) {reason}")
            except Exception as err:
                errors.append(f"{label}: {type(err).__name__}: {str(err)[:160]}")
        if guess and guess.pick:
            return guess.pick, f"grid memory, brain failed ({guess.why}); brain failed: {' | '.join(errors)}"
        with self.gpu:
            pick, why = self.fallback(ch, rep)
        return pick, f"fallback without the brain ({why}); brain failed: {' | '.join(errors)}"

    def _learn_later(self, ch: C.Challenge, rep, emb) -> None:
        """Ask Qwen about a round already answered from memory, on a
        background thread, and store its answer: the memory keeps learning
        without holding up the puzzle. One at a time, so a busy gateway is
        not flooded; skipped while one is running."""
        if not self._learning.acquire(blocking=False):
            return

        def run():
            try:
                pick, _, _ = brain.decide(ch.prompt, ch.kind, len(ch.objects), rep.text, timeout=brain.CALL_TIMEOUT)
                if pick:
                    self.memory.learn(ch.prompt, emb, pick)
            except Exception:
                pass
            finally:
                self._learning.release()

        threading.Thread(target=run, daemon=True).start()

    def fallback(self, ch: C.Challenge, rep) -> tuple[list[int], str]:
        """An answer from the eye alone, for when the brain cannot answer.

        "same ... as the example": the object that looks most like the
        example picture. Otherwise: the objects SigLIP matches best to the
        instruction's own words (a grid: every tile close to the best one, up
        to 4; a picture: the best one)."""
        import re

        n = len(ch.objects)
        sim = rep.raw.get("ex_sim")
        if sim is not None and "example" in ch.prompt.lower():
            best = int(np.argmax(sim))
            return [best], f"closest to the example: {best}"
        if not hasattr(self.eye, "phrase_scores"):
            return [], "no word matching on this eye"
        phrase = re.sub(r"^(please\s+)?(click|tap|select|choose)\s+(on\s+)?(each|every|all|the)?\s*(image|item|thing|object|everything)?s?\s*(that|which|containing)?\s*", "", ch.prompt.strip(), flags=re.I)
        scores = rep.raw.get("emb")
        sc = self.eye.phrase_scores(scores, phrase or ch.prompt)
        order = [int(i) for i in np.argsort(-sc)]
        if ch.kind == "grid":
            pick = [i for i in order[:4] if sc[i] >= 0.5 * sc[order[0]]] or order[:1]
        else:
            pick = order[:1]
        return sorted(pick), f"best match to '{phrase}'"

    def solve(self, image_path: Path, prompt: str, request_type: str) -> tuple[C.Challenge, list[int]]:
        ch, pick, rec = self.solve_round(image_path, prompt, request_type)
        self.rounds.append(rec)
        return ch, pick

    def solve_round(self, image_path: Path, prompt: str, request_type: str) -> tuple[C.Challenge, list[int], dict]:
        """One round: the challenge, the picks and the log record (also appended
        to rounds.jsonl). Safe to call from several threads."""
        t = time.time()
        if "drag" in request_type:
            return self._drag_round(image_path, prompt, request_type, t)
        ch = C.from_image(Image.open(image_path), prompt, request_type, image_path.stem)
        try:
            pick, reason = self.pick(ch)
        except Exception as err:  # never crash the browser loop
            pick, reason = [], f"error: {type(err).__name__}: {err}"[:200]
        rec = {"image": str(image_path), "prompt": ch.prompt, "request_type": request_type, "kind": ch.kind,
               "objects": [list(map(int, o.box)) for o in ch.objects], "pick": pick, "reason": reason,
               "eye": self.eye_name, "seconds": round(time.time() - t, 1)}
        if self.log_dir:
            self.log_dir.mkdir(parents=True, exist_ok=True)
            with self.log_lock, open(self.log_dir / "rounds.jsonl", "a") as f:
                f.write(json.dumps(rec) + "\n")
        return ch, pick, rec

    def _drag_round(self, image_path: Path, prompt: str, request_type: str, t: float):
        """A drag puzzle (solver/local/drag.py): the rec's "path" holds the drag
        from the chosen piece to the empty cell, in screenshot pixels."""
        import types

        import drag

        img = Image.open(image_path)
        try:
            with self.gpu:
                ans = drag.solve(img, self.dino)
        except Exception as err:  # never crash the browser loop
            ans = drag.DragAnswer(None, None, f"error: {type(err).__name__}: {err}"[:200])
        boxes = [list(map(int, b)) for b in ans.pieces] + ([list(map(int, ans.empty))] if ans.empty else [])
        paths = [[list(map(int, a)), list(map(int, b))] for a, b in ans.moves]
        rec = {"image": str(image_path), "prompt": C.clean_prompt(prompt), "request_type": request_type, "kind": "drag",
               "objects": boxes, "pick": [ans.pick] if ans.pick is not None else [], "reason": ans.reason,
               "path": paths[0] if paths else None, "paths": paths,
               "eye": "dinov2", "seconds": round(time.time() - t, 1)}
        if self.log_dir:
            self.log_dir.mkdir(parents=True, exist_ok=True)
            with self.log_lock, open(self.log_dir / "rounds.jsonl", "a") as f:
                f.write(json.dumps(rec) + "\n")
        ch = types.SimpleNamespace(kind="drag", objects=[], view=types.SimpleNamespace(width=img.width, height=img.height))
        return ch, rec["pick"], rec


class RemoteSolver:
    """Same interface as LocalSolver.solve, answered by eye_server.py (the
    models stay loaded there, shared by every solve)."""

    def __init__(self, url: str):
        self.url = url.rstrip("/")
        self.rounds: list[dict] = []

    def warm(self) -> None:
        pass

    def solve(self, image_path: Path, prompt: str, request_type: str):
        import types
        import urllib.request

        body = json.dumps({"image": str(image_path), "prompt": prompt, "request_type": request_type}).encode()
        req = urllib.request.Request(f"{self.url}/solve", data=body, headers={"content-type": "application/json"})
        try:
            # several solves share the models, so a round can wait for others: allow brain time + queue
            with urllib.request.urlopen(req, timeout=400) as r:
                out = json.loads(r.read())
        except Exception as err:
            rec = {"image": str(image_path), "prompt": prompt, "request_type": request_type, "kind": "", "objects": [],
                   "pick": [], "reason": f"eye server failed: {type(err).__name__}: {err}"[:200], "seconds": 0}
            self.rounds.append(rec)
            return types.SimpleNamespace(kind="", objects=[], view=types.SimpleNamespace(width=1, height=1)), []
        self.rounds.append(out["rec"])
        objects = [types.SimpleNamespace(box=tuple(b), center=((b[0] + b[2]) // 2, (b[1] + b[3]) // 2)) for b in out["objects"]]
        view = types.SimpleNamespace(width=out["view"][0], height=out["view"][1])
        return types.SimpleNamespace(kind=out["kind"], objects=objects, view=view), out["pick"]


def install(agent, solver: LocalSolver, note=None) -> None:
    """`note(event, **facts)` records what happened in the browser (drags and
    whether they moved a piece) for the solve log."""
    note = note or (lambda event, **facts: None)
    seen_puzzle: list[bool] = []
    from hcaptcha_challenger.models import (
        ChallengeRouterResult,
        ChallengeTypeEnum,
        ImageAreaSelectChallenge,
        ImageBinaryChallenge,
        ImageDragDropChallenge,
    )
    from hcaptcha_challenger.tools.internal.providers import gemini

    def payload() -> tuple[str, str]:
        """Prompt and request type from the challenge payload the agent decrypted."""
        p = getattr(agent, "_captcha_payload", None)
        if p is None:
            return "", ""
        rtype = getattr(p.request_type, "value", p.request_type) or ""
        return p.get_requester_question(), str(rtype)

    async def dom_prompt() -> str:
        """The prompt as shown in the challenge frame, for when the agent has no
        payload (it attached after hCaptcha loaded its script)."""
        frame = await agent.robotic_arm.get_challenge_frame_locator()
        if frame is None:
            return ""
        for sel in (".prompt-text", ".prompt-padding", ".challenge-prompt", "h2"):
            try:
                text = (await frame.locator(sel).first.inner_text(timeout=1500)).strip()
                if text:
                    return text
            except Exception:
                continue
        return ""

    async def wait_for_objects(shot: Path, prompt: str, rtype: str, limit: float = 60.0) -> None:
        """Retake the round's screenshot until it shows objects (images loaded
        through a slow proxy), for up to `limit` seconds. hcaptcha-challenger
        screenshots each round as soon as it opens; a blank one has nothing
        to click."""
        import asyncio

        until = time.time() + limit
        while time.time() < until:
            ch = C.from_image(Image.open(shot), prompt, rtype)
            # a 3x3 grid always splits into 9 tiles, so check the tiles carry a picture
            painted = [o for o in ch.objects if np.asarray(o.crop.convert("L"), dtype=np.float32).std() > 8]
            if ch.objects and (ch.kind != "grid" or len(painted) >= 7):
                return
            await asyncio.sleep(2)
            frame = await agent.robotic_arm.get_challenge_frame_locator()
            if frame is None:
                return
            try:
                await frame.locator("//div[@class='challenge-view']").screenshot(type="png", path=shot)
            except Exception:
                return

    async def drag_paths(shot: Path, prompt: str):
        """The drag(s) for a drag puzzle, as page coordinates. The pieces can
        arrive late through a slow proxy: re-screenshot for up to 20 s while
        nothing usable is found."""
        import asyncio

        from hcaptcha_challenger.models import PointCoordinate, SpatialPath

        until = time.time() + 20
        while True:
            ch, _ = solver.solve(shot, prompt, "image_drag_drop")
            rec = solver.rounds[-1] if solver.rounds else {}
            paths = rec.get("paths") or ([rec["path"]] if rec.get("path") else [])
            if paths or time.time() > until:
                break
            await asyncio.sleep(2)
            frame = await agent.robotic_arm.get_challenge_frame_locator()
            if frame is None:
                break
            try:
                await frame.locator("//div[@class='challenge-view']").screenshot(type="png", path=shot)
            except Exception:
                break
        frame = await agent.robotic_arm.get_challenge_frame_locator()
        bbox = None
        if frame:
            view = frame.locator("//div[@class='challenge-view']")
            try:
                # mouse events outside the viewport reach nothing: a drag that
                # starts or ends there moves no piece
                await view.scroll_into_view_if_needed(timeout=2000)
            except Exception:
                pass
            bbox = await view.bounding_box()
        if not paths or not bbox:
            return []
        dragged.update(segment=str(rec.get("reason", "")).startswith("segment"), image=Path(str(rec.get("image", ""))).name)
        sx, sy = bbox["width"] / ch.view.width, bbox["height"] / ch.view.height
        page = lambda p: PointCoordinate(x=int(bbox["x"] + p[0] * sx), y=int(bbox["y"] + p[1] * sy))  # noqa: E731
        return [SpatialPath(start_point=page(a), end_point=page(b)) for a, b in paths]

    async def drag_answer(shot: Path, prompt: str):
        return ImageDragDropChallenge(challenge_prompt=prompt, paths=await drag_paths(shot, prompt))

    dragged: dict = {}  # the round whose paths are being dragged

    async def view_state(frame):
        """("Move" label boxes, submit button text) of the challenge view now."""
        import io

        import cv2
        import drag

        labels, button = None, ""
        try:
            png = await frame.locator("//div[@class='challenge-view']").screenshot(type="png", timeout=3000)
            gray = cv2.cvtColor(np.asarray(Image.open(io.BytesIO(png)).convert("RGB")), cv2.COLOR_RGB2GRAY)
            labels = drag.move_labels(gray)
        except Exception:
            pass
        try:
            button = (await frame.locator(".button-submit").first.inner_text(timeout=1000)).strip()
        except Exception:
            pass
        return labels, button

    def moved(before, after) -> bool | None:
        """Did a piece leave its place? Each piece card carries a "Move" label
        that travels with it; None when there was no label to follow."""
        if not before or after is None:
            return None
        return any(all(abs(a[0] - b[0]) > 4 or abs(a[1] - b[1]) > 4 for a in after) for b in before)

    inner_drag = agent.robotic_arm._perform_drag_drop

    async def checked_drag(path, *a, **kw):
        """hcaptcha-challenger's drag, then a look at the puzzle: when the piece
        stayed on its card the drag missed it, so the submit button still reads
        "Skip" and hCaptcha only deals a new puzzle (seen 2026-12-01: segment
        solves that sent no answer at all). A missed segment drag is made once
        more, slower."""
        import asyncio

        frame = await agent.robotic_arm.get_challenge_frame_locator()
        before = (await view_state(frame))[0] if frame else None
        await inner_drag(path, *a, **kw)
        if frame is None:
            return
        await asyncio.sleep(0.4)
        after, button = await view_state(frame)
        ok = moved(before, after)
        vp = agent.page.viewport_size or {}
        where = {"from": [path.start_point.x, path.start_point.y], "to": [path.end_point.x, path.end_point.y], "viewport": [vp.get("width"), vp.get("height")]}
        note("drag", image=dragged.get("image", ""), moved=ok, button=button, **where)
        if ok is False and dragged.get("segment"):
            await inner_drag(path, steps=40, delay_ms=25)
            await asyncio.sleep(0.4)
            after, button = await view_state(frame)
            note("drag again", image=dragged.get("image", ""), moved=moved(before, after), button=button)

    agent.robotic_arm._perform_drag_drop = checked_drag

    def shows_drag(shot: Path) -> bool:
        """The screenshot has draggable pieces ("Move" labels)."""
        import drag

        try:
            return drag.is_drag_puzzle(Image.open(shot))
        except Exception:
            return False

    async def generate_with_images(self, *, images, response_schema, user_prompt=None, description=None, **kw):
        if not seen_puzzle:
            # tells the Node server a puzzle is on screen: from now on a
            # passed reply is this solver's pass, not Craigslist passing by itself
            seen_puzzle.append(True)
            print(json.dumps({"event": "puzzle"}), flush=True)
        prompt, rtype = payload()
        if not prompt:
            prompt = await dom_prompt()
        if response_schema is ChallengeRouterResult:
            # What the screenshot shows decides: draggable pieces carry a "Move"
            # label. The payload's type and the prompt can belong to the
            # previous challenge (seen 2026-12-01: drag puzzles with prompts like
            # "Place the correct animal icon ..." were answered as click puzzles,
            # and a click puzzle under an old "Drag ..." prompt as a drag).
            drag = shows_drag(Path(images[0])) or "drag" in rtype
            kind = ChallengeTypeEnum.IMAGE_DRAG_SINGLE if drag else ChallengeTypeEnum.IMAGE_LABEL_MULTI_SELECT
            return ChallengeRouterResult(challenge_prompt=prompt, challenge_type=kind)
        shot = Path(images[0])
        if response_schema is ImageDragDropChallenge:
            return await drag_answer(shot, prompt)
        if response_schema is ImageAreaSelectChallenge and shows_drag(shot):
            # a drag puzzle handed over as a click puzzle (the payload said
            # area select): make the drag here and click nothing
            for path in await drag_paths(shot, prompt):
                await agent.robotic_arm._perform_drag_drop(path)
            return ImageAreaSelectChallenge(challenge_prompt=prompt, points=[])
        await wait_for_objects(shot, prompt, "image_label_binary" if response_schema is ImageBinaryChallenge else "image_label_area_select")
        if response_schema is ImageBinaryChallenge:
            ch, pick = solver.solve(shot, prompt, "image_label_binary")
            coords = [{"box_2d": [i // 3, i % 3]} for i in pick] or [{"box_2d": [0, 0]}]
            return ImageBinaryChallenge(challenge_prompt=prompt, coordinates=coords)
        if response_schema is ImageAreaSelectChallenge:
            ch, pick = solver.solve(shot, prompt, "image_label_area_select")
            # hcaptcha-challenger clicks these as page coordinates
            frame = await agent.robotic_arm.get_challenge_frame_locator()
            bbox = await frame.locator("//div[@class='challenge-view']").bounding_box() if frame else None
            pts = []
            if bbox:
                sx = bbox["width"] / ch.view.width
                sy = bbox["height"] / ch.view.height
                for i in pick:
                    cx, cy = ch.objects[i].center
                    pts.append({"x": int(bbox["x"] + cx * sx), "y": int(bbox["y"] + cy * sy)})
            return ImageAreaSelectChallenge(challenge_prompt=prompt, points=pts)
        raise ValueError(f"local solver: unsupported schema {response_schema.__name__}")

    gemini.GeminiProvider.generate_with_images = generate_with_images
