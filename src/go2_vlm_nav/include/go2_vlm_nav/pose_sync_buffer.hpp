#pragma once

#include <cstddef>
#include <cstdint>
#include <deque>
#include <mutex>
#include <optional>
#include <vector>

#include <Eigen/Core>
#include <Eigen/Geometry>

namespace go2_vlm_nav
{

/// Full 6-DoF pose sample in `odom` at a specific sensor timestamp.
struct StampedPoseSE3
{
  std::int64_t stamp_ns = 0;
  Eigen::Vector3d position = Eigen::Vector3d::Zero();
  Eigen::Quaterniond orientation = Eigen::Quaterniond::Identity();
};

/// Gravity-aligned horizontal body frame `base_horiz(t)` in `odom`
/// (roll = 0, pitch = 0, preserving trunk 3D position and heading yaw).
struct HorizontalPose
{
  std::int64_t stamp_ns = 0;
  double x = 0.0;
  double y = 0.0;
  double z = 0.0;
  double yaw = 0.0;
};

/// Planar waypoint lifted into a world frame (`odom` or `map`).
struct WorldWaypoint
{
  double x = 0.0;
  double y = 0.0;
  double z = 0.0;
  double yaw = 0.0;
};

double wrap_pi(double angle_rad);
double yaw_from_quaternion(const Eigen::Quaterniond & q);
Eigen::Quaterniond quaternion_from_yaw(double yaw_rad);

/// Thread-safe SE(3) ring buffer for synchronizing camera exposure timestamps
/// `t_img` against FAST-LIVO2 / slam_backend poses (`/body_pose` or `/aft_mapped_to_init`).
class PoseSyncBuffer
{
public:
  explicit PoseSyncBuffer(std::size_t max_samples = 500);

  void push(const StampedPoseSE3 & sample);
  std::size_t size() const;
  std::optional<StampedPoseSE3> latest() const;

  /// Interpolate SE(3) pose at `query_ns` using linear translation + quaternion SLERP.
  /// Returns nullopt when the buffer is empty or the nearest bracket exceeds `max_skew_ns`.
  std::optional<StampedPoseSE3> interpolate(
    std::int64_t query_ns,
    std::int64_t max_skew_ns = 25000000LL) const;

  /// Extract gravity-aligned horizontal frame `base_horiz(t)` from a 6-DoF pose.
  /// `body_offset_in_pose_frame` shifts the origin (e.g. IMU -> trunk offset when
  /// subscribing to `/aft_mapped_to_init` instead of `/body_pose`).
  static HorizontalPose extract_horizontal(
    const StampedPoseSE3 & pose,
    const Eigen::Vector3d & body_offset_in_pose_frame = Eigen::Vector3d::Zero());

  /// Lift a VLM waypoint `[wx, wy, wyaw]` expressed in `base_horiz(t_img)` into `odom`.
  static WorldWaypoint lift_waypoint_to_odom(
    const HorizontalPose & base_horiz_t_img,
    double wx, double wy, double wyaw);

  /// Express a 3D `odom` point in `base_horiz(t_img)` coordinates (x forward, y left, z up).
  static Eigen::Vector3d odom_to_base_horiz(
    const HorizontalPose & base_horiz_t_img,
    const Eigen::Vector3d & point_odom);

  /// Express a future `HorizontalPose` as a relative `[dx, dy, dyaw]` waypoint in `base_horiz(t_img)`
  /// (used for zero-manual-label trajectory SFT dataset generation).
  static Eigen::Vector3d relative_waypoint_in_base_horiz(
    const HorizontalPose & base_horiz_t_img,
    const HorizontalPose & future_pose_odom);

  /// Transform an `odom` waypoint into `map` given `T_{map <- odom}`.
  static WorldWaypoint transform_odom_to_map(
    const WorldWaypoint & wp_odom,
    const Eigen::Isometry3d & T_map_from_odom);

private:
  std::size_t max_samples_;
  mutable std::mutex mutex_;
  std::deque<StampedPoseSE3> buffer_;
};

}  // namespace go2_vlm_nav
