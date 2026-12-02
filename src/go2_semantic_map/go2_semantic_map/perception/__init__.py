"""2D hybrid perception backends (fixed structure + open-vocabulary objects)."""

from .base import Detection2D, PerceptionBackend, VocabConfig, load_vocab
from .base_3d import (
    MockPointCloudSegBackend,
    PointCloudSegBackend,
    PointCloudSegResult,
    SCANNET20_CLASSES,
    SCANNET200_CLASSES,
    canonicalize_label,
    category_group_of_3d,
    estimate_normals,
    is_stuff_label,
    load_lidar_trajectory_xyz,
    prepare_hybrid_colors,
)
from .mock_backend import MockPerceptionBackend

__all__ = [
    "Detection2D",
    "MockPerceptionBackend",
    "MockPointCloudSegBackend",
    "PerceptionBackend",
    "PointCloudSegBackend",
    "PointCloudSegResult",
    "SCANNET20_CLASSES",
    "SCANNET200_CLASSES",
    "VocabConfig",
    "canonicalize_label",
    "category_group_of_3d",
    "estimate_normals",
    "is_stuff_label",
    "load_lidar_trajectory_xyz",
    "load_vocab",
    "prepare_hybrid_colors",
]
