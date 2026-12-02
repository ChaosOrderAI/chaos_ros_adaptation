#pragma once

#include <array>
#include <string>
#include <vector>

#include <Eigen/Core>
#include <Eigen/Geometry>
#include <opencv2/core.hpp>

#include "go2_vlm_nav/pose_sync_buffer.hpp"

namespace go2_vlm_nav
{

struct CameraCalibration
{
  int width = 1224;
  int height = 1024;
  double fx = 1831.53;
  double fy = 1831.15;
  double cx = 608.00;
  double cy = 524.82;
  std::array<double, 5> dist{{ -0.031925, 0.132999, 0.0, 0.0, 0.0 }};

  /// Extrinsic `p_imu = R_il * p_lidar + t_il` (from go2_mid360.yaml).
  Eigen::Matrix3d R_imu_from_lidar = Eigen::Matrix3d::Identity();
  Eigen::Vector3d t_imu_from_lidar = Eigen::Vector3d(-0.011, -0.02329, 0.04412);

  /// Extrinsic `p_cam = R_cl * p_lidar + p_cl` (calibrated optical frame).
  Eigen::Matrix3d R_cam_from_lidar = (Eigen::Matrix3d() <<
    -0.005884, -0.999976, -0.003541,
     0.422569,  0.000723, -0.906331,
     0.906312, -0.006829,  0.422554).finished();
  Eigen::Vector3d t_cam_from_lidar = Eigen::Vector3d(0.00727, -0.07016, 0.09527);
};

struct VisualGroundingConfig
{
  int target_width = 640;
  int target_height = 536;
  int jpeg_quality = 80;
  bool draw_metric_anchors = true;
  double obstacle_clearance_m = 0.35;
  double sector_max_range_m = 5.0;
  double sector_min_range_m = 0.25;
  double obs_z_min_rel_body_m = -0.16;
  double obs_z_max_rel_body_m = 0.55;
  /// Position of Mid-360 IMU (`base_link` / `imu_link`) expressed in the pose stream's frame
  /// (`[0,0,0]` when pose stream is `/aft_mapped_to_init`; `[0.311, 0.02329, 0.10588]`
  /// when `/body_pose` `trunk`, matching `base_to_trunk` in `go2_sensors.urdf`).
  Eigen::Vector3d imu_offset_in_body = Eigen::Vector3d(0.311, 0.02329, 0.10588);
  /// Anchor Z height relative to `base_horiz.z + imu_offset_in_body.z()` plus `slope * cx_m`.
  /// For a horizontal front camera (`pitch = 0`, Lingao UGV), `anchor_z_offset_m = -0.24` and
  /// `anchor_elevation_slope = 0.0` projects `(x, y)` directly onto the physical floor plane.
  double anchor_z_offset_m = 0.0;
  double anchor_elevation_slope = 0.28;
};

struct LidarSectorSummary
{
  /// 12 sectors counter-clockwise starting at 0 deg (front), 30 deg steps:
  /// idx 0=0, 1=+30, 2=+60, 3=+90(left), ..., 6=180(back), ..., 9=-90(right), 11=-30.
  std::array<double, 12> clearance_m{};
  std::string compact_text;
};

struct GroundedKeyframe
{
  cv::Mat annotated_bgr;
  std::vector<unsigned char> jpeg_bytes;
  std::string data_uri_base64;
  int anchored_marks_drawn = 0;
};

/// Load `camera_go2_front.yaml` and `go2_mid360.yaml` directly as single calibration truth.
CameraCalibration load_calibration_from_yaml(
  const std::string & camera_yaml_path,
  const std::string & livo_yaml_path);

std::string base64_encode(const unsigned char * data, std::size_t len);

class VisualGrounding
{
public:
  VisualGrounding(
    const CameraCalibration & calib = CameraCalibration{},
    VisualGroundingConfig config = {});

  const CameraCalibration & calibration() const {return calib_;}
  const Eigen::Isometry3d & T_cam_from_imu() const {return T_cam_from_imu_;}

  /// Summarize 360-deg LiDAR obstacle clearance into 12x30-deg azimuth sectors around `base_horiz`.
  LidarSectorSummary compute_lidar_sectors(
    const HorizontalPose & base_horiz,
    const std::vector<Eigen::Vector3d> & cloud_odom) const;

  /// Project a 3D point in `odom` onto resized undistorted pixel coordinates `(u, v)`.
  /// Returns true when the point is in front of the camera and inside image bounds.
  bool project_odom_point(
    const Eigen::Vector3d & point_odom,
    const StampedPoseSE3 & body_pose_odom,
    Eigen::Vector2d & uv_out) const;

  /// Undistort + resize raw BGR image, draw obstacle-free metric `(x, y)` anchors,
  /// and encode to JPEG + `data:image/jpeg;base64,...`.
  GroundedKeyframe render_grounded_keyframe(
    const cv::Mat & raw_bgr,
    const StampedPoseSE3 & body_pose_t_img,
    const HorizontalPose & base_horiz_t_img,
    const std::vector<Eigen::Vector3d> & cloud_odom) const;

private:
  CameraCalibration calib_;
  VisualGroundingConfig cfg_;
  Eigen::Isometry3d T_cam_from_imu_ = Eigen::Isometry3d::Identity();
  cv::Mat K_scaled_;
  cv::Mat map1_;
  cv::Mat map2_;
};

}  // namespace go2_vlm_nav
