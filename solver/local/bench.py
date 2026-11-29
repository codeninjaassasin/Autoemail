"""Offline benchmark: score each solver on the hand-labelled saved rounds.

Contenders (pick with --arms):
  siglip   SigLIP eye + Qwen brain
  dinov2   DINOv2 eye + Qwen brain
  qwen-vl  the Qwen model looks at the numbered screenshot itself
  gemini   gemini-3.5-flash-lite looks at the same numbered screenshot (baseline;
           uses GEMINI_API_KEY and counts against its quota)
  blocks   block-shape reader (blocks.py: DINOv2 patch masks, cube-grid
           reading, exact layout match); only "matching shapes" rounds

A round counts as solved when the picked objects are exactly the labelled
targets. Labels: bench/labels.json (rotated 3D shapes are marked "low"
confidence). Run from the repo root:

  solver/.venv/bin/python solver/local/bench.py --arms siglip,dinov2,qwen-vl
"""

from __future__ import annotations

import argparse
import json
import os
import statistics
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

import brain  # noqa: E402
import challenge as C  # noqa: E402

ROOT = HERE.parent.parent
LABELS = HERE / "bench" / "labels.json"
WORDS_CACHE = HERE / "bench" / "words-cache.json"


def category(prompt: str) -> str:
    p = prompt.lower()
    if "matching shapes" in p:
        return "shapes"
    if "wheels" in p:
        return "vehicle"
    if "shoebox" in p:
        return "shoebox"
    if "underground" in p:
        return "food"
    return "other"


def gemini_pick(prompt: str, kind: str, n: int, numbered) -> tuple[list[int], str, float]:
    import io

    from google import genai
    from google.genai import types

    client = genai.Client(api_key=os.environ["GEMINI_API_KEY"])
    buf = io.BytesIO()
    numbered.save(buf, format="PNG")
    layout = "a 3x3 grid of tiles" if kind == "grid" else "one picture with objects scattered on it"
    text = (f'Instruction: "{prompt}"\nThe puzzle is {layout}. Each object has a red box with its number '
            f"(0 to {n - 1}). Pick the numbers that answer the instruction.")
    t = time.time()
    r = client.models.generate_content(
        model="gemini-3.5-flash-lite",
        contents=[types.Part.from_bytes(data=buf.getvalue(), mime_type="image/png"), text],
        config=types.GenerateContentConfig(system_instruction=brain.RULES, response_mime_type="application/json",
                                           response_schema=brain.PICK_SCHEMA),
    )
    res = json.loads(r.text)
    return sorted({int(i) for i in res.get("pick", []) if 0 <= int(i) < n}), str(res.get("reason", ""))[:300], time.time() - t


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--arms", default="siglip,dinov2,qwen-vl")
    ap.add_argument("--cache", default=str(ROOT / "data" / "solver-cache"))
    ap.add_argument("--out", default=str(HERE / "bench" / "results.json"))
    args = ap.parse_args()
    arms = args.arms.split(",")

    labels = json.loads(LABELS.read_text())
    rounds = {r.round_id: r for r in C.saved_rounds(Path(args.cache)) if r.round_id in labels}
    for rid, lab in labels.items():
        got = [list(map(int, o.box)) for o in rounds[rid].objects]
        if got != lab["all_boxes"]:
            sys.exit(f"Segmentation of {rid} changed since labelling; relabel before benchmarking.")

    eyes = {}
    if "siglip" in arms:
        from eyes import SigLIPEye
        eyes["siglip"] = SigLIPEye()
    if "dinov2" in arms or "blocks" in arms:
        from eyes import DinoEye
        eyes["dinov2"] = DinoEye()
    if "blocks" in arms:
        import blocks

    words_cache = json.loads(WORDS_CACHE.read_text()) if WORDS_CACHE.exists() else {}
    results = []
    for rid, lab in labels.items():
        ch = rounds[rid]
        n = len(ch.objects)
        target = sorted(lab["targets"])
        numbered = C.draw(ch)
        for arm in arms:
            rec = {"round": rid, "arm": arm, "category": category(ch.prompt), "conf": lab["conf"], "target": target}
            t0 = time.time()
            if arm == "blocks" and rec["category"] != "shapes":
                continue
            try:
                if arm == "blocks":
                    pick, keys, _, exact = blocks.three_by_grid(ch, eyes["dinov2"])
                    reason = f"cube layouts {keys} ({'exact' if exact else 'nearest'})"
                    rec.update(pick=pick, reason=reason, solved=pick == target,
                               hits=len(set(pick) & set(target)), wrong=len(set(pick) - set(target)))
                elif arm in eyes and arm in ("siglip", "dinov2"):
                    extra, wsec = [], 0.0
                    if arm == "siglip":
                        if ch.prompt not in words_cache:
                            words_cache[ch.prompt] = brain.words_for(ch.prompt)[0]
                            WORDS_CACHE.write_text(json.dumps(words_cache, indent=1))
                        extra = words_cache[ch.prompt]
                    rep = eyes[arm].look(ch, extra)
                    pick, reason, bsec = brain.decide(ch.prompt, ch.kind, n, rep.text)
                    rec.update(eye_s=round(rep.seconds, 2), brain_s=round(bsec, 2), report=rep.text)
                elif arm == "qwen-vl":
                    pick, reason, bsec = brain.look_and_decide(ch.prompt, ch.kind, n, numbered)
                    rec.update(brain_s=round(bsec, 2))
                elif arm == "gemini":
                    pick, reason, bsec = gemini_pick(ch.prompt, ch.kind, n, numbered)
                    rec.update(brain_s=round(bsec, 2))
                else:
                    raise ValueError(f"unknown arm {arm}")
                if arm != "blocks":
                    rec.update(pick=pick, reason=reason, solved=pick == target,
                               hits=len(set(pick) & set(target)), wrong=len(set(pick) - set(target)))
            except Exception as err:  # keep going; an error counts as unsolved
                rec.update(pick=None, solved=False, error=f"{type(err).__name__}: {err}"[:200])
            rec["seconds"] = round(time.time() - t0, 2)
            results.append(rec)
            mark = "OK " if rec["solved"] else "-- "
            print(f"{mark}{arm:8s} {rec['category']:8s} {rid} pick={rec.get('pick')} target={target} {rec['seconds']}s {rec.get('error', '')}", flush=True)

    Path(args.out).write_text(json.dumps(results, indent=1))
    summarize(results, arms)


def summarize(results: list[dict], arms: list[str]) -> None:
    cats = ["food", "vehicle", "shoebox", "shapes"]
    head = "| contender | all | " + " | ".join(cats) + " | sure labels only | median s/round |"
    print("\n" + head + "\n|" + "---|" * (len(cats) + 4))
    for arm in arms:
        rs = [r for r in results if r["arm"] == arm]

        def rate(sel):
            sel = list(sel)
            return f"{sum(r['solved'] for r in sel)}/{len(sel)}" if sel else "-"

        med = statistics.median(r["seconds"] for r in rs) if rs else 0
        cells = [rate(r for r in rs if r["category"] == c) for c in cats]
        print(f"| {arm} | {rate(rs)} | " + " | ".join(cells) + f" | {rate(r for r in rs if r['conf'] == 'high')} | {med:.1f} |")


if __name__ == "__main__":
    main()
