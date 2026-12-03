"""Offline ROS 2 Bag (MCAP / SQLite3) adapter via pure-Python `rosbags`.

Reads /camera_front/image_raw, /aft_mapped_to_init, /cloud_registered, and /tf (map -> odom)
without requiring a running ROS graph.
"""

from __future__ import annotations

from bisect import bisect_left
from collections import deque
from pathlib import Path
from typing import Iterator

import cv2
import numpy as np

from ..core.calibration import CameraCalibration, RigidTransform
from ..core.clustering import voxel_downsample
from .colmap_adapter import OfflineKeyframe


def _stamp_ns(header) -> int:
    return int(header.stamp.sec) * 1_000_000_000 + int(header.stamp.nanosec)


def _decode_image_bgr(msg) -> np.ndarray | None:
    enc = str(msg.encoding).lower()
    h, w = int(msg.height), int(msg.width)
    buf = np.frombuffer(msg.data, dtype=np.uint8)
    if enc in ("bgr8",):
        return buf.reshape(h, int(msg.step))[:, : w * 3].reshape(h, w, 3).copy()
    if enc in ("rgb8",):
        rgb = buf.reshape(h, int(msg.step))[:, : w * 3].reshape(h, w, 3)
        return cv2.cvtColor(rgb, cv2.COLOR_RGB2BGR)
    if enc in ("mono8", "8uc1"):
        gray = buf.reshape(h, int(msg.step))[:, :w]
        return cv2.cvtColor(gray, cv2.COLOR_GRAY2BGR)
    if enc in ("bayer_rggb8",):
        raw = buf.reshape(h, int(msg.step))[:, :w]
        return cv2.cvtColor(raw, cv2.COLOR_BAYER_BG2BGR)
    if enc in ("bayer_bggr8",):
        raw = buf.reshape(h, int(msg.step))[:, :w]
        return cv2.cvtColor(raw, cv2.COLOR_BAYER_RG2BGR)
    return None


def _decode_pointcloud2_xyz(msg) -> np.ndarray:
    n_pts = int(msg.width) * int(msg.height)
    if n_pts == 0:
        return np.empty((0, 3), dtype=np.float64)
    offsets = {str(f.name): int(f.offset) for f in msg.fields}
    if not {"x", "y", "z"}.issubset(offsets):
        return np.empty((0, 3), dtype=np.float64)

    point_step = int(msg.point_step)
    dtype = np.dtype(
        {
            "names": ["x", "y", "z"],
            "formats": ["<f4", "<f4", "<f4"],
            "offsets": [offsets["x"], offsets["y"], offsets["z"]],
            "itemsize": point_step,
        }
    )
    arr = np.frombuffer(msg.data, dtype=dtype, count=n_pts)
    pts = np.column_stack([arr["x"], arr["y"], arr["z"]]).astype(np.float64)
    return pts[np.all(np.isfinite(pts), axis=1)]


def _interp_pose(
    stamps: list[int],
    poses: list[RigidTransform],
    target_ns: int,
    max_sync_ns: int,
) -> RigidTransform | None:
    if not stamps:
        return None
    idx = bisect_left(stamps, target_ns)
    if idx == 0:
        return poses[0] if abs(stamps[0] - target_ns) <= max_sync_ns else None
    if idx >= len(stamps):
        return poses[-1] if abs(stamps[-1] - target_ns) <= max_sync_ns else None

    t0, t1 = stamps[idx - 1], stamps[idx]
    if min(abs(target_ns - t0), abs(t1 - target_ns)) > max_sync_ns:
        return None
    if t1 == t0:
        return poses[idx]
    alpha = (target_ns - t0) / float(t1 - t0)
    return RigidTransform.interpolate(poses[idx - 1], poses[idx], alpha)


def _latest_tf(stamps: list[int], tfs: list[RigidTransform], target_ns: int) -> RigidTransform:
    if not stamps:
        return RigidTransform.identity()
    idx = bisect_left(stamps, target_ns)
    if idx == 0:
        return tfs[0]
    return tfs[min(idx - 1, len(tfs) - 1)]


def iter_bag_keyframes(
    bag_path: str | Path,
    calib: CameraCalibration,
    image_topic: str = "/camera_front/image_raw",
    odom_topic: str = "/aft_mapped_to_init",
    cloud_topic: str = "/cloud_registered",
    tf_topic: str = "/tf",
    map_frame: str = "map",
    odom_frame: str = "odom",
    min_translation_m: float = 0.30,
    min_rotation_deg: float = 15.0,
    max_time_sync_ms: float = 25.0,
    sliding_window_scans: int = 10,
    sliding_window_radius_m: float = 10.0,
    sliding_window_voxel_m: float = 0.03,
    max_keyframes: int | None = None,
) -> Iterator[OfflineKeyframe]:
    """Stream synchronized, motion-gated keyframes from a ROS 2 bag."""
    from rosbags.highlevel import AnyReader

    bag = Path(bag_path)
    max_sync_ns = int(max_time_sync_ms * 1_000_000)

    # Pass 1: load lightweight pose and map->odom TF timelines.
    odom_stamps: list[int] = []
    odom_poses: list[RigidTransform] = []
    tf_stamps: list[int] = []
    tf_map_odom: list[RigidTransform] = []

    with AnyReader([bag]) as reader:
        pose_conns = [c for c in reader.connections if c.topic in (odom_topic, tf_topic)]
        for conn, bag_ts, raw in reader.messages(connections=pose_conns):
            msg = reader.deserialize(raw, conn.msgtype)
            if conn.topic == odom_topic:
                ts = _stamp_ns(msg.header) if hasattr(msg, "header") else int(bag_ts)
                p = msg.pose.pose.position
                q = msg.pose.pose.orientation
                pose = RigidTransform.from_quat_wxyz(
                    float(q.w), float(q.x), float(q.y), float(q.z), np.array([p.x, p.y, p.z], dtype=np.float64)
                )
                odom_stamps.append(ts)
                odom_poses.append(pose)
            elif conn.topic == tf_topic:
                for tr in msg.transforms:
                    parent = str(tr.header.frame_id).lstrip("/")
                    child = str(tr.child_frame_id).lstrip("/")
                    if parent == map_frame and child == odom_frame:
                        ts = _stamp_ns(tr.header) if hasattr(tr, "header") else int(bag_ts)
                        t = tr.transform.translation
                        q = tr.transform.rotation
                        tf_stamps.append(ts)
                        tf_map_odom.append(
                            RigidTransform.from_quat_wxyz(
                                float(q.w),
                                float(q.x),
                                float(q.y),
                                float(q.z),
                                np.array([t.x, t.y, t.z], dtype=np.float64),
                            )
                        )

    if not odom_stamps:
        raise RuntimeError(f"No odometry messages found on '{odom_topic}' in bag: {bag}")

    # Ensure chronological order.
    order = np.argsort(odom_stamps)
    odom_stamps = [odom_stamps[i] for i in order]
    odom_poses = [odom_poses[i] for i in order]
    if tf_stamps:
        t_ord = np.argsort(tf_stamps)
        tf_stamps = [tf_stamps[i] for i in t_ord]
        tf_map_odom = [tf_map_odom[i] for i in t_ord]

    # Pass 2: stream clouds + images together, maintaining a sliding window of registered scans.
    cloud_buf: deque[np.ndarray] = deque(maxlen=max(1, sliding_window_scans))
    last_kf_pose: RigidTransform | None = None
    yielded = 0

    with AnyReader([bag]) as reader:
        stream_conns = [c for c in reader.connections if c.topic in (cloud_topic, image_topic)]
        for conn, bag_ts, raw in reader.messages(connections=stream_conns):
            msg = reader.deserialize(raw, conn.msgtype)
            if conn.topic == cloud_topic:
                pts = _decode_pointcloud2_xyz(msg)
                if pts.shape[0] > 0:
                    cloud_buf.append(pts)
            elif conn.topic == image_topic:
                if not cloud_buf:
                    continue
                img_ts = _stamp_ns(msg.header) if hasattr(msg, "header") else int(bag_ts)
                T_odom_imu = _interp_pose(odom_stamps, odom_poses, img_ts, max_sync_ns)
                if T_odom_imu is None:
                    continue

                if last_kf_pose is not None:
                    dt = float(np.linalg.norm(T_odom_imu.t - last_kf_pose.t))
                    drot = T_odom_imu.rotation_angle_deg(last_kf_pose)
                    if dt < min_translation_m and drot < min_rotation_deg:
                        continue

                bgr = _decode_image_bgr(msg)
                if bgr is None:
                    continue
                undist = calib.undistort_image(bgr)

                window_pts = np.concatenate(list(cloud_buf), axis=0)
                diff = window_pts - T_odom_imu.t[None, :]
                dist2 = np.einsum("ij,ij->i", diff, diff)
                window_pts = window_pts[dist2 <= sliding_window_radius_m * sliding_window_radius_m]
                if window_pts.shape[0] > 0 and sliding_window_voxel_m > 0:
                    window_pts = voxel_downsample(window_pts, voxel_size=sliding_window_voxel_m)

                T_cam_odom = calib.T_cam_odom(T_odom_imu)
                T_map_odom = _latest_tf(tf_stamps, tf_map_odom, img_ts)
                last_kf_pose = T_odom_imu

                yield OfflineKeyframe(
                    index=yielded,
                    stamp_ns=img_ts,
                    image_name=f"kf_{yielded:05d}.png",
                    image_bgr_undistorted=undist,
                    T_odom_imu=T_odom_imu,
                    T_cam_odom=T_cam_odom,
                    T_map_odom=T_map_odom,
                    local_pts_odom=window_pts,
                )
                yielded += 1
                if max_keyframes is not None and yielded >= max_keyframes:
                    break
