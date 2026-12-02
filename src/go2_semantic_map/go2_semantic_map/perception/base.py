"""Abstract interfaces for pluggable 2D fixed + open-vocabulary perception backends."""

from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from pathlib import Path

import numpy as np
import yaml


@dataclass
class Detection2D:
    label: str
    category_group: str                 # "structure" | "object" | "dynamic"
    score: float
    bbox_xyxy: np.ndarray               # (4,) float32 [x1, y1, x2, y2]
    mask: np.ndarray                    # (H, W) bool
    embedding: np.ndarray | None = None # (D,) float32 L2-normalized CLIP/SigLIP feature


@dataclass
class VocabConfig:
    structure: list[str] = field(default_factory=list)
    object: list[str] = field(default_factory=list)
    dynamic: list[str] = field(default_factory=list)

    @property
    def all_prompts(self) -> list[str]:
        return list(self.structure) + list(self.object) + list(self.dynamic)

    def group_of(self, label: str) -> str:
        lbl = label.strip().lower()
        if lbl in {s.lower() for s in self.structure}:
            return "structure"
        if lbl in {d.lower() for d in self.dynamic}:
            return "dynamic"
        return "object"

    def add_open_vocab(self, labels: list[str]) -> None:
        existing = {x.lower() for x in self.all_prompts}
        for lbl in labels:
            clean = lbl.strip()
            if clean and clean.lower() not in existing:
                self.object.append(clean)
                existing.add(clean.lower())


def load_vocab(path: str | Path) -> VocabConfig:
    with Path(path).open("r", encoding="utf-8") as f:
        data = yaml.safe_load(f) or {}
    return VocabConfig(
        structure=list(data.get("structure", [])),
        object=list(data.get("object", [])),
        dynamic=list(data.get("dynamic", [])),
    )


class PerceptionBackend(ABC):
    """Unified 2D perception backend shared by offline and online runners."""

    @abstractmethod
    def infer(self, image_bgr_undistorted: np.ndarray) -> list[Detection2D]:
        """Run 2D segmentation/detection on an undistorted BGR image."""

    def update_vocab(self, vocab: VocabConfig) -> None:
        """Optional hook to update open-vocabulary prompts at runtime."""
        raise NotImplementedError
