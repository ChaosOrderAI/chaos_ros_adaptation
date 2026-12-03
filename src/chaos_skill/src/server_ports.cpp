#include "chaos_skill/server_ports.hpp"

#include <chrono>
#include <cmath>
#include <utility>

namespace chaos_skill
{

namespace
{

constexpr const char * kCloudStream = "cloud";
constexpr const char * kImuStream = "imu";

std::int64_t stamp_ns(const builtin_interfaces::msg::Time & stamp)
{
  return static_cast<std::int64_t>(stamp.sec) * 1000000000LL +
    static_cast<std::int64_t>(stamp.nanosec);
}

std::int64_t mono_now_ns()
{
  return std::chrono::duration_cast<std::chrono::nanoseconds>(
    std::chrono::steady_clock::now().time_since_epoch()).count();
}

double yaw_from_quat(double qx, double qy, double qz, double qw)
{
  return std::atan2(
    2.0 * (qw * qz + qx * qy),
    1.0 - 2.0 * (qy * qy + qz * qz));
}

}  // namespace

ServerPorts::ServerPorts(rclcpp::Node * node, ServerPortsOptions options)
: node_(node), options_(std::move(options))
{
  if (!node_) {
    throw std::invalid_argument("ServerPorts requires a node");
  }

  publisher_ = node_->create_publisher<chaos_interfaces::msg::Announcement>(
    options_.announcement_topic, rclcpp::QoS(10).reliable());

  cloud_.stream = kCloudStream;
  imu_.stream = kImuStream;

  if (!options_.cloud_topic.empty()) {
    cloud_sub_ = node_->create_subscription<sensor_msgs::msg::PointCloud2>(
      options_.cloud_topic, rclcpp::SensorDataQoS(),
      [this](sensor_msgs::msg::PointCloud2::ConstSharedPtr message) {on_cloud(message);});
  }
  if (!options_.imu_topic.empty()) {
    imu_sub_ = node_->create_subscription<sensor_msgs::msg::Imu>(
      options_.imu_topic, rclcpp::SensorDataQoS(),
      [this](sensor_msgs::msg::Imu::ConstSharedPtr message) {on_imu(message);});
  }
  if (!options_.planner_goal_topic.empty()) {
    planner_goal_pub_ = node_->create_publisher<geometry_msgs::msg::PoseStamped>(
      options_.planner_goal_topic, rclcpp::QoS(10).reliable());
  }
  if (!options_.planner_cancel_topic.empty()) {
    planner_cancel_pub_ = node_->create_publisher<nav_msgs::msg::Path>(
      options_.planner_cancel_topic, rclcpp::QoS(10).reliable());
  }
  if (!options_.planner_cmd_vel_topic.empty()) {
    planner_twist_sub_ = node_->create_subscription<geometry_msgs::msg::Twist>(
      options_.planner_cmd_vel_topic, rclcpp::QoS(10),
      [this](geometry_msgs::msg::Twist::ConstSharedPtr message) {on_planner_twist(message);});
  }
  if (!options_.planner_pose_topic.empty()) {
    planner_pose_sub_ = node_->create_subscription<nav_msgs::msg::Odometry>(
      options_.planner_pose_topic, rclcpp::SensorDataQoS(),
      [this](nav_msgs::msg::Odometry::ConstSharedPtr message) {on_planner_pose(message);});
  }
}

bool ServerPorts::announce(
  const std::string & topic,
  const std::string & payload_json,
  const SkillOrigin & origin,
  std::string & code,
  std::string & message)
{
  if (!publisher_) {
    code = "skill.no_communication";
    message = "this deployment has no communication channel";
    return false;
  }

  chaos_interfaces::msg::Announcement announcement;
  announcement.request_id = origin.request_id;
  announcement.source = origin.source;
  announcement.topic = topic;
  announcement.payload_json = payload_json;
  announcement.stamp = node_->now();
  publisher_->publish(announcement);

  code.clear();
  message.clear();
  return true;
}

AuxReading ServerPorts::read_aux(const std::string & stream) const
{
  const std::lock_guard<std::mutex> guard(mutex_);
  if (stream == kCloudStream) {
    return cloud_;
  }
  if (stream == kImuStream) {
    return imu_;
  }
  return AuxReading{};
}

std::vector<std::string> ServerPorts::aux_streams() const
{
  std::vector<std::string> streams;
  const std::lock_guard<std::mutex> guard(mutex_);
  if (cloud_sub_) {
    streams.push_back(cloud_.stream);
  }
  if (imu_sub_) {
    streams.push_back(imu_.stream);
  }
  return streams;
}

void ServerPorts::on_cloud(const sensor_msgs::msg::PointCloud2::ConstSharedPtr & message)
{
  if (!message) {
    return;
  }
  const std::lock_guard<std::mutex> guard(mutex_);
  cloud_.stream = kCloudStream;
  cloud_.frame_id = message->header.frame_id;
  cloud_.stamp_ns = stamp_ns(message->header.stamp);
  cloud_.valid = true;
}

void ServerPorts::on_imu(const sensor_msgs::msg::Imu::ConstSharedPtr & message)
{
  if (!message) {
    return;
  }
  const std::lock_guard<std::mutex> guard(mutex_);
  imu_.stream = kImuStream;
  imu_.frame_id = message->header.frame_id;
  imu_.stamp_ns = stamp_ns(message->header.stamp);
  imu_.valid = true;
}

bool ServerPorts::has_planner_bridge() const
{
  return static_cast<bool>(planner_goal_pub_) && static_cast<bool>(planner_twist_sub_);
}

bool ServerPorts::publish_planner_goal(
  const geometry_msgs::msg::PoseStamped & goal,
  std::string & code,
  std::string & message)
{
  if (!planner_goal_pub_) {
    code = "skill.no_planner";
    message = "this deployment has no planner goal channel";
    return false;
  }
  geometry_msgs::msg::PoseStamped stamped = goal;
  if (stamped.header.stamp.sec == 0 && stamped.header.stamp.nanosec == 0) {
    stamped.header.stamp = node_->now();
  }
  planner_goal_pub_->publish(stamped);
  code.clear();
  message.clear();
  return true;
}

void ServerPorts::cancel_planner()
{
  {
    const std::lock_guard<std::mutex> guard(mutex_);
    planner_twist_ = PlannerTwistSample{};
  }
  if (planner_cancel_pub_) {
    nav_msgs::msg::Path empty_path;
    empty_path.header.stamp = node_->now();
    empty_path.header.frame_id = "odom";
    planner_cancel_pub_->publish(empty_path);
  }
}

CapabilityPorts::PlannerTwistSample ServerPorts::read_planner_twist() const
{
  const std::lock_guard<std::mutex> guard(mutex_);
  return planner_twist_;
}

CapabilityPorts::PlannerPoseSample ServerPorts::read_planner_pose() const
{
  const std::lock_guard<std::mutex> guard(mutex_);
  return planner_pose_;
}

void ServerPorts::on_planner_twist(const geometry_msgs::msg::Twist::ConstSharedPtr & message)
{
  if (!message) {
    return;
  }
  if (!std::isfinite(message->linear.x) ||
    !std::isfinite(message->linear.y) ||
    !std::isfinite(message->angular.z))
  {
    return;
  }
  const std::lock_guard<std::mutex> guard(mutex_);
  planner_twist_.valid = true;
  planner_twist_.linear_x = message->linear.x;
  planner_twist_.linear_y = message->linear.y;
  planner_twist_.angular_z = message->angular.z;
  planner_twist_.received_mono_ns = mono_now_ns();
}

void ServerPorts::on_planner_pose(const nav_msgs::msg::Odometry::ConstSharedPtr & message)
{
  if (!message) {
    return;
  }
  const auto & p = message->pose.pose.position;
  const auto & q = message->pose.pose.orientation;
  if (!std::isfinite(p.x) || !std::isfinite(p.y) || !std::isfinite(p.z) ||
    !std::isfinite(q.x) || !std::isfinite(q.y) || !std::isfinite(q.z) || !std::isfinite(q.w))
  {
    return;
  }
  const std::lock_guard<std::mutex> guard(mutex_);
  planner_pose_.valid = true;
  planner_pose_.frame_id = message->header.frame_id;
  planner_pose_.x = p.x;
  planner_pose_.y = p.y;
  planner_pose_.z = p.z;
  planner_pose_.yaw = yaw_from_quat(q.x, q.y, q.z, q.w);
  planner_pose_.stamp_ns = stamp_ns(message->header.stamp);
}

}  // namespace chaos_skill
