"""3D Semantic Scene Graph data model, spatial relation builder, and persistence (JSON + NPY + PCD + crops)."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
import struct
from typing import Any

import cv2
import numpy as np

from .clustering import AABB, YawOBB


def label_to_rgb(label: str) -> tuple[int, int, int]:
    """Deterministic, high-contrast RGB color for a semantic label."""
    digest = hashlib.md5(label.encode("utf-8")).digest()
    r = 60 + int(digest[0] % 190)
    g = 60 + int(digest[1] % 190)
    b = 60 + int(digest[2] % 190)
    return (r, g, b)


def read_pcd_xyz(path: str | Path) -> np.ndarray:
    """Read ASCII or uncompressed binary PCD file and return Nx3 float64 XYZ points."""
    p = Path(path)
    with p.open("rb") as f:
        header: dict[str, list[str]] = {}
        while True:
            raw = f.readline()
            if not raw:
                raise ValueError(f"Missing DATA line in PCD: {p}")
            line = raw.decode("ascii", errors="replace").strip()
            if not line or line.startswith("#"):
                continue
            parts = line.split()
            key = parts[0].upper()
            header[key] = parts[1:]
            if key == "DATA":
                break
        data_offset = f.tell()

        fields = header["FIELDS"]
        sizes = [int(s) for s in header["SIZE"]]
        types = header["TYPE"]
        counts = [int(c) for c in header.get("COUNT", ["1"] * len(fields))]
        n_points = int(header["POINTS"][0])
        data_mode = header["DATA"][0].lower()

        if n_points == 0:
            return np.empty((0, 3), dtype=np.float64)

        if data_mode == "ascii":
            ix = fields.index("x")
            iy = fields.index("y")
            iz = fields.index("z")
            pts = np.empty((n_points, 3), dtype=np.float64)
            actual = 0
            for raw in f:
                vals = raw.decode("ascii", errors="replace").split()
                if len(vals) <= max(ix, iy, iz):
                    continue
                pts[actual, 0] = float(vals[ix])
                pts[actual, 1] = float(vals[iy])
                pts[actual, 2] = float(vals[iz])
                actual += 1
                if actual >= n_points:
                    break
            pts = pts[:actual]
        elif data_mode == "binary":
            type_map = {
                ("F", 4): np.float32,
                ("F", 8): np.float64,
                ("I", 1): np.int8,
                ("I", 2): np.int16,
                ("I", 4): np.int32,
                ("U", 1): np.uint8,
                ("U", 2): np.uint16,
                ("U", 4): np.uint32,
            }
            dt_fields = []
            for name, sz, tp, cnt in zip(fields, sizes, types, counts):
                np_tp = type_map[(tp.upper(), sz)]
                if cnt == 1:
                    dt_fields.append((name, np_tp))
                else:
                    dt_fields.append((name, np_tp, (cnt,)))
            dtype = np.dtype(dt_fields)
            f.seek(data_offset)
            arr = np.frombuffer(f.read(n_points * dtype.itemsize), dtype=dtype, count=n_points)
            pts = np.column_stack([arr["x"], arr["y"], arr["z"]]).astype(np.float64)
        else:
            raise ValueError(f"Unsupported PCD DATA mode '{data_mode}' in {p} (use binary or ascii)")

    finite = np.all(np.isfinite(pts), axis=1)
    return pts[finite]


def read_pcd_xyzrgb(path: str | Path) -> tuple[np.ndarray, np.ndarray | None]:
    """Read ASCII or uncompressed binary PCD and return `(Nx3 float32 XYZ, Nx3 uint8 RGB or None)`."""
    p = Path(path)
    with p.open("rb") as f:
        header: dict[str, list[str]] = {}
        while True:
            raw = f.readline()
            if not raw:
                raise ValueError(f"Missing DATA line in PCD: {p}")
            line = raw.decode("ascii", errors="replace").strip()
            if not line or line.startswith("#"):
                continue
            parts = line.split()
            key = parts[0].upper()
            header[key] = parts[1:]
            if key == "DATA":
                break
        data_offset = f.tell()

        fields = header["FIELDS"]
        sizes = [int(s) for s in header["SIZE"]]
        types = header["TYPE"]
        counts = [int(c) for c in header.get("COUNT", ["1"] * len(fields))]
        n_points = int(header["POINTS"][0])
        data_mode = header["DATA"][0].lower()

        if n_points == 0:
            return np.empty((0, 3), dtype=np.float32), None

        if data_mode == "binary":
            type_map = {
                ("F", 4): np.float32,
                ("F", 8): np.float64,
                ("I", 1): np.int8,
                ("I", 2): np.int16,
                ("I", 4): np.int32,
                ("U", 1): np.uint8,
                ("U", 2): np.uint16,
                ("U", 4): np.uint32,
            }
            dt_fields = []
            for name, sz, tp, cnt in zip(fields, sizes, types, counts):
                np_tp = type_map[(tp.upper(), sz)]
                dt_fields.append((name, np_tp) if cnt == 1 else (name, np_tp, (cnt,)))
            dtype = np.dtype(dt_fields)
            f.seek(data_offset)
            arr = np.frombuffer(f.read(n_points * dtype.itemsize), dtype=dtype, count=n_points)
            pts = np.column_stack([arr["x"], arr["y"], arr["z"]]).astype(np.float32)

            rgb: np.ndarray | None = None
            for col_key in ("rgb", "rgba"):
                if col_key in fields:
                    raw_c = arr[col_key]
                    packed = raw_c.view(np.uint32) if raw_c.dtype == np.float32 else raw_c.astype(np.uint32)
                    r = ((packed >> 16) & 0xFF).astype(np.uint8)
                    g = ((packed >> 8) & 0xFF).astype(np.uint8)
                    b = (packed & 0xFF).astype(np.uint8)
                    rgb = np.column_stack([r, g, b])
                    break
        elif data_mode == "ascii":
            pts_f64 = read_pcd_xyz(p)
            return pts_f64.astype(np.float32), None
        else:
            raise ValueError(f"Unsupported PCD DATA mode '{data_mode}' in {p}")

    finite = np.all(np.isfinite(pts), axis=1)
    pts = np.ascontiguousarray(pts[finite], dtype=np.float32)
    if rgb is not None:
        rgb = np.ascontiguousarray(rgb[finite], dtype=np.uint8)
    return pts, rgb


def write_pcd_xyzrgb(path: str | Path, pts: np.ndarray, rgb: np.ndarray) -> None:
    """Write binary XYZRGB PCD readable by RViz, CloudCompare, PCL, and Open3D."""
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    pts = np.asarray(pts, dtype=np.float32)
    rgb = np.asarray(rgb, dtype=np.uint8)
    n = pts.shape[0]

    header = (
        "# .PCD v0.7 - Point Cloud Data file format\n"
        "VERSION 0.7\n"
        "FIELDS x y z rgb\n"
        "SIZE 4 4 4 4\n"
        "TYPE F F F F\n"
        "COUNT 1 1 1 1\n"
        f"WIDTH {n}\n"
        "HEIGHT 1\n"
        "VIEWPOINT 0 0 0 1 0 0 0\n"
        f"POINTS {n}\n"
        "DATA binary\n"
    )

    with p.open("wb") as f:
        f.write(header.encode("ascii"))
        if n > 0:
            packed_u32 = (
                (rgb[:, 0].astype(np.uint32) << 16)
                | (rgb[:, 1].astype(np.uint32) << 8)
                | rgb[:, 2].astype(np.uint32)
            )
            packed_f32 = packed_u32.view(np.float32)
            out = np.empty((n, 4), dtype=np.float32)
            out[:, :3] = pts
            out[:, 3] = packed_f32
            f.write(out.tobytes())


@dataclass
class SemanticObject:
    id: str
    label: str
    category_group: str                  # "object"
    top_labels: list[dict[str, Any]]
    status: str                          # "confirmed" | "tentative"
    observations: int
    confidence: float
    centroid: np.ndarray                 # (3,) float64 in map frame
    aabb: AABB
    yaw_obb: YawOBB
    nav_standoff_pose: dict[str, float] | None = None
    embedding_idx: int | None = None
    best_crop: str | None = None
    last_seen_ns: int = 0
    # Runtime-only fields (not written into JSON directly)
    points_map: np.ndarray | None = field(default=None, repr=False)
    embedding: np.ndarray | None = field(default=None, repr=False)
    crop_image: np.ndarray | None = field(default=None, repr=False)

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "label": self.label,
            "category_group": self.category_group,
            "top_labels": self.top_labels,
            "status": self.status,
            "observations": int(self.observations),
            "confidence": round(float(self.confidence), 4),
            "centroid": [round(float(x), 4) for x in self.centroid],
            "aabb": self.aabb.to_dict(),
            "yaw_obb": self.yaw_obb.to_dict(),
            "nav_standoff_pose": self.nav_standoff_pose,
            "embedding_idx": self.embedding_idx,
            "best_crop": self.best_crop,
            "last_seen_ns": int(self.last_seen_ns),
        }

    @classmethod
    def from_dict(cls, d: dict[str, Any], embedding: np.ndarray | None = None) -> SemanticObject:
        return cls(
            id=str(d["id"]),
            label=str(d["label"]),
            category_group=str(d.get("category_group", "object")),
            top_labels=list(d.get("top_labels", [])),
            status=str(d.get("status", "confirmed")),
            observations=int(d.get("observations", 1)),
            confidence=float(d.get("confidence", 0.0)),
            centroid=np.asarray(d["centroid"], dtype=np.float64),
            aabb=AABB.from_dict(d["aabb"]),
            yaw_obb=YawOBB.from_dict(d["yaw_obb"]),
            nav_standoff_pose=d.get("nav_standoff_pose"),
            embedding_idx=d.get("embedding_idx"),
            best_crop=d.get("best_crop"),
            last_seen_ns=int(d.get("last_seen_ns", 0)),
            embedding=embedding,
        )


@dataclass
class SemanticStructure:
    id: str
    label: str
    centroid: np.ndarray
    aabb: AABB
    observations: int
    confidence: float = 1.0
    points_map: np.ndarray | None = field(default=None, repr=False)

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "label": self.label,
            "centroid": [round(float(x), 4) for x in self.centroid],
            "aabb": self.aabb.to_dict(),
            "observations": int(self.observations),
            "confidence": round(float(self.confidence), 4),
        }

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> SemanticStructure:
        return cls(
            id=str(d["id"]),
            label=str(d["label"]),
            centroid=np.asarray(d["centroid"], dtype=np.float64),
            aabb=AABB.from_dict(d["aabb"]),
            observations=int(d.get("observations", 1)),
            confidence=float(d.get("confidence", 1.0)),
        )


@dataclass
class Region:
    id: str
    name: str
    polygon_xy: list[list[float]]
    object_ids: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "name": self.name,
            "polygon_xy": self.polygon_xy,
            "object_ids": self.object_ids,
        }

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> Region:
        return cls(
            id=str(d["id"]),
            name=str(d["name"]),
            polygon_xy=[list(pt) for pt in d.get("polygon_xy", [])],
            object_ids=list(d.get("object_ids", [])),
        )


@dataclass
class SpatialEdge:
    source: str
    target: str
    relation: str            # "on" | "near" | "next_to" | "in_region"
    distance_m: float

    def to_dict(self) -> dict[str, Any]:
        return {
            "source": self.source,
            "target": self.target,
            "relation": self.relation,
            "distance_m": round(float(self.distance_m), 3),
        }

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> SpatialEdge:
        return cls(
            source=str(d["source"]),
            target=str(d["target"]),
            relation=str(d["relation"]),
            distance_m=float(d["distance_m"]),
        )


def _xy_overlap_ratio(a: AABB, b: AABB) -> float:
    ix = max(0.0, min(float(a.max_pt[0]), float(b.max_pt[0])) - max(float(a.min_pt[0]), float(b.min_pt[0])))
    iy = max(0.0, min(float(a.max_pt[1]), float(b.max_pt[1])) - max(float(a.min_pt[1]), float(b.min_pt[1])))
    inter = ix * iy
    area_a = max(float(a.extent[0] * a.extent[1]), 1e-6)
    return inter / area_a


def build_spatial_edges(
    objects: list[SemanticObject],
    structures: list[SemanticStructure],
    on_z_tol_m: float = 0.15,
    on_xy_overlap_min: float = 0.20,
    near_object_dist_m: float = 1.00,
    near_structure_dist_m: float = 2.50,
) -> list[SpatialEdge]:
    """Compute geometric spatial relation edges (on, next_to, near) between scene nodes."""
    edges: list[SpatialEdge] = []

    # Object <-> Object relations
    for i, a in enumerate(objects):
        for j, b in enumerate(objects):
            if i == j:
                continue
            z_gap = float(a.aabb.min_pt[2] - b.aabb.max_pt[2])
            if abs(z_gap) <= on_z_tol_m and _xy_overlap_ratio(a.aabb, b.aabb) >= on_xy_overlap_min:
                edges.append(SpatialEdge(source=a.id, target=b.id, relation="on", distance_m=abs(z_gap)))
                continue
            if i < j:
                dist = a.aabb.surface_distance(b.aabb)
                if dist <= near_object_dist_m:
                    rel = "next_to" if dist <= 0.45 else "near"
                    edges.append(SpatialEdge(source=a.id, target=b.id, relation=rel, distance_m=dist))

    # Object <-> Structure relations (doors, stairs, walls, etc.)
    for obj in objects:
        for st in structures:
            if st.label in ("floor", "wall"):
                continue
            dist = obj.aabb.surface_distance(st.aabb)
            if dist <= near_structure_dist_m:
                edges.append(SpatialEdge(source=obj.id, target=st.id, relation="near", distance_m=dist))

    return edges


@dataclass
class SemanticSceneGraph:
    frame_id: str = "map"
    created_at: str = field(default_factory=lambda: datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds"))
    source: dict[str, Any] = field(default_factory=dict)
    objects: list[SemanticObject] = field(default_factory=list)
    structures: list[SemanticStructure] = field(default_factory=list)
    regions: list[Region] = field(default_factory=list)
    edges: list[SpatialEdge] = field(default_factory=list)
    schema_version: str = "1.0"

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "frame_id": self.frame_id,
            "created_at": self.created_at,
            "source": self.source,
            "objects": [o.to_dict() for o in self.objects],
            "structures": [s.to_dict() for s in self.structures],
            "regions": [r.to_dict() for r in self.regions],
            "edges": [e.to_dict() for e in self.edges],
        }

    def save(self, out_dir: str | Path) -> Path:
        """Persist semantic_map.json, embeddings.npy, semantic_cloud.pcd, and crops/."""
        out = Path(out_dir)
        out.mkdir(parents=True, exist_ok=True)
        crops_dir = out / "crops"
        crops_dir.mkdir(exist_ok=True)

        # Pack embeddings and save representative crops
        emb_list: list[np.ndarray] = []
        for obj in self.objects:
            if obj.embedding is not None:
                obj.embedding_idx = len(emb_list)
                emb_list.append(np.asarray(obj.embedding, dtype=np.float16).reshape(-1))
            else:
                obj.embedding_idx = None

            if obj.crop_image is not None and obj.crop_image.size > 0:
                rel_crop = f"crops/{obj.id}.jpg"
                cv2.imwrite(str(out / rel_crop), obj.crop_image)
                obj.best_crop = rel_crop

        if emb_list:
            emb_mat = np.stack(emb_list, axis=0)
            np.save(out / "embeddings.npy", emb_mat)

        # Export semantic colored point cloud
        cloud_pts: list[np.ndarray] = []
        cloud_rgb: list[np.ndarray] = []
        for obj in self.objects:
            if obj.points_map is not None and obj.points_map.shape[0] > 0:
                cloud_pts.append(obj.points_map)
                c = label_to_rgb(obj.label)
                cloud_rgb.append(np.tile(np.array(c, dtype=np.uint8), (obj.points_map.shape[0], 1)))
        for st in self.structures:
            if st.points_map is not None and st.points_map.shape[0] > 0:
                cloud_pts.append(st.points_map)
                c = label_to_rgb(st.label)
                cloud_rgb.append(np.tile(np.array(c, dtype=np.uint8), (st.points_map.shape[0], 1)))

        if cloud_pts:
            write_pcd_xyzrgb(
                out / "semantic_cloud.pcd",
                np.concatenate(cloud_pts, axis=0),
                np.concatenate(cloud_rgb, axis=0),
            )

        json_path = out / "semantic_map.json"
        with json_path.open("w", encoding="utf-8") as f:
            json.dump(self.to_dict(), f, ensure_ascii=False, indent=2)
        return json_path

    @classmethod
    def load(cls, map_dir: str | Path) -> SemanticSceneGraph:
        d = Path(map_dir)
        json_path = d / "semantic_map.json" if d.is_dir() else d
        base_dir = json_path.parent

        with json_path.open("r", encoding="utf-8") as f:
            raw = json.load(f)

        emb_mat: np.ndarray | None = None
        emb_path = base_dir / "embeddings.npy"
        if emb_path.exists():
            emb_mat = np.load(emb_path).astype(np.float32)

        objects: list[SemanticObject] = []
        for od in raw.get("objects", []):
            emb = None
            idx = od.get("embedding_idx")
            if idx is not None and emb_mat is not None and 0 <= idx < emb_mat.shape[0]:
                emb = emb_mat[idx]
            objects.append(SemanticObject.from_dict(od, embedding=emb))

        return cls(
            schema_version=str(raw.get("schema_version", "1.0")),
            frame_id=str(raw.get("frame_id", "map")),
            created_at=str(raw.get("created_at", "")),
            source=dict(raw.get("source", {})),
            objects=objects,
            structures=[SemanticStructure.from_dict(s) for s in raw.get("structures", [])],
            regions=[Region.from_dict(r) for r in raw.get("regions", [])],
            edges=[SpatialEdge.from_dict(e) for e in raw.get("edges", [])],
        )
