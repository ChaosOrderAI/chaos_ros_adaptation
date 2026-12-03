#include <cmath>
#include <filesystem>
#include <fstream>
#include <string>
#include <vector>

#include <gtest/gtest.h>
#include <opencv2/imgproc.hpp>

#include "go2_vlm_nav/dataset_recorder.hpp"
#include "go2_vlm_nav/memory_summarizer.hpp"
#include "go2_vlm_nav/pose_sync_buffer.hpp"
#include "go2_vlm_nav/safety_gate.hpp"
#include "go2_vlm_nav/visual_grounding.hpp"

namespace
{

constexpr double kPi = 3.14159265358979323846;

TEST(PoseSyncBufferTest, InterpolatesAtExposureTimestampAndIgnoresBodyPitch)
{
  go2_vlm_nav::PoseSyncBuffer buf(100);

  // Robot walks forward at 0.5 m/s and turns 0.4 rad/s while pitched +12 deg on a ramp.
  const double pitch_rad = 12.0 * kPi / 180.0;
  for (int i = 0; i <= 20; ++i) {
    const double t_s = i * 0.10;  // 0.0s .. 2.0s
    go2_vlm_nav::StampedPoseSE3 s;
    s.stamp_ns = static_cast<std::int64_t>((100.0 + t_s) * 1e9);
    s.position = Eigen::Vector3d(0.5 * t_s, 0.1 * t_s, 0.25);
    const double yaw = 0.4 * t_s;
    s.orientation =
      Eigen::AngleAxisd(yaw, Eigen::Vector3d::UnitZ()) *
      Eigen::AngleAxisd(pitch_rad, Eigen::Vector3d::UnitY());
    buf.push(s);
  }

  // Camera frame exposed at t_img = 100.25s, evaluated 800ms later at t_now = 101.05s.
  const std::int64_t t_img_ns = static_cast<std::int64_t>(100.25 * 1e9);
  const auto synced = buf.interpolate(t_img_ns, 25000000LL);
  ASSERT_TRUE(synced.has_value());
  EXPECT_NEAR(synced->position.x(), 0.125, 1e-4);
  EXPECT_NEAR(synced->position.y(), 0.025, 1e-4);

  const auto horiz = go2_vlm_nav::PoseSyncBuffer::extract_horizontal(*synced);
  EXPECT_NEAR(horiz.yaw, 0.10, 1e-4);

  // VLM proposes 3.0 m straight ahead in base_horiz(t_img). Despite +12 deg body pitch,
  // lifted Z stays level at 0.25 m (no 3*sin(12deg)=0.62m underground plunge), and XY
  // stays anchored at t_img rather than drifting by the 800ms motion!
  const auto wp_odom = go2_vlm_nav::PoseSyncBuffer::lift_waypoint_to_odom(horiz, 3.0, 0.0, 0.0);
  EXPECT_NEAR(wp_odom.x, 0.125 + 3.0 * std::cos(0.10), 1e-4);
  EXPECT_NEAR(wp_odom.y, 0.025 + 3.0 * std::sin(0.10), 1e-4);
  EXPECT_DOUBLE_EQ(wp_odom.z, 0.25);

  // Skew > 25 ms outside buffer range is rejected.
  const std::int64_t too_late_ns = static_cast<std::int64_t>(102.10 * 1e9);
  EXPECT_FALSE(buf.interpolate(too_late_ns, 25000000LL).has_value());
}

TEST(SafetyGateTest, EnforcesStopFastPathClampingRayPullbackAndCliffCheck)
{
  go2_vlm_nav::SafetyGateConfig cfg;
  cfg.max_frame_age_s = 1.50;
  cfg.max_horizon_m = 3.20;
  cfg.obstacle_clearance_m = 0.35;
  cfg.pullback_step_m = 0.10;
  go2_vlm_nav::SafetyGate gate(cfg);

  go2_vlm_nav::HorizontalPose base;
  base.stamp_ns = 1000000000LL;
  base.x = 0.0;
  base.y = 0.0;
  base.z = 0.25;
  base.yaw = 0.0;

  // 1. Emergency stop bypasses stale frame check (age = 5.0 s > 1.5 s).
  const auto stop_dec = go2_vlm_nav::parse_vlm_decision_json(
    "```json\n{\"waypoint\":[2.0,0.0,0.0],\"stop\":true,\"reason\":\"person ahead\"}\n```");
  ASSERT_TRUE(stop_dec.valid_json);
  const auto stop_res = gate.evaluate(stop_dec, base, 5.0, {});
  EXPECT_EQ(stop_res.action, go2_vlm_nav::GateAction::kEmergencyStop);

  // 2. Stale non-stop waypoint is rejected.
  const auto normal_dec = go2_vlm_nav::parse_vlm_decision_json(
    R"({"waypoint":[2.0, 0.0, 0.0], "stop":false, "reason":"forward"})");
  EXPECT_EQ(gate.evaluate(normal_dec, base, 2.0, {}).action,
    go2_vlm_nav::GateAction::kRejectedStale);

  // 3. Wall at x = 2.0 m: VLM shoots [4.5, 0.0, 0.0] -> L1 clamps to 3.2 m,
  //    then L2 pulls back along sightline to <= 1.65 m (>= 0.35 m clear of wall).
  std::vector<Eigen::Vector3d> wall_cloud;
  for (double y = -1.5; y <= 1.5; y += 0.05) {
    wall_cloud.emplace_back(2.0, y, 0.30);  // dz = +0.05 m relative to body
  }
  // Add normal flat floor at z = 0.006 m (drop = 0.244 m < 0.80 m).
  for (double x = 0.2; x <= 1.9; x += 0.15) {
    wall_cloud.emplace_back(x, 0.0, 0.006);
  }

  const auto overshoot_dec = go2_vlm_nav::parse_vlm_decision_json(
    R"({"waypoint":[4.5, 0.0, 0.0], "stop":false, "reason":"far corridor"})");
  const auto pb_res = gate.evaluate(overshoot_dec, base, 0.4, wall_cloud);
  ASSERT_EQ(pb_res.action, go2_vlm_nav::GateAction::kExecuteWaypoint);
  EXPECT_TRUE(pb_res.was_clamped);
  EXPECT_TRUE(pb_res.was_pulled_back);
  EXPECT_LE(pb_res.safe_waypoint_odom.x, 1.65);
  EXPECT_GE(pb_res.safe_waypoint_odom.x, 1.45);

  // 4. Sunken cliff / stairwell at x = 1.5 m (z = -0.90 m -> drop = 1.15 m > 0.80 m).
  std::vector<Eigen::Vector3d> cliff_cloud;
  cliff_cloud.emplace_back(1.5, 0.0, -0.90);
  const auto cliff_dec = go2_vlm_nav::parse_vlm_decision_json(
    R"({"waypoint":[1.5, 0.0, 0.0], "stop":false, "reason":"ahead"})");
  const auto cliff_res = gate.evaluate(cliff_dec, base, 0.3, cliff_cloud);
  EXPECT_EQ(cliff_res.action, go2_vlm_nav::GateAction::kRejectedCliff);

  // 5. Pure rotation look-left subgoal [0.0, 0.0, 1.2].
  const auto rot_dec = go2_vlm_nav::parse_vlm_decision_json(
    R"({"waypoint":[0.0, 0.0, 1.2], "stop":false, "reason":"look left"})");
  const auto rot_res = gate.evaluate(rot_dec, base, 0.3, wall_cloud);
  EXPECT_EQ(rot_res.action, go2_vlm_nav::GateAction::kExecuteWaypoint);
  EXPECT_TRUE(rot_res.is_pure_rotation);
  EXPECT_NEAR(rot_res.safe_waypoint_odom.yaw, 1.2, 1e-6);

  // 6. Ultra-compact wire JSON (`w`, `s`, `d`, `r`) for low-latency Orin decode.
  const auto compact_go = go2_vlm_nav::parse_vlm_decision_json(
    R"({"w":[1.4, 0.0, 0.0], "r":"go door"})");
  ASSERT_TRUE(compact_go.valid_json);
  EXPECT_FALSE(compact_go.stop);
  EXPECT_NEAR(compact_go.waypoint_base.x(), 1.4, 1e-6);
  EXPECT_EQ(compact_go.reason, "go door");

  const auto compact_stop = go2_vlm_nav::parse_vlm_decision_json(
    R"({"w":[0,0,0],"s":1,"r":"blocked"})");
  ASSERT_TRUE(compact_stop.valid_json);
  EXPECT_TRUE(compact_stop.stop);
  EXPECT_EQ(gate.evaluate(compact_stop, base, 0.3, {}).action,
    go2_vlm_nav::GateAction::kEmergencyStop);
}

TEST(VisualGroundingAndFlywheelTest, LoadsRealCalibrationDrawsAnchorsAndRecordsDataset)
{
  const std::string root = REPO_SOURCE_DIR;
  const auto calib = go2_vlm_nav::load_calibration_from_yaml(
    root + "/src/fast_livo2/config/camera_go2_front.yaml",
    root + "/src/fast_livo2/config/go2_mid360.yaml");
  EXPECT_EQ(calib.width, 1224);
  EXPECT_EQ(calib.height, 1024);
  EXPECT_NEAR(calib.fx, 1831.53, 1e-2);

  go2_vlm_nav::VisualGrounding vg(calib);
  go2_vlm_nav::StampedPoseSE3 body_pose;
  body_pose.stamp_ns = 2000000000LL;
  body_pose.position = Eigen::Vector3d(0.0, 0.0, 0.25);
  body_pose.orientation = Eigen::Quaterniond::Identity();
  const auto horiz = go2_vlm_nav::PoseSyncBuffer::extract_horizontal(body_pose);

  // Wall on right (-90 deg at 0.9 m), wide open on left (+90 deg).
  std::vector<Eigen::Vector3d> cloud = {Eigen::Vector3d(0.0, -0.9, 0.30)};
  const auto sectors = vg.compute_lidar_sectors(horiz, cloud);
  EXPECT_NEAR(sectors.clearance_m[9], 0.9, 1e-3);
  EXPECT_NE(sectors.compact_text.find("left_90:5.0(open)"), std::string::npos);

  cv::Mat raw(1024, 1224, CV_8UC3, cv::Scalar(60, 60, 60));
  const auto kf = vg.render_grounded_keyframe(raw, body_pose, horiz, cloud);
  EXPECT_EQ(kf.annotated_bgr.cols, 640);
  EXPECT_EQ(kf.annotated_bgr.rows, 536);
  EXPECT_GT(kf.anchored_marks_drawn, 0);
  EXPECT_FALSE(kf.jpeg_bytes.empty());
  EXPECT_EQ(kf.data_uri_base64.rfind("data:image/jpeg;base64,", 0), 0U);

  // Verify MemorySummarizer + DatasetRecorder retroactive 1.5s ground-truth label.
  go2_vlm_nav::MemorySummarizer mem;
  ASSERT_TRUE(mem.update_scene_graph_json(R"({
    "objects": [{"id":"obj_1","label":"fire_extinguisher","status":"confirmed","centroid":[3.0,1.0,0.4]}]
  })"));
  const auto summary = mem.build_summary(horiz, "find the fire_extinguisher");
  ASSERT_EQ(summary["landmarks_rel"].size(), 1U);
  EXPECT_EQ(summary["landmarks_rel"][0]["label"], "fire_extinguisher");

  const std::filesystem::path tmp_dir =
    std::filesystem::temp_directory_path() / "go2_vlm_dataset_unit_test";
  std::filesystem::remove_all(tmp_dir);

  go2_vlm_nav::DatasetRecorderConfig rec_cfg;
  rec_cfg.enabled = true;
  rec_cfg.output_dir = tmp_dir.string();
  rec_cfg.expert_horizon_s = 1.50;
  go2_vlm_nav::DatasetRecorder recorder(rec_cfg);

  go2_vlm_nav::SafetyGateResult dummy_gate;
  dummy_gate.action = go2_vlm_nav::GateAction::kExecuteWaypoint;
  dummy_gate.code = "gate.ok_pullback";
  dummy_gate.was_pulled_back = true;
  dummy_gate.raw_waypoint_base = Eigen::Vector3d(3.5, 0.0, 0.0);
  dummy_gate.safe_waypoint_base = Eigen::Vector3d(2.0, 0.0, 0.0);

  recorder.record_step(
    1, horiz, kf.jpeg_bytes, "walk forward", sectors.compact_text,
    summary, R"({"waypoint":[3.5,0,0]})", dummy_gate, 320);

  go2_vlm_nav::PoseSyncBuffer pose_buf;
  pose_buf.push(body_pose);
  go2_vlm_nav::StampedPoseSE3 future_pose = body_pose;
  future_pose.stamp_ns = body_pose.stamp_ns + 1500000000LL;
  future_pose.position = Eigen::Vector3d(0.75, 0.15, 0.25);
  pose_buf.push(future_pose);
  future_pose.stamp_ns = body_pose.stamp_ns + 1600000000LL;
  pose_buf.push(future_pose);

  EXPECT_EQ(recorder.flush_ready(pose_buf), 1U);
  std::ifstream ifs(tmp_dir / "vlm_nav_dataset.jsonl");
  ASSERT_TRUE(ifs.is_open());
  std::string line;
  ASSERT_TRUE(static_cast<bool>(std::getline(ifs, line)));
  const auto row = nlohmann::json::parse(line);
  EXPECT_TRUE(row["dpo_pair_candidate"].get<bool>());
  EXPECT_NEAR(row["expert_waypoint_1p5s"][0].get<double>(), 0.75, 1e-2);
  EXPECT_NEAR(row["expert_waypoint_1p5s"][1].get<double>(), 0.15, 1e-2);

  std::filesystem::remove_all(tmp_dir);
}

}  // namespace
