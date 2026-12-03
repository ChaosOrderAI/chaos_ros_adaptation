"""Unified 3D point cloud semantic/panoptic perception interfaces, taxonomy, and geometry helpers."""

from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass
from pathlib import Path
import numpy as np
from scipy.spatial import cKDTree


SCANNET20_CLASSES: tuple[str, ...] = (
    "wall", "floor", "cabinet", "bed", "chair", "sofa", "table", "door", "window", "bookshelf",
    "picture", "counter", "desk", "curtain", "refrigerator", "shower curtain", "toilet", "sink",
    "bathtub", "otherfurniture",
)

SCANNET200_CLASSES: tuple[str, ...] = (
    "wall", "chair", "floor", "table", "door", "couch", "cabinet", "shelf",
    "desk", "office chair", "bed", "pillow", "sink", "picture", "window",
    "toilet", "bookshelf", "monitor", "curtain", "book", "armchair",
    "coffee table", "box", "refrigerator", "lamp", "kitchen cabinet", "towel",
    "clothes", "tv", "nightstand", "counter", "dresser", "stool", "cushion",
    "plant", "ceiling", "bathtub", "end table", "dining table", "keyboard",
    "bag", "backpack", "toilet paper", "printer", "tv stand", "whiteboard",
    "blanket", "shower curtain", "trash can", "closet", "stairs", "microwave",
    "stove", "shoe", "computer tower", "bottle", "bin", "ottoman", "bench",
    "board", "washing machine", "mirror", "copier", "basket", "sofa chair",
    "file cabinet", "fan", "laptop", "shower", "paper", "person",
    "paper towel dispenser", "oven", "blinds", "rack", "plate", "blackboard",
    "piano", "suitcase", "rail", "radiator", "recycling bin", "container",
    "wardrobe", "soap dispenser", "telephone", "bucket", "clock", "stand",
    "light", "laundry basket", "pipe", "clothes dryer", "guitar",
    "toilet paper holder", "seat", "speaker", "column", "bicycle", "ladder",
    "bathroom stall", "shower wall", "cup", "jacket", "storage bin",
    "coffee maker", "dishwasher", "paper towel roll", "machine", "mat",
    "windowsill", "bar", "toaster", "bulletin board", "ironing board",
    "fireplace", "soap dish", "kitchen counter", "doorframe",
    "toilet paper dispenser", "mini fridge", "fire extinguisher", "ball",
    "hat", "shower curtain rod", "water cooler", "paper cutter", "tray",
    "shower door", "pillar", "ledge", "toaster oven", "mouse",
    "toilet seat cover dispenser", "furniture", "cart", "storage container",
    "scale", "tissue box", "light switch", "crate", "power outlet",
    "decoration", "sign", "projector", "closet door", "vacuum cleaner",
    "candle", "plunger", "stuffed animal", "headphones", "dish rack", "broom",
    "guitar case", "range hood", "dustpan", "hair dryer", "water bottle",
    "handicap bar", "purse", "vent", "shower floor", "water pitcher",
    "mailbox", "bowl", "paper bag", "alarm clock", "music stand",
    "projector screen", "divider", "laundry detergent", "bathroom counter",
    "object", "bathroom vanity", "closet wall", "laundry hamper",
    "bathroom stall door", "ceiling light", "trash bin", "dumbbell",
    "stair rail", "tube", "bathroom cabinet", "cd case", "closet rod",
    "coffee kettle", "structure", "shower head", "keyboard piano",
    "case of water bottles", "coat rack", "storage organizer", "folded chair",
    "fire alarm", "power strip", "calendar", "poster", "potted plant",
    "luggage", "mattress",
)

# Synonym normalization to canonical robot navigation / Go2 vocabulary while keeping specificity.
CANONICAL_SYNONYMS: dict[str, str] = {
    "couch": "sofa",
    "sofa chair": "sofa",
    "office chair": "chair",
    "armchair": "chair",
    "folded chair": "chair",
    "coffee table": "table",
    "end table": "table",
    "dining table": "table",
    "kitchen cabinet": "cabinet",
    "file cabinet": "cabinet",
    "bathroom cabinet": "cabinet",
    "bookshelf": "shelf",
    "rack": "shelf",
    "trash bin": "trash can",
    "recycling bin": "trash can",
    "bin": "trash can",
    "crate": "box",
    "storage bin": "box",
    "storage container": "box",
    "tv": "monitor",
    "plant": "potted plant",
    "water bottle": "bottle",
    "column": "pillar",
    "shower wall": "wall",
    "closet wall": "wall",
    "shower floor": "floor",
    "closet door": "door",
    "bathroom stall door": "door",
    "shower door": "door",
    "doorframe": "door",
    "windowsill": "window",
    "stair rail": "stairs",
    "luggage": "suitcase",
    "otherfurniture": "furniture",
}

# Amorphous background surfaces: inst_id = 0 in panoptic maps, full dense point cloud retained.
STUFF_LABELS: frozenset[str] = frozenset({
    "wall",
    "floor",
    "ceiling",
    "corridor",
    "road",
    "grass",
    "ramp",
    "structure",
})

# Discrete architectural landmarks: category_group = "structure" in SemanticSceneGraph.
STRUCTURE_LANDMARK_LABELS: frozenset[str] = frozenset({
    "door",
    "window",
    "stairs",
    "pillar",
    "rail",
    "radiator",
    "ledge",
    "divider",
    "ceiling light",
    "light",
    "vent",
    "pipe",
})

DYNAMIC_LABELS: frozenset[str] = frozenset({
    "person",
    "dog",
    "bicycle",
})

GENERIC_OBJECT_LABELS: frozenset[str] = frozenset({
    "furniture",
    "otherfurniture",
    "object",
    "container",
})


def canonicalize_label(raw_label: str) -> str:
    clean = raw_label.strip().lower()
    return CANONICAL_SYNONYMS.get(clean, clean)


def category_group_of_3d(label: str) -> str:
    canon = canonicalize_label(label)
    if canon in DYNAMIC_LABELS:
        return "dynamic"
    if canon in STUFF_LABELS or canon in STRUCTURE_LANDMARK_LABELS:
        return "structure"
    return "object"


def is_stuff_label(label: str) -> bool:
    return canonicalize_label(label) in STUFF_LABELS


@dataclass
class PointCloudSegResult:
    """Per-point 3D semantic predictions and optional dense point embeddings."""

    sem_ids: np.ndarray                 # (N,) int32 index into class_names
    sem_scores: np.ndarray              # (N,) float32 [0, 1] top-1 probability
    class_names: tuple[str, ...]        # vocabulary of sem_ids
    features: np.ndarray | None = None  # (N, D) float16 L2-normalized per-point decoder features


class PointCloudSegBackend(ABC):
    """Abstract interface for native 3D point cloud semantic segmentation backends."""

    @property
    @abstractmethod
    def class_names(self) -> tuple[str, ...]:
        """Ordered semantic class names matching predicted `sem_ids`."""

    @abstractmethod
    def infer_points(
        self,
        pts_xyz: np.ndarray,
        rgb_u8: np.ndarray | None = None,
        normals: np.ndarray | None = None,
        sensor_origins: np.ndarray | None = None,
    ) -> PointCloudSegResult:
        """Run per-point 3D semantic segmentation on an (N, 3) metric point cloud."""


def load_lidar_trajectory_xyz(poses_path: str | Path | None) -> np.ndarray | None:
    """Load TUM-format `lidar_poses.txt` (`timestamp tx ty tz qx qy qz qw`) sensor positions."""
    if poses_path is None:
        return None
    p = Path(poses_path)
    if not p.is_file() or p.stat().st_size == 0:
        return None
    try:
        raw = np.loadtxt(p, dtype=np.float64)
        if raw.ndim == 1 and raw.size >= 4:
            raw = raw.reshape(1, -1)
        if raw.ndim == 2 and raw.shape[1] >= 4:
            xyz = raw[:, 1:4].astype(np.float32)
            # Subsample dense 10Hz trajectories to <= 1000 poses for sub-millisecond KDTree lookup.
            if len(xyz) > 1000:
                step = max(1, len(xyz) // 1000)
                xyz = xyz[::step]
            return xyz
    except Exception:
        return None
    return None


def prepare_hybrid_colors(
    pts_xyz: np.ndarray,
    rgb_u8: np.ndarray | None,
    nn_radius_m: float = 0.20,
    neutral_gray: int = 148,
    use_gpu: bool | None = None,
) -> tuple[np.ndarray, np.ndarray]:
    """Prepare RGB colors for 360° LiDAR + front-camera hybrid clouds.

    Points outside the front camera frustum in FAST-LIVO2 PCDs often carry `(0, 0, 0)` RGB,
    which maps to `-1.0` (pitch black) under signed normalization and biases ScanNet models.
    We propagate True-RGB across small frustum-boundary gaps (`<= nn_radius_m`) and fill
    pure-LiDAR regions with neutral diffuse indoor reflectance (`neutral_gray`).

    Returns:
        rgb_clean: (N, 3) float32 in [0, 255]
        has_true_rgb: (N,) bool mask of points originally carrying camera RGB
    """
    n = int(pts_xyz.shape[0])
    if n == 0:
        return np.empty((0, 3), dtype=np.float32), np.empty(0, dtype=bool)

    if rgb_u8 is None or rgb_u8.shape != (n, 3):
        return np.full((n, 3), float(neutral_gray), dtype=np.float32), np.zeros(n, dtype=bool)

    has_true = np.any(rgb_u8 > 2, axis=1)
    out = rgb_u8.astype(np.float32)
    if np.any(has_true):
        # Gentle auto-gamma lift when indoor camera keyframes are severely underexposed.
        luma = 0.299 * out[has_true, 0] + 0.587 * out[has_true, 1] + 0.114 * out[has_true, 2]
        med_luma = float(np.clip(np.median(luma), 8.0, 250.0))
        if med_luma < 92.0:
            gamma = float(np.clip(np.log(124.0 / 255.0) / np.log(med_luma / 255.0), 0.42, 1.0))
            out[has_true] = 255.0 * np.power(np.clip(out[has_true] / 255.0, 0.0, 1.0), gamma)

    if np.all(has_true):
        return out, has_true
    if not np.any(has_true):
        out[:] = float(neutral_gray)
        return out, has_true

    missing_idx = np.flatnonzero(~has_true)
    if nn_radius_m > 0.0:
        from ..core.gpu_accel import cuda_available, gpu_radius_1nn

        run_gpu = cuda_available() if use_gpu is None else (bool(use_gpu) and cuda_available())
        if run_gpu and (n >= 512 or use_gpu is True):
            dist, cidx = gpu_radius_1nn(pts_xyz[has_true], pts_xyz[missing_idx], float(nn_radius_m))
        else:
            tree = cKDTree(pts_xyz[has_true])
            dist, cidx = tree.query(
                pts_xyz[missing_idx], k=1, distance_upper_bound=float(nn_radius_m), workers=2
            )
        valid_nn = np.isfinite(dist) & (cidx >= 0)
        true_colors = out[has_true]
        out[missing_idx[valid_nn]] = true_colors[cidx[valid_nn]]
        out[missing_idx[~valid_nn]] = float(neutral_gray)
    else:
        out[missing_idx] = float(neutral_gray)
    return out, has_true


def estimate_normals(
    pts_xyz: np.ndarray,
    sensor_origins: np.ndarray | None = None,
    k: int = 25,
    max_radius_m: float = 0.50,
    use_gpu: bool | None = None,
) -> np.ndarray:
    """Fast GPU (Triton + closed-form Cardano 3x3) or CPU (KDTree + LAPACK) normal estimation.

    Defaults to zero-cuSOLVER GPU execution when CUDA + Triton are available (`n >= 256`),
    eliminating 8-core CPU contention with FAST-LIVO2 while staying within `< 25 MiB` VRAM.
    """
    pts = np.asarray(pts_xyz, dtype=np.float32)
    n = int(pts.shape[0])
    if n == 0:
        return np.empty((0, 3), dtype=np.float32)
    if n < 3:
        out = np.zeros((n, 3), dtype=np.float32)
        out[:, 2] = 1.0
        return out

    from ..core.gpu_accel import gpu_estimate_normals, triton_cuda_available

    run_gpu = triton_cuda_available() if use_gpu is None else (bool(use_gpu) and triton_cuda_available())
    if run_gpu and (n >= 256 or use_gpu is True):
        return gpu_estimate_normals(
            pts, sensor_origins=sensor_origins, k=k, max_radius_m=max_radius_m
        )

    k_eff = min(max(3, int(k)), n)
    tree = cKDTree(pts)
    dists, idx = tree.query(pts, k=k_eff, workers=2)
    if idx.ndim == 1:
        idx = idx[:, None]
        dists = dists[:, None]

    normals_np = np.empty((n, 3), dtype=np.float32)
    chunk = 32768
    r_max = float(max_radius_m)
    for s in range(0, n, chunk):
        e = min(n, s + chunk)
        nbrs = pts[idx[s:e]]  # (B, K, 3)
        # Mask distant outlier neighbors across gaps; always keep at least the 3 nearest points.
        w = (dists[s:e] <= r_max).astype(np.float32)
        w[:, : min(3, k_eff)] = 1.0
        w_sum = np.maximum(w.sum(axis=1, keepdims=True), 1.0)
        mean = np.einsum("bk,bki->bi", w, nbrs) / w_sum
        centered = (nbrs - mean[:, None, :]) * w[:, :, None]
        cov = np.einsum("bki,bkj->bij", centered, centered)
        # Tiny diagonal jitter prevents singular degeneracy on collinear scan lines.
        cov[:, 0, 0] += 1e-7
        cov[:, 1, 1] += 1e-7
        cov[:, 2, 2] += 1e-7
        _, evecs = np.linalg.eigh(cov)
        nv = evecs[:, :, 0]
        norms = np.linalg.norm(nv, axis=-1, keepdims=True)
        normals_np[s:e] = nv / np.maximum(norms, 1e-8)

    # Consistent sign disambiguation toward free space / sensor trajectory
    if sensor_origins is not None and len(sensor_origins) > 0:
        origins = np.asarray(sensor_origins, dtype=np.float32).reshape(-1, 3)
        ptree = cKDTree(origins)
        _, pidx = ptree.query(pts, k=1, workers=2)
        view_vec = origins[pidx] - pts
        flip = np.einsum("ij,ij->i", normals_np, view_vec) < 0.0
        normals_np[flip] *= -1.0
    else:
        z_vals = pts[:, 2]
        z_low, z_high = np.percentile(z_vals, [10.0, 90.0])
        interior = np.array(
            [
                float(np.median(pts[:, 0])),
                float(np.median(pts[:, 1])),
                float(z_low + min(1.1, 0.45 * max(z_high - z_low, 0.5))),
            ],
            dtype=np.float32,
        )
        view_vec = interior[None, :] - pts
        flip = np.einsum("ij,ij->i", normals_np, view_vec) < 0.0
        normals_np[flip] *= -1.0

        # Reinforce horizontal floor (+Z) and ceiling (-Z) orientation
        horiz = np.abs(normals_np[:, 2]) > 0.75
        floor_mask = horiz & (z_vals <= z_low + 0.20) & (normals_np[:, 2] < 0.0)
        ceil_mask = horiz & (z_vals >= z_high - 0.20) & (normals_np[:, 2] > 0.0)
        normals_np[floor_mask] *= -1.0
        normals_np[ceil_mask] *= -1.0

    return normals_np.astype(np.float32, copy=False)


class MockPointCloudSegBackend(PointCloudSegBackend):
    """Deterministic geometric rule-based 3D backend for fast offline/CPU unit tests."""

    _CLASSES: tuple[str, ...] = ("wall", "floor", "ceiling", "door", "chair", "table")

    @property
    def class_names(self) -> tuple[str, ...]:
        return self._CLASSES

    def infer_points(
        self,
        pts_xyz: np.ndarray,
        rgb_u8: np.ndarray | None = None,
        normals: np.ndarray | None = None,
        sensor_origins: np.ndarray | None = None,
    ) -> PointCloudSegResult:
        pts = np.asarray(pts_xyz, dtype=np.float32)
        n = len(pts)
        if n == 0:
            return PointCloudSegResult(
                sem_ids=np.empty(0, dtype=np.int32),
                sem_scores=np.empty(0, dtype=np.float32),
                class_names=self._CLASSES,
                features=np.empty((0, 8), dtype=np.float16),
            )
        if normals is None:
            normals = estimate_normals(pts, sensor_origins=sensor_origins)
        is_floor = (z_arr := pts[:, 2]) <= float(np.percentile(pts[:, 2], 3.0)) + 0.12
        is_floor = is_floor & (normals[:, 2] > 0.65)
        z_min = float(np.percentile(z_arr, 3.0))
        z_max = float(np.percentile(z_arr, 97.0))
        sem_ids = np.full(n, 4, dtype=np.int32)  # default: chair
        sem_scores = np.full(n, 0.85, dtype=np.float32)

        is_ceil = (z_arr >= z_max - 0.12) & (normals[:, 2] < -0.65) & ((z_max - z_min) > 1.8)
        xy_min = pts[:, :2].min(axis=0)
        xy_max = pts[:, :2].max(axis=0)
        near_border = (
            (np.abs(pts[:, 0] - xy_min[0]) < 0.18)
            | (np.abs(pts[:, 0] - xy_max[0]) < 0.18)
            | (np.abs(pts[:, 1] - xy_min[1]) < 0.18)
            | (np.abs(pts[:, 1] - xy_max[1]) < 0.18)
        )
        is_wall = (~is_floor) & (np.abs(normals[:, 2]) < 0.35) & near_border

        sem_ids[is_wall] = 0
        sem_ids[is_floor] = 1
        if isinstance(is_ceil, np.ndarray):
            sem_ids[is_ceil] = 2

        # Synthetic 8-d spatial+class feature for instance separation tests
        feats = np.zeros((n, 8), dtype=np.float32)
        feats[:, :3] = pts * 0.5
        feats[:, 3:6] = normals * 0.5
        for cid in range(min(2, len(self._CLASSES))):
            feats[:, 6 + cid] = (sem_ids == cid).astype(np.float32)
        norms = np.linalg.norm(feats, axis=-1, keepdims=True)
        feats = (feats / np.maximum(norms, 1e-6)).astype(np.float16)

        return PointCloudSegResult(
            sem_ids=sem_ids,
            sem_scores=sem_scores,
            class_names=self._CLASSES,
            features=feats,
        )
