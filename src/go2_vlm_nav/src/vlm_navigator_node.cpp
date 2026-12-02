#include "go2_vlm_nav/vlm_navigator_node.hpp"

#include <algorithm>
#include <chrono>
#include <cmath>
#include <cstring>
#include <fstream>
#include <sstream>

#include <cv_bridge/cv_bridge.hpp>

namespace go2_vlm_nav
{

namespace
{

std::int64_t ros_stamp_to_ns(const builtin_interfaces::msg::Time & stamp)
{
  return static_cast<std::int64_t>(stamp.sec) * 1000000000LL +
    static_cast<std::int64_t>(stamp.nanosec);
}

std::string default_system_prompt()
{
  return
    "You are the high-level visual navigation planner for a mobile robot with a flat chassis, "
    "a horizontal front RGB camera (narrow 37-deg HFOV, pitch 0 deg), and a 360-deg Mid-360 "
    "LiDAR tilted 25 deg downward.\n"
    "Side corridors outside +-18.5 deg lie outside the camera image, so ALWAYS cross-check "
    "`lidar`.\n"
    "Green `(x,y)` labels drawn on the floor show LiDAR-verified obstacle-free coordinates "
    "(x forward, y left in metres) in the horizontal robot body frame `base_horiz(t_img)`.\n"
    "Output ONLY one ultra-compact JSON line (`w`=[x,y,yaw], `s`=1 to stop, `d`=1 when arrived, "
    "`r`<=3 words):\n"
    "{\"w\":[x,y,yaw],\"r\":\"<=3 words\"}\n"
    "Rules:\n"
    "1. Set `stop:true` immediately on sudden hazards, people blocking close ahead, or stop commands.\n"
    "2. Set `done:true` when the robot has arrived in front of the instructed goal.\n"
    "3. When the target or open side corridor (`(open)` in `lidar_clearance_m` or `landmarks_rel`) "
    "lies outside the 37-deg front view, emit an in-place look turn `[0.0, 0.0, yaw_rad]` first.\n"
    "4. Avoid revisiting `breadcrumbs_rel_xy` unless backing out of a dead end.\n"
    "5. Keep `x` in [-0.3, 3.2], `y` in [-2.0, 2.0], `yaw` in [-3.14, 3.14].";
}

bool is_immediate_stop_command(const std::string & text)
{
  if (text == "stop" || text == "STOP" || text == "halt" ||
    text == "停" || text == "停下" || text == "急停")
  {
    return true;
  }
  return false;
}

std::vector<Eigen::Vector3d> decode_pointcloud2_xyz(
  const sensor_msgs::msg::PointCloud2 & msg,
  const Eigen::Vector2d * center_xy = nullptr,
  double half_span_m = 5.4,
  std::size_t max_points = 40000)
{
  int off_x = -1;
  int off_y = -1;
  int off_z = -1;
  for (const auto & f : msg.fields) {
    if (f.datatype == sensor_msgs::msg::PointField::FLOAT32) {
      if (f.name == "x") {off_x = static_cast<int>(f.offset);}
      if (f.name == "y") {off_y = static_cast<int>(f.offset);}
      if (f.name == "z") {off_z = static_cast<int>(f.offset);}
    }
  }
  std::vector<Eigen::Vector3d> pts;
  if (off_x < 0 || off_y < 0 || off_z < 0 || msg.point_step == 0) {
    return pts;
  }
  const std::size_t total = static_cast<std::size_t>(msg.width) * static_cast<std::size_t>(msg.height);
  if (total == 0 || msg.data.size() < total * msg.point_step) {
    return pts;
  }
  const std::size_t stride = std::max<std::size_t>(1, total / std::max<std::size_t>(1, max_points));
  pts.reserve(std::min<std::size_t>(total / stride + 1, 16384));

  for (std::size_t i = 0; i < total; i += stride) {
    const unsigned char * base = msg.data.data() + i * msg.point_step;
    float x = 0.0F;
    float y = 0.0F;
    float z = 0.0F;
    std::memcpy(&x, base + off_x, sizeof(float));
    std::memcpy(&y, base + off_y, sizeof(float));
    std::memcpy(&z, base + off_z, sizeof(float));
    if (std::isfinite(x) && std::isfinite(y) && std::isfinite(z)) {
      const double dx = static_cast<double>(x);
      const double dy = static_cast<double>(y);
      if (center_xy != nullptr &&
        (std::fabs(dx - center_xy->x()) > half_span_m ||
        std::fabs(dy - center_xy->y()) > half_span_m))
      {
        continue;
      }
      pts.emplace_back(dx, dy, static_cast<double>(z));
    }
  }
  return pts;
}

}  // namespace

VlmNavigatorNode::VlmNavigatorNode(const rclcpp::NodeOptions & options)
: Node("vlm_navigator", options),
  pose_buffer_(600)
{
  declare_parameter("asset_id", std::string{"dog_001"});
  declare_parameter("skill_intent_topic", std::string{"/robots/dog_001/skill_intent"});
  declare_parameter("image_topic", std::string{"/camera_front/image_raw"});
  declare_parameter("odom_topic", std::string{"/body_pose"});
  declare_parameter("cloud_topic", std::string{"/cloud_registered"});
  declare_parameter("instruction_topic", std::string{"/vlm_nav/instruction"});
  declare_parameter("scene_graph_topic", std::string{"/semantic_map/scene_graph_json"});
  declare_parameter("scene_graph_file", std::string{""});

  declare_parameter("goal_frame", std::string{"odom"});
  declare_parameter("odom_frame", std::string{"odom"});
  declare_parameter("map_frame", std::string{"map"});
  declare_parameter("pose_is_imu_frame", false);

  declare_parameter("camera_calib_yaml", std::string{""});
  declare_parameter("livo_calib_yaml", std::string{""});
  declare_parameter("system_prompt_file", std::string{""});
  declare_parameter("initial_instruction", std::string{""});

  declare_parameter("vlm_endpoint", std::string{"http://127.0.0.1:8081"});
  declare_parameter("vlm_model", std::string{"gemma-4-e4b"});
  declare_parameter("vlm_api_key", std::string{""});
  declare_parameter("vlm_timeout_ms", 6000);
  declare_parameter("decision_rate_hz", 1.0);
  declare_parameter("use_json_response_format", false);
  declare_parameter("publish_direct_goal", false);
  declare_parameter("direct_goal_topic", std::string{"/goal_pose"});
  declare_parameter("max_output_tokens", 48);
  declare_parameter("temperature", 0.1);
  declare_parameter("max_consecutive_vlm_failures", 3);

  declare_parameter("max_pose_skew_ms", 25.0);
  declare_parameter("adaptive_odom_clock_sync", true);
  declare_parameter("expected_odom_lag_ms", 65.0);
  declare_parameter("max_frame_age_s", 3.50);
  declare_parameter("max_horizon_m", 3.20);
  declare_parameter("obstacle_clearance_m", 0.35);
  declare_parameter("pullback_on_ray_occlusion", true);
  declare_parameter("max_linear_mps", 0.30);
  declare_parameter("max_angular_rps", 0.50);
  declare_parameter("draw_metric_anchors", true);
  declare_parameter("body_offset_xyz", std::vector<double>{-0.311, -0.02329, -0.10588});
  declare_parameter("anchor_z_offset_m", 0.0);
  declare_parameter("anchor_elevation_slope", 0.28);

  declare_parameter("record_dataset_jsonl", false);
  declare_parameter("dataset_output_dir", std::string{"log/vlm_dataset"});
  declare_parameter("dataset_expert_horizon_s", 1.50);

  asset_id_ = get_parameter("asset_id").as_string();
  skill_intent_topic_ = get_parameter("skill_intent_topic").as_string();
  goal_frame_ = get_parameter("goal_frame").as_string();
  odom_frame_ = get_parameter("odom_frame").as_string();
  map_frame_ = get_parameter("map_frame").as_string();
  decision_rate_hz_ = std::clamp(get_parameter("decision_rate_hz").as_double(), 0.2, 5.0);
  max_pose_skew_ns_ = static_cast<std::int64_t>(
    std::max(1.0, get_parameter("max_pose_skew_ms").as_double()) * 1e6);
  adaptive_odom_clock_sync_ = get_parameter("adaptive_odom_clock_sync").as_bool();
  expected_odom_lag_ns_ = static_cast<std::int64_t>(
    std::max(0.0, get_parameter("expected_odom_lag_ms").as_double()) * 1e6);
  max_linear_mps_ = get_parameter("max_linear_mps").as_double();
  max_angular_rps_ = get_parameter("max_angular_rps").as_double();
  max_consecutive_vlm_failures_ =
    static_cast<int>(get_parameter("max_consecutive_vlm_failures").as_int());
  use_json_response_format_ = get_parameter("use_json_response_format").as_bool();
  publish_direct_goal_ = get_parameter("publish_direct_goal").as_bool();
  max_output_tokens_ = static_cast<int>(get_parameter("max_output_tokens").as_int());
  temperature_ = get_parameter("temperature").as_double();

  const bool pose_is_imu = get_parameter("pose_is_imu_frame").as_bool();
  const auto body_off_vec = get_parameter("body_offset_xyz").as_double_array();
  if (pose_is_imu && body_off_vec.size() == 3) {
    body_offset_in_pose_frame_ =
      Eigen::Vector3d(body_off_vec[0], body_off_vec[1], body_off_vec[2]);
  } else {
    body_offset_in_pose_frame_ = pose_is_imu ?
      Eigen::Vector3d(-0.311, -0.02329, -0.10588) : Eigen::Vector3d::Zero();
  }

  const std::string prompt_file = get_parameter("system_prompt_file").as_string();
  if (!prompt_file.empty()) {
    std::ifstream ifs(prompt_file);
    if (ifs.is_open()) {
      system_prompt_.assign(
        std::istreambuf_iterator<char>(ifs), std::istreambuf_iterator<char>());
    }
  }
  if (system_prompt_.empty()) {
    system_prompt_ = default_system_prompt();
  }

  CameraCalibration calib;
  try {
    calib = load_calibration_from_yaml(
      get_parameter("camera_calib_yaml").as_string(),
      get_parameter("livo_calib_yaml").as_string());
  } catch (const std::exception & e) {
    RCLCPP_WARN(get_logger(), "Failed to load calibration YAML (%s); using Go2 defaults", e.what());
  }

  VisualGroundingConfig vg_cfg;
  vg_cfg.draw_metric_anchors = get_parameter("draw_metric_anchors").as_bool();
  vg_cfg.obstacle_clearance_m = get_parameter("obstacle_clearance_m").as_double();
  vg_cfg.imu_offset_in_body = pose_is_imu ?
    Eigen::Vector3d::Zero() : Eigen::Vector3d(0.311, 0.02329, 0.10588);
  vg_cfg.anchor_z_offset_m = get_parameter("anchor_z_offset_m").as_double();
  vg_cfg.anchor_elevation_slope = get_parameter("anchor_elevation_slope").as_double();
  visual_grounding_ = std::make_unique<VisualGrounding>(calib, vg_cfg);

  SafetyGateConfig sg_cfg;
  sg_cfg.max_frame_age_s = get_parameter("max_frame_age_s").as_double();
  sg_cfg.max_horizon_m = get_parameter("max_horizon_m").as_double();
  sg_cfg.obstacle_clearance_m = get_parameter("obstacle_clearance_m").as_double();
  sg_cfg.pullback_on_ray_occlusion = get_parameter("pullback_on_ray_occlusion").as_bool();
  safety_gate_ = std::make_unique<SafetyGate>(sg_cfg);

  memory_ = std::make_unique<MemorySummarizer>();
  const std::string sg_path = get_parameter("scene_graph_file").as_string();
  if (!sg_path.empty() && memory_->load_scene_graph_file(sg_path)) {
    RCLCPP_INFO(get_logger(), "Loaded %zu semantic landmarks from %s",
      memory_->landmark_count(), sg_path.c_str());
  }

  DatasetRecorderConfig rec_cfg;
  rec_cfg.enabled = get_parameter("record_dataset_jsonl").as_bool();
  rec_cfg.output_dir = get_parameter("dataset_output_dir").as_string();
  rec_cfg.expert_horizon_s = get_parameter("dataset_expert_horizon_s").as_double();
  recorder_ = std::make_unique<DatasetRecorder>(rec_cfg);

  vlm_client_ = std::make_unique<chaos_agent::LlamaClient>(
    get_parameter("vlm_endpoint").as_string(),
    std::chrono::milliseconds(get_parameter("vlm_timeout_ms").as_int()),
    get_parameter("vlm_model").as_string(),
    get_parameter("vlm_api_key").as_string());

  tf_buffer_ = std::make_shared<tf2_ros::Buffer>(get_clock());
  tf_listener_ = std::make_shared<tf2_ros::TransformListener>(*tf_buffer_);

  intent_pub_ = create_publisher<chaos_interfaces::msg::SkillIntent>(
    skill_intent_topic_, rclcpp::QoS(10).reliable());
  direct_goal_pub_ = create_publisher<geometry_msgs::msg::PoseStamped>(
    get_parameter("direct_goal_topic").as_string(), rclcpp::QoS(10).reliable());
  grounded_img_pub_ = create_publisher<sensor_msgs::msg::Image>(
    "/vlm_nav/grounded_image", rclcpp::QoS(2));
  marker_pub_ = create_publisher<visualization_msgs::msg::MarkerArray>(
    "/vlm_nav/debug_markers", rclcpp::QoS(5));
  status_pub_ = create_publisher<std_msgs::msg::String>(
    "/vlm_nav/status", rclcpp::QoS(10));

  image_sub_ = create_subscription<sensor_msgs::msg::Image>(
    get_parameter("image_topic").as_string(), rclcpp::SensorDataQoS(),
    [this](sensor_msgs::msg::Image::ConstSharedPtr msg) {on_image(msg);});
  odom_sub_ = create_subscription<nav_msgs::msg::Odometry>(
    get_parameter("odom_topic").as_string(), rclcpp::SensorDataQoS(),
    [this](nav_msgs::msg::Odometry::ConstSharedPtr msg) {on_odom(msg);});
  cloud_sub_ = create_subscription<sensor_msgs::msg::PointCloud2>(
    get_parameter("cloud_topic").as_string(), rclcpp::SensorDataQoS(),
    [this](sensor_msgs::msg::PointCloud2::ConstSharedPtr msg) {on_cloud(msg);});
  instruction_sub_ = create_subscription<std_msgs::msg::String>(
    get_parameter("instruction_topic").as_string(), rclcpp::QoS(10).reliable(),
    [this](std_msgs::msg::String::ConstSharedPtr msg) {on_instruction(msg);});
  scene_graph_sub_ = create_subscription<std_msgs::msg::String>(
    get_parameter("scene_graph_topic").as_string(), rclcpp::QoS(2).reliable(),
    [this](std_msgs::msg::String::ConstSharedPtr msg) {on_scene_graph(msg);});

  run_id_ = static_cast<std::uint64_t>(
    std::chrono::steady_clock::now().time_since_epoch().count());

  const std::string init_instr = get_parameter("initial_instruction").as_string();
  if (!init_instr.empty()) {
    active_instruction_ = init_instr;
    task_completed_ = false;
  }

  running_.store(true);
  worker_thread_ = std::thread([this]() {decision_worker_loop();});

  RCLCPP_INFO(
    get_logger(),
    "vlm_navigator started for asset '%s' (rate=%.2f Hz, endpoint=%s, dataset_rec=%s)",
    asset_id_.c_str(),
    decision_rate_hz_,
    get_parameter("vlm_endpoint").as_string().c_str(),
    rec_cfg.enabled ? "ON" : "OFF");
}

VlmNavigatorNode::~VlmNavigatorNode()
{
  running_.store(false);
  worker_cv_.notify_all();
  if (worker_thread_.joinable()) {
    worker_thread_.join();
  }
  if (recorder_) {
    recorder_->flush_all();
  }
}

void VlmNavigatorNode::on_image(const sensor_msgs::msg::Image::ConstSharedPtr & msg)
{
  if (!msg) {
    return;
  }
  cv_bridge::CvImageConstPtr cv_ptr;
  try {
    cv_ptr = cv_bridge::toCvCopy(msg, "bgr8");
  } catch (const cv_bridge::Exception & err) {
    RCLCPP_WARN_THROTTLE(
      get_logger(), *get_clock(), 5000, "cv_bridge conversion failed: %s", err.what());
    return;
  }
  const std::int64_t stamp_ns = ros_stamp_to_ns(msg->header.stamp);
  if (stamp_ns <= 0 || cv_ptr->image.empty()) {
    return;
  }
  {
    const std::lock_guard<std::mutex> guard(data_mutex_);
    latest_image_.stamp_ns = stamp_ns;
    latest_image_.frame_id = msg->header.frame_id;
    latest_image_.bgr = cv_ptr->image;
    image_buffer_.push_back(latest_image_);
    while (image_buffer_.size() > 12) {
      image_buffer_.pop_front();
    }
  }
  worker_cv_.notify_one();
}

void VlmNavigatorNode::on_odom(const nav_msgs::msg::Odometry::ConstSharedPtr & msg)
{
  if (!msg) {
    return;
  }
  const std::int64_t raw_stamp_ns = ros_stamp_to_ns(msg->header.stamp);
  if (raw_stamp_ns <= 0) {
    return;
  }

  std::int64_t synced_stamp_ns = raw_stamp_ns;
  if (adaptive_odom_clock_sync_) {
    const std::int64_t now_ns = get_clock()->now().nanoseconds();
    const std::int64_t raw_lag_ns = now_ns - raw_stamp_ns;
    // When PTP/chrony keeps LiDAR and host clocks within +-250 ms, preserve exact
    // hardware timestamps (offset = 0). When Mid-360 runs free-running or with GPRMC
    // integer-second slip (e.g. -0.95s..-2.3s), track the clock offset smoothly via EMA.
    if (std::llabs(raw_lag_ns) <= 250000000LL) {
      odom_clock_offset_init_ = false;
      odom_clock_offset_ns_ = 0.0;
    } else {
      const double target_off =
        static_cast<double>((now_ns - expected_odom_lag_ns_) - raw_stamp_ns);
      if (!odom_clock_offset_init_ ||
        std::fabs(target_off - odom_clock_offset_ns_) > 400000000.0)
      {
        odom_clock_offset_ns_ = target_off;
        odom_clock_offset_init_ = true;
      } else {
        odom_clock_offset_ns_ += 0.06 * (target_off - odom_clock_offset_ns_);
      }
      synced_stamp_ns = raw_stamp_ns + static_cast<std::int64_t>(std::llround(odom_clock_offset_ns_));
    }
  }

  StampedPoseSE3 sample;
  sample.stamp_ns = synced_stamp_ns;
  sample.position = Eigen::Vector3d(
    msg->pose.pose.position.x,
    msg->pose.pose.position.y,
    msg->pose.pose.position.z);
  sample.orientation = Eigen::Quaterniond(
    msg->pose.pose.orientation.w,
    msg->pose.pose.orientation.x,
    msg->pose.pose.orientation.y,
    msg->pose.pose.orientation.z);

  pose_buffer_.push(sample);
  const HorizontalPose horiz = PoseSyncBuffer::extract_horizontal(
    sample, body_offset_in_pose_frame_);
  memory_->record_pose(horiz);
  recorder_->flush_ready(pose_buffer_, body_offset_in_pose_frame_);
}

void VlmNavigatorNode::on_cloud(const sensor_msgs::msg::PointCloud2::ConstSharedPtr & msg)
{
  if (!msg) {
    return;
  }
  const std::lock_guard<std::mutex> guard(data_mutex_);
  latest_cloud_msg_ = msg;
}

void VlmNavigatorNode::on_instruction(const std_msgs::msg::String::ConstSharedPtr & msg)
{
  if (!msg) {
    return;
  }
  std::string text = msg->data;
  while (!text.empty() && (text.back() == '\n' || text.back() == '\r' || text.back() == ' ')) {
    text.pop_back();
  }
  if (text.empty()) {
    return;
  }
  if (is_immediate_stop_command(text)) {
    {
      const std::lock_guard<std::mutex> guard(data_mutex_);
      task_completed_ = true;
      active_instruction_.clear();
    }
    publish_skill_intent("stop", nlohmann::json::object());
    SafetyGateResult stop_gate;
    stop_gate.action = GateAction::kEmergencyStop;
    stop_gate.code = "emergency_stop";
    VlmDecision stop_dec;
    stop_dec.stop = true;
    stop_dec.reason = "User immediate stop command";
    publish_status(step_seq_, "STOP", stop_gate, stop_dec, 0);
    RCLCPP_WARN(get_logger(), "Immediate stop instruction received; preempting navigation");
    return;
  }

  bool has_img = false;
  {
    const std::lock_guard<std::mutex> guard(data_mutex_);
    active_instruction_ = text;
    task_completed_ = false;
    consecutive_vlm_failures_ = 0;
    has_img = (latest_image_.stamp_ns > 0 && !latest_image_.bgr.empty());
  }
  memory_->reset_episodic_memory();
  {
    SafetyGateResult pend_gate;
    pend_gate.code = has_img ? "thinking" : "waiting_camera";
    VlmDecision pend_dec;
    pend_dec.reason = has_img ?
      "Running Gemma4 E4B multimodal inference..." :
      "Instruction accepted; waiting for /camera_front/image_raw";
    publish_status(step_seq_, text, pend_gate, pend_dec, 0);
  }
  RCLCPP_INFO(get_logger(), "Accepted new VLM instruction: '%s'", text.c_str());
  worker_cv_.notify_one();
}

void VlmNavigatorNode::on_scene_graph(const std_msgs::msg::String::ConstSharedPtr & msg)
{
  if (msg && !msg->data.empty()) {
    memory_->update_scene_graph_json(msg->data);
  }
}

void VlmNavigatorNode::decision_worker_loop()
{
  const auto period = std::chrono::duration_cast<std::chrono::milliseconds>(
    std::chrono::duration<double>(1.0 / decision_rate_hz_));

  while (running_.load()) {
    const auto cycle_start = std::chrono::steady_clock::now();
    const bool did_step = run_one_vlm_step();

    std::unique_lock<std::mutex> lock(data_mutex_);
    const auto elapsed = std::chrono::steady_clock::now() - cycle_start;
    if (task_completed_ || active_instruction_.empty()) {
      worker_cv_.wait_for(lock, std::chrono::milliseconds(500), [this]() {
        return !running_.load() || (!task_completed_ && !active_instruction_.empty());
      });
    } else if (!did_step) {
      worker_cv_.wait_for(lock, std::chrono::milliseconds(100), [this]() {return !running_.load();});
    } else if (elapsed < period) {
      worker_cv_.wait_for(lock, period - elapsed, [this]() {return !running_.load();});
    }
  }
}

bool VlmNavigatorNode::run_one_vlm_step()
{
  ImageSample img;
  std::optional<StampedPoseSE3> synced_pose;
  sensor_msgs::msg::PointCloud2::ConstSharedPtr cloud_msg_t0;
  std::string instruction;
  std::int64_t newest_img_ns = 0;
  {
    const std::lock_guard<std::mutex> guard(data_mutex_);
    if (task_completed_ || active_instruction_.empty() || image_buffer_.empty()) {
      return false;
    }
    newest_img_ns = image_buffer_.back().stamp_ns;
    for (auto it = image_buffer_.rbegin(); it != image_buffer_.rend(); ++it) {
      if (it->stamp_ns <= last_processed_img_ns_ || it->bgr.empty()) {
        continue;
      }
      auto p = pose_buffer_.interpolate(it->stamp_ns, max_pose_skew_ns_);
      if (p) {
        img.stamp_ns = it->stamp_ns;
        img.frame_id = it->frame_id;
        img.bgr = it->bgr.clone();
        synced_pose = p;
        break;
      }
    }
    cloud_msg_t0 = latest_cloud_msg_;
    instruction = active_instruction_;
  }

  if (!synced_pose) {
    if (newest_img_ns > last_processed_img_ns_) {
      RCLCPP_WARN_THROTTLE(
        get_logger(), *get_clock(), 3000,
        "Waiting for FAST-LIVO2 pose matching t_img=%ld (skew <= %.1f ms)",
        static_cast<long>(newest_img_ns), static_cast<double>(max_pose_skew_ns_) / 1e6);
    }
    return false;
  }

  {
    const std::lock_guard<std::mutex> guard(data_mutex_);
    last_processed_img_ns_ = img.stamp_ns;
  }

  const HorizontalPose base_horiz = PoseSyncBuffer::extract_horizontal(
    *synced_pose, body_offset_in_pose_frame_);
  const Eigen::Vector2d center_xy(base_horiz.x, base_horiz.y);
  std::vector<Eigen::Vector3d> cloud_odom =
    cloud_msg_t0 ? decode_pointcloud2_xyz(*cloud_msg_t0, &center_xy) : std::vector<Eigen::Vector3d>{};
  const Eigen::Isometry3d T_map_from_odom = lookup_map_from_odom();

  const GroundedKeyframe keyframe = visual_grounding_->render_grounded_keyframe(
    img.bgr, *synced_pose, base_horiz, cloud_odom);
  const LidarSectorSummary sectors = visual_grounding_->compute_lidar_sectors(
    base_horiz, cloud_odom);
  const nlohmann::json mem_json = memory_->build_summary(
    base_horiz, instruction, T_map_from_odom);

  if (grounded_img_pub_->get_subscription_count() > 0 && !keyframe.annotated_bgr.empty()) {
    std_msgs::msg::Header hdr;
    hdr.stamp.sec = static_cast<std::int32_t>(img.stamp_ns / 1000000000LL);
    hdr.stamp.nanosec = static_cast<std::uint32_t>(img.stamp_ns % 1000000000LL);
    hdr.frame_id = img.frame_id.empty() ? "camera_front" : img.frame_id;
    grounded_img_pub_->publish(*cv_bridge::CvImage(hdr, "bgr8", keyframe.annotated_bgr).toImageMsg());
  }

  nlohmann::json mem_compact = nlohmann::json::object();
  if (mem_json.contains("landmarks_rel") && !mem_json["landmarks_rel"].empty()) {
    mem_compact["lm"] = mem_json["landmarks_rel"];
  }
  if (mem_json.contains("breadcrumbs_rel_xy") && !mem_json["breadcrumbs_rel_xy"].empty()) {
    mem_compact["crumbs"] = mem_json["breadcrumbs_rel_xy"];
  }
  if (mem_json.contains("recent_steps") && !mem_json["recent_steps"].empty()) {
    mem_compact["prev"] = mem_json["recent_steps"];
  }

  std::ostringstream prompt_text;
  prompt_text << "goal: " << instruction << "\n"
              << "lidar: " << sectors.compact_text;
  if (!mem_compact.empty()) {
    prompt_text << "\nmem: " << mem_compact.dump();
  }

  const nlohmann::json user_mm = nlohmann::json::array({
    {{"type", "image_url"}, {"image_url", {{"url", keyframe.data_uri_base64}}}},
    {{"type", "text"}, {"text", prompt_text.str()}},
  });

  nlohmann::json extra = {
    {"temperature", temperature_},
    {"max_tokens", max_output_tokens_},
  };
  if (use_json_response_format_) {
    extra["response_format"] = {{"type", "json_object"}};
  }

  const auto vlm_resp = vlm_client_->chat(
    system_prompt_, user_mm, nlohmann::json::array(), extra);

  if (!vlm_resp.ok) {
    ++consecutive_vlm_failures_;
    RCLCPP_WARN(
      get_logger(), "VLM call failed (%d/%d): %s %s",
      consecutive_vlm_failures_, max_consecutive_vlm_failures_,
      vlm_resp.code.c_str(), vlm_resp.message.c_str());
    if (consecutive_vlm_failures_ >= max_consecutive_vlm_failures_) {
      publish_skill_intent("stop", nlohmann::json::object());
      RCLCPP_ERROR(get_logger(), "VLM failed %d times consecutively; issued protective stop",
        consecutive_vlm_failures_);
    }
    return true;
  }
  consecutive_vlm_failures_ = 0;

  // Refresh latest cloud after VLM latency so L2/L3 collision check uses the freshest scan!
  sensor_msgs::msg::PointCloud2::ConstSharedPtr cloud_msg_now;
  {
    const std::lock_guard<std::mutex> guard(data_mutex_);
    cloud_msg_now = latest_cloud_msg_;
    // Abort stale result if instruction was cancelled/stopped while VLM was running.
    if (task_completed_ || active_instruction_ != instruction) {
      return false;
    }
  }
  if (cloud_msg_now && cloud_msg_now != cloud_msg_t0) {
    cloud_odom = decode_pointcloud2_xyz(*cloud_msg_now, &center_xy);
  }

  const VlmDecision parsed = parse_vlm_decision_json(vlm_resp.content);
  const std::int64_t now_ns = get_clock()->now().nanoseconds();
  const double frame_age_s = std::max(0.0, static_cast<double>(now_ns - img.stamp_ns) / 1e9);

  const SafetyGateResult gate_res = safety_gate_->evaluate(
    parsed, base_horiz, frame_age_s, cloud_odom);

  const std::uint64_t seq = ++step_seq_;
  memory_->record_decision(gate_res.code, gate_res.safe_waypoint_base, parsed.reason);
  recorder_->record_step(
    seq, base_horiz, keyframe.jpeg_bytes, instruction, sectors.compact_text,
    mem_json, vlm_resp.content, gate_res, vlm_resp.latency.count());

  switch (gate_res.action) {
    case GateAction::kEmergencyStop:
      publish_skill_intent("stop", nlohmann::json::object());
      break;

    case GateAction::kCompleted:
      {
        const std::lock_guard<std::mutex> guard(data_mutex_);
        task_completed_ = true;
      }
      publish_skill_intent("stop", nlohmann::json::object());
      RCLCPP_INFO(get_logger(), "VLM task completed: %s", parsed.reason.c_str());
      break;

    case GateAction::kHold:
      publish_skill_intent("hold", nlohmann::json::object());
      break;

    case GateAction::kExecuteWaypoint:
      {
        WorldWaypoint target_world = gate_res.safe_waypoint_odom;
        std::string target_frame = odom_frame_;
        if (goal_frame_ == map_frame_) {
          target_world = PoseSyncBuffer::transform_odom_to_map(
            gate_res.safe_waypoint_odom, T_map_from_odom);
          target_frame = map_frame_;
        }
        publish_skill_intent(
          "navigate_waypoint",
          {
            {"x", target_world.x},
            {"y", target_world.y},
            {"yaw", target_world.yaw},
            {"frame_id", target_frame},
            {"max_linear_mps", max_linear_mps_},
            {"max_angular_rps", max_angular_rps_},
          });
        if (publish_direct_goal_ && direct_goal_pub_) {
          geometry_msgs::msg::PoseStamped gmsg;
          gmsg.header.stamp = now();
          gmsg.header.frame_id = target_frame;
          gmsg.pose.position.x = target_world.x;
          gmsg.pose.position.y = target_world.y;
          gmsg.pose.position.z = target_world.z;
          const auto q = quaternion_from_yaw(target_world.yaw);
          gmsg.pose.orientation.x = q.x();
          gmsg.pose.orientation.y = q.y();
          gmsg.pose.orientation.z = q.z();
          gmsg.pose.orientation.w = q.w();
          direct_goal_pub_->publish(gmsg);
        }
        publish_debug_markers(base_horiz, gate_res, target_world, target_frame);
      }
      break;

    case GateAction::kRejectedInvalid:
    case GateAction::kRejectedStale:
    case GateAction::kRejectedBlocked:
    case GateAction::kRejectedCliff:
      RCLCPP_WARN(
        get_logger(), "SafetyGate rejected VLM proposal (%s): %s",
        gate_res.code.c_str(), gate_res.message.c_str());
      break;
  }

  publish_status(seq, instruction, gate_res, parsed, vlm_resp.latency.count());
  return true;
}

void VlmNavigatorNode::publish_skill_intent(
  const std::string & token, const nlohmann::json & args)
{
  chaos_interfaces::msg::SkillIntent intent;
  intent.token.token = token;
  intent.token.arguments_json = args.dump();
  intent.token.decided_at = now();
  intent.token.source = "agent:" + asset_id_;
  intent.request_id = next_request_id();
  intent.expires_at = builtin_interfaces::msg::Time();
  intent.enforce_hub_precondition = (token != "stop");
  intent_pub_->publish(intent);
}

void VlmNavigatorNode::publish_debug_markers(
  const HorizontalPose & base_horiz_t_img,
  const SafetyGateResult & gate_res,
  const WorldWaypoint & final_goal,
  const std::string & goal_frame)
{
  visualization_msgs::msg::MarkerArray arr;
  const auto stamp = now();

  // 1. Raw VLM waypoint sphere in odom (red)
  visualization_msgs::msg::Marker raw_m;
  raw_m.header.stamp = stamp;
  raw_m.header.frame_id = odom_frame_;
  raw_m.ns = "vlm_raw";
  raw_m.id = 1;
  raw_m.type = visualization_msgs::msg::Marker::SPHERE;
  raw_m.action = visualization_msgs::msg::Marker::ADD;
  raw_m.pose.position.x = gate_res.raw_waypoint_odom.x;
  raw_m.pose.position.y = gate_res.raw_waypoint_odom.y;
  raw_m.pose.position.z = gate_res.raw_waypoint_odom.z;
  raw_m.pose.orientation.w = 1.0;
  raw_m.scale.x = 0.18;
  raw_m.scale.y = 0.18;
  raw_m.scale.z = 0.18;
  raw_m.color.r = 1.0F;
  raw_m.color.g = 0.25F;
  raw_m.color.b = 0.25F;
  raw_m.color.a = 0.75F;
  arr.markers.push_back(raw_m);

  // 2. Validated safe goal arrow (green)
  visualization_msgs::msg::Marker safe_m;
  safe_m.header.stamp = stamp;
  safe_m.header.frame_id = goal_frame;
  safe_m.ns = "vlm_safe";
  safe_m.id = 2;
  safe_m.type = visualization_msgs::msg::Marker::ARROW;
  safe_m.action = visualization_msgs::msg::Marker::ADD;
  safe_m.pose.position.x = final_goal.x;
  safe_m.pose.position.y = final_goal.y;
  safe_m.pose.position.z = final_goal.z;
  const auto q = quaternion_from_yaw(final_goal.yaw);
  safe_m.pose.orientation.x = q.x();
  safe_m.pose.orientation.y = q.y();
  safe_m.pose.orientation.z = q.z();
  safe_m.pose.orientation.w = q.w();
  safe_m.scale.x = 0.45;
  safe_m.scale.y = 0.10;
  safe_m.scale.z = 0.10;
  safe_m.color.r = 0.15F;
  safe_m.color.g = 0.95F;
  safe_m.color.b = 0.35F;
  safe_m.color.a = 0.95F;
  arr.markers.push_back(safe_m);

  // 3. Ray from p(t_img) to safe_waypoint_odom (cyan)
  visualization_msgs::msg::Marker ray_m;
  ray_m.header.stamp = stamp;
  ray_m.header.frame_id = odom_frame_;
  ray_m.ns = "vlm_ray";
  ray_m.id = 3;
  ray_m.type = visualization_msgs::msg::Marker::LINE_STRIP;
  ray_m.action = visualization_msgs::msg::Marker::ADD;
  ray_m.pose.orientation.w = 1.0;
  ray_m.scale.x = 0.04;
  ray_m.color.r = 0.2F;
  ray_m.color.g = 0.85F;
  ray_m.color.b = 1.0F;
  ray_m.color.a = 0.8F;
  geometry_msgs::msg::Point p0;
  p0.x = base_horiz_t_img.x;
  p0.y = base_horiz_t_img.y;
  p0.z = base_horiz_t_img.z;
  geometry_msgs::msg::Point p1;
  p1.x = gate_res.safe_waypoint_odom.x;
  p1.y = gate_res.safe_waypoint_odom.y;
  p1.z = gate_res.safe_waypoint_odom.z;
  ray_m.points = {p0, p1};
  arr.markers.push_back(ray_m);

  marker_pub_->publish(arr);
}

void VlmNavigatorNode::publish_status(
  std::uint64_t seq,
  const std::string & instruction,
  const SafetyGateResult & gate_res,
  const VlmDecision & vlm_dec,
  std::int64_t latency_ms)
{
  nlohmann::json st = {
    {"seq", seq},
    {"asset_id", asset_id_},
    {"instruction", instruction},
    {"gate_code", gate_res.code},
    {"was_clamped", gate_res.was_clamped},
    {"was_pulled_back", gate_res.was_pulled_back},
    {"raw_wp_base", {
        gate_res.raw_waypoint_base.x(),
        gate_res.raw_waypoint_base.y(),
        gate_res.raw_waypoint_base.z()}},
    {"safe_wp_base", {
        gate_res.safe_waypoint_base.x(),
        gate_res.safe_waypoint_base.y(),
        gate_res.safe_waypoint_base.z()}},
    {"origin_odom", {
        gate_res.raw_waypoint_odom.x - (
          std::cos(gate_res.raw_waypoint_odom.yaw - gate_res.raw_waypoint_base.z()) * gate_res.raw_waypoint_base.x() -
          std::sin(gate_res.raw_waypoint_odom.yaw - gate_res.raw_waypoint_base.z()) * gate_res.raw_waypoint_base.y()),
        gate_res.raw_waypoint_odom.y - (
          std::sin(gate_res.raw_waypoint_odom.yaw - gate_res.raw_waypoint_base.z()) * gate_res.raw_waypoint_base.x() +
          std::cos(gate_res.raw_waypoint_odom.yaw - gate_res.raw_waypoint_base.z()) * gate_res.raw_waypoint_base.y()),
        gate_res.raw_waypoint_odom.z}},
    {"raw_wp_odom", {
        gate_res.raw_waypoint_odom.x,
        gate_res.raw_waypoint_odom.y,
        gate_res.raw_waypoint_odom.z,
        gate_res.raw_waypoint_odom.yaw}},
    {"safe_wp_odom", {
        gate_res.safe_waypoint_odom.x,
        gate_res.safe_waypoint_odom.y,
        gate_res.safe_waypoint_odom.z,
        gate_res.safe_waypoint_odom.yaw}},
    {"stop", vlm_dec.stop},
    {"done", vlm_dec.done},
    {"reason", vlm_dec.reason},
    {"vlm_latency_ms", latency_ms},
  };
  std_msgs::msg::String msg;
  msg.data = st.dump();
  status_pub_->publish(msg);
}

Eigen::Isometry3d VlmNavigatorNode::lookup_map_from_odom() const
{
  Eigen::Isometry3d T = Eigen::Isometry3d::Identity();
  if (goal_frame_ != map_frame_ || map_frame_ == odom_frame_) {
    return T;
  }
  try {
    const auto tf = tf_buffer_->lookupTransform(
      map_frame_, odom_frame_, tf2::TimePointZero);
    T.translation() = Eigen::Vector3d(
      tf.transform.translation.x,
      tf.transform.translation.y,
      tf.transform.translation.z);
    const Eigen::Quaterniond q(
      tf.transform.rotation.w,
      tf.transform.rotation.x,
      tf.transform.rotation.y,
      tf.transform.rotation.z);
    T.linear() = q.normalized().toRotationMatrix();
  } catch (const std::exception &) {
    // Before slam_backend publishes map->odom, identity coincides with initial frame.
  }
  return T;
}

std::string VlmNavigatorNode::next_request_id()
{
  return asset_id_ + ":vlm:" + std::to_string(run_id_) + ":" +
    std::to_string(++intent_seq_);
}

}  // namespace go2_vlm_nav
