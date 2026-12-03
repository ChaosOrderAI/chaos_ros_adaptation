#pragma once

#include <cstddef>
#include <deque>
#include <mutex>
#include <string>
#include <vector>

#include <Eigen/Core>
#include <Eigen/Geometry>
#include <nlohmann/json.hpp>

#include "go2_vlm_nav/pose_sync_buffer.hpp"

namespace go2_vlm_nav
{

struct MemorySummarizerConfig
{
  double max_landmark_radius_m = 15.0;
  std::size_t max_landmarks = 8;
  double breadcrumb_spacing_m = 0.50;
  std::size_t max_breadcrumbs = 6;
  std::size_t max_recent_decisions = 3;
  double visited_radius_m = 1.20;
};

struct SemanticLandmark
{
  std::string id;
  std::string label;
  std::string group;  // "object" or "structure"
  Eigen::Vector3d centroid_map = Eigen::Vector3d::Zero();
  double confidence = 1.0;
};

class MemorySummarizer
{
public:
  explicit MemorySummarizer(MemorySummarizerConfig config = {});

  /// Load `scene_graph.json` exported by `go2_semantic_map`. Returns true on success.
  bool load_scene_graph_file(const std::string & path);

  /// Parse a live `go2_semantic_map` JSON document string.
  bool update_scene_graph_json(const std::string & json_str);

  /// Clear breadcrumbs and decision history (e.g. when a new task instruction arrives).
  void reset_episodic_memory();

  /// Append robot pose to anti-oscillation breadcrumb trail if moved >= breadcrumb_spacing_m.
  void record_pose(const HorizontalPose & pose_odom);

  /// Record the outcome of one VLM step for short-term temporal continuity.
  void record_decision(
    const std::string & action_code,
    const Eigen::Vector3d & safe_wp_base,
    const std::string & reason);

  /// Build compact JSON memory summary relative to `base_horiz_t_img` (< ~180 tokens).
  nlohmann::json build_summary(
    const HorizontalPose & base_horiz_t_img,
    const std::string & instruction,
    const Eigen::Isometry3d & T_map_from_odom = Eigen::Isometry3d::Identity()) const;

  std::size_t landmark_count() const;

private:
  struct DecisionEntry
  {
    std::string action;
    Eigen::Vector3d wp_base = Eigen::Vector3d::Zero();
    std::string reason;
  };

  MemorySummarizerConfig cfg_;
  mutable std::mutex mutex_;
  std::vector<SemanticLandmark> landmarks_;
  std::deque<HorizontalPose> breadcrumbs_odom_;
  std::vector<Eigen::Vector2d> visited_history_odom_;
  std::deque<DecisionEntry> recent_decisions_;
};

}  // namespace go2_vlm_nav
