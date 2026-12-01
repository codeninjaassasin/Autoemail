"""The "brain": a Qwen model on the LLM gateway (LLM_GATEWAY_* in .env, an
OpenAI-compatible /v1 API) that reads the challenge prompt and an eye's
report, and picks which objects to click.

Two text-only calls go through `_chat()`:
- words_for(prompt): object names that may appear in this kind of challenge,
  matching or not, so SigLIP has the right words to name things with;
- decide(...): the object numbers to click, from the eye's report.

`look_and_decide()` sends the numbered screenshot itself; it only works when
the gateway's model can read images (qwen3:14b cannot).
"""

from __future__ import annotations

import base64
import io
import json
import os
import time
import re
import urllib.error
import urllib.request
from pathlib import Path

from PIL import Image


def _load_env() -> None:
    """Fill missing LLM_GATEWAY_* from the repo's .env (the solver is started
    without the server's environment when run on its own, e.g. bench.py)."""
    env = Path(__file__).resolve().parents[2] / ".env"
    if not env.exists():
        return
    for line in env.read_text().splitlines():
        m = re.match(r"\s*(LLM_GATEWAY_[A-Z0-9_]+)\s*=\s*(.*)\s*$", line)
        if m and not os.environ.get(m.group(1)):
            os.environ[m.group(1)] = m.group(2).strip().strip('"').strip("'")


_load_env()
URLS = [u.rstrip("/") for u in (os.environ.get("LLM_GATEWAY_URL"), os.environ.get("LLM_GATEWAY_URL_V6")) if u]
TOKEN = os.environ.get("LLM_GATEWAY_TOKEN", "")
MODEL = os.environ.get("LLM_GATEWAY_MODEL", "qwen3:14b")

RULES = """You solve image puzzles (hCaptcha). You get the puzzle's instruction and a report
from a vision tool about numbered objects. Pick the object numbers that answer the
instruction. Rules:
- "Click the THREE matching shapes": pick exactly the 3 objects that are the same shape.
- "same ... as the example": compare with the example picture.
- grid puzzles ("Select every item ...", "Tap everything ..."): pick every object that fits,
  usually 2 to 4 of the 9.
- otherwise pick every object that fits the instruction, at least one.
- Treat odd spellings in the instruction as normal words.
- Keep the reason short: one sentence, under 20 words."""


# Gateway health, shared by every solver process (each solve is a new one).
# The gateway's /models answers at once even when its model is stuck, so the
# only real check is a chat call. After DOWN_AFTER failed calls in a row the
# gateway is skipped for DOWN_S seconds and the solver answers from the eye
# alone; that keeps a dead gateway from eating 150 s of every round (seen
# 2026-11-28: 301 solves overnight, none reached a puzzle because startup
# waited on the gateway). One slow reply is not an outage: on 2026-11-29 every
# failure was a busy gateway answering after 90 s, and skipping it for 5 min
# after each one turned 157 slow calls into 3,500 unasked ones.
#
# On 2026-11-30/12-01 (server, 2 solver slots) the gateway was "unreachable"
# in 703 rounds. About half were calls cut by the round's 45 s limit: the
# IPv4 address timed out, then the IPv6 one was refused, and the refusal was
# reported, so a busy gateway counted as down. The rest failed within 1-2 s;
# one short retry rides out such blips. Three failures in a row (not two)
# mark it down, for 30 s (not 60), so a blip shared by two solves does not
# switch the brain off for everyone.
STATE = Path(__file__).resolve().parents[2] / "data" / "solver-cache" / "local" / "gateway-state.json"
DOWN_S = 30
DOWN_AFTER = 3
RETRY_WAIT_S = 2  # pause before retrying a call that failed fast
CALL_TIMEOUT = 90  # a healthy call takes 20-50 s; the gateway cuts calls at about 120 s


class GatewayDown(RuntimeError):
    pass


def _state() -> dict:
    try:
        return json.loads(STATE.read_text())
    except (OSError, ValueError):
        return {}


def _mark(ok: bool, why: str = "") -> None:
    s, now = _state(), time.time()
    if ok:
        s.update(up_at=now, down_until=0, fails=0, why="")
    else:
        s.update(fails=s.get("fails", 0) + 1, miss_at=now, why=why[:200])
        if s["fails"] >= DOWN_AFTER:
            s.update(down_at=now, down_until=now + DOWN_S)
    try:
        STATE.parent.mkdir(parents=True, exist_ok=True)
        tmp = STATE.with_suffix(f".{os.getpid()}.tmp")
        tmp.write_text(json.dumps(s))
        tmp.replace(STATE)
    except OSError:
        pass


def down_reason() -> str:
    """Why the gateway is being skipped right now ('' when it is not)."""
    s = _state()
    left = s.get("down_until", 0) - time.time()
    return f"gateway skipped for {int(left)} s more after: {s.get('why', '')}" if left > 0 else ""


_probe = None


def probe_in_background() -> None:
    """Check the gateway with one tiny call on a background thread, so the
    solver's startup never waits for it. Skipped when its state is recent."""
    import threading

    global _probe
    if down_reason() or time.time() - _state().get("up_at", 0) < DOWN_S:
        return

    def run():
        try:
            _chat([{"role": "user", "content": "Say ok."}], {"required": ["ok"]}, timeout=60)
        except Exception:
            pass

    _probe = threading.Thread(target=run, daemon=True)
    _probe.start()


def wait_probe(limit: float = 60) -> None:
    """Let a running startup check finish before the first real call."""
    if _probe is not None and _probe.is_alive():
        _probe.join(limit)


def _chat(messages: list[dict], schema: dict, timeout: float = CALL_TIMEOUT) -> tuple[dict, float]:
    """_chat_once, skipped while the gateway is marked down; every outcome
    updates the shared gateway state."""
    why = down_reason()
    if why:
        raise GatewayDown(why)
    t = time.time()
    try:
        try:
            out = _chat_once(messages, schema, timeout)
        except Exception as err:
            # failed at once (connection refused or reset): retry once after a short pause
            spent = time.time() - t
            if _is_timeout(err) or isinstance(err, urllib.error.HTTPError) or spent > 5 or timeout - spent < RETRY_WAIT_S + 10:
                raise
            time.sleep(RETRY_WAIT_S)
            out = _chat_once(messages, schema, timeout - (time.time() - t))
    except Exception as err:
        # a call cut short by the round's own time limit says nothing about the gateway
        if not (timeout < CALL_TIMEOUT and _is_timeout(err)):
            _mark(False, f"{type(err).__name__}: {err}")
        raise
    _mark(True)
    return out


def _is_timeout(err: Exception) -> bool:
    text = str(err).lower()
    return isinstance(err, TimeoutError) or "timed out" in text or "(28)" in text


def _chat_once(messages: list[dict], schema: dict, timeout: float) -> tuple[dict, float]:
    """One chat call to the gateway; returns the reply's JSON object and the seconds taken.

    The reply format is asked for in words and the first JSON object is read
    out of the reply, so this works whether or not the gateway supports
    structured output. "/no_think" turns off Qwen3's thinking: a short answer
    is all we need, and thinking costs many seconds."""
    if not URLS:
        raise RuntimeError("Set LLM_GATEWAY_URL in .env (the brain runs on the LLM gateway).")
    keys = ", ".join(f'"{k}"' for k in schema.get("required", []))
    messages = [dict(m) for m in messages]
    messages[-1]["content"] = _with_text(messages[-1]["content"], f"\n\nReply with only one JSON object with the keys {keys}. No other text. /no_think")
    body = json.dumps({"model": MODEL, "messages": messages, "temperature": 0, "stream": False}).encode()
    headers = {"content-type": "application/json"}
    if TOKEN:
        headers["authorization"] = f"Bearer {TOKEN}"
    t = time.time()
    errors: list[str] = []
    for url in URLS:  # IPv4 address first, then the IPv6 one
        try:
            try:
                req = urllib.request.Request(f"{url}/chat/completions", data=body, headers=headers)
                with urllib.request.urlopen(req, timeout=timeout) as r:
                    out = json.loads(r.read())
            except urllib.error.URLError as err:
                if getattr(err.reason, "errno", None) != 65:  # EHOSTUNREACH
                    raise
                out = _post_with_curl(f"{url}/chat/completions", body, headers, timeout)
            text = out["choices"][0]["message"]["content"] or ""
            text = re.sub(r"<think>.*?</think>", "", text, flags=re.S)  # in case thinking stays on
            return _first_json(text), time.time() - t
        except urllib.error.HTTPError:
            raise  # the gateway answered: an error here is not a network problem
        except (urllib.error.URLError, OSError) as err:
            if _is_timeout(err):
                # the gateway took the call but is slow; the time is used up,
                # so trying the other address would only hide the real cause
                raise TimeoutError(f"LLM gateway timed out after {time.time() - t:.0f} s at {url}") from err
            errors.append(f"{url}: {getattr(err, 'reason', err)}")
    raise RuntimeError(f"LLM gateway unreachable: {'; '.join(errors)}")


def _post_with_curl(url: str, body: bytes, headers: dict, timeout: float) -> dict:
    """POST through /usr/bin/curl.

    macOS Local Network privacy lets Apple's own tools (curl, nc) reach the
    LAN but answers "No route to host" to Python and Node, even when the
    terminal app is allowed (seen 2026-11-27). The token and body go through
    a private temp file, not the command line."""
    import subprocess
    import tempfile

    with tempfile.TemporaryDirectory() as d:
        data, cfg = Path(d, "body.json"), Path(d, "curl.cfg")
        data.write_bytes(body)
        lines = [f'header = "{k}: {v}"' for k, v in headers.items()]
        lines += [f'url = "{url}"', f'data-binary = "@{data}"', "silent", "show-error", "fail-with-body"]
        cfg.write_text("\n".join(lines) + "\n")
        cfg.chmod(0o600)
        r = subprocess.run(["/usr/bin/curl", "-K", str(cfg), "-m", str(max(1, int(timeout)))], capture_output=True, timeout=timeout + 10)
    if r.returncode != 0:
        raise RuntimeError(f"curl to the LLM gateway failed ({r.returncode}): {(r.stdout or r.stderr)[:200]!r}")
    return json.loads(r.stdout)


def _with_text(content, extra: str):
    """Append text to a message body (a plain string or a list of parts)."""
    if isinstance(content, str):
        return content + extra
    return content + [{"type": "text", "text": extra}]


def _first_json(text: str) -> dict:
    start = text.find("{")
    while start != -1:
        depth = 0
        for i in range(start, len(text)):
            depth += {"{": 1, "}": -1}.get(text[i], 0)
            if depth == 0:
                try:
                    return json.loads(text[start: i + 1])
                except json.JSONDecodeError:
                    break
        start = text.find("{", start + 1)
    return {}


WORDS_SCHEMA = {"type": "object", "properties": {"words": {"type": "array", "items": {"type": "string"}}}, "required": ["words"]}
PICK_SCHEMA = {
    "type": "object",
    "properties": {"reason": {"type": "string"}, "pick": {"type": "array", "items": {"type": "integer"}}},
    "required": ["reason", "pick"],
}


def words_for(prompt: str, timeout: float = CALL_TIMEOUT) -> tuple[list[str], float]:
    msg = (
        f'An image puzzle says: "{prompt}".\n'
        "List 25 short object names (1 to 3 words each) that are likely to be drawn in it: "
        "things that answer the instruction and common look-alike distractors."
    )
    res, s = _chat([{"role": "user", "content": msg}], WORDS_SCHEMA, timeout)
    return [w for w in res.get("words", []) if isinstance(w, str)][:40], s


def decide(prompt: str, kind: str, n: int, report: str, timeout: float = CALL_TIMEOUT) -> tuple[list[int], str, float]:
    layout = "a 3x3 grid of tiles" if kind == "grid" else "one picture with objects scattered on it"
    msg = f'Instruction: "{prompt}"\nThe puzzle is {layout}; {n} objects, numbered 0 to {n - 1}.\n\nVision report:\n{report}'
    res, s = _chat([{"role": "system", "content": RULES}, {"role": "user", "content": msg}], PICK_SCHEMA, timeout)
    pick = sorted({int(i) for i in res.get("pick", []) if 0 <= int(i) < n})
    return pick, str(res.get("reason", ""))[:300], s


def look_and_decide(prompt: str, kind: str, n: int, numbered: Image.Image) -> tuple[list[int], str, float]:
    buf = io.BytesIO()
    numbered.save(buf, format="PNG")
    layout = "a 3x3 grid of tiles" if kind == "grid" else "one picture with objects scattered on it"
    msg = (
        f'Instruction: "{prompt}"\nThe puzzle is {layout}. Each object has a red box with its number '
        f"(0 to {n - 1}). Pick the numbers that answer the instruction."
    )
    image = {"type": "image_url", "image_url": {"url": "data:image/png;base64," + base64.b64encode(buf.getvalue()).decode()}}
    res, s = _chat(
        [{"role": "system", "content": RULES.replace("a report\nfrom a vision tool about numbered objects", "a screenshot with numbered objects")},
         {"role": "user", "content": [{"type": "text", "text": msg}, image]}],
        PICK_SCHEMA,
    )
    pick = sorted({int(i) for i in res.get("pick", []) if 0 <= int(i) < n})
    return pick, str(res.get("reason", ""))[:300], s
