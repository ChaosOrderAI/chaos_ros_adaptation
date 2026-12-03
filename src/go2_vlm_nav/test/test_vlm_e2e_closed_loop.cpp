#include <atomic>
#include <chrono>
#include <cstring>
#include <filesystem>
#include <memory>
#include <mutex>
#include <netinet/in.h>
#include <string>
#include <sys/socket.h>
#include <thread>
#include <unistd.h>
#include <vector>

#include <cv_bridge/cv_bridge.hpp>
#include <geometry_msgs/msg/pose_stamped.hpp>
#include <geometry_msgs/msg/twist.hpp>
#include <gtest/gtest.h>
#include <nav_msgs/msg/odometry.hpp>
#include <nlohmann/json.hpp>
#include <opencv2/core.hpp>
#include <rclcpp/rclcpp.hpp>
#include <sensor_msgs/msg/image.hpp>
#include <sensor_msgs/msg/point_cloud2.hpp>
#include <std_msgs/msg/string.hpp>

#include "chaos_interfaces/msg/robot_state.hpp"
#include "chaos_interfaces/msg/velocity_command.hpp"
#include "chaos_interfaces/srv/control_lease.hpp"
#include "chaos_interfaces/srv/get_description.hpp"
#include "chaos_interfaces/srv/stop.hpp"
#include "chaos_sdk/robot.hpp"
#include "chaos_skill/executor.hpp"
#include "chaos_skill/intent_ingress.hpp"
#include "chaos_skill/server_ports.hpp"
#include "chaos_skill/vocabulary.hpp"
#include "go2_vlm_nav/vlm_navigator_node.hpp"

namespace
{

using namespace std::chrono_literals;

/// Minimal HTTP mock of Gemma4 E4B `/v1/chat/completions` serving scripted JSON decisions.
class MockGemma4Server
{
public:
  MockGemma4Server()
  {
    server_fd_ = ::socket(AF_INET, SOCK_STREAM, 0);
    int opt = 1;
    ::setsockopt(server_fd_, SOL_SOCKET, SO_REUSEADDR, &opt, sizeof(opt));
    sockaddr_in addr{};
    addr.sin_family = AF_INET;
    addr.sin_addr.s_addr = htonl(INADDR_LOOPBACK);
    addr.sin_port = 0;
    (void)::bind(server_fd_, reinterpret_cast<sockaddr *>(&addr), sizeof(addr));
    socklen_t len = sizeof(addr);
    (void)::getsockname(server_fd_, reinterpret_cast<sockaddr *>(&addr), &len);
    port_ = ntohs(addr.sin_port);
    (void)::listen(server_fd_, 8);
    worker_ = std::thread([this]() {serve_loop();});
  }

  ~MockGemma4Server()
  {
    stop();
  }

  void stop()
  {
    if (stopped_.exchange(true)) {
      return;
    }
    ::shutdown(server_fd_, SHUT_RDWR);
    ::close(server_fd_);
    if (worker_.joinable()) {
      worker_.join();
    }
  }

  int port() const {return port_;}
  int call_count() const {return calls_.load();}

  void set_next_reply(const std::string & content_json)
  {
    const std::lock_guard<std::mutex> guard(mutex_);
    next_reply_ = content_json;
  }

  bool saw_multimodal_image() const
  {
    const std::lock_guard<std::mutex> guard(mutex_);
    return saw_image_;
  }

private:
  void serve_loop()
  {
    while (!stopped_.load()) {
      const int client_fd = ::accept(server_fd_, nullptr, nullptr);
      if (client_fd < 0) {
        if (stopped_.load()) {
          break;
        }
        continue;
      }
      std::string raw;
      char buf[8192];
      std::size_t content_len = 0;
      std::size_t header_end = std::string::npos;
      while (true) {
        const ssize_t n = ::recv(client_fd, buf, sizeof(buf), 0);
        if (n <= 0) {
          break;
        }
        raw.append(buf, static_cast<std::size_t>(n));
        if (header_end == std::string::npos) {
          header_end = raw.find("\r\n\r\n");
          if (header_end != std::string::npos) {
            const auto pos = raw.find("Content-Length:");
            if (pos != std::string::npos) {
              content_len = static_cast<std::size_t>(std::stoul(raw.substr(pos + 15)));
            }
          }
        }
        if (header_end != std::string::npos && raw.size() >= header_end + 4 + content_len) {
          break;
        }
      }

      std::string reply_content;
      {
        const std::lock_guard<std::mutex> guard(mutex_);
        if (header_end != std::string::npos) {
          const std::string req_body = raw.substr(header_end + 4, content_len);
          if (req_body.find("data:image/jpeg;base64,") != std::string::npos &&
            (req_body.find("lidar:") != std::string::npos ||
            req_body.find("lidar_clearance_m:") != std::string::npos))
          {
            saw_image_ = true;
          }
        }
        reply_content = next_reply_;
      }
      ++calls_;

      nlohmann::json envelope = {
        {"choices", nlohmann::json::array({
            {{"message", {{"role", "assistant"}, {"content", reply_content}}}}
          })}
      };
      const std::string body = envelope.dump();
      const std::string resp =
        "HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nContent-Length: " +
        std::to_string(body.size()) + "\r\nConnection: close\r\n\r\n" + body;
      (void)::send(client_fd, resp.data(), resp.size(), 0);
      ::close(client_fd);
    }
  }

  int server_fd_ = -1;
  int port_ = 0;
  std::atomic<bool> stopped_{false};
  std::atomic<int> calls_{0};
  mutable std::mutex mutex_;
  std::string next_reply_ =
    R"({"waypoint":[3.0,0.0,0.0],"stop":false,"hold":false,"done":false,"reason":"forward"})";
  bool saw_image_ = false;
  std::thread worker_;
};

/// Mock Go2 Runtime endpoints (`/robots/dog_001/{description,control/lease,motion/velocity,motion/stop,state}`).
class MockGo2Runtime : public rclcpp::Node
{
public:
  MockGo2Runtime()
  : Node("mock_go2_runtime", "/robots/dog_001")
  {
    desc_srv_ = create_service<chaos_interfaces::srv::GetDescription>(
      "description",
      [](const std::shared_ptr<chaos_interfaces::srv::GetDescription::Request>,
        std::shared_ptr<chaos_interfaces::srv::GetDescription::Response> resp) {
        resp->asset_id = "dog_001";
        resp->model = "unitree_go2";
        resp->capabilities = {"state", "motion.velocity", "motion.stop"};
        resp->base_frame = "dog_001/base_link";
        resp->map_frame = "dog_001/map";
        resp->command_timeout_s = 0.30;
      });

    lease_srv_ = create_service<chaos_interfaces::srv::ControlLease>(
      "control/lease",
      [this](
        const std::shared_ptr<chaos_interfaces::srv::ControlLease::Request> req,
        std::shared_ptr<chaos_interfaces::srv::ControlLease::Response> resp) {
        if (req->operation == "acquire") {
          ++lease_acquires;
        }
        resp->success = true;
        resp->code = "OK";
        resp->token = req->operation == "release" ? "" : "go2-lease-tok";
        resp->remaining_s = req->duration_s;
      });

    stop_srv_ = create_service<chaos_interfaces::srv::Stop>(
      "motion/stop",
      [this](
        const std::shared_ptr<chaos_interfaces::srv::Stop::Request>,
        std::shared_ptr<chaos_interfaces::srv::Stop::Response> resp) {
        ++stop_calls;
        resp->success = true;
        resp->code = "OK";
      });

    vel_sub_ = create_subscription<chaos_interfaces::msg::VelocityCommand>(
      "motion/velocity", 10,
      [this](chaos_interfaces::msg::VelocityCommand::ConstSharedPtr msg) {
        const std::lock_guard<std::mutex> guard(mutex_);
        last_vel_ = *msg;
        ++vel_count_;
      });

    state_pub_ = create_publisher<chaos_interfaces::msg::RobotState>(
      "state", rclcpp::QoS(1).reliable().transient_local());
    timer_ = create_wall_timer(50ms, [this]() {
      chaos_interfaces::msg::RobotState st;
      st.stamp = now();
      st.asset_id = "dog_001";
      st.model = "unitree_go2";
      st.connected = true;
      st.ready = true;
      st.pose_valid = true;
      state_pub_->publish(st);
    });
  }

  int vel_count() const
  {
    const std::lock_guard<std::mutex> guard(mutex_);
    return vel_count_;
  }

  chaos_interfaces::msg::VelocityCommand last_vel() const
  {
    const std::lock_guard<std::mutex> guard(mutex_);
    return last_vel_;
  }

  std::atomic<int> lease_acquires{0};
  std::atomic<int> stop_calls{0};

private:
  rclcpp::Service<chaos_interfaces::srv::GetDescription>::SharedPtr desc_srv_;
  rclcpp::Service<chaos_interfaces::srv::ControlLease>::SharedPtr lease_srv_;
  rclcpp::Service<chaos_interfaces::srv::Stop>::SharedPtr stop_srv_;
  rclcpp::Subscription<chaos_interfaces::msg::VelocityCommand>::SharedPtr vel_sub_;
  rclcpp::Publisher<chaos_interfaces::msg::RobotState>::SharedPtr state_pub_;
  rclcpp::TimerBase::SharedPtr timer_;
  mutable std::mutex mutex_;
  int vel_count_ = 0;
  chaos_interfaces::msg::VelocityCommand last_vel_{};
};

sensor_msgs::msg::PointCloud2 make_wall_cloud(
  const builtin_interfaces::msg::Time & stamp, double wall_x)
{
  sensor_msgs::msg::PointCloud2 cloud;
  cloud.header.stamp = stamp;
  cloud.header.frame_id = "odom";
  cloud.height = 1;

  std::vector<std::array<float, 3>> pts;
  for (float y = -1.0F; y <= 1.0F; y += 0.10F) {
    pts.push_back({static_cast<float>(wall_x), y, 0.30F});
  }
  for (float x = 0.3F; x < static_cast<float>(wall_x); x += 0.20F) {
    pts.push_back({x, 0.0F, 0.01F});
  }

  cloud.width = static_cast<uint32_t>(pts.size());
  cloud.is_dense = true;
  cloud.point_step = 12;
  cloud.row_step = cloud.width * cloud.point_step;

  sensor_msgs::msg::PointField fx;
  fx.name = "x";
  fx.offset = 0;
  fx.datatype = sensor_msgs::msg::PointField::FLOAT32;
  fx.count = 1;
  sensor_msgs::msg::PointField fy = fx;
  fy.name = "y";
  fy.offset = 4;
  sensor_msgs::msg::PointField fz = fx;
  fz.name = "z";
  fz.offset = 8;
  cloud.fields = {fx, fy, fz};

  cloud.data.resize(pts.size() * 12);
  std::memcpy(cloud.data.data(), pts.data(), cloud.data.size());
  return cloud;
}

TEST(VlmClosedLoopE2E, StreamsPullbackWaypointsRenewsSingleLeaseAndPreemptsOnStop)
{
  setenv("ROS_DOMAIN_ID", "191", 1);
  if (!rclcpp::ok()) {
    rclcpp::init(0, nullptr);
  }

  MockGemma4Server vlm_server;
  const std::filesystem::path ds_dir =
    std::filesystem::temp_directory_path() / "go2_vlm_e2e_dataset";
  std::filesystem::remove_all(ds_dir);

  auto runtime_node = std::make_shared<MockGo2Runtime>();
  auto skill_host = std::make_shared<rclcpp::Node>("skill_host", "/robots/dog_001");
  auto sensor_sim = std::make_shared<rclcpp::Node>("sensor_and_planner_sim");

  rclcpp::executors::MultiThreadedExecutor exec(rclcpp::ExecutorOptions(), 4);
  exec.add_node(runtime_node);
  exec.add_node(skill_host);
  exec.add_node(sensor_sim);
  std::thread spin_thread([&exec]() {exec.spin();});

  auto robot = chaos_sdk::Robot::create_standalone("dog_001", "/robots/dog_001");
  ASSERT_TRUE(robot->wait_ready(10s));

  const auto vocab_doc = nlohmann::json::parse(R"json({
    "hub_states": ["idle"],
    "skills": [
      {"token": "navigate_waypoint", "entry_hub": "idle", "exit_hub": "idle",
       "capability": "navigation", "needs_lease": true, "allow_inflight_update": true,
       "arguments_schema": {"x": {"type": "number"}, "y": {"type": "number"}}},
      {"token": "stop", "entry_hub": "idle", "exit_hub": "idle",
       "capability": "motion", "needs_lease": true, "any_entry_hub": true,
       "arguments_schema": {}},
      {"token": "hold", "entry_hub": "idle", "exit_hub": "idle",
       "capability": "motion", "needs_lease": false, "any_entry_hub": true,
       "arguments_schema": {}}
    ]
  })json");
  auto vocab = chaos_skill::Vocabulary::from_json(vocab_doc);

  chaos_skill::ServerPortsOptions port_opts;
  port_opts.planner_goal_topic = "/goal_pose";
  port_opts.planner_cmd_vel_topic = "/planner/cmd_vel";
  port_opts.planner_pose_topic = "/body_pose";
  port_opts.planner_cancel_topic = "/initial_path";
  auto ports = std::make_shared<chaos_skill::ServerPorts>(skill_host.get(), port_opts);
  auto skill_executor = std::make_unique<chaos_skill::Executor>(
    robot, vocab, "idle", "odom", ports);
  chaos_skill::IntentIngress ingress(skill_host, *skill_executor);
  ingress.start();

  // Mock SCAN-Planner: whenever `/goal_pose` arrives, records it and emits 0.65 m/s Twist.
  std::mutex goal_mutex;
  std::vector<geometry_msgs::msg::PoseStamped> received_goals;
  auto planner_twist_pub = sensor_sim->create_publisher<geometry_msgs::msg::Twist>(
    "/planner/cmd_vel", 10);
  auto goal_sub = sensor_sim->create_subscription<geometry_msgs::msg::PoseStamped>(
    "/goal_pose", 10,
    [&](geometry_msgs::msg::PoseStamped::ConstSharedPtr msg) {
      {
        const std::lock_guard<std::mutex> guard(goal_mutex);
        received_goals.push_back(*msg);
      }
      geometry_msgs::msg::Twist cmd;
      cmd.linear.x = 0.65;
      cmd.angular.z = 0.10;
      planner_twist_pub->publish(cmd);
    });

  rclcpp::NodeOptions vlm_opts;
  vlm_opts.parameter_overrides({
    rclcpp::Parameter("asset_id", "dog_001"),
    rclcpp::Parameter("skill_intent_topic", "/robots/dog_001/skill_intent"),
    rclcpp::Parameter("vlm_endpoint", "http://127.0.0.1:" + std::to_string(vlm_server.port())),
    rclcpp::Parameter("decision_rate_hz", 4.0),
    rclcpp::Parameter("record_dataset_jsonl", true),
    rclcpp::Parameter("dataset_output_dir", ds_dir.string()),
  });
  auto vlm_node = std::make_shared<go2_vlm_nav::VlmNavigatorNode>(vlm_opts);
  exec.add_node(vlm_node);

  auto odom_pub = sensor_sim->create_publisher<nav_msgs::msg::Odometry>(
    "/body_pose", rclcpp::SensorDataQoS());
  auto cloud_pub = sensor_sim->create_publisher<sensor_msgs::msg::PointCloud2>(
    "/cloud_registered", rclcpp::SensorDataQoS());
  auto img_pub = sensor_sim->create_publisher<sensor_msgs::msg::Image>(
    "/camera_front/image_raw", rclcpp::SensorDataQoS());
  auto instr_pub = sensor_sim->create_publisher<std_msgs::msg::String>(
    "/vlm_nav/instruction", rclcpp::QoS(10).reliable());

  std::this_thread::sleep_for(200ms);

  auto publish_frame_bundle = [&](double robot_x) {
      const auto stamp = sensor_sim->now();
      nav_msgs::msg::Odometry odom;
      odom.header.stamp = stamp;
      odom.header.frame_id = "odom";
      odom.pose.pose.position.x = robot_x;
      odom.pose.pose.position.z = 0.25;
      odom.pose.pose.orientation.w = 1.0;
      odom_pub->publish(odom);

      cloud_pub->publish(make_wall_cloud(stamp, 2.20));

      cv::Mat bgr(536, 640, CV_8UC3, cv::Scalar(80, 90, 80));
      std_msgs::msg::Header hdr;
      hdr.stamp = stamp;
      hdr.frame_id = "camera_front";
      img_pub->publish(*cv_bridge::CvImage(hdr, "bgr8", bgr).toImageMsg());
    };

  // Step 1: Send instruction; VLM proposes [3.0, 0.0, 0.0] which hits wall at x = 2.20 m.
  vlm_server.set_next_reply(
    R"({"waypoint":[3.0,0.0,0.0],"stop":false,"hold":false,"done":false,"reason":"go to door"})");
  std_msgs::msg::String instr;
  instr.data = "walk toward the door";
  instr_pub->publish(instr);

  for (int i = 0; i < 40; ++i) {
    publish_frame_bundle(0.0);
    {
      const std::lock_guard<std::mutex> guard(goal_mutex);
      if (!received_goals.empty() && runtime_node->vel_count() > 0) {
        break;
      }
    }
    std::this_thread::sleep_for(80ms);
  }

  ASSERT_TRUE(vlm_server.saw_multimodal_image());
  {
    const std::lock_guard<std::mutex> guard(goal_mutex);
    ASSERT_GE(received_goals.size(), 1U);
    // Wall is at x = 2.20 m, so L2 Ray-Pullback must pull 3.0 m back to <= 1.85 m!
    EXPECT_LE(received_goals.front().pose.position.x, 1.85);
    EXPECT_GE(received_goals.front().pose.position.x, 1.50);
  }
  ASSERT_GT(runtime_node->vel_count(), 0);
  EXPECT_NEAR(runtime_node->last_vel().velocity.linear.x, 0.30, 1e-5);
  EXPECT_EQ(runtime_node->lease_acquires.load(), 1);

  // Step 2: Stream an updated waypoint [1.4, 0.3, 0.1] while robot is at x = 0.20 m;
  // single lease must stay uninterrupted!
  vlm_server.set_next_reply(
    R"({"waypoint":[1.4,0.3,0.1],"stop":false,"hold":false,"done":false,"reason":"align left"})");
  for (int i = 0; i < 30; ++i) {
    publish_frame_bundle(0.20);
    {
      const std::lock_guard<std::mutex> guard(goal_mutex);
      if (received_goals.back().pose.position.y > 0.20) {
        break;
      }
    }
    std::this_thread::sleep_for(80ms);
  }
  {
    const std::lock_guard<std::mutex> guard(goal_mutex);
    EXPECT_NEAR(received_goals.back().pose.position.y, 0.30, 1e-2);
  }
  EXPECT_EQ(runtime_node->lease_acquires.load(), 1);

  // Step 3: Sudden obstacle -> VLM outputs stop:true -> immediate preemption!
  vlm_server.set_next_reply(
    R"({"waypoint":[0.0,0.0,0.0],"stop":true,"hold":false,"done":false,"reason":"person ahead"})");
  for (int i = 0; i < 30 && runtime_node->stop_calls.load() == 0; ++i) {
    publish_frame_bundle(0.30);
    std::this_thread::sleep_for(80ms);
  }
  EXPECT_GE(runtime_node->stop_calls.load(), 1);

  // Clean shutdown before local destruction.
  ingress.stop();
  exec.remove_node(vlm_node);
  vlm_node.reset();
  robot->close();
  exec.cancel();
  if (spin_thread.joinable()) {
    spin_thread.join();
  }
  vlm_server.stop();

  EXPECT_TRUE(std::filesystem::exists(ds_dir / "vlm_nav_dataset.jsonl"));
  std::filesystem::remove_all(ds_dir);
  rclcpp::shutdown();
}

}  // namespace
