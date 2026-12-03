#pragma once

#include <atomic>
#include <condition_variable>
#include <cstdint>
#include <deque>
#include <memory>
#include <mutex>
#include <string>
#include <thread>
#include <vector>

#include <Eigen/Core>
#include <Eigen/Geometry>
#include <geometry_msgs/msg/pose_stamped.hpp>
#include <nav_msgs/msg/odometry.hpp>
#include <opencv2/core.hpp>
#include <rclcpp/rclcpp.hpp>
#include <sensor_msgs/msg/image.hpp>
#include <sensor_msgs/msg/point_cloud2.hpp>
#include <std_msgs/msg/string.hpp>
#include <tf2_ros/buffer.h>
#include <tf2_ros/transform_listener.h>
#include <visualization_msgs/msg/marker_array.hpp>

#include "chaos_agent/llama_client.hpp"
#include "chaos_interfaces/msg/skill_intent.hpp"
#include "go2_vlm_nav/dataset_recorder.hpp"
#include "go2_vlm_nav/memory_summarizer.hpp"
#include "go2_vlm_nav/pose_sync_buffer.hpp"
#include "go2_vlm_nav/safety_gate.hpp"
#include "go2_vlm_nav/visual_grounding.hpp"

namespace go2_vlm_nav
{

class VlmNavigatorNode : public rclcpp::Node
{
public:
  explicit VlmNavigatorNode(const rclcpp::NodeOptions & options = rclcpp::NodeOptions());
  ~VlmNavigatorNode() override;

private:
  struct ImageSample
  {
    std::int64_t stamp_ns = 0;
    std::string frame_id;
    cv::Mat bgr;
  };

  void on_image(const sensor_msgs::msg::Image::ConstSharedPtr & msg);
  void on_odom(const nav_msgs::msg::Odometry::ConstSharedPtr & msg);
  void on_cloud(const sensor_msgs::msg::PointCloud2::ConstSharedPtr & msg);
  void on_instruction(const std_msgs::msg::String::ConstSharedPtr & msg);
  void on_scene_graph(const std_msgs::msg::String::ConstSharedPtr & msg);

  void decision_worker_loop();
  bool run_one_vlm_step();

  void publish_skill_intent(const std::string & token, const nlohmann::json & args);
  void publish_debug_markers(
    const HorizontalPose & base_horiz_t_img,
    const SafetyGateResult & gate_res,
    const WorldWaypoint & final_goal,
    const std::string & goal_frame);
  void publish_status(
    std::uint64_t seq,
    const std::string & instruction,
    const SafetyGateResult & gate_res,
    const VlmDecision & vlm_dec,
    std::int64_t latency_ms);

  Eigen::Isometry3d lookup_map_from_odom() const;
  std::string next_request_id();

  // Parameters
  std::string asset_id_;
  std::string skill_intent_topic_;
  std::string goal_frame_;
  std::string odom_frame_;
  std::string map_frame_;
  double decision_rate_hz_ = 1.5;
  std::int64_t max_pose_skew_ns_ = 25000000LL;
  bool adaptive_odom_clock_sync_ = true;
  std::int64_t expected_odom_lag_ns_ = 65000000LL;
  double max_linear_mps_ = 0.30;
  double max_angular_rps_ = 0.50;
  int max_consecutive_vlm_failures_ = 3;
  bool use_json_response_format_ = true;
  bool publish_direct_goal_ = false;
  int max_output_tokens_ = 96;
  double temperature_ = 0.1;
  Eigen::Vector3d body_offset_in_pose_frame_ = Eigen::Vector3d::Zero();
  std::string system_prompt_;

  // Core components
  PoseSyncBuffer pose_buffer_;
  std::unique_ptr<VisualGrounding> visual_grounding_;
  std::unique_ptr<SafetyGate> safety_gate_;
  std::unique_ptr<MemorySummarizer> memory_;
  std::unique_ptr<DatasetRecorder> recorder_;
  std::unique_ptr<chaos_agent::LlamaClient> vlm_client_;

  // TF2
  std::shared_ptr<tf2_ros::Buffer> tf_buffer_;
  std::shared_ptr<tf2_ros::TransformListener> tf_listener_;

  // ROS endpoints
  rclcpp::Subscription<sensor_msgs::msg::Image>::SharedPtr image_sub_;
  rclcpp::Subscription<nav_msgs::msg::Odometry>::SharedPtr odom_sub_;
  rclcpp::Subscription<sensor_msgs::msg::PointCloud2>::SharedPtr cloud_sub_;
  rclcpp::Subscription<std_msgs::msg::String>::SharedPtr instruction_sub_;
  rclcpp::Subscription<std_msgs::msg::String>::SharedPtr scene_graph_sub_;

  rclcpp::Publisher<chaos_interfaces::msg::SkillIntent>::SharedPtr intent_pub_;
  rclcpp::Publisher<geometry_msgs::msg::PoseStamped>::SharedPtr direct_goal_pub_;
  rclcpp::Publisher<sensor_msgs::msg::Image>::SharedPtr grounded_img_pub_;
  rclcpp::Publisher<visualization_msgs::msg::MarkerArray>::SharedPtr marker_pub_;
  rclcpp::Publisher<std_msgs::msg::String>::SharedPtr status_pub_;

  // Shared runtime state
  mutable std::mutex data_mutex_;
  std::condition_variable worker_cv_;
  ImageSample latest_image_;
  std::deque<ImageSample> image_buffer_;
  std::int64_t last_processed_img_ns_ = 0;
  sensor_msgs::msg::PointCloud2::ConstSharedPtr latest_cloud_msg_;
  bool odom_clock_offset_init_ = false;
  double odom_clock_offset_ns_ = 0.0;
  std::string active_instruction_;
  bool task_completed_ = true;

  std::atomic<bool> running_{false};
  std::thread worker_thread_;
  std::uint64_t run_id_ = 0;
  std::atomic<std::uint64_t> intent_seq_{0};
  std::uint64_t step_seq_ = 0;
  int consecutive_vlm_failures_ = 0;
};

}  // namespace go2_vlm_nav
