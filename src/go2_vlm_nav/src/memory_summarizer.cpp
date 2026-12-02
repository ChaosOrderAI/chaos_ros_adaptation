#include "go2_vlm_nav/memory_summarizer.hpp"

#include <algorithm>
#include <cctype>
#include <cmath>
#include <fstream>

namespace go2_vlm_nav
{

namespace
{

constexpr double kPi = 3.14159265358979323846;

double round2(double v)
{
  return std::round(v * 100.0) / 100.0;
}

std::string to_lower_ascii(std::string s)
{
  for (char & c : s) {
    c = static_cast<char>(std::tolower(static_cast<unsigned char>(c)));
  }
  return s;
}

}  // namespace

MemorySummarizer::MemorySummarizer(MemorySummarizerConfig config)
: cfg_(std::move(config))
{
}

bool MemorySummarizer::load_scene_graph_file(const std::string & path)
{
  if (path.empty()) {
    return false;
  }
  std::ifstream ifs(path);
  if (!ifs.is_open()) {
    return false;
  }
  std::string content((std::istreambuf_iterator<char>(ifs)), std::istreambuf_iterator<char>());
  return update_scene_graph_json(content);
}

bool MemorySummarizer::update_scene_graph_json(const std::string & json_str)
{
  nlohmann::json doc;
  try {
    doc = nlohmann::json::parse(json_str);
  } catch (const std::exception &) {
    return false;
  }
  if (!doc.is_object()) {
    return false;
  }

  std::vector<SemanticLandmark> parsed;
  auto parse_list = [&](const char * key, const char * group_name) {
      if (!doc.contains(key) || !doc[key].is_array()) {
        return;
      }
      for (const auto & item : doc[key]) {
        if (!item.is_object()) {
          continue;
        }
        const std::string status = item.value("status", "confirmed");
        if (status != "confirmed") {
          continue;
        }
        if (!item.contains("centroid") || !item["centroid"].is_array() ||
          item["centroid"].size() != 3)
        {
          continue;
        }
        SemanticLandmark lm;
        lm.id = item.value("id", "");
        lm.label = item.value("label", "");
        lm.group = group_name;
        lm.confidence = item.value("confidence", 1.0);
        lm.centroid_map = Eigen::Vector3d(
          item["centroid"][0].get<double>(),
          item["centroid"][1].get<double>(),
          item["centroid"][2].get<double>());
        if (!lm.label.empty() && lm.centroid_map.allFinite()) {
          parsed.push_back(std::move(lm));
        }
      }
    };

  parse_list("objects", "object");
  parse_list("structures", "structure");

  const std::lock_guard<std::mutex> guard(mutex_);
  landmarks_ = std::move(parsed);
  return true;
}

void MemorySummarizer::reset_episodic_memory()
{
  const std::lock_guard<std::mutex> guard(mutex_);
  breadcrumbs_odom_.clear();
  visited_history_odom_.clear();
  recent_decisions_.clear();
}

void MemorySummarizer::record_pose(const HorizontalPose & pose_odom)
{
  const std::lock_guard<std::mutex> guard(mutex_);
  if (!breadcrumbs_odom_.empty()) {
    const auto & last = breadcrumbs_odom_.back();
    if (std::hypot(pose_odom.x - last.x, pose_odom.y - last.y) < cfg_.breadcrumb_spacing_m) {
      return;
    }
  }
  breadcrumbs_odom_.push_back(pose_odom);
  while (breadcrumbs_odom_.size() > cfg_.max_breadcrumbs) {
    breadcrumbs_odom_.pop_front();
  }
  visited_history_odom_.emplace_back(pose_odom.x, pose_odom.y);
  if (visited_history_odom_.size() > 256) {
    visited_history_odom_.erase(visited_history_odom_.begin());
  }
}

void MemorySummarizer::record_decision(
  const std::string & action_code,
  const Eigen::Vector3d & safe_wp_base,
  const std::string & reason)
{
  const std::lock_guard<std::mutex> guard(mutex_);
  DecisionEntry entry;
  entry.action = action_code;
  entry.wp_base = safe_wp_base;
  entry.reason = reason.size() > 80 ? reason.substr(0, 80) : reason;
  recent_decisions_.push_back(std::move(entry));
  while (recent_decisions_.size() > cfg_.max_recent_decisions) {
    recent_decisions_.pop_front();
  }
}

std::size_t MemorySummarizer::landmark_count() const
{
  const std::lock_guard<std::mutex> guard(mutex_);
  return landmarks_.size();
}

nlohmann::json MemorySummarizer::build_summary(
  const HorizontalPose & base_horiz_t_img,
  const std::string & instruction,
  const Eigen::Isometry3d & T_map_from_odom) const
{
  const std::lock_guard<std::mutex> guard(mutex_);
  const Eigen::Isometry3d T_odom_from_map = T_map_from_odom.inverse();
  const std::string instr_lower = to_lower_ascii(instruction);

  struct RankedLandmark
  {
    bool matches_instruction = false;
    double dist_m = 0.0;
    double bearing_deg = 0.0;
    Eigen::Vector3d rel_xyz = Eigen::Vector3d::Zero();
    bool visited = false;
    const SemanticLandmark * lm = nullptr;
  };

  std::vector<RankedLandmark> ranked;
  const double visit_r2 = cfg_.visited_radius_m * cfg_.visited_radius_m;
  for (const auto & lm : landmarks_) {
    const Eigen::Vector3d p_odom = T_odom_from_map * lm.centroid_map;
    const Eigen::Vector3d rel = PoseSyncBuffer::odom_to_base_horiz(base_horiz_t_img, p_odom);
    const double dist = std::hypot(rel.x(), rel.y());
    const bool matches = !lm.label.empty() &&
      instr_lower.find(to_lower_ascii(lm.label)) != std::string::npos;
    if (!matches && dist > cfg_.max_landmark_radius_m) {
      continue;
    }

    bool visited = false;
    for (const auto & v : visited_history_odom_) {
      const double dx = v.x() - p_odom.x();
      const double dy = v.y() - p_odom.y();
      if (dx * dx + dy * dy <= visit_r2) {
        visited = true;
        break;
      }
    }

    RankedLandmark r;
    r.matches_instruction = matches;
    r.dist_m = dist;
    r.bearing_deg = std::atan2(rel.y(), rel.x()) * 180.0 / kPi;
    r.rel_xyz = rel;
    r.visited = visited;
    r.lm = &lm;
    ranked.push_back(r);
  }

  std::sort(
    ranked.begin(), ranked.end(),
    [](const RankedLandmark & a, const RankedLandmark & b) {
      if (a.matches_instruction != b.matches_instruction) {
        return a.matches_instruction > b.matches_instruction;
      }
      return a.dist_m < b.dist_m;
    });

  nlohmann::json lm_json = nlohmann::json::array();
  const std::size_t keep = std::min(ranked.size(), cfg_.max_landmarks);
  for (std::size_t i = 0; i < keep; ++i) {
    const auto & r = ranked[i];
    lm_json.push_back({
      {"id", r.lm->id},
      {"label", r.lm->label},
      {"rel_xy", {round2(r.rel_xyz.x()), round2(r.rel_xyz.y())}},
      {"bearing_deg", static_cast<int>(std::lround(r.bearing_deg))},
      {"visited", r.visited},
    });
  }

  nlohmann::json crumbs_json = nlohmann::json::array();
  for (const auto & bc : breadcrumbs_odom_) {
    const Eigen::Vector3d rel = PoseSyncBuffer::odom_to_base_horiz(
      base_horiz_t_img, Eigen::Vector3d(bc.x, bc.y, bc.z));
    crumbs_json.push_back({round2(rel.x()), round2(rel.y())});
  }

  nlohmann::json hist_json = nlohmann::json::array();
  for (const auto & d : recent_decisions_) {
    hist_json.push_back({
      {"code", d.action},
      {"wp", {round2(d.wp_base.x()), round2(d.wp_base.y()), round2(d.wp_base.z())}},
      {"reason", d.reason},
    });
  }

  return {
    {"landmarks_rel", std::move(lm_json)},
    {"breadcrumbs_rel_xy", std::move(crumbs_json)},
    {"recent_steps", std::move(hist_json)},
  };
}

}  // namespace go2_vlm_nav
