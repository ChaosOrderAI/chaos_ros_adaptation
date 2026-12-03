"""Real-time ROS 2 FAST-LIVO2 topic subscriber, global non-dropping 3cm voxel map accumulator,
and non-blocking background COLMAP keyframe recorder."""

from __future__ import annotations

from collections import deque
from dataclasses import dataclass
import json
from pathlib import Path
import queue
import shutil
import struct
import threading
import time
from typing import Any

import cv2
import numpy as np
from scipy.spatial.transform import Rotation

from ..core.calibration import CameraCalibration, RigidTransform, load_calibration
from ..core.online_worker import OnlinePanopticWorker
from ..core.scene_graph import write_pcd_xyzrgb


def _height_colorize(pts_xyz: np.ndarray, subtle: bool = False) -> np.ndarray:
    """Colorize XYZ points by height Z (subtle slate for hybrid 360° fill, or TURBO for lidar-only)."""
    if pts_xyz.shape[0] == 0:
        return np.empty((0, 3), dtype=np.uint8)
    z = pts_xyz[:, 2]
    norm = np.clip((z + 0.5) / 3.2, 0.0, 1.0)
    if subtle:
        # Clean structural slate-blue gradient so True-RGB camera points blend naturally
        v = (68.0 + norm * 115.0).astype(np.uint8)
        b = np.clip(v.astype(np.int32) + 18, 0, 255).astype(np.uint8)
        return np.column_stack([v, v, b])
    gray = (norm * 255.0).astype(np.uint8).reshape(-1, 1)
    bgr = cv2.applyColorMap(gray, cv2.COLORMAP_TURBO).reshape(-1, 3)
    return np.ascontiguousarray(bgr[:, ::-1])


def _pack_voxel_keys(pts: np.ndarray, voxel_m: float) -> np.ndarray:
    inv_v = 1.0 / float(voxel_m)
    ix = (np.floor(pts[:, 0] * inv_v).astype(np.int64) + 524288) & 0x1FFFFF
    iy = (np.floor(pts[:, 1] * inv_v).astype(np.int64) + 524288) & 0x1FFFFF
    iz = (np.floor(pts[:, 2] * inv_v).astype(np.int64) + 524288) & 0x1FFFFF
    return (ix << 42) | (iy << 21) | iz


def _decode_pc2_xyzrgb(msg) -> tuple[np.ndarray, np.ndarray, np.ndarray | None, bool]:
    """Decode PointCloud2 into (Nx3 float32 XYZ, Nx3 uint8 RGB, intensity_or_None, has_rgb)."""
    n_pts = int(msg.width) * int(msg.height)
    if n_pts == 0:
        return np.empty((0, 3), dtype=np.float32), np.empty((0, 3), dtype=np.uint8), None, False

    offsets = {str(f.name): int(f.offset) for f in msg.fields}
    if not {"x", "y", "z"}.issubset(offsets):
        return np.empty((0, 3), dtype=np.float32), np.empty((0, 3), dtype=np.uint8), None, False

    point_step = int(msg.point_step)
    has_rgb = "rgb" in offsets or "rgba" in offsets
    has_inten = "intensity" in offsets

    names = ["x", "y", "z"]
    formats = ["<f4", "<f4", "<f4"]
    offs = [offsets["x"], offsets["y"], offsets["z"]]
    if "rgb" in offsets:
        names.append("rgb")
        formats.append("<u4")
        offs.append(offsets["rgb"])
    elif "rgba" in offsets:
        names.append("rgb")
        formats.append("<u4")
        offs.append(offsets["rgba"])
    if has_inten:
        names.append("intensity")
        formats.append("<f4")
        offs.append(offsets["intensity"])

    dtype = np.dtype({"names": names, "formats": formats, "offsets": offs, "itemsize": point_step})
    arr = np.frombuffer(msg.data, dtype=dtype, count=n_pts)
    pts = np.column_stack([arr["x"], arr["y"], arr["z"]]).astype(np.float32)
    finite = np.all(np.isfinite(pts), axis=1)
    pts = pts[finite]

    if pts.shape[0] == 0:
        return np.empty((0, 3), dtype=np.float32), np.empty((0, 3), dtype=np.uint8), None, has_rgb

    inten = arr["intensity"][finite].astype(np.float32) if has_inten else None
    if has_rgb:
        packed = arr["rgb"][finite]
        r = ((packed >> 16) & 0xFF).astype(np.uint8)
        g = ((packed >> 8) & 0xFF).astype(np.uint8)
        b = (packed & 0xFF).astype(np.uint8)
        rgb = np.column_stack([r, g, b])
    else:
        rgb = _height_colorize(pts, subtle=False)
    return np.ascontiguousarray(pts, dtype=np.float32), np.ascontiguousarray(rgb, dtype=np.uint8), inten, has_rgb


def _intensity_slate_rgb(pts: np.ndarray, inten: np.ndarray | None) -> np.ndarray:
    """Shade 360° non-camera LiDAR points by reflectivity + height so walls/objects look crisp."""
    if pts.shape[0] == 0:
        return np.empty((0, 3), dtype=np.uint8)
    if inten is not None and inten.shape[0] == pts.shape[0]:
        norm_i = np.clip(inten / 85.0, 0.0, 1.0)
        norm_z = np.clip((pts[:, 2] + 0.5) / 3.2, 0.0, 1.0)
        lum = (58.0 + 115.0 * norm_i + 35.0 * norm_z).astype(np.uint8)
        b = np.clip(lum.astype(np.int32) + 16, 0, 255).astype(np.uint8)
        return np.column_stack([lum, lum, b])
    return _height_colorize(pts, subtle=True)


def _decode_ros_image_bgr(msg) -> np.ndarray | None:
    enc = str(msg.encoding).lower()
    h, w = int(msg.height), int(msg.width)
    if h == 0 or w == 0:
        return None
    buf = np.frombuffer(msg.data, dtype=np.uint8)
    step = int(msg.step)
    if enc == "bgr8":
        return buf.reshape(h, step)[:, : w * 3].reshape(h, w, 3).copy()
    if enc == "rgb8":
        rgb = buf.reshape(h, step)[:, : w * 3].reshape(h, w, 3)
        return cv2.cvtColor(rgb, cv2.COLOR_RGB2BGR)
    if enc in ("mono8", "8uc1"):
        gray = buf.reshape(h, step)[:, :w]
        return cv2.cvtColor(gray, cv2.COLOR_GRAY2BGR)
    if enc in ("bayer_rggb8", "bayerrg8"):
        raw = buf.reshape(h, step)[:, :w]
        return cv2.cvtColor(raw, cv2.COLOR_BAYER_BG2BGR)
    if enc in ("bayer_bggr8", "bayerbg8"):
        raw = buf.reshape(h, step)[:, :w]
        return cv2.cvtColor(raw, cv2.COLOR_BAYER_RG2BGR)
    return None


@dataclass
class _CloudChunk:
    seq: int
    pts: np.ndarray  # (M, 3) float32
    rgb: np.ndarray  # (M, 3) uint8


class _GlobalVoxelStream:
    """Global spatial-voxel deduplicated stream: previously mapped rooms NEVER drop out!

    Uses a fixed 2^21-slot (2,097,152) vectorized hash table (~18 MB RAM):
      - Stationary / re-observed voxels emit ZERO duplicate points.
      - When `allow_rgb_upgrade=True` (hybrid mode), a True-RGB camera observation
        upgrades a previously LiDAR-only voxel in-place and emits the colored point!
    """

    TABLE_BITS = 21
    TABLE_SIZE = 1 << TABLE_BITS
    TABLE_MASK = TABLE_SIZE - 1

    def __init__(self, voxel_m: float = 0.03, max_points: int = 1_200_000, table_bits: int = 21) -> None:
        self.TABLE_BITS = int(table_bits)
        self.TABLE_SIZE = 1 << self.TABLE_BITS
        self.TABLE_MASK = self.TABLE_SIZE - 1
        self.voxel_m = float(voxel_m)
        self.max_points = int(max_points)
        self._slot_keys = np.full(self.TABLE_SIZE, -1, dtype=np.int64)
        self._slot_is_rgb = np.zeros(self.TABLE_SIZE, dtype=np.bool_)
        self._slot_xyz = np.zeros((self.TABLE_SIZE, 3), dtype=np.float32)
        self._slot_rgb = np.zeros((self.TABLE_SIZE, 3), dtype=np.uint8)
        self._occ_buf = np.empty(self.TABLE_SIZE, dtype=np.int32)
        self._occ_len = 0

        self.chunks: deque[_CloudChunk] = deque()
        self.total_points = 0
        self.unique_voxels = 0
        self.latest_seq = 0
        self.scan_count = 0
        self.last_rx_time = 0.0
        self.dropped_before_seq = 0
        self._rx_times: deque[float] = deque(maxlen=25)

    def clear(self) -> None:
        self._slot_keys.fill(-1)
        self._slot_is_rgb.fill(False)
        self._occ_len = 0
        self.chunks.clear()
        self.total_points = 0
        self.unique_voxels = 0
        self.latest_seq += 1
        self.dropped_before_seq = self.latest_seq

    def push(
        self,
        pts: np.ndarray,
        rgb: np.ndarray,
        is_rgb_obs: bool = True,
        force_color_update: bool = False,
        update_rx_stats: bool = True,
    ) -> None:
        if pts.shape[0] == 0:
            return
        if update_rx_stats:
            now = time.monotonic()
            self.scan_count += 1
            self.last_rx_time = now
            self._rx_times.append(now)

        if self.voxel_m > 0.0:
            packed = _pack_voxel_keys(pts, self.voxel_m)
            slots = (
                (packed.astype(np.uint64) * np.uint64(2654435761)) >> np.uint64(64 - self.TABLE_BITS)
            ) & np.uint64(self.TABLE_MASK)
            slots = slots.astype(np.int64)
            u_slots, u_idx = np.unique(slots, return_index=True)
            u_keys = packed[u_idx]
            u_pts = pts[u_idx]
            u_rgb = rgb[u_idx]

            existing_keys = self._slot_keys[u_slots]
            is_empty_or_diff = existing_keys != u_keys
            if force_color_update:
                color_changed = np.any(self._slot_rgb[u_slots] != u_rgb, axis=1)
                emit_mask = is_empty_or_diff | (~self._slot_is_rgb[u_slots]) | color_changed
            elif is_rgb_obs:
                # Emit if voxel is unseen OR was previously LiDAR-only (upgrade to True RGB!)
                emit_mask = is_empty_or_diff | (~self._slot_is_rgb[u_slots])
            else:
                # LiDAR-only never overwrites an existing True-RGB/segmented voxel in the same cell
                emit_mask = is_empty_or_diff & (~self._slot_is_rgb[u_slots])

            if not np.any(emit_mask):
                return

            newly_occupied = emit_mask & (existing_keys == -1)
            n_new_occ = int(np.sum(newly_occupied))
            if n_new_occ > 0:
                new_slots = u_slots[newly_occupied].astype(np.int32)
                end_occ = min(self.TABLE_SIZE, self._occ_len + n_new_occ)
                take_occ = end_occ - self._occ_len
                if take_occ > 0:
                    self._occ_buf[self._occ_len : end_occ] = new_slots[:take_occ]
                    self._occ_len = end_occ
                self.unique_voxels += n_new_occ

            upd_slots = u_slots[emit_mask]
            if force_color_update:
                # Keep exact stored XYZ on in-place color upgrades so WebGL LEQUAL overwrites cleanly!
                same_cell = (~is_empty_or_diff)[emit_mask]
                pts_merged = np.where(same_cell[:, None], self._slot_xyz[upd_slots], u_pts[emit_mask])
                pts_emit = np.ascontiguousarray(pts_merged, dtype=np.float32)
            else:
                pts_emit = np.ascontiguousarray(u_pts[emit_mask], dtype=np.float32)
            rgb_emit = np.ascontiguousarray(u_rgb[emit_mask], dtype=np.uint8)

            self._slot_keys[upd_slots] = u_keys[emit_mask]
            self._slot_xyz[upd_slots] = pts_emit
            self._slot_rgb[upd_slots] = rgb_emit
            if is_rgb_obs or force_color_update:
                self._slot_is_rgb[upd_slots] = True
        else:
            pts_emit = np.ascontiguousarray(pts, dtype=np.float32)
            rgb_emit = np.ascontiguousarray(rgb, dtype=np.uint8)
            self.unique_voxels += int(pts_emit.shape[0])

        self.latest_seq += 1
        self.chunks.append(_CloudChunk(seq=self.latest_seq, pts=pts_emit, rgb=rgb_emit))
        self.total_points += int(pts_emit.shape[0])

        while self.total_points > self.max_points and len(self.chunks) > 1:
            old = self.chunks.popleft()
            self.total_points -= int(old.pts.shape[0])
            self.dropped_before_seq = old.seq

    def export_all_voxels(self) -> tuple[np.ndarray, np.ndarray]:
        """Return all unique occupied voxels (XYZ float32, RGB uint8) in O(occupied) time."""
        if self._occ_len > 0:
            occ = self._occ_buf[: self._occ_len]
            return self._slot_xyz[occ].copy(), self._slot_rgb[occ].copy()
        valid = self._slot_keys != -1
        if not np.any(valid):
            return np.empty((0, 3), dtype=np.float32), np.empty((0, 3), dtype=np.uint8)
        return self._slot_xyz[valid].copy(), self._slot_rgb[valid].copy()

    def hz(self) -> float:
        if len(self._rx_times) < 2:
            return 0.0
        dt = self._rx_times[-1] - self._rx_times[0]
        if dt <= 1e-3 or (time.monotonic() - self._rx_times[-1]) > 3.0:
            return 0.0
        return float((len(self._rx_times) - 1) / dt)

    def select_since(self, since_seq: int) -> tuple[int, int, np.ndarray, np.ndarray]:
        reset = 1 if (since_seq <= 0 or since_seq < self.dropped_before_seq or since_seq > self.latest_seq) else 0
        selected = list(self.chunks) if reset else [c for c in self.chunks if c.seq > since_seq]
        if not selected:
            return reset, self.latest_seq, np.empty((0, 3), dtype=np.float32), np.empty((0, 3), dtype=np.uint8)
        if len(selected) == 1:
            return reset, self.latest_seq, selected[0].pts, selected[0].rgb
        pts = np.concatenate([c.pts for c in selected], axis=0)
        rgb = np.concatenate([c.rgb for c in selected], axis=0)
        return reset, self.latest_seq, pts, rgb

    def pack_since(self, since_seq: int) -> bytes:
        reset, seq, pts, rgb = self.select_since(since_seq)
        n = int(pts.shape[0])
        if n == 0:
            return struct.pack("<III", reset, seq, 0)
        return (
            struct.pack("<III", reset, seq, n)
            + pts.astype("<f4", copy=False).tobytes()
            + rgb.astype(np.uint8, copy=False).tobytes()
        )


class AsyncColmapRecorder:
    """Non-blocking background worker saving motion-gated undistorted keyframes in COLMAP format."""

    def __init__(
        self,
        out_dir: Path,
        calib: CameraCalibration,
        min_trans_m: float = 0.25,
        min_rot_deg: float = 12.0,
    ) -> None:
        self.out_dir = out_dir
        self.calib = calib
        self.min_trans_m = float(min_trans_m)
        self.min_rot_deg = float(min_rot_deg)

        self._q: queue.Queue[tuple[np.ndarray, RigidTransform] | None] = queue.Queue(maxsize=8)
        self._pose_lock = threading.Lock()
        self._last_pose: RigidTransform | None = None
        self._saved_count = 0
        self._thread = threading.Thread(target=self._worker, name="async_colmap_rec", daemon=True)
        self._reset_dirs()
        self._thread.start()

    def _reset_dirs(self) -> None:
        if self.out_dir.exists():
            imgs = list((self.out_dir / "images").glob("*")) if (self.out_dir / "images").exists() else []
            if len(imgs) > 1:
                prev_dir = self.out_dir.parent / f"{self.out_dir.name}_prev"
                if prev_dir.exists():
                    shutil.rmtree(prev_dir, ignore_errors=True)
                shutil.move(str(self.out_dir), str(prev_dir))
            else:
                shutil.rmtree(self.out_dir, ignore_errors=True)
        (self.out_dir / "images").mkdir(parents=True, exist_ok=True)
        (self.out_dir / "sparse" / "0").mkdir(parents=True, exist_ok=True)
        with (self.out_dir / "sparse" / "0" / "images.txt").open("w", encoding="utf-8") as f:
            f.write("# Image list with two lines of data per image:\n")
            f.write("#   IMAGE_ID, QW, QX, QY, QZ, TX, TY, TZ, CAMERA_ID, NAME\n")

    def clear(self) -> None:
        while not self._q.empty():
            try:
                self._q.get_nowait()
            except queue.Empty:
                break
        with self._pose_lock:
            self._last_pose = None
            self._saved_count = 0
        self._reset_dirs()

    def needs_keyframe(self, T_odom_imu: RigidTransform) -> bool:
        with self._pose_lock:
            if self._last_pose is None:
                return True
            dt = float(np.linalg.norm(T_odom_imu.t - self._last_pose.t))
            drot = T_odom_imu.rotation_angle_deg(self._last_pose)
            return dt >= self.min_trans_m or drot >= self.min_rot_deg

    def maybe_enqueue(self, raw_bgr: np.ndarray, T_odom_imu: RigidTransform) -> None:
        with self._pose_lock:
            if self._last_pose is not None:
                dt = float(np.linalg.norm(T_odom_imu.t - self._last_pose.t))
                drot = T_odom_imu.rotation_angle_deg(self._last_pose)
                if dt < self.min_trans_m and drot < self.min_rot_deg:
                    return
            try:
                self._q.put_nowait((raw_bgr, T_odom_imu))
                self._last_pose = T_odom_imu
            except queue.Full:
                pass

    @property
    def saved_count(self) -> int:
        return self._saved_count

    def stop(self) -> None:
        try:
            self._q.put_nowait(None)
        except queue.Full:
            pass
        self._thread.join(timeout=2.0)

    def _worker(self) -> None:
        images_txt = self.out_dir / "sparse" / "0" / "images.txt"
        while True:
            item = self._q.get()
            if item is None:
                break
            raw_bgr, T_odom_imu = item
            try:
                undist = self.calib.undistort_image(raw_bgr)
                self._saved_count += 1
                idx = self._saved_count
                fname = f"{idx:05d}.jpg"
                cv2.imwrite(
                    str(self.out_dir / "images" / fname),
                    undist,
                    [int(cv2.IMWRITE_JPEG_QUALITY), 93],
                )
                T_cam_odom = self.calib.T_cam_odom(T_odom_imu)
                qx, qy, qz, qw = Rotation.from_matrix(T_cam_odom.R).as_quat()
                tx, ty, tz = T_cam_odom.t
                with images_txt.open("a", encoding="utf-8") as f:
                    f.write(
                        f"{idx} {qw:.6f} {qx:.6f} {qy:.6f} {qz:.6f} "
                        f"{tx:.6f} {ty:.6f} {tz:.6f} 1 {fname}\n0.0 0.0 -1\n"
                    )
            except Exception:
                pass


class LiveLivoAccumulator:
    """Thread-safe global non-dropping point cloud + pose + path + camera preview container."""

    def __init__(
        self,
        voxel_m: float = 0.03,
        max_points: int = 1_200_000,
        enable_online_streams: bool = True,
    ) -> None:
        self._lock = threading.Lock()
        self.ros_connected = False
        # Hybrid stream fuses 360° Mid-360 geometry + True-RGB camera color in one 3cm global voxel map!
        self.hybrid_stream = _GlobalVoxelStream(voxel_m=voxel_m, max_points=max_points)
        self.rgb_stream = _GlobalVoxelStream(voxel_m=voxel_m, max_points=max_points)
        self.lidar_stream = _GlobalVoxelStream(voxel_m=voxel_m, max_points=max_points)
        if enable_online_streams:
            self.semantic_stream = _GlobalVoxelStream(voxel_m=voxel_m, max_points=max_points)
            self.panoptic_stream = _GlobalVoxelStream(voxel_m=voxel_m, max_points=max_points)
        else:
            # Tiny placeholder streams when --no-online-3d is active (saves ~112 MB RAM).
            self.semantic_stream = _GlobalVoxelStream(voxel_m=voxel_m, max_points=1024, table_bits=10)
            self.panoptic_stream = _GlobalVoxelStream(voxel_m=voxel_m, max_points=1024, table_bits=10)

        self.pose: dict[str, Any] | None = None
        self.trunk_pose: dict[str, Any] | None = None
        self.joint_positions: dict[str, float] = {}
        self.latest_T_odom_imu: RigidTransform | None = None
        self.latest_odom_mono: float = 0.0
        self.path_pts: list[list[float]] = []
        self._odom_trail: list[list[float]] = []

        self._img_jpeg: bytes | None = None
        self._img_source: str = ""
        self._img_seq: int = 0
        self._img_last_rgb_time: float = 0.0
        self.kf_recorder: AsyncColmapRecorder | None = None
        self.online_worker: OnlinePanopticWorker | None = None
        self._online_stats: dict[str, Any] = {"online_3d_active": False}
        self._live_entities: list[dict[str, Any]] = []
        self._ros_pub_seq: int = 0
        self._pending_goals: list[tuple[float, float, float, str]] = []
        # Manual drive command (vx, vy, wz, monotonic deadline); watchdog-expired -> stop.
        self._drive_cmd: tuple[float, float, float, float] = (0.0, 0.0, 0.0, 0.0)
        self.drive_hook = None
        self._pending_vlm_instructions: list[str] = []
        self._vlm_status: dict[str, Any] | None = None
        self._vlm_grounded_jpeg: bytes | None = None
        self._vlm_grounded_seq: int = 0
        self._planned_route: list[list[float]] = []
        self._latest_sem_delta: tuple[np.ndarray, np.ndarray, int] | None = None
        self._clear_epoch: int = 0

    def get_clear_epoch(self) -> int:
        with self._lock:
            return self._clear_epoch

    def push_cloud(
        self,
        pts: np.ndarray,
        rgb: np.ndarray,
        is_rgb: bool,
        intensity: np.ndarray | None = None,
    ) -> None:
        # Only camera-fused (RGB) points go into the exported / semantic maps.
        # Un-fused LiDAR-only points are kept solely in lidar_stream (raw view).
        slate_rgb = _intensity_slate_rgb(pts, intensity)
        with self._lock:
            if is_rgb:
                self.rgb_stream.push(pts, rgb, is_rgb_obs=True)
                self.hybrid_stream.push(pts, rgb, is_rgb_obs=True)
                if self.online_worker is not None:
                    # Immediate 10 Hz unsegmented geometry preview; OnlinePanopticWorker paints colors in-place!
                    self.semantic_stream.push(pts, slate_rgb, is_rgb_obs=False)
                    self.panoptic_stream.push(pts, slate_rgb, is_rgb_obs=False)
            else:
                self.lidar_stream.push(pts, rgb, is_rgb_obs=False)

    def export_hybrid_cloud(self) -> tuple[np.ndarray, np.ndarray]:
        with self._lock:
            return self.hybrid_stream.export_all_voxels()

    def save_hybrid_pcd(self, out_path: Path) -> int:
        pts, rgb = self.export_hybrid_cloud()
        if pts.shape[0] == 0:
            return 0
        write_pcd_xyzrgb(out_path, pts, rgb)
        return int(pts.shape[0])

    def sample_online_submap(
        self,
        half_xy_m: float = 4.5,
        z_min_m: float = -2.2,
        z_max_m: float = 2.8,
        max_points: int = 85_000,
        prefer_unsegmented_seed: bool = False,
        min_points: int = 48,
        last_scan_seen: int = 0,
    ) -> tuple[np.ndarray, np.ndarray, np.ndarray | None, int]:
        """Fast `<0.5 ms` snapshot of active or unsegmented local 3cm voxels for GPU inference."""
        empty_pts = np.empty((0, 3), dtype=np.float32)
        empty_rgb = np.empty((0, 3), dtype=np.uint8)
        with self._lock:
            hs = self.hybrid_stream
            ss = self.semantic_stream
            if hs._occ_len < min_points:
                return empty_pts, empty_rgb, None, hs.scan_count

            occ_slots = hs._occ_buf[: hs._occ_len]
            all_xyz = hs._slot_xyz[occ_slots]
            unseg_mask = ~ss._slot_is_rgb[occ_slots]
            cur_scans = max(self.lidar_stream.scan_count, self.rgb_stream.scan_count, hs.scan_count)

            center: np.ndarray | None = None
            if not prefer_unsegmented_seed:
                if self.latest_T_odom_imu is not None:
                    center = self.latest_T_odom_imu.t.astype(np.float32)
                elif hs.chunks:
                    center = np.mean(hs.chunks[-1].pts, axis=0).astype(np.float32)

                if center is not None:
                    in_local = (
                        (np.abs(all_xyz[:, 0] - center[0]) <= half_xy_m)
                        & (np.abs(all_xyz[:, 1] - center[1]) <= half_xy_m)
                        & (all_xyz[:, 2] >= center[2] + z_min_m)
                        & (all_xyz[:, 2] <= center[2] + z_max_m)
                    )
                    n_local_unseg = int(np.sum(unseg_mask & in_local))
                    has_new_scans = cur_scans > last_scan_seen
                    if int(np.sum(in_local)) >= min_points and (n_local_unseg >= 16 or has_new_scans):
                        sel = occ_slots[in_local]
                        pts_out = hs._slot_xyz[sel].copy()
                        rgb_out = hs._slot_rgb[sel].copy()
                        trail = np.asarray(self._odom_trail, dtype=np.float32) if self._odom_trail else (
                            center.reshape(1, 3)
                        )
                        if len(pts_out) > max_points:
                            step = np.linspace(0, len(pts_out) - 1, max_points, dtype=np.int64)
                            pts_out, rgb_out = pts_out[step], rgb_out[step]
                        return pts_out, rgb_out, trail, cur_scans

            # Fallback / catch-up: pick an unsegmented distant voxel region if any remain
            unseg_indices = np.flatnonzero(unseg_mask)
            if len(unseg_indices) < 16:
                return empty_pts, empty_rgb, None, cur_scans

            seed_xyz = all_xyz[unseg_indices[len(unseg_indices) // 2]]
            in_patch = (
                (np.abs(all_xyz[:, 0] - seed_xyz[0]) <= half_xy_m)
                & (np.abs(all_xyz[:, 1] - seed_xyz[1]) <= half_xy_m)
                & (all_xyz[:, 2] >= seed_xyz[2] + z_min_m)
                & (all_xyz[:, 2] <= seed_xyz[2] + z_max_m)
            )
            if int(np.sum(in_patch)) < min_points:
                return empty_pts, empty_rgb, None, cur_scans

            sel = occ_slots[in_patch]
            pts_out = hs._slot_xyz[sel].copy()
            rgb_out = hs._slot_rgb[sel].copy()
            trail = np.asarray(self._odom_trail, dtype=np.float32) if self._odom_trail else None
            if len(pts_out) > max_points:
                step = np.linspace(0, len(pts_out) - 1, max_points, dtype=np.int64)
                pts_out, rgb_out = pts_out[step], rgb_out[step]
            return pts_out, rgb_out, trail, cur_scans

    def apply_online_segmentation(
        self,
        pts: np.ndarray,
        sem_rgb: np.ndarray,
        pan_rgb: np.ndarray,
        entities: list[dict[str, Any]],
        stats: dict[str, Any],
        expected_epoch: int | None = None,
    ) -> bool:
        with self._lock:
            if expected_epoch is not None and expected_epoch != self._clear_epoch:
                return False
            self.semantic_stream.push(
                pts, sem_rgb, is_rgb_obs=True, force_color_update=True, update_rx_stats=False
            )
            self.panoptic_stream.push(
                pts, pan_rgb, is_rgb_obs=True, force_color_update=True, update_rx_stats=False
            )
            self._live_entities = entities
            self._online_stats = stats
            self._ros_pub_seq += 1
            self._latest_sem_delta = (pts, sem_rgb, self._ros_pub_seq)
            return True

    def pop_ros_sem_update(self, last_seq: int) -> tuple[int, np.ndarray, np.ndarray, list[dict[str, Any]]] | None:
        with self._lock:
            if self._latest_sem_delta is None or self._latest_sem_delta[2] <= last_seq:
                return None
            pts, rgb, seq = self._latest_sem_delta
            return seq, pts, rgb, list(self._live_entities)

    def push_odom(self, pos_xyz: tuple[float, float, float], quat_wxyz: tuple[float, float, float, float]) -> None:
        qw, qx, qy, qz = quat_wxyz
        yaw = float(np.arctan2(2.0 * (qw * qz + qx * qy), 1.0 - 2.0 * (qy * qy + qz * qz)))
        x, y, z = float(pos_xyz[0]), float(pos_xyz[1]), float(pos_xyz[2])
        T_oi = RigidTransform.from_quat_wxyz(qw, qx, qy, qz, np.array([x, y, z], dtype=np.float64))
        now = time.monotonic()
        with self._lock:
            self.latest_T_odom_imu = T_oi
            self.latest_odom_mono = now
            self.pose = {
                "x": round(x, 4),
                "y": round(y, 4),
                "z": round(z, 4),
                "qw": round(float(qw), 5),
                "qx": round(float(qx), 5),
                "qy": round(float(qy), 5),
                "qz": round(float(qz), 5),
                "yaw_rad": round(yaw, 4),
                "t": now,
            }
            if not self._odom_trail:
                self._odom_trail.append([round(x, 3), round(y, 3), round(z, 3)])
            else:
                lx, ly, lz = self._odom_trail[-1]
                if (x - lx) ** 2 + (y - ly) ** 2 + (z - lz) ** 2 >= 0.05 * 0.05:
                    self._odom_trail.append([round(x, 3), round(y, 3), round(z, 3)])
                    if len(self._odom_trail) > 4000:
                        self._odom_trail = self._odom_trail[::2]

    def push_trunk_odom(self, pos_xyz: tuple[float, float, float], quat_wxyz: tuple[float, float, float, float]) -> None:
        qw, qx, qy, qz = quat_wxyz
        with self._lock:
            self.trunk_pose = {
                "x": round(float(pos_xyz[0]), 4),
                "y": round(float(pos_xyz[1]), 4),
                "z": round(float(pos_xyz[2]), 4),
                "qw": round(float(qw), 5),
                "qx": round(float(qx), 5),
                "qy": round(float(qy), 5),
                "qz": round(float(qz), 5),
            }

    def push_joints(self, names: list[str], positions: list[float]) -> None:
        with self._lock:
            for k, v in zip(names, positions):
                self.joint_positions[k] = round(float(v), 4)

    MAX_DRIVE_LIN = 0.6
    MAX_DRIVE_ANG = 1.0
    DRIVE_TTL_S = 0.4

    def set_drive(self, vx: float, vy: float, wz: float) -> tuple[float, float, float]:
        clamp = lambda v, m: max(-m, min(m, float(v)))
        vx, vy, wz = clamp(vx, self.MAX_DRIVE_LIN), clamp(vy, self.MAX_DRIVE_LIN), clamp(wz, self.MAX_DRIVE_ANG)
        with self._lock:
            self._drive_cmd = (vx, vy, wz, time.monotonic() + self.DRIVE_TTL_S)
        hook = self.drive_hook
        if hook is not None:
            try:
                hook(vx, vy, wz)  # publish right now; do not wait for any timer
            except Exception:
                pass
        return vx, vy, wz

    def get_drive(self) -> tuple[float, float, float]:
        with self._lock:
            vx, vy, wz, deadline = self._drive_cmd
        if time.monotonic() > deadline:
            return 0.0, 0.0, 0.0
        return vx, vy, wz

    def enqueue_goal(self, x: float, y: float, z: float, frame_id: str = "map") -> None:
        with self._lock:
            self._pending_goals.append((float(x), float(y), float(z), str(frame_id or "map")))

    def pop_pending_goals(self) -> list[tuple[float, float, float, str]]:
        with self._lock:
            out = list(self._pending_goals)
            self._pending_goals.clear()
            return out

    def enqueue_vlm_instruction(self, instruction: str) -> None:
        txt = str(instruction or "").strip()
        if not txt:
            return
        with self._lock:
            self._pending_vlm_instructions.append(txt)

    def pop_pending_vlm_instructions(self) -> list[str]:
        with self._lock:
            out = list(self._pending_vlm_instructions)
            self._pending_vlm_instructions.clear()
            return out

    def push_vlm_status(self, payload: dict[str, Any]) -> None:
        with self._lock:
            self._vlm_status = payload

    def push_vlm_grounded_image(self, bgr: np.ndarray) -> None:
        ok, buf = cv2.imencode(".jpg", bgr, [int(cv2.IMWRITE_JPEG_QUALITY), 82])
        if not ok:
            return
        with self._lock:
            self._vlm_grounded_jpeg = buf.tobytes()
            self._vlm_grounded_seq += 1

    def get_vlm_grounded_jpeg(self) -> bytes | None:
        with self._lock:
            return self._vlm_grounded_jpeg

    def push_planned_route(self, pts_xyz: list[list[float]]) -> None:
        if len(pts_xyz) > 600:
            step = max(1, len(pts_xyz) // 600)
            pts_xyz = pts_xyz[::step] + [pts_xyz[-1]]
        with self._lock:
            self._planned_route = [
                [round(float(p[0]), 3), round(float(p[1]), 3), round(float(p[2]), 3)]
                for p in pts_xyz
            ]

    def push_path(self, pts_xyz: list[list[float]]) -> None:
        if len(pts_xyz) > 3000:
            step = max(1, len(pts_xyz) // 3000)
            pts_xyz = pts_xyz[::step] + [pts_xyz[-1]]
        with self._lock:
            self.path_pts = [[round(float(p[0]), 3), round(float(p[1]), 3), round(float(p[2]), 3)] for p in pts_xyz]

    def push_image(self, bgr: np.ndarray, source: str) -> None:
        now = time.monotonic()
        with self._lock:
            if source == "camera_raw" and (now - self._img_last_rgb_time) < 2.0:
                return
            if source == "rgb_img":
                self._img_last_rgb_time = now

        h, w = bgr.shape[:2]
        if w > 640:
            nh = max(1, int(round(h * 640.0 / w)))
            bgr = cv2.resize(bgr, (640, nh), interpolation=cv2.INTER_AREA)
        ok, buf = cv2.imencode(".jpg", bgr, [int(cv2.IMWRITE_JPEG_QUALITY), 76])
        if not ok:
            return
        with self._lock:
            self._img_jpeg = buf.tobytes()
            self._img_source = source
            self._img_seq += 1

    def clear(self) -> None:
        with self._lock:
            self._clear_epoch += 1
            self.hybrid_stream.clear()
            self.rgb_stream.clear()
            self.lidar_stream.clear()
            self.semantic_stream.clear()
            self.panoptic_stream.clear()
            self.pose = None
            self.latest_T_odom_imu = None
            self.latest_odom_mono = 0.0
            self.path_pts = []
            self._odom_trail = []
            self._live_entities = []
            self._latest_sem_delta = None
            self._online_stats = {"online_3d_active": False}
            if self.kf_recorder is not None:
                self.kf_recorder.clear()
        if self.online_worker is not None:
            self.online_worker.clear()

    def _select_stream(self, requested: str) -> tuple[str, _GlobalVoxelStream]:
        if requested == "semantic":
            if self.online_worker is None:
                return self._select_stream("auto")
            return "semantic", self.semantic_stream
        if requested == "panoptic":
            if self.online_worker is None:
                return self._select_stream("auto")
            return "panoptic", self.panoptic_stream
        if requested == "rgb":
            return "rgb", self.rgb_stream
        if requested == "lidar":
            return "lidar", self.lidar_stream
        if requested == "hybrid":
            return "hybrid", self.hybrid_stream
        # "auto": if both 360° lidar and camera RGB are present, use full 360° + RGB hybrid!
        if self.lidar_stream.unique_voxels > 0 and self.rgb_stream.unique_voxels > 0:
            return "hybrid", self.hybrid_stream
        if self.rgb_stream.unique_voxels > 0:
            return "rgb", self.rgb_stream
        return "lidar", self.lidar_stream

    def _build_state_unlocked(self) -> dict[str, Any]:
        now = time.monotonic()
        auto_name, _ = self._select_stream("auto")
        is_live = (now - max(self.rgb_stream.last_rx_time, self.lidar_stream.last_rx_time)) < 3.0
        pose_out = {k: v for k, v in self.pose.items() if k != "t"} if self.pose is not None else None
        trail = self.path_pts if self.path_pts else self._odom_trail
        hz = max(self.lidar_stream.hz(), self.rgb_stream.hz())
        return {
            "ros_connected": self.ros_connected,
            "active": is_live,
            "auto_source": auto_name,
            "hybrid_points": self.hybrid_stream.unique_voxels,
            "rgb_points": self.rgb_stream.unique_voxels,
            "lidar_points": self.lidar_stream.unique_voxels,
            "semantic_points": self.semantic_stream.unique_voxels,
            "hybrid_seq": self.hybrid_stream.latest_seq,
            "rgb_seq": self.rgb_stream.latest_seq,
            "lidar_seq": self.lidar_stream.latest_seq,
            "semantic_seq": self.semantic_stream.latest_seq,
            "panoptic_seq": self.panoptic_stream.latest_seq,
            "scan_count": max(self.lidar_stream.scan_count, self.rgb_stream.scan_count),
            "hz": round(hz, 1),
            "saved_keyframes": self.kf_recorder.saved_count if self.kf_recorder is not None else 0,
            "pose": pose_out,
            "trunk_pose": self.trunk_pose,
            "joints": dict(self.joint_positions),
            "path": trail,
            "has_image": self._img_jpeg is not None,
            "image_source": self._img_source,
            "image_seq": self._img_seq,
            "online_3d_enabled": self.online_worker is not None and self.online_worker.cfg.enabled,
            "online_3d": self._online_stats,
            "live_entities": self._live_entities,
            "vlm": self._vlm_status,
            "has_vlm_img": self._vlm_grounded_jpeg is not None,
            "vlm_img_seq": self._vlm_grounded_seq,
            "planned_route": self._planned_route,
        }

    def get_state(self) -> dict[str, Any]:
        with self._lock:
            return self._build_state_unlocked()

    def get_cloud_binary(self, source: str = "auto", since_seq: int = 0) -> bytes:
        with self._lock:
            _, stream = self._select_stream(source)
            return stream.pack_since(since_seq)

    def get_frame_binary(self, source: str = "auto", since_seq: int = 0) -> bytes:
        with self._lock:
            st = self._build_state_unlocked()
            _, stream = self._select_stream(source)
            reset, seq, pts, rgb = stream.select_since(since_seq)

        json_raw = json.dumps(st, separators=(",", ":")).encode("utf-8")
        pad = (4 - (len(json_raw) % 4)) % 4
        if pad:
            json_raw += b" " * pad
        n = int(pts.shape[0])
        header = struct.pack("<IIII", len(json_raw), reset, seq, n)
        if n == 0:
            return header + json_raw
        return (
            header
            + json_raw
            + pts.astype("<f4", copy=False).tobytes()
            + rgb.astype(np.uint8, copy=False).tobytes()
        )

    def get_image_jpeg(self) -> bytes | None:
        with self._lock:
            return self._img_jpeg


def _build_ros_pc2_xyzrgb(pts: np.ndarray, rgb: np.ndarray, frame_id: str, stamp_msg):
    """Build `sensor_msgs/msg/PointCloud2` (XYZRGB, 16 B/pt) in `<0.5 ms`."""
    from sensor_msgs.msg import PointCloud2, PointField

    n = int(len(pts))
    msg = PointCloud2()
    msg.header.frame_id = frame_id
    msg.header.stamp = stamp_msg
    msg.height = 1
    msg.width = n
    msg.is_bigendian = False
    msg.point_step = 16
    msg.row_step = 16 * n
    msg.is_dense = True
    msg.fields = [
        PointField(name="x", offset=0, datatype=PointField.FLOAT32, count=1),
        PointField(name="y", offset=4, datatype=PointField.FLOAT32, count=1),
        PointField(name="z", offset=8, datatype=PointField.FLOAT32, count=1),
        PointField(name="rgb", offset=12, datatype=PointField.UINT32, count=1),
    ]
    if n > 0:
        packed_rgb = (
            (rgb[:, 0].astype(np.uint32) << 16)
            | (rgb[:, 1].astype(np.uint32) << 8)
            | rgb[:, 2].astype(np.uint32)
        )
        buf = np.empty((n, 4), dtype=np.float32)
        buf[:, :3] = pts
        buf[:, 3] = packed_rgb.view(np.float32)
        msg.data = buf.tobytes()
    return msg


class Ros2LiveLivoBridge:
    """Background rclpy node feeding FAST-LIVO2 live topics + async keyframe & 3D semantic publisher."""

    def __init__(
        self,
        accumulator: LiveLivoAccumulator,
        livo_config: str = "src/fast_livo2/config/go2_mid360.yaml",
        camera_config: str = "src/fast_livo2/config/camera_go2_front.yaml",
        async_colmap_dir: Path | None = None,
        maps_root: Path | None = None,
    ) -> None:
        self.acc = accumulator
        self.livo_config = livo_config
        self.camera_config = camera_config
        self.livo_log_dir = Path.home() / ".ros" / "fast_livo2" / "Log"
        self.async_colmap_dir = (
            async_colmap_dir if async_colmap_dir is not None else (self.livo_log_dir / "Colmap_async")
        )
        self.maps_root = maps_root
        self._stop_evt = threading.Event()
        self._thread: threading.Thread | None = None
        self._last_img_encode = 0.0

    def start(self) -> bool:
        if self.acc.online_worker is not None:
            self.acc.online_worker.start()

        try:
            import rclpy  # noqa: F401
        except Exception as exc:
            print(f"[live_livo_bridge] rclpy unavailable ({exc}); live ROS 2 mode disabled.")
            return False

        try:
            calib = load_calibration(self.livo_config, self.camera_config)
            self.acc.kf_recorder = AsyncColmapRecorder(self.async_colmap_dir, calib)
        except Exception as exc:
            print(f"[live_livo_bridge] Async keyframe recorder disabled ({exc}).")

        self._thread = threading.Thread(target=self._run, name="live_livo_ros2", daemon=True)
        self._thread.start()
        return True

    def stop(self) -> None:
        self._stop_evt.set()
        if self._thread is not None:
            self._thread.join(timeout=2.0)
        if self.acc.online_worker is not None:
            self.acc.online_worker.stop()
        if self.acc.kf_recorder is not None:
            self.acc.kf_recorder.stop()
        # Flush dense 3cm hybrid (360° + True RGB) global map & online 3D semantic map if scans collected
        try:
            hybrid_pcd = self.livo_log_dir / "pcd" / "hybrid_dense_map.pcd"
            n_saved = self.acc.save_hybrid_pcd(hybrid_pcd)
            if n_saved > 0:
                print(f"[live_livo_bridge] Saved dense 360°+RGB hybrid map ({n_saved} pts) -> {hybrid_pcd}")
            if (
                self.acc.online_worker is not None
                and self.maps_root is not None
                and self.acc.online_worker.panoptic_map.num_voxels >= 100
            ):
                auto_dir = self.maps_root / "live_online_latest"
                res = self.acc.online_worker.export_semantic_map(auto_dir)
                if res.get("ok"):
                    print(
                        f"[live_livo_bridge] Auto-saved online 3D panoptic map -> {auto_dir} "
                        f"(objects={res.get('objects')}, voxels={res.get('voxels')})"
                    )
        except Exception:
            pass

    def _run(self) -> None:
        import rclpy
        from geometry_msgs.msg import PoseStamped
        from nav_msgs.msg import Odometry, Path as RosPath
        from rclpy.executors import ExternalShutdownException, SingleThreadedExecutor
        from rclpy.node import Node
        from rclpy.qos import HistoryPolicy, QoSProfile, ReliabilityPolicy, qos_profile_sensor_data
        from sensor_msgs.msg import Image, JointState, PointCloud2
        from std_msgs.msg import String as RosString

        inited_here = False
        if not rclpy.ok():
            rclpy.init(args=None)
            inited_here = True

        node = Node("semantic_web_livo_bridge")
        qos_rel = QoSProfile(
            reliability=ReliabilityPolicy.RELIABLE,
            history=HistoryPolicy.KEEP_LAST,
            depth=5,
        )

        last_cloud_rgb_t = 0.0
        last_cloud_lidar_t = 0.0
        cloud_min_dt = 0.15 if self.acc.online_worker is not None else 0.25

        def on_cloud_rgb(msg: PointCloud2) -> None:
            nonlocal last_cloud_rgb_t
            now = time.monotonic()
            if (now - last_cloud_rgb_t) < cloud_min_dt:
                return
            last_cloud_rgb_t = now
            pts, rgb, _inten, _ = _decode_pc2_xyzrgb(msg)
            self.acc.push_cloud(pts, rgb, is_rgb=True)

        def on_cloud_lidar(msg: PointCloud2) -> None:
            nonlocal last_cloud_lidar_t
            now = time.monotonic()
            if (now - last_cloud_lidar_t) < cloud_min_dt:
                return
            last_cloud_lidar_t = now
            pts, rgb, inten, has_rgb = _decode_pc2_xyzrgb(msg)
            self.acc.push_cloud(pts, rgb, is_rgb=has_rgb, intensity=inten)

        def on_odom(msg: Odometry) -> None:
            p = msg.pose.pose.position
            q = msg.pose.pose.orientation
            self.acc.push_odom((p.x, p.y, p.z), (q.w, q.x, q.y, q.z))

        def on_path(msg: RosPath) -> None:
            pts = [[ps.pose.position.x, ps.pose.position.y, ps.pose.position.z] for ps in msg.poses]
            self.acc.push_path(pts)

        def on_rgb_img(msg: Image) -> None:
            now = time.monotonic()
            if (now - self._last_img_encode) < 0.095:
                return
            bgr = _decode_ros_image_bgr(msg)
            if bgr is not None:
                self._last_img_encode = now
                self.acc.push_image(bgr, "rgb_img")

        def on_cam_raw(msg: Image) -> None:
            now = time.monotonic()
            with self.acc._lock:
                T_oi = self.acc.latest_T_odom_imu
                odom_mono = self.acc.latest_odom_mono
            if (
                self.acc.kf_recorder is not None
                and T_oi is not None
                and (now - odom_mono) < 0.25
                and self.acc.kf_recorder.needs_keyframe(T_oi)
            ):
                bgr_kf = _decode_ros_image_bgr(msg)
                if bgr_kf is not None:
                    self.acc.kf_recorder.maybe_enqueue(bgr_kf, T_oi)

            if (now - self._last_img_encode) < 0.12:
                return
            bgr = _decode_ros_image_bgr(msg)
            if bgr is not None:
                self._last_img_encode = now
                self.acc.push_image(bgr, "camera_raw")

        def on_body_odom(msg: Odometry) -> None:
            p = msg.pose.pose.position
            q = msg.pose.pose.orientation
            self.acc.push_trunk_odom((p.x, p.y, p.z), (q.w, q.x, q.y, q.z))

        def on_joints(msg: JointState) -> None:
            if msg.name and msg.position:
                self.acc.push_joints(list(msg.name), list(msg.position))

        def on_vlm_status(msg: RosString) -> None:
            try:
                self.acc.push_vlm_status(json.loads(msg.data))
            except Exception:
                pass

        def on_vlm_grounded_img(msg: Image) -> None:
            bgr = _decode_ros_image_bgr(msg)
            if bgr is not None:
                self.acc.push_vlm_grounded_image(bgr)

        def on_initial_path(msg: RosPath) -> None:
            pts = [[ps.pose.position.x, ps.pose.position.y, ps.pose.position.z] for ps in msg.poses]
            self.acc.push_planned_route(pts)

        node.create_subscription(PointCloud2, "/cloud_registered_rgb", on_cloud_rgb, qos_rel)
        node.create_subscription(PointCloud2, "/cloud_registered", on_cloud_lidar, qos_rel)
        node.create_subscription(Odometry, "/aft_mapped_to_init", on_odom, qos_rel)
        node.create_subscription(Odometry, "/body_pose", on_body_odom, qos_profile_sensor_data)
        node.create_subscription(JointState, "/joint_states", on_joints, qos_profile_sensor_data)
        node.create_subscription(JointState, "/sim/go2/joint_states", on_joints, qos_profile_sensor_data)
        # NOT subscribing to /path: FAST-LIVO2 republishes the whole trajectory (~3 MB, tens of
        # thousands of poses) at 10 Hz; deserializing it in Python starved the cloud callbacks
        # (UI scan rate fell to ~0.5 Hz). The decimated odom trail built in push_odom() is used instead.
        node.create_subscription(RosPath, "/initial_path", on_initial_path, qos_rel)
        node.create_subscription(Image, "/rgb_img", on_rgb_img, qos_rel)
        node.create_subscription(Image, "/camera_front/image_raw", on_cam_raw, qos_profile_sensor_data)
        node.create_subscription(RosString, "/vlm_nav/status", on_vlm_status, 10)
        node.create_subscription(Image, "/vlm_nav/grounded_image", on_vlm_grounded_img, 2)

        pub_sem_cloud = node.create_publisher(PointCloud2, "/semantic_map/live_cloud", qos_rel)
        pub_sem_objs = node.create_publisher(RosString, "/semantic_map/live_objects", qos_rel)
        pub_goal = node.create_publisher(PoseStamped, "/goal_pose", 10)
        from geometry_msgs.msg import Twist
        pub_cmd_vel = node.create_publisher(Twist, "/cmd_vel", 10)
        drive_state = {"active": False}

        # Teleop is published from the HTTP request thread (immediately) and a dedicated watchdog
        # thread, NOT from this node's executor: that executor is busy decoding clouds/images and
        # would delay timer callbacks by hundreds of ms.
        drive_lock = threading.Lock()

        def publish_drive(vx: float, vy: float, wz: float) -> None:
            tw = Twist()
            tw.linear.x, tw.linear.y, tw.angular.z = float(vx), float(vy), float(wz)
            with drive_lock:
                pub_cmd_vel.publish(tw)

        self.acc.drive_hook = publish_drive

        def drive_watchdog() -> None:
            while not self._stop_evt.is_set():
                vx, vy, wz = self.acc.get_drive()
                moving = bool(vx or vy or wz)
                if moving or drive_state["active"]:
                    publish_drive(vx, vy, wz)  # keep-alive at 20 Hz while moving; one zero on expiry
                    drive_state["active"] = moving
                time.sleep(0.05)

        threading.Thread(target=drive_watchdog, name="web_teleop_watchdog", daemon=True).start()
        pub_vlm_instr = node.create_publisher(RosString, "/vlm_nav/instruction", qos_rel)
        last_pub_seq = 0

        def on_pub_timer() -> None:
            nonlocal last_pub_seq
            for instr_txt in self.acc.pop_pending_vlm_instructions():
                imsg = RosString()
                imsg.data = instr_txt
                pub_vlm_instr.publish(imsg)
            for gx, gy, gz, gframe in self.acc.pop_pending_goals():
                gmsg = PoseStamped()
                gmsg.header.stamp = node.get_clock().now().to_msg()
                gmsg.header.frame_id = gframe
                gmsg.pose.position.x = gx
                gmsg.pose.position.y = gy
                gmsg.pose.position.z = gz
                gmsg.pose.orientation.w = 1.0
                pub_goal.publish(gmsg)
            upd = self.acc.pop_ros_sem_update(last_pub_seq)
            if upd is None:
                return
            seq, pts, rgb, entities = upd
            last_pub_seq = seq
            now_msg = node.get_clock().now().to_msg()
            if pub_sem_cloud.get_subscription_count() > 0:
                pub_sem_cloud.publish(_build_ros_pc2_xyzrgb(pts, rgb, "odom", now_msg))
            if pub_sem_objs.get_subscription_count() > 0:
                s_msg = RosString()
                s_msg.data = json.dumps({"frame_id": "odom", "entities": entities}, ensure_ascii=False)
                pub_sem_objs.publish(s_msg)

        node.create_timer(0.1, on_pub_timer)

        self.acc.ros_connected = True
        print("[live_livo_bridge] Global 3cm 360°+RGB + Online 3D Panoptic voxel map active.")

        executor = SingleThreadedExecutor()
        executor.add_node(node)
        try:
            while not self._stop_evt.is_set() and rclpy.ok():
                try:
                    executor.spin_once(timeout_sec=0.05)
                except ExternalShutdownException:
                    break
        finally:
            self.acc.ros_connected = False
            executor.remove_node(node)
            node.destroy_node()
            if inited_here and rclpy.ok():
                rclpy.shutdown()
