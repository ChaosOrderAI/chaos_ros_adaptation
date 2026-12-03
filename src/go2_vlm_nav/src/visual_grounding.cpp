#include "go2_vlm_nav/visual_grounding.hpp"

#include <algorithm>
#include <cmath>
#include <iomanip>
#include <sstream>

#include <opencv2/calib3d.hpp>
#include <opencv2/imgcodecs.hpp>
#include <opencv2/imgproc.hpp>
#include <yaml-cpp/yaml.h>

namespace go2_vlm_nav
{

namespace
{

constexpr double kPi = 3.14159265358979323846;

YAML::Node unwrap_ros_params(const YAML::Node & root)
{
  if (root["/**"] && root["/**"]["ros__parameters"]) {
    return root["/**"]["ros__parameters"];
  }
  for (auto it = root.begin(); it != root.end(); ++it) {
    if (it->second.IsMap() && it->second["ros__parameters"]) {
      return it->second["ros__parameters"];
    }
  }
  return root;
}

}  // namespace

std::string base64_encode(const unsigned char * data, std::size_t len)
{
  static constexpr char kTable[] =
    "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789+/";
  std::string out;
  out.reserve(((len + 2) / 3) * 4);
  for (std::size_t i = 0; i < len; i += 3) {
    const unsigned int b0 = data[i];
    const unsigned int b1 = (i + 1 < len) ? data[i + 1] : 0U;
    const unsigned int b2 = (i + 2 < len) ? data[i + 2] : 0U;
    const unsigned int triple = (b0 << 16U) | (b1 << 8U) | b2;
    out.push_back(kTable[(triple >> 18U) & 0x3FU]);
    out.push_back(kTable[(triple >> 12U) & 0x3FU]);
    out.push_back((i + 1 < len) ? kTable[(triple >> 6U) & 0x3FU] : '=');
    out.push_back((i + 2 < len) ? kTable[triple & 0x3FU] : '=');
  }
  return out;
}

CameraCalibration load_calibration_from_yaml(
  const std::string & camera_yaml_path,
  const std::string & livo_yaml_path)
{
  CameraCalibration calib;
  if (!camera_yaml_path.empty()) {
    const YAML::Node cam_params = unwrap_ros_params(YAML::LoadFile(camera_yaml_path));
    if (cam_params["cam_width"]) {calib.width = cam_params["cam_width"].as<int>();}
    if (cam_params["cam_height"]) {calib.height = cam_params["cam_height"].as<int>();}
    if (cam_params["cam_fx"]) {calib.fx = cam_params["cam_fx"].as<double>();}
    if (cam_params["cam_fy"]) {calib.fy = cam_params["cam_fy"].as<double>();}
    if (cam_params["cam_cx"]) {calib.cx = cam_params["cam_cx"].as<double>();}
    if (cam_params["cam_cy"]) {calib.cy = cam_params["cam_cy"].as<double>();}
    if (cam_params["cam_d0"]) {calib.dist[0] = cam_params["cam_d0"].as<double>();}
    if (cam_params["cam_d1"]) {calib.dist[1] = cam_params["cam_d1"].as<double>();}
    if (cam_params["cam_d2"]) {calib.dist[2] = cam_params["cam_d2"].as<double>();}
    if (cam_params["cam_d3"]) {calib.dist[3] = cam_params["cam_d3"].as<double>();}
    if (cam_params["cam_d4"]) {calib.dist[4] = cam_params["cam_d4"].as<double>();}
  }

  if (!livo_yaml_path.empty()) {
    const YAML::Node livo_params = unwrap_ros_params(YAML::LoadFile(livo_yaml_path));
    const YAML::Node ext = livo_params["extrin_calib"];
    if (ext) {
      if (ext["extrinsic_T"] && ext["extrinsic_T"].size() == 3) {
        const auto v = ext["extrinsic_T"].as<std::vector<double>>();
        calib.t_imu_from_lidar = Eigen::Vector3d(v[0], v[1], v[2]);
      }
      if (ext["extrinsic_R"] && ext["extrinsic_R"].size() == 9) {
        const auto v = ext["extrinsic_R"].as<std::vector<double>>();
        calib.R_imu_from_lidar <<
          v[0], v[1], v[2],
          v[3], v[4], v[5],
          v[6], v[7], v[8];
      }
      if (ext["Pcl"] && ext["Pcl"].size() == 3) {
        const auto v = ext["Pcl"].as<std::vector<double>>();
        calib.t_cam_from_lidar = Eigen::Vector3d(v[0], v[1], v[2]);
      }
      if (ext["Rcl"] && ext["Rcl"].size() == 9) {
        const auto v = ext["Rcl"].as<std::vector<double>>();
        calib.R_cam_from_lidar <<
          v[0], v[1], v[2],
          v[3], v[4], v[5],
          v[6], v[7], v[8];
      }
    }
  }
  return calib;
}

VisualGrounding::VisualGrounding(
  const CameraCalibration & calib,
  VisualGroundingConfig config)
: calib_(calib), cfg_(std::move(config))
{
  Eigen::Isometry3d T_imu_from_lidar = Eigen::Isometry3d::Identity();
  T_imu_from_lidar.linear() = calib_.R_imu_from_lidar;
  T_imu_from_lidar.translation() = calib_.t_imu_from_lidar;

  Eigen::Isometry3d T_cam_from_lidar = Eigen::Isometry3d::Identity();
  T_cam_from_lidar.linear() = calib_.R_cam_from_lidar;
  T_cam_from_lidar.translation() = calib_.t_cam_from_lidar;

  T_cam_from_imu_ = T_cam_from_lidar * T_imu_from_lidar.inverse();

  const cv::Mat K_raw = (cv::Mat_<double>(3, 3) <<
    calib_.fx, 0.0, calib_.cx,
    0.0, calib_.fy, calib_.cy,
    0.0, 0.0, 1.0);
  const cv::Mat D_raw = (cv::Mat_<double>(1, 5) <<
    calib_.dist[0], calib_.dist[1], calib_.dist[2], calib_.dist[3], calib_.dist[4]);

  const double sx = static_cast<double>(cfg_.target_width) / std::max(1, calib_.width);
  const double sy = static_cast<double>(cfg_.target_height) / std::max(1, calib_.height);
  K_scaled_ = (cv::Mat_<double>(3, 3) <<
    calib_.fx * sx, 0.0, calib_.cx * sx,
    0.0, calib_.fy * sy, calib_.cy * sy,
    0.0, 0.0, 1.0);

  cv::initUndistortRectifyMap(
    K_raw, D_raw, cv::Mat(), K_scaled_,
    cv::Size(cfg_.target_width, cfg_.target_height),
    CV_16SC2, map1_, map2_);
}

LidarSectorSummary VisualGrounding::compute_lidar_sectors(
  const HorizontalPose & base_horiz,
  const std::vector<Eigen::Vector3d> & cloud_odom) const
{
  LidarSectorSummary summary;
  summary.clearance_m.fill(cfg_.sector_max_range_m);

  for (const auto & p_odom : cloud_odom) {
    if (!p_odom.allFinite()) {
      continue;
    }
    const Eigen::Vector3d rel = PoseSyncBuffer::odom_to_base_horiz(base_horiz, p_odom);
    if (rel.z() < cfg_.obs_z_min_rel_body_m || rel.z() > cfg_.obs_z_max_rel_body_m) {
      continue;
    }
    const double r = std::hypot(rel.x(), rel.y());
    if (r < cfg_.sector_min_range_m || r > cfg_.sector_max_range_m) {
      continue;
    }
    const double angle_deg = std::atan2(rel.y(), rel.x()) * 180.0 / kPi;
    // Wrap [-180, 180] onto 12 x 30-deg bins centered at 0, +30, ..., +180, ..., -30.
    double shifted = angle_deg + 15.0;
    if (shifted < 0.0) {
      shifted += 360.0;
    }
    const int bin = static_cast<int>(std::floor(shifted / 30.0)) % 12;
    summary.clearance_m[bin] = std::min(summary.clearance_m[bin], r);
  }

  static constexpr const char * kLabels[12] = {
    "front_0", "left_30", "left_60", "left_90",
    "back_left_120", "back_left_150", "back_180", "back_right_-150",
    "back_right_-120", "right_-90", "right_-60", "right_-30"
  };

  std::ostringstream oss;
  oss << std::fixed << std::setprecision(1) << "{";
  for (int i = 0; i < 12; ++i) {
    if (i > 0) {
      oss << ", ";
    }
    oss << kLabels[i] << ":" << summary.clearance_m[i];
    if ((i == 2 || i == 3 || i == 9 || i == 10) && summary.clearance_m[i] >= 2.8) {
      oss << "(open)";
    }
  }
  oss << "}";
  summary.compact_text = oss.str();
  return summary;
}

bool VisualGrounding::project_odom_point(
  const Eigen::Vector3d & point_odom,
  const StampedPoseSE3 & body_pose_odom,
  Eigen::Vector2d & uv_out) const
{
  Eigen::Isometry3d T_odom_from_body = Eigen::Isometry3d::Identity();
  T_odom_from_body.linear() = body_pose_odom.orientation.normalized().toRotationMatrix();
  T_odom_from_body.translation() = body_pose_odom.position;

  Eigen::Isometry3d T_body_from_imu = Eigen::Isometry3d::Identity();
  T_body_from_imu.translation() = cfg_.imu_offset_in_body;

  const Eigen::Isometry3d T_odom_from_imu = T_odom_from_body * T_body_from_imu;
  const Eigen::Vector3d p_imu = T_odom_from_imu.inverse() * point_odom;
  const Eigen::Vector3d p_cam = T_cam_from_imu_ * p_imu;
  if (p_cam.z() <= 0.20) {
    return false;
  }

  const double fx = K_scaled_.at<double>(0, 0);
  const double fy = K_scaled_.at<double>(1, 1);
  const double cx = K_scaled_.at<double>(0, 2);
  const double cy = K_scaled_.at<double>(1, 2);

  const double u = fx * (p_cam.x() / p_cam.z()) + cx;
  const double v = fy * (p_cam.y() / p_cam.z()) + cy;
  if (u < 0.0 || u >= cfg_.target_width || v < 0.0 || v >= cfg_.target_height) {
    return false;
  }
  uv_out = Eigen::Vector2d(u, v);
  return true;
}

GroundedKeyframe VisualGrounding::render_grounded_keyframe(
  const cv::Mat & raw_bgr,
  const StampedPoseSE3 & body_pose_t_img,
  const HorizontalPose & base_horiz_t_img,
  const std::vector<Eigen::Vector3d> & cloud_odom) const
{
  GroundedKeyframe out;
  if (raw_bgr.empty()) {
    return out;
  }

  if (raw_bgr.cols == calib_.width && raw_bgr.rows == calib_.height) {
    cv::remap(raw_bgr, out.annotated_bgr, map1_, map2_, cv::INTER_LINEAR);
  } else {
    cv::resize(
      raw_bgr, out.annotated_bgr,
      cv::Size(cfg_.target_width, cfg_.target_height), 0.0, 0.0, cv::INTER_LINEAR);
  }

  if (cfg_.draw_metric_anchors) {
    std::vector<Eigen::Vector2d> obstacles_xy;
    obstacles_xy.reserve(cloud_odom.size() / 2 + 1);
    for (const auto & p : cloud_odom) {
      if (!p.allFinite()) {
        continue;
      }
      const double dz = p.z() - base_horiz_t_img.z;
      if (dz >= cfg_.obs_z_min_rel_body_m && dz <= cfg_.obs_z_max_rel_body_m) {
        obstacles_xy.emplace_back(p.x(), p.y());
      }
    }
    const double r_sq = cfg_.obstacle_clearance_m * cfg_.obstacle_clearance_m;

    static constexpr double kCandidateX[] = {1.5, 2.5, 3.5};
    static constexpr double kCandidateY[] = {-0.45, 0.0, 0.45};

    for (double cx_m : kCandidateX) {
      for (double cy_m : kCandidateY) {
        if (std::fabs(cy_m) > 0.30 * cx_m) {
          // Outside the 37-deg narrow HFOV cone.
          continue;
        }
        const auto wp_odom = PoseSyncBuffer::lift_waypoint_to_odom(
          base_horiz_t_img, cx_m, cy_m, 0.0);
        bool clear = true;
        for (const auto & obs : obstacles_xy) {
          const double dx = obs.x() - wp_odom.x;
          const double dy = obs.y() - wp_odom.y;
          if (dx * dx + dy * dy < r_sq) {
            clear = false;
            break;
          }
        }
        if (!clear) {
          continue;
        }

        // Project obstacle-free `(x, y)` candidate coordinates onto the image:
        // - Horizontal camera (`anchor_elevation_slope = 0.0, anchor_z_offset_m = -0.24`):
        //   places anchors directly on the physical floor plane in front of the robot.
        // - Upward-tilted camera (`anchor_elevation_slope = 0.28`): lifts anchors into FOV.
        const double z_anchor =
          wp_odom.z + cfg_.imu_offset_in_body.z() + cfg_.anchor_z_offset_m +
          cfg_.anchor_elevation_slope * cx_m;
        Eigen::Vector2d uv;
        if (!project_odom_point(Eigen::Vector3d(wp_odom.x, wp_odom.y, z_anchor), body_pose_t_img, uv)) {
          continue;
        }

        const cv::Point pt(static_cast<int>( std::lround(uv.x()) ),
          static_cast<int>( std::lround(uv.y()) ));
        cv::line(
          out.annotated_bgr, pt,
          cv::Point(pt.x, std::min(cfg_.target_height - 1, pt.y + 36)),
          cv::Scalar(40, 230, 80), 1, cv::LINE_AA);
        cv::circle(out.annotated_bgr, pt, 5, cv::Scalar(0, 0, 0), -1, cv::LINE_AA);
        cv::circle(out.annotated_bgr, pt, 4, cv::Scalar(50, 255, 100), -1, cv::LINE_AA);

        std::ostringstream label;
        label << std::fixed << std::setprecision(1) << "(" << cx_m << "," << cy_m << ")";
        cv::putText(
          out.annotated_bgr, label.str(),
          cv::Point(std::max(2, pt.x - 28), std::max(14, pt.y - 8)),
          cv::FONT_HERSHEY_SIMPLEX, 0.36, cv::Scalar(0, 0, 0), 2, cv::LINE_AA);
        cv::putText(
          out.annotated_bgr, label.str(),
          cv::Point(std::max(2, pt.x - 28), std::max(14, pt.y - 8)),
          cv::FONT_HERSHEY_SIMPLEX, 0.36, cv::Scalar(180, 255, 180), 1, cv::LINE_AA);
        ++out.anchored_marks_drawn;
      }
    }
  }

  const std::vector<int> encode_params = {
    cv::IMWRITE_JPEG_QUALITY, std::clamp(cfg_.jpeg_quality, 30, 95)
  };
  cv::imencode(".jpg", out.annotated_bgr, out.jpeg_bytes, encode_params);
  out.data_uri_base64 = "data:image/jpeg;base64," +
    base64_encode(out.jpeg_bytes.data(), out.jpeg_bytes.size());
  return out;
}

}  // namespace go2_vlm_nav
