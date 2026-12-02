"""Deterministic mock 2D perception backend for synthetic tests and dry runs."""

from __future__ import annotations

from typing import Callable

import numpy as np

from .base import Detection2D, PerceptionBackend


class MockPerceptionBackend(PerceptionBackend):
    """Returns pre-registered or callback-generated 2D detections without GPU/weights."""

    def __init__(self, fn: Callable[[np.ndarray, int], list[Detection2D]] | None = None) -> None:
        self._fn = fn
        self._call_idx = 0

    def infer(self, image_bgr_undistorted: np.ndarray) -> list[Detection2D]:
        idx = self._call_idx
        self._call_idx += 1
        if self._fn is None:
            return []
        return self._fn(image_bgr_undistorted, idx)
