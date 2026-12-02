#!/usr/bin/env python3
"""Frontier-based autonomous exploration node for Lingao UGV + FAST-LIVO2.

Subscribes to:
  - /cloud_registered (sensor_msgs/PointCloud2, in odom frame)
  - /aft_mapped_to_init (nav_msgs/Odometry, robot pose in odom frame)

Publishes:
  - /goal_pose (geometry_msgs/PoseStamped, to scan_planner_node in navi_mode=1)
  - /explore/grid (nav_msgs/OccupancyGrid, 2D exploration grid for visualization)
"""

from __future__ import annotations

from collections import deque
import math
import time

from geometry_msgs.msg import PoseStamped
from nav_msgs.msg import OccupancyGrid, Odometry
import numpy as np
import rclpy
from rclpy.node import Node
from rclpy.qos import QoSProfile, ReliabilityPolicy
from sensor_msgs.msg import PointCloud2


UNKNOWN = -1
FREE = 0
OCCUPIED = 100


def _raycast_free(grid: np.ndarray, x0: int, y0: int, x1: int, y1: int) -> None:
    """Mark cells along Bresenham line from (x0, y0) to (x1, y1) exclusive as FREE."""
    dx = abs(x1 - x0)
    dy = abs(y1 - y0)
    sx = 1 if x0 < x1 else -1
    sy = 1 if y0 < y1 else -1
    err = dx - dy
    x, y = x0, y0
    h, w = grid.shape
    while (x, y) != (x1, y1):
        if 0 <= x < w and 0 <= y < h:
            if grid[y, x] != OCCUPIED:
                grid[y, x] = FREE
        e2 = 2 * err
        if e2 > -dy:
            err -= dy
            x += sx
        if e2 < dx:
            err += dx
            y += sy


def find_frontier_clusters(
    grid: np.ndarray,
    inflation_cells: int = 2,
    min_cluster_size: int = 3,
) -> list[tuple[float, float, int]]:
    """Return list of (cx_cell, cy_cell, size) for valid frontier clusters."""
    h, w = grid.shape
    free_mask = grid == FREE
    unknown_mask = grid == UNKNOWN
    occ_mask = grid == OCCUPIED

    # Inflate occupied cells so frontiers stay clear of obstacles.
    inflated = occ_mask.copy()
    if inflation_cells > 0:
        for dy in range(-inflation_cells, inflation_cells + 1):
            for dx in range(-inflation_cells, inflation_cells + 1):
                if dx * dx + dy * dy > inflation_cells * inflation_cells:
                    continue
                ys = slice(max(0, dy), h + min(0, dy))
                xs = slice(max(0, dx), w + min(0, dx))
                yd = slice(max(0, -dy), h + min(0, -dy))
                xd = slice(max(0, -dx), w + min(0, -dx))
                inflated[ys, xs] |= occ_mask[yd, xd]

    # Frontier = FREE cell 4-adjacent to UNKNOWN and not in inflated obstacle zone.
    adj_unknown = np.zeros_like(free_mask)
    adj_unknown[1:, :] |= unknown_mask[:-1, :]
    adj_unknown[:-1, :] |= unknown_mask[1:, :]
    adj_unknown[:, 1:] |= unknown_mask[:, :-1]
    adj_unknown[:, :-1] |= unknown_mask[:, 1:]
    frontier_mask = free_mask & adj_unknown & (~inflated)

    visited = np.zeros_like(frontier_mask)
    clusters: list[tuple[float, float, int]] = []
    ys, xs = np.where(frontier_mask)
    for sy, sx in zip(ys.tolist(), xs.tolist()):
        if visited[sy, sx]:
            continue
        q = deque([(sy, sx)])
        visited[sy, sx] = True
        pts: list[tuple[int, int]] = []
        while q:
            cy, cx = q.popleft()
            pts.append((cx, cy))
            for ny in range(max(0, cy - 1), min(h, cy + 2)):
                for nx in range(max(0, cx - 1), min(w, cx + 2)):
                    if not visited[ny, nx] and frontier_mask[ny, nx]:
                        visited[ny, nx] = True
                        q.append((ny, nx))
        if len(pts) >= min_cluster_size:
            mx = sum(p[0] for p in pts) / len(pts)
            my = sum(p[1] for p in pts) / len(pts)
            clusters.append((mx, my, len(pts)))
    return clusters


class LingaoFrontierExplorer(Node):
    def __init__(self) -> None:
        super().__init__("lingao_frontier_explorer")
        self.resolution = float(self.declare_parameter("grid_resolution", 0.20).value)
        self.grid_size_m = float(self.declare_parameter("grid_size_m", 40.0).value)
        self.obstacle_min_z = float(self.declare_parameter("obstacle_min_z", -0.05).value)
        self.obstacle_max_z = float(self.declare_parameter("obstacle_max_z", 0.90).value)
        self.max_ray_range = float(self.declare_parameter("max_ray_range", 5.0).value)
        self.inflation_radius = float(self.declare_parameter("inflation_radius", 0.40).value)
        self.min_goal_dist = float(self.declare_parameter("min_goal_dist", 0.80).value)
        self.max_goal_dist = float(self.declare_parameter("max_goal_dist", 6.0).value)
        self.goal_reached_dist = float(self.declare_parameter("goal_reached_dist", 0.45).value)
        self.goal_timeout_s = float(self.declare_parameter("goal_timeout_s", 20.0).value)
        self.replan_period_s = float(self.declare_parameter("replan_period_s", 2.0).value)
        self.min_cloud_period_s = float(self.declare_parameter("min_cloud_period_s", 0.35).value)
        self.max_cloud_points = int(self.declare_parameter("max_cloud_points", 600).value)
        self.publish_goals = bool(self.declare_parameter("publish_goals", True).value)
        self.frame_id = str(self.declare_parameter("frame_id", "odom").value)
        self._last_cloud_time: float = 0.0

        cells = int(round(self.grid_size_m / self.resolution))
        self.width = cells
        self.height = cells
        self.origin_x = -0.5 * self.grid_size_m
        self.origin_y = -0.5 * self.grid_size_m
        self.grid = np.full((self.height, self.width), UNKNOWN, dtype=np.int8)

        self.pose: tuple[float, float, float] | None = None
        self.current_goal: tuple[float, float] | None = None
        self.goal_sent_time: float = 0.0
        self.blacklist: list[tuple[float, float]] = []

        sensor_qos = QoSProfile(depth=5, reliability=ReliabilityPolicy.BEST_EFFORT)
        self.create_subscription(Odometry, "/aft_mapped_to_init", self._on_odom, sensor_qos)
        self.create_subscription(PointCloud2, "/cloud_registered", self._on_cloud, sensor_qos)
        self.goal_pub = self.create_publisher(PoseStamped, "/goal_pose", 10)
        self.grid_pub = self.create_publisher(OccupancyGrid, "/explore/grid", 1)
        self.create_timer(self.replan_period_s, self._tick)
        self.get_logger().info(
            f"lingao_frontier_explorer ready (grid={self.width}x{self.height} @ {self.resolution}m, "
            f"publish_goals={self.publish_goals})"
        )

    def _world_to_cell(self, wx: float, wy: float) -> tuple[int, int]:
        cx = int(math.floor((wx - self.origin_x) / self.resolution))
        cy = int(math.floor((wy - self.origin_y) / self.resolution))
        return cx, cy

    def _cell_to_world(self, cx: float, cy: float) -> tuple[float, float]:
        return self.origin_x + (cx + 0.5) * self.resolution, self.origin_y + (cy + 0.5) * self.resolution

    def _on_odom(self, msg: Odometry) -> None:
        p = msg.pose.pose.position
        q = msg.pose.pose.orientation
        yaw = math.atan2(2.0 * (q.w * q.z + q.x * q.y), 1.0 - 2.0 * (q.y * q.y + q.z * q.z))
        self.pose = (float(p.x), float(p.y), yaw)

    def _on_cloud(self, msg: PointCloud2) -> None:
        if self.pose is None or msg.width * msg.height == 0:
            return
        now = time.monotonic()
        if self.min_cloud_period_s > 0.0 and (now - self._last_cloud_time) < self.min_cloud_period_s:
            return
        self._last_cloud_time = now

        offsets = {f.name: f.offset for f in msg.fields}
        if not {"x", "y", "z"}.issubset(offsets):
            return
        step = msg.point_step
        n_pts = msg.width * msg.height
        if step < 12 or len(msg.data) < n_pts * step:
            return
        stride = max(1, n_pts // max(1, self.max_cloud_points))
        rx, ry, _ = self.pose
        cx0, cy0 = self._world_to_cell(rx, ry)
        if not (0 <= cx0 < self.width and 0 <= cy0 < self.height):
            return
        self.grid[cy0, cx0] = FREE

        endian = ">" if msg.is_bigendian else "<"
        dt = np.dtype({
            "names": ["x", "y", "z"],
            "formats": [f"{endian}f4", f"{endian}f4", f"{endian}f4"],
            "offsets": [offsets["x"], offsets["y"], offsets["z"]],
            "itemsize": step,
        })
        pts = np.frombuffer(msg.data, dtype=dt, count=n_pts)[::stride]
        px = pts["x"].astype(np.float64, copy=False)
        py = pts["y"].astype(np.float64, copy=False)
        pz = pts["z"].astype(np.float64, copy=False)
        valid = np.isfinite(px) & np.isfinite(py) & np.isfinite(pz)
        dx = px - rx
        dy = py - ry
        dist = np.hypot(dx, dy)
        valid &= dist >= 0.2

        res = self.resolution
        ox_m, oy_m = self.origin_x, self.origin_y
        max_r = self.max_ray_range
        min_z, max_z = self.obstacle_min_z, self.obstacle_max_z
        w, h = self.width, self.height

        for p_x, p_y, p_z, d_x, d_y, d in zip(
            px[valid].tolist(), py[valid].tolist(), pz[valid].tolist(),
            dx[valid].tolist(), dy[valid].tolist(), dist[valid].tolist(),
        ):
            if d > max_r:
                scale = max_r / d
                cx1 = int(math.floor((rx + d_x * scale - ox_m) / res))
                cy1 = int(math.floor((ry + d_y * scale - oy_m) / res))
                _raycast_free(self.grid, cx0, cy0, cx1, cy1)
                continue
            cx1 = int(math.floor((p_x - ox_m) / res))
            cy1 = int(math.floor((p_y - oy_m) / res))
            _raycast_free(self.grid, cx0, cy0, cx1, cy1)
            if min_z <= p_z <= max_z and 0 <= cx1 < w and 0 <= cy1 < h:
                self.grid[cy1, cx1] = OCCUPIED

    def select_goal(self) -> tuple[float, float] | None:
        if self.pose is None:
            return None
        rx, ry, _ = self.pose
        inf_cells = max(1, int(math.ceil(self.inflation_radius / self.resolution)))
        clusters = find_frontier_clusters(self.grid, inflation_cells=inf_cells, min_cluster_size=3)
        best: tuple[float, float, float] | None = None
        for cx, cy, size in clusters:
            wx, wy = self._cell_to_world(cx, cy)
            dist = math.hypot(wx - rx, wy - ry)
            if dist < self.min_goal_dist or dist > self.max_goal_dist:
                continue
            if any(math.hypot(wx - bx, wy - by) < 0.6 for bx, by in self.blacklist):
                continue
            score = dist - 0.05 * min(size, 20)
            if best is None or score < best[0]:
                best = (score, wx, wy)
        return None if best is None else (best[1], best[2])

    def _publish_grid(self) -> None:
        msg = OccupancyGrid()
        msg.header.stamp = self.get_clock().now().to_msg()
        msg.header.frame_id = self.frame_id
        msg.info.resolution = float(self.resolution)
        msg.info.width = self.width
        msg.info.height = self.height
        msg.info.origin.position.x = self.origin_x
        msg.info.origin.position.y = self.origin_y
        msg.info.origin.orientation.w = 1.0
        msg.data = self.grid.reshape(-1).tolist()
        self.grid_pub.publish(msg)

    def _tick(self) -> None:
        self._publish_grid()
        if self.pose is None:
            return
        rx, ry, _ = self.pose
        now = time.monotonic()
        if self.current_goal is not None:
            gx, gy = self.current_goal
            if math.hypot(gx - rx, gy - ry) <= self.goal_reached_dist:
                self.get_logger().info(f"Reached frontier goal ({gx:.2f}, {gy:.2f})")
                self.current_goal = None
            elif now - self.goal_sent_time >= self.goal_timeout_s:
                self.get_logger().warn(f"Frontier goal timed out, blacklisting ({gx:.2f}, {gy:.2f})")
                self.blacklist.append((gx, gy))
                self.current_goal = None

        if self.current_goal is None:
            goal = self.select_goal()
            if goal is None:
                return
            self.current_goal = goal
            self.goal_sent_time = now
            gx, gy = goal
            yaw = math.atan2(gy - ry, gx - rx)
            if self.publish_goals:
                msg = PoseStamped()
                msg.header.stamp = self.get_clock().now().to_msg()
                msg.header.frame_id = self.frame_id
                msg.pose.position.x = gx
                msg.pose.position.y = gy
                msg.pose.position.z = 0.0
                msg.pose.orientation.z = math.sin(yaw * 0.5)
                msg.pose.orientation.w = math.cos(yaw * 0.5)
                self.goal_pub.publish(msg)
            self.get_logger().info(f"Published frontier goal -> ({gx:.2f}, {gy:.2f})")


def main(args=None) -> None:
    rclpy.init(args=args)
    node = LingaoFrontierExplorer()
    try:
        rclpy.spin(node)
    except KeyboardInterrupt:
        pass
    finally:
        node.destroy_node()
        rclpy.shutdown()


if __name__ == "__main__":
    main()
