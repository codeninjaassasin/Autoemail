"""The two "eyes": they look at the cut-out objects and report to the brain.

- SigLIPEye matches pictures to words, so it can name each object (from a
  word list) and also say which objects look alike.
- DinoEye only measures how alike pictures look (DINOv2 has no text side),
  so it reports look-alike groups and closeness to the example picture.

Each eye returns plain text for the brain plus the raw numbers for logs.
"""

from __future__ import annotations

import time
from dataclasses import dataclass

import numpy as np
import torch
from PIL import Image
from sklearn.cluster import AgglomerativeClustering

from challenge import Challenge

DEVICE = "mps" if torch.backends.mps.is_available() else "cpu"
# Half precision only on the Mac GPU: on a CPU float16 runs about 3x slower
# than float32 (SigLIP on 9 tiles, measured 2026-11-30: 97 s against 32 s).
DTYPE = torch.float16 if DEVICE == "mps" else torch.float32
# SigLIP size: the large model on the Mac GPU; on a CPU the base model. On the
# Linux server (8 CPUs shared with the scrape browsers) the large model took
# 24-26 s for 10 tiles, leaving Qwen no time inside the 45 s round limit, so
# picture puzzles fell back to the eye alone; the base model takes 1.4 s.
# Its word labels match the large model's top word 66% of the time (top 3:
# 84%), and most differences are near-synonyms (pickup truck / car).
SIGLIP_MODEL = "google/siglip-so400m-patch14-384" if DEVICE == "mps" else "google/siglip-base-patch16-224"

# Common things hCaptcha draws. The brain adds words for each prompt.
VOCAB = sorted(set(
    [w for line in """apple|banana|orange|grapes|strawberry|watermelon|pineapple|pear|peach|cherry|lemon|tomato|potato|potatoes|carrot|onion|garlic|ginger|radish|beetroot|sweet potato|turnip|corn|corn on the cob|broccoli|cabbage|lettuce|mushroom|peanut|cucumber|pumpkin|eggplant|pepper|bread|cake|pizza|burger|sandwich|egg|cheese|rice|noodles|fish|meat|chicken|cookie|donut|ice cream|cup of coffee|bottle|glass|plate|bowl|spoon|fork|knife
car|sports car|sedan|pickup truck|monster truck|bus|van|motorcycle|scooter|bicycle|tricycle|skateboard|boat|rowboat|canoe|sailboat|ship|airplane|helicopter|train|tractor|tank|rocket|wheelchair
chair|office chair|armchair|sofa|bed|table|desk|lamp|bookshelf|wardrobe|cabinet|door|window|clock|mirror|refrigerator|microwave|oven|washing machine|dishwasher|toaster|kettle|blender|television|computer|laptop|keyboard|computer mouse|phone|smartphone|tablet|camera|headphones|earbuds|speaker|remote control
watch|ring|necklace|sunglasses|hat|shoe|sneaker|boot|shirt|dress|jacket|backpack|handbag|suitcase|wallet|umbrella|key|book|pen|pencil|scissors|envelope|box|shoebox|ball|football|basketball|tennis ball|guitar|piano|violin|drum
dog|cat|horse|cow|pig|sheep|goat|duck|bird|parrot|owl|eagle|shark|whale|dolphin|turtle|frog|snake|lizard|elephant|giraffe|lion|tiger|bear|monkey|rabbit|butterfly|bee|spider|tree|leaf|flower|cactus|mountain|house|building|bridge|tent
cube|toy blocks|puzzle piece|3d shape made of cubes""".split("\n") for w in line.split("|")]
))


@dataclass
class Report:
    text: str  # what the brain reads
    seconds: float
    raw: dict


def _cluster(emb: np.ndarray, threshold: float) -> list[list[int]]:
    if len(emb) < 2:
        return [[0]] if len(emb) else []
    cl = AgglomerativeClustering(n_clusters=None, metric="cosine", linkage="average", distance_threshold=threshold)
    lab = cl.fit_predict(emb)
    groups: dict[int, list[int]] = {}
    for i, g in enumerate(lab):
        groups.setdefault(int(g), []).append(i)
    return sorted(groups.values(), key=lambda g: (-len(g), g))


def _similarity_lines(emb: np.ndarray, ex: np.ndarray | None, threshold: float) -> list[str]:
    sim = emb @ emb.T
    lines = []
    groups = _cluster(emb, threshold)
    lines.append("Look-alike groups (objects that look the same kind): " + "; ".join("{" + ", ".join(map(str, g)) + "}" for g in groups))
    for i in range(len(emb)):
        order = [j for j in np.argsort(-sim[i]) if j != i][:2]
        lines.append(f"Object {i} looks most like: " + ", ".join(f"{j} ({sim[i, j]:.2f})" for j in order))
    if ex is not None:
        s = emb @ ex
        order = np.argsort(-s)
        lines.append("Closeness to the example picture: " + ", ".join(f"{j} ({s[j]:.2f})" for j in order))
    return lines


def _vec(out):
    """transformers 5 returns an output object here; older versions a tensor."""
    return out if torch.is_tensor(out) else out.pooler_output


class DinoEye:
    name = "dinov2"

    def __init__(self, model_id: str = "facebook/dinov2-base"):
        from transformers import AutoImageProcessor, AutoModel

        self.proc = AutoImageProcessor.from_pretrained(model_id)
        self.model = AutoModel.from_pretrained(model_id).to(DEVICE).eval()

    @torch.no_grad()
    def embed(self, images: list[Image.Image]) -> np.ndarray:
        inp = self.proc(images=images, return_tensors="pt").to(DEVICE)
        out = self.model(**inp).last_hidden_state
        # CLS token plus mean of patch tokens: a common, robust image vector.
        v = torch.cat([out[:, 0], out[:, 1:].mean(1)], dim=1)
        return torch.nn.functional.normalize(v, dim=-1).float().cpu().numpy()

    def look(self, ch: Challenge, extra_words: list[str] | None = None) -> Report:
        t = time.time()
        emb = self.embed([o.crop for o in ch.objects])
        ex = self.embed([ch.example])[0] if ch.example is not None else None
        lines = [f"{len(ch.objects)} objects, numbered 0 to {len(ch.objects) - 1}. This eye cannot name objects; it only measures how alike they look."]
        lines += _similarity_lines(emb, ex, threshold=0.35)
        return Report("\n".join(lines), time.time() - t, {"emb_dim": int(emb.shape[1])})


class SigLIPEye:
    name = "siglip"

    def __init__(self, model_id: str = SIGLIP_MODEL):
        from transformers import AutoModel, AutoProcessor

        self.model_id = model_id
        self.proc = AutoProcessor.from_pretrained(model_id)
        self.model = AutoModel.from_pretrained(model_id, dtype=DTYPE).to(DEVICE).eval()
        self._text_cache: dict[str, np.ndarray] = {}

    @torch.no_grad()
    def embed(self, images: list[Image.Image]) -> np.ndarray:
        inp = self.proc(images=images, return_tensors="pt").to(DEVICE)
        v = _vec(self.model.get_image_features(pixel_values=inp["pixel_values"].to(DTYPE)))
        return torch.nn.functional.normalize(v, dim=-1).float().cpu().numpy()

    @torch.no_grad()
    def embed_words(self, words: list[str]) -> np.ndarray:
        todo = [w for w in words if w not in self._text_cache]
        for k in range(0, len(todo), 64):
            batch = todo[k:k + 64]
            inp = self.proc(text=[f"This is a photo of {w}." for w in batch], padding="max_length", return_tensors="pt").to(DEVICE)
            v = _vec(self.model.get_text_features(**inp))
            v = torch.nn.functional.normalize(v, dim=-1).float().cpu().numpy()
            for w, e in zip(batch, v):
                self._text_cache[w] = e
        return np.stack([self._text_cache[w] for w in words])

    def look(self, ch: Challenge, extra_words: list[str] | None = None) -> Report:
        t = time.time()
        words = sorted(set(VOCAB) | {w.lower().strip() for w in (extra_words or []) if w.strip()})
        emb = self.embed([o.crop for o in ch.objects])
        txt = self.embed_words(words)
        scale = float(self.model.logit_scale.exp().item())
        bias = float(self.model.logit_bias.item())
        prob = 1 / (1 + np.exp(-(emb @ txt.T * scale + bias)))
        ex = self.embed([ch.example])[0] if ch.example is not None else None
        lines = [f"{len(ch.objects)} objects, numbered 0 to {len(ch.objects) - 1}. Best word matches (confidence 0 to 1):"]
        names = {}
        for i in range(len(ch.objects)):
            top = np.argsort(-prob[i])[:4]
            names[i] = [(words[j], float(prob[i, j])) for j in top]
            lines.append(f"Object {i}: " + ", ".join(f"{w} ({p:.2f})" for w, p in names[i]))
        if ex is not None:
            p_ex = 1 / (1 + np.exp(-(ex @ txt.T * scale + bias)))
            top = np.argsort(-p_ex)[:4]
            lines.append("Example picture: " + ", ".join(f"{words[j]} ({p_ex[j]:.2f})" for j in top))
        ex_sim = (emb @ ex).tolist() if ex is not None else None
        short = [f"{len(ch.objects)} objects, numbered 0 to {len(ch.objects) - 1}. Best word matches:"]
        short += [f"Object {i}: " + ", ".join(f"{w} ({p:.2f})" for w, p in names[i][:2]) for i in names]
        if ex is not None:
            short.append("Example picture: " + ", ".join(f"{words[j]} ({p_ex[j]:.2f})" for j in np.argsort(-p_ex)[:2]))
            short.append("Closeness to the example picture: " + ", ".join(f"{j} ({ex_sim[j]:.2f})" for j in np.argsort(-np.array(ex_sim))))
        lines += _similarity_lines(emb, ex, threshold=0.25)
        # raw: a shorter report for a retry, and the numbers for the no-brain fallback
        return Report("\n".join(lines), time.time() - t, {"names": names, "short": "\n".join(short), "emb": emb, "ex_sim": ex_sim})

    def phrase_scores(self, emb: np.ndarray, phrase: str) -> np.ndarray:
        """How well each object matches a free text phrase (0 to 1)."""
        txt = self.embed_words([phrase])
        scale = float(self.model.logit_scale.exp())
        bias = float(self.model.logit_bias)
        return (1 / (1 + np.exp(-(emb @ txt.T * scale + bias))))[:, 0]
