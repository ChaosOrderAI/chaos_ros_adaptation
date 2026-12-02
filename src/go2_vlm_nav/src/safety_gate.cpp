#include "go2_vlm_nav/safety_gate.hpp"

#include <algorithm>
#include <cmath>
#include <limits>

#include <nlohmann/json.hpp>

namespace go2_vlm_nav
{

namespace
{

std::string extract_json_object_slice(const std::string & text)
{
  const auto first = text.find('{');
  const auto last = text.rfind('}');
  if (first == std::string::npos || last == std::string::npos || last < first) {
    return text;
  }
  return text.substr(first, last - first + 1);
}

bool is_clear_2d(
  double x, double y, double clearance_sq,
  const std::vector<Eigen::Vector2d> & obstacles_xy)
{
  for (const auto & obs : obstacles_xy) {
    const double dx = obs.x() - x;
    const double dy = obs.y() - y;
    if (dx * dx + dy * dy < clearance_sq) {
      return false;
    }
  }
  return true;
}

}  // namespace

VlmDecision parse_vlm_decision_json(const std::string & content)
{
  VlmDecision out;
  const std::string slice = extract_json_object_slice(content);
  nlohmann::json doc;
  try {
    doc = nlohmann::json::parse(slice);
  } catch (const std::exception & e) {
    out.parse_error = e.what();
    return out;
  }
  if (!doc.is_object()) {
    out.parse_error = "root JSON value is not an object";
    return out;
  }

  auto parse_flag = [&doc](const char * full_k, const char * short_k, bool & dst) {
      for (const char * k : {full_k, short_k}) {
        if (!doc.contains(k)) {
          continue;
        }
        if (doc[k].is_boolean()) {
          dst = doc[k].get<bool>();
          return;
        }
        if (doc[k].is_number_integer()) {
          dst = (doc[k].get<int>() != 0);
          return;
        }
      }
    };
  parse_flag("stop", "s", out.stop);
  parse_flag("hold", "h", out.hold);
  parse_flag("done", "d", out.done);

  for (const char * rk : {"reason", "r"}) {
    if (doc.contains(rk) && doc[rk].is_string()) {
      out.reason = doc[rk].get<std::string>();
      if (out.reason.size() > 240) {
        out.reason.resize(240);
      }
      break;
    }
  }

  const char * wp_key = doc.contains("waypoint") ? "waypoint" : (doc.contains("w") ? "w" : nullptr);
  if (wp_key != nullptr) {
    const auto & wp = doc[wp_key];
    if (!wp.is_array() || wp.size() < 2 || wp.size() > 3) {
      if (!out.stop && !out.hold && !out.done) {
        out.parse_error = "'waypoint' must be an array of 2 or 3 numbers";
        return out;
      }
    } else {
      if (!wp[0].is_number() || !wp[1].is_number() ||
        (wp.size() == 3 && !wp[2].is_number()))
      {
        if (!out.stop && !out.hold && !out.done) {
          out.parse_error = "'waypoint' elements must be numbers";
          return out;
        }
      } else {
        out.waypoint_base.x() = wp[0].get<double>();
        out.waypoint_base.y() = wp[1].get<double>();
        out.waypoint_base.z() = wp.size() == 3 ? wp[2].get<double>() : 0.0;
      }
    }
  } else if (!out.stop && !out.hold && !out.done) {
    out.parse_error = "missing 'waypoint' array when stop/hold/done are all false";
    return out;
  }

  out.valid_json = true;
  return out;
}

SafetyGate::SafetyGate(SafetyGateConfig config)
: cfg_(std::move(config))
{
}

SafetyGateResult SafetyGate::evaluate(
  const VlmDecision & decision,
  const HorizontalPose & base_horiz_t_img,
  double frame_age_s,
  const std::vector<Eigen::Vector3d> & cloud_odom) const
{
  SafetyGateResult res;
  res.raw_waypoint_base = decision.waypoint_base;

  // --- L0: Emergency stop fast-path, structural validity, and freshness ---
  if (decision.valid_json && decision.stop) {
    res.action = GateAction::kEmergencyStop;
    res.code = "gate.emergency_stop";
    res.message = decision.reason.empty() ? "VLM requested immediate stop" : decision.reason;
    return res;
  }
  if (!decision.valid_json) {
    res.action = GateAction::kRejectedInvalid;
    res.code = "gate.invalid_json";
    res.message = decision.parse_error;
    return res;
  }
  if (decision.done) {
    res.action = GateAction::kCompleted;
    res.code = "gate.done";
    res.message = decision.reason.empty() ? "VLM reported task completed" : decision.reason;
    return res;
  }
  if (decision.hold) {
    res.action = GateAction::kHold;
    res.code = "gate.hold";
    res.message = decision.reason.empty() ? "VLM requested hold" : decision.reason;
    return res;
  }
  if (!decision.waypoint_base.allFinite() || !std::isfinite(frame_age_s)) {
    res.action = GateAction::kRejectedInvalid;
    res.code = "gate.non_finite";
    res.message = "waypoint or frame age contains NaN/Inf";
    return res;
  }
  if (frame_age_s > cfg_.max_frame_age_s) {
    res.action = GateAction::kRejectedStale;
    res.code = "gate.stale_frame";
    res.message = "keyframe age exceeded max_frame_age_s";
    return res;
  }

  res.raw_waypoint_odom = PoseSyncBuffer::lift_waypoint_to_odom(
    base_horiz_t_img,
    decision.waypoint_base.x(),
    decision.waypoint_base.y(),
    decision.waypoint_base.z());

  // --- L1: Kinematic & local planning horizon clamp ---
  double wx = decision.waypoint_base.x();
  double wy = decision.waypoint_base.y();
  const double wyaw = wrap_pi(decision.waypoint_base.z());

  if (wx < cfg_.min_x_m) {
    wx = cfg_.min_x_m;
    res.was_clamped = true;
  }
  if (std::fabs(wy) > cfg_.max_abs_y_m) {
    wy = std::copysign(cfg_.max_abs_y_m, wy);
    res.was_clamped = true;
  }
  const double radial = std::hypot(wx, wy);
  if (radial > cfg_.max_horizon_m && radial > 1e-6) {
    const double scale = cfg_.max_horizon_m / radial;
    wx *= scale;
    wy *= scale;
    res.was_clamped = true;
  }

  const double clamped_radial = std::hypot(wx, wy);
  if (clamped_radial < cfg_.pure_rotation_radius_m && std::fabs(wyaw) >= cfg_.min_rotation_rad) {
    res.is_pure_rotation = true;
    res.safe_waypoint_base = Eigen::Vector3d(0.0, 0.0, wyaw);
    res.safe_waypoint_odom = PoseSyncBuffer::lift_waypoint_to_odom(
      base_horiz_t_img, 0.0, 0.0, wyaw);
    res.action = GateAction::kExecuteWaypoint;
    res.code = "gate.ok_rotation";
    res.message = "in-place rotation subgoal validated";
    return res;
  }

  // Partition nearby 3D points into obstacle band and stance/terrain band.
  std::vector<Eigen::Vector2d> obstacles_xy;
  std::vector<Eigen::Vector3d> ground_pts;
  obstacles_xy.reserve(cloud_odom.size() / 2 + 1);
  ground_pts.reserve(cloud_odom.size() / 2 + 1);

  const double max_query_r_sq = (cfg_.max_horizon_m + 1.5) * (cfg_.max_horizon_m + 1.5);
  for (const auto & p : cloud_odom) {
    if (!p.allFinite()) {
      continue;
    }
    const double dx = p.x() - base_horiz_t_img.x;
    const double dy = p.y() - base_horiz_t_img.y;
    if (dx * dx + dy * dy > max_query_r_sq) {
      continue;
    }
    const double dz = p.z() - base_horiz_t_img.z;
    if (dz >= cfg_.obs_z_min_rel_body_m && dz <= cfg_.obs_z_max_rel_body_m) {
      obstacles_xy.emplace_back(p.x(), p.y());
    } else if (dz < cfg_.obs_z_min_rel_body_m && dz >= -1.80) {
      ground_pts.push_back(p);
    }
  }

  // --- L2: 3D obstacle inflation + ray-pullback ---
  const double clearance_sq = cfg_.obstacle_clearance_m * cfg_.obstacle_clearance_m;
  double candidate_dist = clamped_radial;
  const double dir_x = clamped_radial > 1e-6 ? wx / clamped_radial : 1.0;
  const double dir_y = clamped_radial > 1e-6 ? wy / clamped_radial : 0.0;

  // Optional line-of-sight wall cap: prevent shooting a waypoint through a
  // thin wall into unobserved space behind it.
  if (cfg_.pullback_on_ray_occlusion && !obstacles_xy.empty() &&
    candidate_dist > cfg_.min_forward_progress_m)
  {
    const double step = std::max(0.05, cfg_.pullback_step_m);
    for (double s = cfg_.min_forward_progress_m; s <= candidate_dist; s += step) {
      const auto probe = PoseSyncBuffer::lift_waypoint_to_odom(
        base_horiz_t_img, dir_x * s, dir_y * s, wyaw);
      if (!is_clear_2d(probe.x, probe.y, clearance_sq, obstacles_xy)) {
        candidate_dist = std::max(0.0, s - step);
        res.was_pulled_back = true;
        break;
      }
    }
  }

  bool found_clear = false;
  WorldWaypoint chosen_odom{};
  double chosen_dist = candidate_dist;
  const double step = std::max(0.05, cfg_.pullback_step_m);
  for (double s = candidate_dist; s >= cfg_.min_forward_progress_m - 1e-9; s -= step) {
    const auto probe = PoseSyncBuffer::lift_waypoint_to_odom(
      base_horiz_t_img, dir_x * s, dir_y * s, wyaw);
    if (is_clear_2d(probe.x, probe.y, clearance_sq, obstacles_xy)) {
      found_clear = true;
      chosen_odom = probe;
      chosen_dist = s;
      if (s < candidate_dist - 1e-6) {
        res.was_pulled_back = true;
      }
      break;
    }
    res.was_pulled_back = true;
  }

  // Very short nudges (< min_forward_progress_m originally) still get checked directly.
  if (!found_clear && clamped_radial < cfg_.min_forward_progress_m) {
    const auto probe = PoseSyncBuffer::lift_waypoint_to_odom(base_horiz_t_img, wx, wy, wyaw);
    if (is_clear_2d(probe.x, probe.y, clearance_sq, obstacles_xy)) {
      found_clear = true;
      chosen_odom = probe;
      chosen_dist = clamped_radial;
      res.was_pulled_back = false;
    }
  }

  if (!found_clear) {
    res.action = GateAction::kRejectedBlocked;
    res.code = "gate.blocked";
    res.message = "no obstacle-free point found along waypoint ray";
    return res;
  }

  // --- L3: 2.5D terrain step-height and cliff / negative-obstacle check ---
  if (cfg_.enable_terrain_check && !ground_pts.empty()) {
    const double snap_r_sq = cfg_.terrain_snap_radius_m * cfg_.terrain_snap_radius_m;
    const double foot_r_sq = cfg_.footprint_radius_m * cfg_.footprint_radius_m;
    double min_z = std::numeric_limits<double>::infinity();
    double max_z = -std::numeric_limits<double>::infinity();
    double nearest_snap_z = std::numeric_limits<double>::quiet_NaN();
    double nearest_snap_d2 = std::numeric_limits<double>::infinity();
    int foot_count = 0;

    for (const auto & gp : ground_pts) {
      const double dx = gp.x() - chosen_odom.x;
      const double dy = gp.y() - chosen_odom.y;
      const double d2 = dx * dx + dy * dy;
      if (d2 <= snap_r_sq && d2 < nearest_snap_d2) {
        nearest_snap_d2 = d2;
        nearest_snap_z = gp.z();
      }
      if (d2 <= foot_r_sq) {
        min_z = std::min(min_z, gp.z());
        max_z = std::max(max_z, gp.z());
        ++foot_count;
      }
    }

    if (std::isfinite(nearest_snap_z)) {
      const double drop_from_body = base_horiz_t_img.z - nearest_snap_z;
      if (drop_from_body > cfg_.max_stance_drop_m) {
        res.action = GateAction::kRejectedCliff;
        res.code = "gate.cliff_drop";
        res.message = "terrain drop below body exceeds max_stance_drop_m";
        return res;
      }
    }
    if (foot_count >= 2 && (max_z - min_z) > cfg_.max_step_height_m * 2.0) {
      res.action = GateAction::kRejectedCliff;
      res.code = "gate.steep_step";
      res.message = "footprint surface height span exceeds traversable step limit";
      return res;
    }
  }

  res.safe_waypoint_base = Eigen::Vector3d(dir_x * chosen_dist, dir_y * chosen_dist, wyaw);
  res.safe_waypoint_odom = chosen_odom;
  res.action = GateAction::kExecuteWaypoint;
  res.code = res.was_pulled_back ? "gate.ok_pullback" :
    (res.was_clamped ? "gate.ok_clamped" : "gate.ok");
  res.message = "waypoint passed L0-L3 safety gate";
  return res;
}

}  // namespace go2_vlm_nav
