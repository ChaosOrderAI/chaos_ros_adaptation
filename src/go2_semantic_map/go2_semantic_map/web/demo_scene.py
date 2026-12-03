"""Generate a realistic synthetic 3D semantic map demo scene for testing the Web Visualizer."""

from __future__ import annotations

import argparse
from pathlib import Path

import cv2
import numpy as np

from ..core.clustering import fit_aabb, fit_yaw_obb
from ..core.query import compute_nav_standoff_pose
from ..core.scene_graph import (
    Region,
    SemanticObject,
    SemanticSceneGraph,
    SemanticStructure,
    build_spatial_edges,
    label_to_rgb,
    write_pcd_xyzrgb,
)


def _sample_box(min_pt: list[float], max_pt: list[float], n: int, rng: np.random.Generator, yaw_deg: float = 0.0) -> np.ndarray:
    lo = np.asarray(min_pt, dtype=np.float64)
    hi = np.asarray(max_pt, dtype=np.float64)
    center = 0.5 * (lo + hi)
    half = 0.5 * (hi - lo)

    # Sample mostly on the 6 faces so it looks like a realistic LiDAR scan.
    pts_list = []
    per_face = max(20, n // 6)
    for axis in range(3):
        for side in (-1.0, 1.0):
            p = rng.uniform(-half, half, size=(per_face, 3))
            p[:, axis] = side * half[axis] + rng.normal(0.0, 0.008, size=per_face)
            pts_list.append(p)
    pts = np.concatenate(pts_list, axis=0)
    if abs(yaw_deg) > 1e-3:
        y = np.radians(yaw_deg)
        R = np.array([[np.cos(y), -np.sin(y), 0.0], [np.sin(y), np.cos(y), 0.0], [0.0, 0.0, 1.0]])
        pts = pts @ R.T
    return pts + center[None, :]


def _make_synthetic_crop(label: str, obj_id: str, rgb: tuple[int, int, int]) -> np.ndarray:
    img = np.full((180, 240, 3), 28, dtype=np.uint8)
    bgr = (rgb[2], rgb[1], rgb[0])
    cv2.rectangle(img, (24, 24), (216, 140), bgr, -1)
    cv2.rectangle(img, (24, 24), (216, 140), (235, 235, 235), 2)
    cv2.putText(img, label, (16, 166), cv2.FONT_HERSHEY_SIMPLEX, 0.58, (240, 240, 240), 1, cv2.LINE_AA)
    cv2.putText(img, obj_id, (32, 52), cv2.FONT_HERSHEY_SIMPLEX, 0.52, (20, 20, 20), 2, cv2.LINE_AA)
    return img


def _make_demo_projection_image(idx: int) -> np.ndarray:
    img = np.full((360, 640, 3), 22, dtype=np.uint8)
    # Stylized corridor perspective lines + depth-colored synthetic LiDAR dots
    cv2.rectangle(img, (120, 60), (520, 300), (55, 65, 78), 2)
    cv2.line(img, (0, 360), (120, 300), (55, 65, 78), 2)
    cv2.line(img, (640, 360), (520, 300), (55, 65, 78), 2)
    cv2.line(img, (0, 0), (120, 60), (55, 65, 78), 2)
    cv2.line(img, (640, 0), (520, 60), (55, 65, 78), 2)
    rng = np.random.default_rng(100 + idx)
    xs = rng.integers(60, 580, size=420)
    ys = rng.integers(50, 330, size=420)
    depths = np.clip(1.0 + 7.5 * (1.0 - np.abs(xs - 320) / 320.0), 1.0, 9.0)
    gray = ((depths - 0.5) / 9.5 * 255).astype(np.uint8).reshape(-1, 1)
    cols = cv2.applyColorMap(gray, cv2.COLORMAP_TURBO).reshape(-1, 3)
    for x, y, c in zip(xs, ys, cols):
        cv2.circle(img, (int(x), int(y)), 2, (int(c[0]), int(c[1]), int(c[2])), -1)
    cv2.putText(
        img,
        f"DEMO Phase-0 Projection Check kf_{idx:04d} (replace with real verify_projection output)",
        (14, 24),
        cv2.FONT_HERSHEY_SIMPLEX,
        0.46,
        (240, 240, 240),
        1,
        cv2.LINE_AA,
    )
    return img


def generate_demo_scene(out_dir: str | Path) -> Path:
    """Create a realistic corridor + office 3D semantic scene for immediate Web UI verification."""
    out = Path(out_dir)
    out.mkdir(parents=True, exist_ok=True)
    rng = np.random.default_rng(2026)

    # Background LiDAR map: floor + outer walls
    bg_pts = []
    bg_rgb = []

    # Floor (-1..11, -3.5..3.5, z=0)
    fx = rng.uniform(-1.0, 11.0, 14000)
    fy = rng.uniform(-3.5, 3.5, 14000)
    fz = rng.normal(0.0, 0.01, 14000)
    bg_pts.append(np.column_stack([fx, fy, fz]))
    bg_rgb.append(np.tile(np.array([72, 78, 88], dtype=np.uint8), (14000, 1)))

    # Corridor/room walls
    for wall_y in (-3.5, 3.5):
        wx = rng.uniform(-1.0, 11.0, 4500)
        wy = np.full(4500, wall_y) + rng.normal(0.0, 0.012, 4500)
        wz = rng.uniform(0.0, 2.6, 4500)
        bg_pts.append(np.column_stack([wx, wy, wz]))
        bg_rgb.append(np.tile(np.array([96, 104, 118], dtype=np.uint8), (4500, 1)))

    for wall_x in (-1.0, 11.0):
        wx = np.full(2500, wall_x) + rng.normal(0.0, 0.012, 2500)
        wy = rng.uniform(-3.5, 3.5, 2500)
        wz = rng.uniform(0.0, 2.6, 2500)
        bg_pts.append(np.column_stack([wx, wy, wz]))
        bg_rgb.append(np.tile(np.array([96, 104, 118], dtype=np.uint8), (2500, 1)))

    write_pcd_xyzrgb(
        out / "background.pcd",
        np.concatenate(bg_pts, axis=0),
        np.concatenate(bg_rgb, axis=0),
    )

    # Structures
    struct_specs = [
        ("struct_0001", "stairs", [8.6, 1.2, 0.0], [10.8, 3.2, 1.25], 12),
        ("struct_0002", "door", [5.2, 3.35, 0.0], [6.2, 3.55, 2.15], 9),
    ]
    structures: list[SemanticStructure] = []
    for sid, lbl, lo, hi, obs in struct_specs:
        pts = _sample_box(lo, hi, 700, rng)
        structures.append(
            SemanticStructure(
                id=sid,
                label=lbl,
                centroid=np.mean(pts, axis=0),
                aabb=fit_aabb(pts),
                observations=obs,
                confidence=0.92,
                points_map=pts,
            )
        )

    # Objects
    obj_specs = [
        ("obj_0001", "table", [2.6, -1.6, 0.0], [4.0, -0.7, 0.76], 8, 0.93, 0.0),
        ("obj_0002", "fire extinguisher", [3.05, -1.28, 0.77], [3.32, -1.02, 1.32], 6, 0.91, 0.0),
        ("obj_0003", "chair", [2.85, -0.55, 0.0], [3.40, 0.0, 0.88], 7, 0.88, 18.0),
        ("obj_0004", "chair", [3.45, -2.25, 0.0], [3.98, -1.72, 0.88], 5, 0.86, -12.0),
        ("obj_0005", "cabinet", [1.0, 2.55, 0.0], [2.4, 3.30, 1.45], 9, 0.94, 0.0),
        ("obj_0006", "potted plant", [4.55, 2.65, 0.0], [5.05, 3.15, 1.15], 6, 0.87, 0.0),
        ("obj_0007", "red toolbox", [6.6, -2.9, 0.0], [7.25, -2.4, 0.42], 4, 0.84, 22.0),
        ("obj_0008", "trash can", [6.4, 2.75, 0.0], [6.8, 3.15, 0.65], 5, 0.85, 0.0),
        ("obj_0009", "desk", [6.6, -1.5, 0.0], [8.0, -0.6, 0.78], 8, 0.92, 0.0),
        ("obj_0010", "monitor", [7.1, -1.25, 0.79], [7.65, -1.05, 1.28], 5, 0.89, 0.0),
    ]
    objects: list[SemanticObject] = []
    for oid, lbl, lo, hi, obs, conf, yaw_deg in obj_specs:
        pts = _sample_box(lo, hi, 550, rng, yaw_deg=yaw_deg)
        aabb = fit_aabb(pts)
        centroid = np.mean(pts, axis=0)
        rgb = label_to_rgb(lbl)
        objects.append(
            SemanticObject(
                id=oid,
                label=lbl,
                category_group="object",
                top_labels=[{"label": lbl, "score": conf}],
                status="confirmed",
                observations=obs,
                confidence=conf,
                centroid=centroid,
                aabb=aabb,
                yaw_obb=fit_yaw_obb(pts),
                nav_standoff_pose=compute_nav_standoff_pose(aabb, centroid, standoff_m=0.70),
                points_map=pts,
                crop_image=_make_synthetic_crop(lbl, oid, rgb),
                last_seen_ns=1796007600_000_000_000,
            )
        )

    regions = [
        Region(
            id="reg_0001",
            name="work_area",
            polygon_xy=[[-1.0, -3.5], [5.5, -3.5], [5.5, 3.5], [-1.0, 3.5]],
            object_ids=["obj_0001", "obj_0002", "obj_0003", "obj_0004", "obj_0005", "obj_0006"],
        ),
        Region(
            id="reg_0002",
            name="corridor_east",
            polygon_xy=[[5.5, -3.5], [11.0, -3.5], [11.0, 3.5], [5.5, 3.5]],
            object_ids=["obj_0007", "obj_0008", "obj_0009", "obj_0010"],
        ),
    ]

    edges = build_spatial_edges(objects, structures)
    sg = SemanticSceneGraph(
        frame_id="map",
        source={
            "slam": "demo_synthetic (replace with fast_livo2 + go2_slam_backend)",
            "mode": "demo",
            "keyframes": 24,
        },
        objects=objects,
        structures=structures,
        regions=regions,
        edges=edges,
    )
    json_path = sg.save(out)

    # Also write 3 sample projection overlay images so the Phase-0 tab can be previewed immediately
    proj_dir = out / "proj_verify"
    proj_dir.mkdir(exist_ok=True)
    for k in range(3):
        cv2.imwrite(str(proj_dir / f"proj_{k:04d}.png"), _make_demo_projection_image(k))

    print(f"[demo_scene] Generated demo semantic map at {out} ({len(objects)} objects, {len(structures)} structures)")
    return json_path


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Generate a synthetic demo 3D semantic map.")
    parser.add_argument("--out-dir", default="maps/semantic/demo_office")
    args = parser.parse_args(argv)
    generate_demo_scene(args.out_dir)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
