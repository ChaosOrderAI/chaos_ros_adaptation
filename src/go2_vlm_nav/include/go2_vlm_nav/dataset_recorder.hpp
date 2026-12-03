#pragma once

#include <cstdint>
#include <deque>
#include <mutex>
#include <string>
#include <vector>

#include <nlohmann/json.hpp>

#include "go2_vlm_nav/pose_sync_buffer.hpp"
#include "go2_vlm_nav/safety_gate.hpp"

namespace go2_vlm_nav
{

struct DatasetRecorderConfig
{
  bool enabled = false;
  std::string output_dir = "log/vlm_dataset";
  /// Lookahead horizon (seconds) used to compute zero-manual-label ground-truth
  /// trajectory waypoints `expert_waypoint_base` from actual robot motion.
  double expert_horizon_s = 1.50;
};

/// Records synchronized keyframes, prompts, raw VLM outputs, safety-gated
/// actions, and retroactive `t_img + 1.5s` ground-truth trajectory waypoints
/// into JSONL for LoRA SFT and DPO post-training.
class DatasetRecorder
{
public:
  explicit DatasetRecorder(DatasetRecorderConfig config = {});

  bool enabled() const {return cfg_.enabled;}

  void record_step(
    std::uint64_t seq,
    const HorizontalPose & base_horiz_t_img,
    const std::vector<unsigned char> & jpeg_bytes,
    const std::string & instruction,
    const std::string & lidar_sectors,
    const nlohmann::json & memory_summary,
    const std::string & raw_vlm_content,
    const SafetyGateResult & gate_result,
    std::int64_t latency_ms);

  /// Flush pending steps whose `t_img + expert_horizon_s` is now available in `pose_buffer`.
  std::size_t flush_ready(
    const PoseSyncBuffer & pose_buffer,
    const Eigen::Vector3d & body_offset_in_pose_frame = Eigen::Vector3d::Zero());

  /// Write any remaining buffered samples (without future lookahead) before shutdown.
  std::size_t flush_all();

private:
  struct PendingStep
  {
    std::uint64_t seq = 0;
    HorizontalPose base_horiz{};
    std::string image_rel_path;
    std::string instruction;
    std::string lidar_sectors;
    nlohmann::json memory_summary;
    std::string raw_vlm_content;
    SafetyGateResult gate_result;
    std::int64_t latency_ms = 0;
  };

  bool write_jsonl_line_locked(
    const PendingStep & step,
    const Eigen::Vector3d * expert_wp_base);

  DatasetRecorderConfig cfg_;
  std::mutex mutex_;
  bool dirs_created_ = false;
  std::deque<PendingStep> pending_;
};

}  // namespace go2_vlm_nav
