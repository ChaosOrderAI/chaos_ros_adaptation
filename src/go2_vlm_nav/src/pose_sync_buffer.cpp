#include "go2_vlm_nav/pose_sync_buffer.hpp"

#include <algorithm>
#include <cmath>

namespace go2_vlm_nav
{

namespace
{
constexpr double kPi = 3.14159265358979323846;
}  // namespace

double wrap_pi(double angle_rad)
{
  if (!std::isfinite(angle_rad)) {
    return 0.0;
  }
  angle_rad = std::fmod(angle_rad + kPi, 2.0 * kPi);
  if (angle_rad < 0.0) {
    angle_rad += 2.0 * kPi;
  }
  return angle_rad - kPi;
}

double yaw_from_quaternion(const Eigen::Quaterniond & q_in)
{
  const Eigen::Quaterniond q = q_in.normalized();
  return std::atan2(
    2.0 * (q.w() * q.z() + q.x() * q.y()),
    1.0 - 2.0 * (q.y() * q.y() + q.z() * q.z()));
}

Eigen::Quaterniond quaternion_from_yaw(double yaw_rad)
{
  return Eigen::Quaterniond(Eigen::AngleAxisd(yaw_rad, Eigen::Vector3d::UnitZ()));
}

PoseSyncBuffer::PoseSyncBuffer(std::size_t max_samples)
: max_samples_(std::max<std::size_t>(max_samples, 4))
{
}

void PoseSyncBuffer::push(const StampedPoseSE3 & sample)
{
  if (sample.stamp_ns <= 0 || !sample.position.allFinite()) {
    return;
  }
  const double qnorm = sample.orientation.coeffs().norm();
  if (!std::isfinite(qnorm) || qnorm < 1e-6) {
    return;
  }

  StampedPoseSE3 clean = sample;
  clean.orientation.normalize();

  const std::lock_guard<std::mutex> guard(mutex_);
  if (!buffer_.empty()) {
    // Reset buffer on bag loop / clock reset (> 0.5 s backward jump); ignore tiny out-of-order jitter.
    const std::int64_t delta = clean.stamp_ns - buffer_.back().stamp_ns;
    if (delta < -500000000LL) {
      buffer_.clear();
    } else if (delta <= 0) {
      return;
    }
  }
  buffer_.push_back(clean);
  while (buffer_.size() > max_samples_) {
    buffer_.pop_front();
  }
}

std::size_t PoseSyncBuffer::size() const
{
  const std::lock_guard<std::mutex> guard(mutex_);
  return buffer_.size();
}

std::optional<StampedPoseSE3> PoseSyncBuffer::latest() const
{
  const std::lock_guard<std::mutex> guard(mutex_);
  if (buffer_.empty()) {
    return std::nullopt;
  }
  return buffer_.back();
}

std::optional<StampedPoseSE3> PoseSyncBuffer::interpolate(
  std::int64_t query_ns,
  std::int64_t max_skew_ns) const
{
  const std::lock_guard<std::mutex> guard(mutex_);
  if (buffer_.empty() || query_ns <= 0 || max_skew_ns < 0) {
    return std::nullopt;
  }

  if (query_ns <= buffer_.front().stamp_ns) {
    if (buffer_.front().stamp_ns - query_ns <= max_skew_ns) {
      StampedPoseSE3 out = buffer_.front();
      out.stamp_ns = query_ns;
      return out;
    }
    return std::nullopt;
  }

  if (query_ns >= buffer_.back().stamp_ns) {
    if (query_ns - buffer_.back().stamp_ns <= max_skew_ns) {
      StampedPoseSE3 out = buffer_.back();
      out.stamp_ns = query_ns;
      return out;
    }
    return std::nullopt;
  }

  auto upper = std::lower_bound(
    buffer_.begin(), buffer_.end(), query_ns,
    [](const StampedPoseSE3 & s, std::int64_t t) {return s.stamp_ns < t;});
  if (upper == buffer_.begin() || upper == buffer_.end()) {
    return std::nullopt;
  }
  const StampedPoseSE3 & s1 = *upper;
  const StampedPoseSE3 & s0 = *(upper - 1);

  const std::int64_t dt_left = query_ns - s0.stamp_ns;
  const std::int64_t span_ns = s1.stamp_ns - s0.stamp_ns;
  // Normal FAST-LIVO2 / slam_backend pose rate is 10 Hz (100 ms period). When
  // `query_ns` is bracketed on both sides [s0, s1], SLERP is valid as long as
  // there was no sensor dropout gap (> max(250 ms, 4 * max_skew_ns)).
  const std::int64_t max_bracket_span_ns = std::max<std::int64_t>(250000000LL, 4 * max_skew_ns);
  if (span_ns > max_bracket_span_ns && std::min(dt_left, s1.stamp_ns - query_ns) > max_skew_ns) {
    return std::nullopt;
  }

  const double span = static_cast<double>(span_ns);
  const double alpha = span > 0.0 ? static_cast<double>(dt_left) / span : 0.0;

  StampedPoseSE3 out;
  out.stamp_ns = query_ns;
  out.position = (1.0 - alpha) * s0.position + alpha * s1.position;
  out.orientation = s0.orientation.slerp(alpha, s1.orientation).normalized();
  return out;
}

HorizontalPose PoseSyncBuffer::extract_horizontal(
  const StampedPoseSE3 & pose,
  const Eigen::Vector3d & body_offset_in_pose_frame)
{
  const Eigen::Vector3d p_body = pose.position + pose.orientation * body_offset_in_pose_frame;
  HorizontalPose horiz;
  horiz.stamp_ns = pose.stamp_ns;
  horiz.x = p_body.x();
  horiz.y = p_body.y();
  horiz.z = p_body.z();
  horiz.yaw = yaw_from_quaternion(pose.orientation);
  return horiz;
}

WorldWaypoint PoseSyncBuffer::lift_waypoint_to_odom(
  const HorizontalPose & base_horiz_t_img,
  double wx, double wy, double wyaw)
{
  const double c = std::cos(base_horiz_t_img.yaw);
  const double s = std::sin(base_horiz_t_img.yaw);
  WorldWaypoint out;
  out.x = base_horiz_t_img.x + c * wx - s * wy;
  out.y = base_horiz_t_img.y + s * wx + c * wy;
  out.z = base_horiz_t_img.z;
  out.yaw = wrap_pi(base_horiz_t_img.yaw + wyaw);
  return out;
}

Eigen::Vector3d PoseSyncBuffer::odom_to_base_horiz(
  const HorizontalPose & base_horiz_t_img,
  const Eigen::Vector3d & point_odom)
{
  const double dx = point_odom.x() - base_horiz_t_img.x;
  const double dy = point_odom.y() - base_horiz_t_img.y;
  const double dz = point_odom.z() - base_horiz_t_img.z;
  const double c = std::cos(base_horiz_t_img.yaw);
  const double s = std::sin(base_horiz_t_img.yaw);
  return Eigen::Vector3d(c * dx + s * dy, -s * dx + c * dy, dz);
}

Eigen::Vector3d PoseSyncBuffer::relative_waypoint_in_base_horiz(
  const HorizontalPose & base_horiz_t_img,
  const HorizontalPose & future_pose_odom)
{
  const Eigen::Vector3d rel_xyz = odom_to_base_horiz(
    base_horiz_t_img,
    Eigen::Vector3d(future_pose_odom.x, future_pose_odom.y, future_pose_odom.z));
  const double dyaw = wrap_pi(future_pose_odom.yaw - base_horiz_t_img.yaw);
  return Eigen::Vector3d(rel_xyz.x(), rel_xyz.y(), dyaw);
}

WorldWaypoint PoseSyncBuffer::transform_odom_to_map(
  const WorldWaypoint & wp_odom,
  const Eigen::Isometry3d & T_map_from_odom)
{
  const Eigen::Vector3d p_map =
    T_map_from_odom * Eigen::Vector3d(wp_odom.x, wp_odom.y, wp_odom.z);
  const Eigen::Quaterniond q_map =
    Eigen::Quaterniond(T_map_from_odom.linear()) * quaternion_from_yaw(wp_odom.yaw);
  WorldWaypoint out;
  out.x = p_map.x();
  out.y = p_map.y();
  out.z = p_map.z();
  out.yaw = yaw_from_quaternion(q_map);
  return out;
}

}  // namespace go2_vlm_nav
