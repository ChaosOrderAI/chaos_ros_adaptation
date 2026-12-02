"""Hybrid lexical + open-vocabulary embedding query engine and navigation standoff pose solver."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Callable

import numpy as np

from .clustering import AABB
from .scene_graph import SemanticObject, SemanticSceneGraph


@dataclass
class QueryResult:
    object_id: str
    label: str
    score: float
    lexical_score: float
    semantic_score: float
    centroid: list[float]
    aabb: dict[str, Any]
    nav_standoff_pose: dict[str, float] | None
    observations: int
    best_crop: str | None


def compute_nav_standoff_pose(
    aabb: AABB,
    centroid: np.ndarray,
    occupancy_grid: dict[str, Any] | None = None,
    standoff_m: float = 0.70,
    robot_xy: tuple[float, float] | None = None,
    n_angles: int = 24,
) -> dict[str, float]:
    """Compute a safe map-frame approach pose around an object's AABB facing its centroid.

    If `occupancy_grid` is provided with keys {'data' (H,W int8), 'resolution', 'origin_xy'},
    selects the closest free cell (value == 0) on the standoff ring to `robot_xy` (or origin).
    """
    half_xy = 0.5 * aabb.extent[:2]
    radius = float(np.hypot(half_xy[0], half_xy[1])) + float(standoff_m)
    cx, cy = float(centroid[0]), float(centroid[1])
    ref_x, ref_y = robot_xy if robot_xy is not None else (0.0, 0.0)

    angles = np.linspace(0.0, 2.0 * np.pi, n_angles, endpoint=False)
    candidates: list[tuple[float, float, float, bool]] = []
    for ang in angles:
        px = cx + radius * float(np.cos(ang))
        py = cy + radius * float(np.sin(ang))
        dist_ref = float(np.hypot(px - ref_x, py - ref_y))

        is_free = True
        if occupancy_grid is not None:
            grid = occupancy_grid["data"]
            res = float(occupancy_grid["resolution"])
            ox, oy = occupancy_grid["origin_xy"]
            gx = int(np.floor((px - ox) / res))
            gy = int(np.floor((py - oy) / res))
            if 0 <= gy < grid.shape[0] and 0 <= gx < grid.shape[1]:
                is_free = int(grid[gy, gx]) == 0
            else:
                is_free = False
        candidates.append((dist_ref, px, py, is_free))

    free_cands = [c for c in candidates if c[3]]
    chosen = min(free_cands, key=lambda c: c[0]) if free_cands else min(candidates, key=lambda c: c[0])
    _, sx, sy, _ = chosen
    yaw = float(np.arctan2(cy - sy, cx - sx))
    return {
        "x": round(sx, 4),
        "y": round(sy, 4),
        "z": 0.0,
        "yaw_rad": round(yaw, 4),
    }


_ZH_TO_EN = {
    "椅子": "chair",
    "办公椅": "chair",
    "桌子": "table desk",
    "办公桌": "desk",
    "显示器": "monitor",
    "屏幕": "monitor",
    "电脑": "monitor",
    "绿植": "potted plant",
    "植物": "potted plant",
    "盆栽": "potted plant",
    "沙发": "sofa",
    "柜子": "cabinet",
    "货架": "shelf",
    "架子": "shelf",
    "垃圾桶": "trash can",
    "箱子": "box",
    "纸箱": "box",
    "瓶子": "bottle",
    "水瓶": "bottle",
    "背包": "backpack",
    "书包": "backpack",
    "推车": "cart",
    "灭火器": "fire extinguisher",
    "工具箱": "red toolbox",
    "标识": "sign",
    "门": "door",
    "窗户": "window",
    "楼梯": "stairs",
}


def _normalize_query(query: str) -> str:
    q = query.strip()
    for zh, en in _ZH_TO_EN.items():
        if zh in q:
            q = f"{q} {en}"
    return q


def _lexical_score(query: str, obj: SemanticObject) -> float:
    q = _normalize_query(query).strip().lower()
    if not q:
        return 0.0
    lbl = obj.label.strip().lower()
    if q == lbl:
        return 1.0
    if q in lbl or lbl in q:
        return 0.80
    q_tokens = set(q.split())
    l_tokens = set(lbl.split())
    if q_tokens and l_tokens:
        overlap = len(q_tokens & l_tokens) / max(len(q_tokens), len(l_tokens))
        if overlap > 0:
            return 0.65 * overlap
    for entry in obj.top_labels:
        cand = str(entry.get("label", "")).strip().lower()
        if q == cand or q in cand:
            return 0.55 * float(entry.get("score", 0.5))
    return 0.0


class SemanticQueryEngine:
    """Hybrid text + CLIP embedding query engine over a SemanticSceneGraph."""

    def __init__(
        self,
        scene_graph: SemanticSceneGraph,
        text_encoder: Callable[[str], np.ndarray] | None = None,
        w_lexical: float = 0.45,
        w_semantic: float = 0.55,
    ) -> None:
        self.scene_graph = scene_graph
        self.text_encoder = text_encoder
        self.w_lexical = w_lexical
        self.w_semantic = w_semantic

    def query(
        self,
        text: str,
        top_k: int = 5,
        min_score: float = 0.05,
        robot_xy: tuple[float, float] | None = None,
        occupancy_grid: dict[str, Any] | None = None,
    ) -> list[QueryResult]:
        norm_text = _normalize_query(text)
        q_emb: np.ndarray | None = None
        if self.text_encoder is not None:
            raw_emb = np.asarray(self.text_encoder(norm_text), dtype=np.float32).reshape(-1)
            norm = float(np.linalg.norm(raw_emb))
            if norm > 1e-8:
                q_emb = raw_emb / norm

        results: list[QueryResult] = []
        for obj in self.scene_graph.objects:
            lex = _lexical_score(text, obj)
            sem = 0.0
            has_sem = q_emb is not None and obj.embedding is not None
            if has_sem:
                o_emb = np.asarray(obj.embedding, dtype=np.float32).reshape(-1)
                o_norm = float(np.linalg.norm(o_emb))
                if o_norm > 1e-8:
                    # Rescale CLIP cosine similarity (~[0.15, 0.35] typical) into [0, 1].
                    cos = float(np.dot(q_emb, o_emb / o_norm))
                    sem = float(np.clip((cos - 0.12) / 0.28, 0.0, 1.0))

            if has_sem:
                score = self.w_lexical * lex + self.w_semantic * sem
            else:
                score = lex

            if score < min_score:
                continue

            standoff = obj.nav_standoff_pose
            if robot_xy is not None or occupancy_grid is not None or standoff is None:
                standoff = compute_nav_standoff_pose(
                    obj.aabb, obj.centroid, occupancy_grid=occupancy_grid, robot_xy=robot_xy
                )

            results.append(
                QueryResult(
                    object_id=obj.id,
                    label=obj.label,
                    score=round(float(score), 4),
                    lexical_score=round(float(lex), 4),
                    semantic_score=round(float(sem), 4),
                    centroid=[round(float(x), 4) for x in obj.centroid],
                    aabb=obj.aabb.to_dict(),
                    nav_standoff_pose=standoff,
                    observations=obj.observations,
                    best_crop=obj.best_crop,
                )
            )

        results.sort(key=lambda r: r.score, reverse=True)
        return results[:top_k]
