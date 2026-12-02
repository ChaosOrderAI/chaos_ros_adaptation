// The in-flight decision is a pure function. The snapshot is what the model
// is shown: role, yaw, and teammate task progress. Neither test calls a model.
#include <chrono>
#include <cmath>
#include <cstring>
#include <memory>
#include <mutex>
#include <netinet/in.h>
#include <string>
#include <sys/socket.h>
#include <thread>
#include <unistd.h>

#include <gtest/gtest.h>
#include <rclcpp/rclcpp.hpp>

#include "chaos_agent/agent_loop.hpp"
#include "chaos_agent/llama_client.hpp"
#include "chaos_interfaces/msg/announcement.hpp"
#include "chaos_interfaces/msg/robot_state.hpp"

namespace
{

using namespace std::chrono_literals;

TEST(InflightDecision, StopCancelsAndEverythingElseWaitsOrIsIgnored)
{
  using chaos_agent::InflightDecision;
  EXPECT_EQ(chaos_agent::decide_inflight("stop"), InflightDecision::kStop);
  EXPECT_EQ(chaos_agent::decide_inflight("continue"), InflightDecision::kWait);
  EXPECT_EQ(chaos_agent::decide_inflight("hold"), InflightDecision::kWait);
  // done would end the task while the body is still moving.
  EXPECT_EQ(chaos_agent::decide_inflight("done"), InflightDecision::kIgnore);
  EXPECT_EQ(chaos_agent::decide_inflight("navigate_to"), InflightDecision::kIgnore);
  // The tool prefix is stripped before this function. A raw tool name is not
  // a stop.
  EXPECT_EQ(chaos_agent::decide_inflight("skill_stop"), InflightDecision::kIgnore);
  EXPECT_EQ(chaos_agent::decide_inflight(""), InflightDecision::kIgnore);
}

nlohmann::json test_vocabulary()
{
  return {
    {"hub_states", nlohmann::json::array({"idle"})},
    {"skills", nlohmann::json::array({
        {{"token", "navigate_to"}, {"description", "go"},
          {"entry_hub", "idle"}, {"exit_hub", "idle"}},
        {{"token", "stop"}, {"description", "stop"},
          {"entry_hub", "idle"}, {"exit_hub", "idle"}, {"any_entry_hub", true}},
      })},
  };
}

class ObservationTest : public ::testing::Test
{
protected:
  static void SetUpTestSuite()
  {
    if (!rclcpp::ok()) {
      rclcpp::init(0, nullptr);
    }
  }

  static void TearDownTestSuite()
  {
    if (rclcpp::ok()) {
      rclcpp::shutdown();
    }
  }

  void SetUp() override
  {
    node_ = std::make_shared<rclcpp::Node>("chaos_agent", "/robots/dog_001");
    executor_ = std::make_shared<rclcpp::executors::SingleThreadedExecutor>();
    executor_->add_node(node_);
    spin_ = std::thread([this]() {executor_->spin();});
  }

  void TearDown() override
  {
    loop_.reset();
    executor_->cancel();
    if (spin_.joinable()) {
      spin_.join();
    }
    executor_->remove_node(node_);
    node_.reset();
  }

  template<typename Pred>
  bool wait_until(Pred pred, std::chrono::milliseconds budget = 2000ms)
  {
    const auto deadline = std::chrono::steady_clock::now() + budget;
    while (std::chrono::steady_clock::now() < deadline) {
      if (pred()) {
        return true;
      }
      std::this_thread::sleep_for(20ms);
    }
    return pred();
  }

  rclcpp::Node::SharedPtr node_;
  std::shared_ptr<rclcpp::executors::SingleThreadedExecutor> executor_;
  std::thread spin_;
  std::shared_ptr<chaos_agent::AgentLoop> loop_;
};

TEST_F(ObservationTest, SnapshotCarriesRoleYawAndTeammateProgress)
{
  chaos_interfaces::msg::Announcement::SharedPtr own;
  std::mutex own_mutex;
  auto own_sub = node_->create_subscription<chaos_interfaces::msg::Announcement>(
    "team_status", rclcpp::QoS(10).reliable(),
    [&](chaos_interfaces::msg::Announcement::SharedPtr msg) {
      const std::lock_guard<std::mutex> guard(own_mutex);
      own = std::move(msg);
    });

  loop_ = std::make_shared<chaos_agent::AgentLoop>(
    node_, "dog_001", "", test_vocabulary(), "",
    "http://127.0.0.1:9", "receiver", std::vector<std::string>{"/robots/dog_002"});
  EXPECT_NE(loop_->system_prompt().find("skill_continue"), std::string::npos);
  EXPECT_NE(loop_->system_prompt().find("not its camera"), std::string::npos);
  loop_->set_task("receive the box");

  // Let the graph match, then publish again. The constructor's first message
  // can be lost before the subscription connects.
  std::this_thread::sleep_for(200ms);
  loop_->set_role("receiver");

  ASSERT_TRUE(wait_until([&]() {
      const std::lock_guard<std::mutex> guard(own_mutex);
      return static_cast<bool>(own);
    }));
  {
    const std::lock_guard<std::mutex> guard(own_mutex);
    EXPECT_EQ(own->source, "dog_001");
    EXPECT_EQ(own->topic, "team_progress");
    const auto body = nlohmann::json::parse(own->payload_json);
    EXPECT_EQ(body["asset_id"], "dog_001");
    EXPECT_EQ(body["role"], "receiver");
    EXPECT_EQ(body["phase"], "idle");
    EXPECT_EQ(body["task"], "receive the box");
    EXPECT_FALSE(body.contains("image"));
  }

  auto state_pub = node_->create_publisher<chaos_interfaces::msg::RobotState>(
    "state", rclcpp::QoS(1).best_effort());
  chaos_interfaces::msg::RobotState state;
  state.asset_id = "dog_001";
  state.pose_valid = true;
  state.pose.pose.position.x = 1.5;
  state.pose.pose.position.y = -0.25;
  // Yaw of pi/2: z = w = sqrt(1/2), x = y = 0.
  state.pose.pose.orientation.z = std::sqrt(0.5);
  state.pose.pose.orientation.w = std::sqrt(0.5);
  state.twist.twist.linear.x = 0.1;

  auto peer_pub = node_->create_publisher<chaos_interfaces::msg::Announcement>(
    "/robots/dog_002/team_status", rclcpp::QoS(10).reliable());
  chaos_interfaces::msg::Announcement garbage;
  garbage.source = "dog_002";
  garbage.topic = "team_progress";
  garbage.payload_json = "not-json";
  chaos_interfaces::msg::Announcement peer;
  peer.source = "dog_002";
  peer.topic = "team_progress";
  peer.payload_json = R"({
    "asset_id": "dog_002",
    "role": "giver",
    "hub": "idle",
    "task": "hand the box",
    "token": "navigate_to",
    "progress": 0.4,
    "phase": "feedback",
    "success": false,
    "image": "not-a-camera"
  })";

  ASSERT_TRUE(wait_until([&]() {
      state_pub->publish(state);
      peer_pub->publish(garbage);
      peer_pub->publish(peer);
      const auto obs = loop_->observation();
      return !obs["state"].is_null() && obs["teammates"].size() == 1;
    }));

  const auto obs = loop_->observation();
  EXPECT_EQ(obs["asset_id"], "dog_001");
  EXPECT_EQ(obs["role"], "receiver");
  EXPECT_EQ(obs["task"], "receive the box");
  EXPECT_NEAR(obs["state"]["pose"]["yaw"].get<double>(), 1.5707963267948966, 1e-6);
  EXPECT_DOUBLE_EQ(obs["state"]["pose"]["x"].get<double>(), 1.5);
  EXPECT_DOUBLE_EQ(obs["state"]["twist"]["linear_x"].get<double>(), 0.1);
  ASSERT_EQ(obs["teammates"].size(), 1u);
  const auto & mate = obs["teammates"].front();
  EXPECT_EQ(mate["asset_id"], "dog_002");
  EXPECT_EQ(mate["role"], "giver");
  EXPECT_EQ(mate["hub"], "idle");
  EXPECT_EQ(mate["token"], "navigate_to");
  EXPECT_EQ(mate["task"], "hand the box");
  EXPECT_EQ(mate["phase"], "feedback");
  EXPECT_DOUBLE_EQ(mate["progress"].get<double>(), 0.4);
  EXPECT_FALSE(mate["success"].get<bool>());
  EXPECT_FALSE(mate["stale"].get<bool>());
  EXPECT_LT(mate["age_s"].get<double>(), 5.0);
  EXPECT_FALSE(mate.contains("image"));
  EXPECT_TRUE(obs["system_prompt"].is_null() || !obs.contains("system_prompt"));
}

TEST(LlamaClientMultimodal, PreservesMultimodalContentArrayAndResponseFormat)
{
  const int server_fd = ::socket(AF_INET, SOCK_STREAM, 0);
  ASSERT_GE(server_fd, 0);
  int opt = 1;
  ::setsockopt(server_fd, SOL_SOCKET, SO_REUSEADDR, &opt, sizeof(opt));
  sockaddr_in addr{};
  addr.sin_family = AF_INET;
  addr.sin_addr.s_addr = htonl(INADDR_LOOPBACK);
  addr.sin_port = 0;
  ASSERT_EQ(::bind(server_fd, reinterpret_cast<sockaddr *>(&addr), sizeof(addr)), 0);
  socklen_t len = sizeof(addr);
  ASSERT_EQ(::getsockname(server_fd, reinterpret_cast<sockaddr *>(&addr), &len), 0);
  const int port = ntohs(addr.sin_port);
  ASSERT_EQ(::listen(server_fd, 1), 0);

  std::string captured_body;
  std::thread server([server_fd, &captured_body]() {
    const int client_fd = ::accept(server_fd, nullptr, nullptr);
    if (client_fd < 0) {
      ::close(server_fd);
      return;
    }
    std::string raw;
    char buf[4096];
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
          const auto cl_pos = raw.find("Content-Length:");
          if (cl_pos != std::string::npos) {
            content_len = static_cast<std::size_t>(
              std::stoul(raw.substr(cl_pos + 15)));
          }
        }
      }
      if (header_end != std::string::npos && raw.size() >= header_end + 4 + content_len) {
        break;
      }
    }
    if (header_end != std::string::npos) {
      captured_body = raw.substr(header_end + 4, content_len);
    }
    const std::string reply_json =
      R"({"choices":[{"message":{"role":"assistant","content":"{\"waypoint\":[2.1,0.3,0.0],\"stop\":false,\"reason\":\"clear\"}"}}]})";
    const std::string http_resp =
      "HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nContent-Length: " +
      std::to_string(reply_json.size()) + "\r\nConnection: close\r\n\r\n" + reply_json;
    (void)::send(client_fd, http_resp.data(), http_resp.size(), 0);
    ::close(client_fd);
    ::close(server_fd);
  });

  chaos_agent::LlamaClient client(
    "http://127.0.0.1:" + std::to_string(port),
    std::chrono::milliseconds{2000},
    "google/gemma-4-E4B-it",
    "test-key");

  const nlohmann::json mm_content = nlohmann::json::array({
    {{"type", "image_url"}, {"image_url", {{"url", "data:image/jpeg;base64,AAAA"}}}},
    {{"type", "text"}, {"text", "go to the open door"}},
  });
  const nlohmann::json extra = {
    {"max_tokens", 64},
    {"response_format", {{"type", "json_object"}}},
  };
  const auto resp = client.chat("nav system", mm_content, nlohmann::json::array(), extra);
  server.join();

  ASSERT_TRUE(resp.ok) << resp.code << ": " << resp.message;
  const auto parsed_out = nlohmann::json::parse(resp.content);
  EXPECT_DOUBLE_EQ(parsed_out["waypoint"][0].get<double>(), 2.1);
  EXPECT_FALSE(parsed_out["stop"].get<bool>());

  const auto sent_req = nlohmann::json::parse(captured_body);
  EXPECT_EQ(sent_req["model"], "google/gemma-4-E4B-it");
  EXPECT_FALSE(sent_req.contains("tools"));
  ASSERT_TRUE(sent_req["messages"][1]["content"].is_array());
  EXPECT_EQ(sent_req["messages"][1]["content"][0]["type"], "image_url");
  EXPECT_EQ(sent_req["response_format"]["type"], "json_object");
}

}  // namespace
