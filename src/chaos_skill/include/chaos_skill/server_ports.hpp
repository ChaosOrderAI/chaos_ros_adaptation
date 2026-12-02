#pragma once

#include <memory>
#include <mutex>
#include <string>
#include <vector>

#include <geometry_msgs/msg/pose_stamped.hpp>
#include <geometry_msgs/msg/twist.hpp>
#include <nav_msgs/msg/odometry.hpp>
#include <nav_msgs/msg/path.hpp>
#include <rclcpp/rclcpp.hpp>
#include <sensor_msgs/msg/imu.hpp>
#include <sensor_msgs/msg/point_cloud2.hpp>

#include "chaos_interfaces/msg/announcement.hpp"
#include "chaos_skill/capability.hpp"

namespace chaos_skill
{

/// The streams and the channel one deployment exposes to the skill layer.
struct ServerPortsOptions
{
  /// Topic the announcements are published on.
  std::string announcement_topic = "communication/announcement";
  /// Point cloud stream the "observe" skill may read; empty disables it.
  std::string cloud_topic;
  /// IMU stream the "observe" skill may read; empty disables it.
  std::string imu_topic;
  /// External planner goal topic (e.g. "/goal_pose"); when set together with
  /// `planner_cmd_vel_topic`, enables planner-bridged `navigate_waypoint`.
  std::string planner_goal_topic;
  /// External planner local Twist output topic (e.g. "/planner/cmd_vel").
  std::string planner_cmd_vel_topic;
  /// Optional Odometry topic in the planner's goal frame (e.g. "/body_pose").
  std::string planner_pose_topic;
  /// Optional nav_msgs/Path topic where an empty Path cancels active trajectories
  /// (e.g. "/initial_path" for scan_planner).
  std::string planner_cancel_topic;
};

/// The base capabilities of one deployment, as the skill server sees them.
///
/// The communication channel is a plain ROS topic: the inter-machine transport
/// subscribes to it and forwards the announcements. Nothing in this class
/// knows which transport that is, so replacing the transport touches neither
/// the skill layer nor the base capabilities below it.
///
/// The auxiliary sensor streams are read-only probes: the skill layer reports
/// the newest sample of each configured stream, never the payload itself.
class ServerPorts : public CapabilityPorts
{
public:
  /// The node that owns the publishers and subscriptions of the ports. The
  /// node outlives the ports: both belong to the same skill server.
  explicit ServerPorts(rclcpp::Node * node, ServerPortsOptions options = {});
  ~ServerPorts() override = default;

  bool announce(
    const std::string & topic,
    const std::string & payload_json,
    const SkillOrigin & origin,
    std::string & code,
    std::string & message) override;

  AuxReading read_aux(const std::string & stream) const override;

  std::vector<std::string> aux_streams() const override;

  bool has_planner_bridge() const override;
  bool publish_planner_goal(
    const geometry_msgs::msg::PoseStamped & goal,
    std::string & code,
    std::string & message) override;
  void cancel_planner() override;
  PlannerTwistSample read_planner_twist() const override;
  PlannerPoseSample read_planner_pose() const override;

private:
  void on_cloud(const sensor_msgs::msg::PointCloud2::ConstSharedPtr & message);
  void on_imu(const sensor_msgs::msg::Imu::ConstSharedPtr & message);
  void on_planner_twist(const geometry_msgs::msg::Twist::ConstSharedPtr & message);
  void on_planner_pose(const nav_msgs::msg::Odometry::ConstSharedPtr & message);

  rclcpp::Node * node_;
  ServerPortsOptions options_;
  rclcpp::Publisher<chaos_interfaces::msg::Announcement>::SharedPtr publisher_;
  rclcpp::Subscription<sensor_msgs::msg::PointCloud2>::SharedPtr cloud_sub_;
  rclcpp::Subscription<sensor_msgs::msg::Imu>::SharedPtr imu_sub_;
  rclcpp::Publisher<geometry_msgs::msg::PoseStamped>::SharedPtr planner_goal_pub_;
  rclcpp::Publisher<nav_msgs::msg::Path>::SharedPtr planner_cancel_pub_;
  rclcpp::Subscription<geometry_msgs::msg::Twist>::SharedPtr planner_twist_sub_;
  rclcpp::Subscription<nav_msgs::msg::Odometry>::SharedPtr planner_pose_sub_;
  mutable std::mutex mutex_;
  AuxReading cloud_;
  AuxReading imu_;
  PlannerTwistSample planner_twist_;
  PlannerPoseSample planner_pose_;
};

}  // namespace chaos_skill
