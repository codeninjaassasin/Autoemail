"""Grid memory: answer 3x3 grid puzzles from tiles seen before.

hCaptcha repeats a few grid prompts with the same small set of pictures. On
the server (2026-11-30 to 12-01) 743 grid rounds used 15 prompts, and three
of them made up 92% ("things that light up when you press a button": lamps
among jeans, mops and scarves; "animals with gills": sharks and fish among
rubber ducks, otters, penguins, frogs, lizards and crocodiles). Asking Qwen
for every round took a median 29 s; a third of the rounds ran out of the 45 s
round limit and fell back to a guess.

So every tile Qwen has judged is kept: its SigLIP picture vector and whether
Qwen picked it, per prompt. A new tile is judged by the weighted vote of its
K closest stored tiles. A tile is "sure" when it has enough close neighbours
and their vote is clear, and "new" when nothing stored looks like it.

Checked offline on those 743 rounds, in time order with only earlier rounds
in memory, against tiles whose right answer is clear (sorted by eye):
- rounds where every tile was sure: 345, one with a wrong tile (99.7% right);
- the other rounds, answered by the vote anyway: 291 of 321 right (91%);
- Qwen's own answers: 343 of 415 right (83%). On rounds both answered,
  memory got 148 of 162 right, Qwen 121, and memory with Qwen deciding only
  the unsure tiles 128.
67 of the last 100 rounds had every tile sure.

So the solver (solve.py) answers from memory once a prompt has enough stored
tiles, unless a tile is new; then Qwen is asked and its answer stored. After
a memory answer with unsure tiles, Qwen is asked in the background so the
memory keeps learning without holding up the round.

The vectors depend on the SigLIP model, so each model has its own file.
"""

from __future__ import annotations

import base64
import json
import re
import threading
from pathlib import Path

import numpy as np

K = 11  # neighbours that vote
CLOSE = 0.80  # cosine similarity of a close neighbour
MIN_CLOSE = 4  # close neighbours a tile needs before memory is sure of it
SURE = 0.7  # a vote at or above this (or at or below 1 - this) is sure
NEW = 0.70  # a tile whose closest stored tile is below this is new
MIN_TILES = 45  # stored tiles (5 rounds) before memory guesses at all
TRUST_TILES = 90  # stored tiles (10 rounds) before an unsure guess is used without Qwen
MAX_TILES = 3000  # newest tiles kept per prompt


def key(prompt: str) -> str:
    return re.sub(r"\s+", " ", prompt).strip().lower()


class Guess:
    def __init__(self, pick: list[int], unsure: list[int], new: list[int], stored: int):
        self.pick, self.unsure, self.new, self.stored = pick, unsure, new, stored
        self.sure = not unsure and bool(pick)
        # good enough to answer without Qwen
        self.usable = bool(pick) and not new and (self.sure or stored >= TRUST_TILES)
        self.why = f"{stored} stored tiles; " + (
            f"new tiles {new}" if new else f"unsure about tiles {unsure}" if unsure else "every tile matched" if pick else "no tile picked")


class GridMemory:
    def __init__(self, folder: Path, model_id: str):
        slug = re.sub(r"[^a-z0-9]+", "-", model_id.lower()).strip("-")
        self.file = folder / f"grid-memory-{slug}.jsonl"
        self.lock = threading.Lock()
        self.vecs: dict[str, list[np.ndarray]] = {}
        self.labels: dict[str, list[int]] = {}
        self._load()

    def _load(self) -> None:
        try:
            lines = self.file.read_text().splitlines()
        except OSError:
            return
        for line in lines:
            try:
                rec = json.loads(line)
                vec = np.frombuffer(base64.b64decode(rec["e"]), dtype=np.float16).astype(np.float32)
            except (ValueError, KeyError, TypeError):
                continue
            self._add(rec["p"], vec, int(rec["y"]))
        kept = sum(len(v) for v in self.labels.values())
        if len(lines) > 2 * kept:  # drop the tiles past MAX_TILES from the file too
            self._rewrite()

    def _rewrite(self) -> None:
        tmp = self.file.with_suffix(".tmp")
        try:
            with open(tmp, "w") as f:
                for k, vecs in self.vecs.items():
                    for vec, y in zip(vecs, self.labels[k]):
                        f.write(self._line(k, vec, y) + "\n")
            tmp.replace(self.file)
        except OSError:
            pass

    @staticmethod
    def _line(k: str, vec: np.ndarray, y: int) -> str:
        return json.dumps({"p": k, "y": y, "e": base64.b64encode(vec.astype(np.float16).tobytes()).decode()})

    def _add(self, k: str, vec: np.ndarray, y: int) -> None:
        v, lab = self.vecs.setdefault(k, []), self.labels.setdefault(k, [])
        v.append(vec)
        lab.append(y)
        if len(v) > MAX_TILES:
            del v[: len(v) - MAX_TILES], lab[: len(lab) - MAX_TILES]

    def size(self, prompt: str) -> int:
        return len(self.labels.get(key(prompt), []))

    def learn(self, prompt: str, emb: np.ndarray, pick: list[int]) -> None:
        """Store one round's tiles with Qwen's answer."""
        k = key(prompt)
        chosen = set(pick)
        lines = []
        with self.lock:
            for i, vec in enumerate(np.asarray(emb, dtype=np.float32)):
                y = int(i in chosen)
                self._add(k, vec, y)
                lines.append(self._line(k, vec, y))
            try:
                self.file.parent.mkdir(parents=True, exist_ok=True)
                with open(self.file, "a") as f:
                    f.write("\n".join(lines) + "\n")
            except OSError:
                pass

    def guess(self, prompt: str, emb: np.ndarray) -> Guess | None:
        """The memory's answer for one round, or None when it has too few tiles."""
        k = key(prompt)
        with self.lock:
            if len(self.labels.get(k, [])) < MIN_TILES:
                return None
            X = np.stack(self.vecs[k])
            L = np.array(self.labels[k], dtype=np.float32)
        pick, unsure, new = [], [], []
        for i, vec in enumerate(np.asarray(emb, dtype=np.float32)):
            sim = X @ vec
            top = np.argsort(-sim)[:K]
            w = np.clip(sim[top], 1e-3, None)
            vote = float((L[top] * w).sum() / w.sum())
            if vote >= 0.5:
                pick.append(i)
            if int((sim[top] >= CLOSE).sum()) < MIN_CLOSE or 1 - SURE < vote < SURE:
                unsure.append(i)
            if sim[top[0]] < NEW:
                new.append(i)
        return Guess(pick, unsure, new, len(L))
