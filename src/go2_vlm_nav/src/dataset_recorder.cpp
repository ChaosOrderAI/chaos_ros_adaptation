#include "go2_vlm_nav/dataset_recorder.hpp"

#include <cmath>
#include <filesystem>
#include <fstream>
#include <iomanip>
#include <sstream>

namespace go2_vlm_nav
{

namespace
{
double round3(double v)
{
  return std::round(v * 1000.0) / 1000.0;
}
}  // namespace

DatasetRecorder::DatasetRecorder(DatasetRecorderConfig config)
: cfg_(std::move(config))
{
}

void DatasetRecorder::record_step(
  std::uint64_t seq,
  const HorizontalPose & base_horiz_t_img,
  const std::vector<unsigned char> & jpeg_bytes,
  const std::string & instruction,
  const std::string & lidar_sectors,
  const nlohmann::json & memory_summary,
  const std::string & raw_vlm_content,
  const SafetyGateResult & gate_result,
  std::int64_t latency_ms)
{
  if (!cfg_.enabled) {
    return;
  }

  const std::lock_guard<std::mutex> guard(mutex_);
  std::filesystem::path root(cfg_.output_dir);
  std::filesystem::path img_dir = root / "images";
  if (!dirs_created_) {
    std::error_code ec;
    std::filesystem::create_directories(img_dir, ec);
    dirs_created_ = true;
  }

  std::ostringstream fname;
  fname << "seq_" << std::setw(6) << std::setfill('0') << seq << ".jpg";
  const std::string rel_path = std::string("images/") + fname.str();
  if (!jpeg_bytes.empty()) {
    std::ofstream img_out(img_dir / fname.str(), std::ios::binary);
    img_out.write(
      reinterpret_cast<const char *>(jpeg_bytes.data()),
      static_cast<std::streamsize>(jpeg_bytes.size()));
  }

  PendingStep step;
  step.seq = seq;
  step.base_horiz = base_horiz_t_img;
  step.image_rel_path = rel_path;
  step.instruction = instruction;
  step.lidar_sectors = lidar_sectors;
  step.memory_summary = memory_summary;
  step.raw_vlm_content = raw_vlm_content;
  step.gate_result = gate_result;
  step.latency_ms = latency_ms;
  pending_.push_back(std::move(step));
}

std::size_t DatasetRecorder::flush_ready(
  const PoseSyncBuffer & pose_buffer,
  const Eigen::Vector3d & body_offset_in_pose_frame)
{
  if (!cfg_.enabled) {
    return 0;
  }
  const auto newest = pose_buffer.latest();
  if (!newest) {
    return 0;
  }

  const std::int64_t horizon_ns =
    static_cast<std::int64_t>(std::max(0.2, cfg_.expert_horizon_s) * 1e9);
  std::size_t written = 0;

  const std::lock_guard<std::mutex> guard(mutex_);
  while (!pending_.empty()) {
    const auto & front = pending_.front();
    const std::int64_t target_ns = front.base_horiz.stamp_ns + horizon_ns;
    if (newest->stamp_ns < target_ns) {
      break;
    }

    const auto future_pose = pose_buffer.interpolate(target_ns, 100000000LL);
    if (future_pose) {
      const HorizontalPose future_horiz = PoseSyncBuffer::extract_horizontal(
        *future_pose, body_offset_in_pose_frame);
      const Eigen::Vector3d expert_wp = PoseSyncBuffer::relative_waypoint_in_base_horiz(
        front.base_horiz, future_horiz);
      if (write_jsonl_line_locked(front, &expert_wp)) {
        ++written;
      }
    } else {
      if (write_jsonl_line_locked(front, nullptr)) {
        ++written;
      }
    }
    pending_.pop_front();
  }
  return written;
}

std::size_t DatasetRecorder::flush_all()
{
  if (!cfg_.enabled) {
    return 0;
  }
  const std::lock_guard<std::mutex> guard(mutex_);
  std::size_t written = 0;
  while (!pending_.empty()) {
    if (write_jsonl_line_locked(pending_.front(), nullptr)) {
      ++written;
    }
    pending_.pop_front();
  }
  return written;
}

bool DatasetRecorder::write_jsonl_line_locked(
  const PendingStep & step,
  const Eigen::Vector3d * expert_wp_base)
{
  const std::filesystem::path jsonl_path =
    std::filesystem::path(cfg_.output_dir) / "vlm_nav_dataset.jsonl";
  std::ofstream ofs(jsonl_path, std::ios::app);
  if (!ofs.is_open()) {
    return false;
  }

  const bool safety_intervened =
    step.gate_result.was_clamped ||
    step.gate_result.was_pulled_back ||
    step.gate_result.action == GateAction::kRejectedBlocked ||
    step.gate_result.action == GateAction::kRejectedCliff;

  nlohmann::json row = {
    {"seq", step.seq},
    {"t_img_ns", step.base_horiz.stamp_ns},
    {"image", step.image_rel_path},
    {"instruction", step.instruction},
    {"lidar_clearance_m", step.lidar_sectors},
    {"memory", step.memory_summary},
    {"vlm_raw_output", step.raw_vlm_content},
    {"vlm_raw_waypoint", {
        round3(step.gate_result.raw_waypoint_base.x()),
        round3(step.gate_result.raw_waypoint_base.y()),
        round3(step.gate_result.raw_waypoint_base.z())}},
    {"gated_waypoint", {
        round3(step.gate_result.safe_waypoint_base.x()),
        round3(step.gate_result.safe_waypoint_base.y()),
        round3(step.gate_result.safe_waypoint_base.z())}},
    {"gate_code", step.gate_result.code},
    {"dpo_pair_candidate", safety_intervened},
    {"latency_ms", step.latency_ms},
  };
  if (expert_wp_base != nullptr) {
    row["expert_waypoint_1p5s"] = {
      round3(expert_wp_base->x()),
      round3(expert_wp_base->y()),
      round3(expert_wp_base->z())
    };
  } else {
    row["expert_waypoint_1p5s"] = nullptr;
  }

  ofs << row.dump() << "\n";
  return true;
}

}  // namespace go2_vlm_nav
