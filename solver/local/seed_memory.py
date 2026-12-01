"""Fill the grid memory (memory.py) from past rounds.

Reads rounds.jsonl in the log folder and, for every grid round that Qwen
answered and whose screenshot is still on disk, stores the tiles' SigLIP
vectors with Qwen's picks. Run once where the solver runs, before the first
start with grid memory:

    solver/.venv/bin/python solver/local/seed_memory.py --log-dir data/solver-cache/local

It does nothing when the memory file already exists (use --force to add the
rounds again).
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from PIL import Image

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

import challenge as C  # noqa: E402
import eyes  # noqa: E402
import memory  # noqa: E402

NOT_QWEN = ("fallback without", "grid memory", "error:", "block reader", "no objects")


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--log-dir", default=str(HERE.parents[1] / "data" / "solver-cache" / "local"))
    ap.add_argument("--force", action="store_true")
    args = ap.parse_args()
    log_dir = Path(args.log_dir)

    rounds = []
    for line in (log_dir / "rounds.jsonl").read_text().splitlines():
        try:
            r = json.loads(line)
        except ValueError:
            continue
        if (r.get("kind") == "grid" and r.get("eye") == "siglip" and len(r.get("objects") or []) == 9
                and r.get("pick") and not str(r.get("reason", "")).startswith(NOT_QWEN)
                and Path(r["image"]).exists()):
            rounds.append(r)

    eye = eyes.SigLIPEye()
    mem = memory.GridMemory(log_dir, eye.model_id)
    if mem.file.exists() and not args.force:
        print(f"{mem.file} exists; nothing done (use --force to add again)")
        return
    for n, r in enumerate(rounds, 1):
        img = Image.open(r["image"]).convert("RGB")
        emb = eye.embed([img.crop(tuple(b)) for b in r["objects"]])
        mem.learn(C.clean_prompt(r["prompt"]), emb, r["pick"])
        if n % 50 == 0:
            print(f"{n}/{len(rounds)} rounds", flush=True)
    sizes = {k: len(v) for k, v in mem.labels.items()}
    print(f"stored {sum(sizes.values())} tiles from {len(rounds)} rounds in {mem.file}")
    for k, v in sorted(sizes.items(), key=lambda x: -x[1]):
        print(f"  {v:5d}  {k}")


if __name__ == "__main__":
    main()
