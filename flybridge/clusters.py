"""clusters.py -- emotions that grow out of the substrate, not out of a table.

Old design: 28 hand-written prototypes in 4-axis space -> nearest label.
That is an instruction written by a human, which is what we are trying to avoid.

New design
----------
The brain produces a continuous affect vector every step. A growing k-means
("online, never frozen") turns the *visited region* of that space into
clusters. A cluster is an emotion only in the weak sense that it is a
recurrent mode of this individual's affect dynamics.

Labels are learned, not given:
* each cluster keeps a weight vector over the expression vocabulary
  (the 28 keys Neuro already has -- that is only an OUTPUT ALPHABET,
   like a mouth, not a definition of emotion);
* the weights start at zero -> `expression` is null and the client should fall
  back to neutral;
* when a reward arrives while a cluster is active, the expression that was
  actually used gets reinforced (see `reinforce`).

So: the *structure* of emotion is emergent (clusters), and the *word* for it is
learned from what happens after she shows it.
"""
from __future__ import annotations

import json
import time
from pathlib import Path

import numpy as np

from .paths import STATE  # noqa: E402  （受 NEURO_STATE_DIR 管辖，测试可隔离）

MAX_CLUSTERS = 48
NEW_CLUSTER_DIST = 0.45      # in 4-axis units (axes are tanh'd to -1..1)
MOVE_RATE = 0.02             # centroid drift per visit
MAX_EXPR = 64


class AffectClusters:
    def __init__(self):
        self.centroids: list[list[float]] = []
        self.counts: list[int] = []
        self.expr: list[dict] = []          # per cluster: {expression: weight}
        self.last_id = -1
        self.last_dist = 1e9
        self.updates = 0

    # ---- online clustering -------------------------------------------
    def observe(self, axes: dict) -> dict:
        """Feed one affect vector; returns {cluster, distance, confidence, was_new}."""
        x = np.asarray([axes.get(k, 0.0) for k in ("valence", "arousal", "tension", "satiety")],
                       dtype=np.float32)
        self.updates += 1
        was_new = False
        i = 0
        dist = 0.0
        if not self.centroids:
            self._add(x)
            was_new = True
            i = len(self.centroids) - 1
        else:
            C = np.asarray(self.centroids, dtype=np.float32)
            d = np.linalg.norm(C - x[None, :], axis=1)
            i = int(np.argmin(d))
            if d[i] > NEW_CLUSTER_DIST and len(self.centroids) < MAX_CLUSTERS:
                self._add(x)
                was_new = True
                i = len(self.centroids) - 1
                dist = 0.0
            else:
                # move the centroid toward this sample (online mean-ish)
                c = np.asarray(self.centroids[i], dtype=np.float32)
                c = c + MOVE_RATE * (x - c)
                self.centroids[i] = c.astype(float).tolist()
                self.counts[i] += 1
                dist = float(d[i])
        self.last_id = i
        self.last_dist = dist
        conf = float(max(0.0, 1.0 - dist / 1.5))
        return {"cluster": i, "distance": round(dist, 3), "confidence": round(conf, 3),
                "was_new": was_new, "n_clusters": len(self.centroids)}

    def _add(self, x):
        self.centroids.append(np.asarray(x, dtype=float).tolist())
        self.counts.append(1)
        self.expr.append({})

    # ---- learned labels ----------------------------------------------
    def expression(self) -> str | None:
        if self.last_id < 0 or self.last_id >= len(self.expr):
            return None
        w = self.expr[self.last_id]
        if not w:
            return None
        return max(w.items(), key=lambda kv: kv[1])[0]

    def reinforce(self, expression: str | None, reward: float):
        """Called when the client reports what she showed / what happened after."""
        if not expression or self.last_id < 0 or self.last_id >= len(self.expr):
            return
        d = self.expr[self.last_id]
        d[expression] = float(d.get(expression, 0.0) + max(-1.0, min(1.0, reward)))
        if len(d) > MAX_EXPR:
            keep = sorted(d.items(), key=lambda kv: -abs(kv[1]))[:MAX_EXPR]
            self.expr[self.last_id] = dict(keep)

    # ---- disk ---------------------------------------------------------
    def save(self, path: str = "clusters.json") -> str:
        STATE.mkdir(parents=True, exist_ok=True)
        p = STATE / path
        p.write_text(json.dumps({"saved_at": time.time(), "centroids": self.centroids,
                                 "counts": self.counts, "expr": self.expr,
                                 "updates": self.updates}, ensure_ascii=False),
                     encoding="utf-8")
        return str(p)

    def load(self, path: str = "clusters.json") -> bool:
        p = STATE / path
        if not p.exists():
            return False
        try:
            d = json.loads(p.read_text(encoding="utf-8"))
            self.centroids = [list(map(float, c)) for c in d.get("centroids", [])]
            self.counts = [int(c) for c in d.get("counts", [])]
            self.expr = [dict(e) for e in d.get("expr", [])]
            self.updates = int(d.get("updates", 0))
            return bool(self.centroids)
        except Exception as e:
            print(f"[clusters] 读档失败: {e}")
            return False
