#pragma once

#include <string>
#include <vector>

#include <Eigen/Core>

#include "go2_vlm_nav/pose_sync_buffer.hpp"

namespace go2_vlm_nav
{

struct SafetyGateConfig
{
  /// L0: maximum allowed latency (t_now - t_img) in seconds before a waypoint is stale.
  double max_frame_age_s = 1.50;

  /// L1: kinematic & local planner horizon bounds in `base_horiz(t_img)`.
  double max_horizon_m = 3.20;
  double min_x_m = -0.30;
  double max_abs_y_m = 2.00;
  double pure_rotation_radius_m = 0.15;
  double min_rotation_rad = 0.20;

  /// L2: 3D obstacle inflation and ray-pullback parameters.
  /// Relative to `trunk` (body center, ~0.244 m above flat ground):
  /// [-0.16, +0.55] catches >= 8 cm floor obstacles while ignoring flat ground.
  double obs_z_min_rel_body_m = -0.16;
  double obs_z_max_rel_body_m = 0.55;
  double obstacle_clearance_m = 0.35;
  double pullback_step_m = 0.10;
  double min_forward_progress_m = 0.30;
  /// When true, also caps ray distance before the first solid obstacle along
  /// the line of sight so goals cannot punch through walls into unobserved space.
  bool pullback_on_ray_occlusion = true;

  /// L3: 2.5D terrain / cliff limits (aligned with go2_terrain_planner).
  bool enable_terrain_check = true;
  double footprint_radius_m = 0.22;
  double terrain_snap_radius_m = 0.45;
  double max_step_height_m = 0.16;
  double max_stance_drop_m = 0.80;
};

struct VlmDecision
{
  bool valid_json = false;
  Eigen::Vector3d waypoint_base = Eigen::Vector3d::Zero();  // [x, y, yaw] in base_horiz(t_img)
  bool stop = false;
  bool hold = false;
  bool done = false;
  std::string reason;
  std::string parse_error;
};

enum class GateAction
{
  kEmergencyStop,
  kCompleted,
  kHold,
  kExecuteWaypoint,
  kRejectedInvalid,
  kRejectedStale,
  kRejectedBlocked,
  kRejectedCliff,
};

struct SafetyGateResult
{
  GateAction action = GateAction::kRejectedInvalid;
  std::string code;
  std::string message;
  bool was_clamped = false;
  bool was_pulled_back = false;
  bool is_pure_rotation = false;
  Eigen::Vector3d raw_waypoint_base = Eigen::Vector3d::Zero();
  Eigen::Vector3d safe_waypoint_base = Eigen::Vector3d::Zero();
  WorldWaypoint raw_waypoint_odom{};
  WorldWaypoint safe_waypoint_odom{};
};

/// Parse raw VLM text (strict JSON or markdown-fenced JSON) into `VlmDecision`.
VlmDecision parse_vlm_decision_json(const std::string & content);

class SafetyGate
{
public:
  explicit SafetyGate(SafetyGateConfig config = {});

  const SafetyGateConfig & config() const {return cfg_;}

  /// Run deterministic L0-L3 validation on a VLM proposal anchored at `base_horiz_t_img`.
  /// `cloud_odom` contains registered 3D LiDAR points in `odom`.
  SafetyGateResult evaluate(
    const VlmDecision & decision,
    const HorizontalPose & base_horiz_t_img,
    double frame_age_s,
    const std::vector<Eigen::Vector3d> & cloud_odom) const;

private:
  SafetyGateConfig cfg_;
};

}  // namespace go2_vlm_nav
