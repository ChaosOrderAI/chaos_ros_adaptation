#include "chaos_skill/executor.hpp"

#include <algorithm>
#include <chrono>
#include <cmath>
#include <functional>
#include <future>
#include <optional>
#include <stdexcept>
#include <thread>
#include <utility>
#include <vector>

#include <geometry_msgs/msg/pose_stamped.hpp>

#include "chaos_core/errors.hpp"
#include "chaos_sdk/action_task.hpp"
#include "chaos_sdk/robot.hpp"

namespace chaos_skill
{

namespace
{

constexpr std::chrono::seconds kLeaseDuration{10};
/// Renew well inside the lease, so a slow lease response still lands before it expires.
constexpr std::chrono::seconds kLeaseRenewAfter{3};
constexpr std::chrono::milliseconds kCancelPoll{200};
/// chaos_sdk::validate_ttl rejects anything above this.
constexpr double kSdkTtlMaxS = 30.0;

struct WaitFlags
{
  bool cancel_requested = false;
  std::string fail_code;
  std::string fail_message;
};

struct StartTtl
{
  bool expired = false;
  std::optional<double> seconds;
};

/// Remaining start TTL for a goal. A deadline the caller set is clamped to the
/// SDK maximum and never extended; zero means the caller set none.
StartTtl start_ttl(std::int64_t deadline_ns)
{
  StartTtl ttl;
  if (deadline_ns <= 0) {
    return ttl;
  }
  const auto now = std::chrono::duration_cast<std::chrono::nanoseconds>(
    std::chrono::system_clock::now().time_since_epoch()).count();
  const double remaining = static_cast<double>(deadline_ns - now) / 1e9;
  if (!(remaining > 0.0)) {
    ttl.expired = true;
    return ttl;
  }
  ttl.seconds = std::min(remaining, kSdkTtlMaxS);
  return ttl;
}

template<typename Future, typename IsCancelled, typename Renew, typename OnCancel>
void poll_until_ready(
  Future & future, bool renew_lease, IsCancelled is_cancelled, Renew renew, OnCancel on_cancel,
  WaitFlags & flags)
{
  auto next_renew = std::chrono::steady_clock::now() + kLeaseRenewAfter;
  bool cancel_sent = false;
  while (future.wait_for(kCancelPoll) != std::future_status::ready) {
    if (!cancel_sent && is_cancelled()) {
      cancel_sent = true;
      flags.cancel_requested = true;
      try {
        on_cancel();
      } catch (const std::exception &) {
      }
    }
    if (!renew_lease || std::chrono::steady_clock::now() < next_renew) {
      continue;
    }
    std::string code;
    std::string message;
    if (!renew(code, message)) {
      flags.fail_code = code;
      flags.fail_message = message;
      renew_lease = false;
      if (!cancel_sent) {
        cancel_sent = true;
        try {
          on_cancel();
        } catch (const std::exception &) {
        }
      }
    }
    next_renew = std::chrono::steady_clock::now() + kLeaseRenewAfter;
  }
}

template<typename Task>
SkillOutcome consume_action(
  std::shared_future<std::shared_ptr<Task>> acceptance,
  bool renew_lease,
  const std::string & rejected_message,
  const std::function<bool()> & is_cancelled,
  const std::function<bool(std::string &, std::string &)> & renew)
{
  SkillOutcome outcome;
  WaitFlags accept_flags;
  poll_until_ready(acceptance, renew_lease, is_cancelled, renew, [] {}, accept_flags);

  std::shared_ptr<Task> task;
  try {
    task = acceptance.get();
  } catch (const std::exception & error) {
    outcome.code = "skill.internal_error";
    outcome.message = error.what();
    return outcome;
  }
  if (!task) {
    outcome.code = "skill.goal_rejected";
    outcome.message = rejected_message;
    return outcome;
  }

  auto cancel_task = [&task]() {
    try {
      task->cancel();
    } catch (const std::exception &) {
    }
  };
  if (accept_flags.cancel_requested || is_cancelled()) {
    cancel_task();
    outcome.code = "skill.cancelled";
    outcome.message = "the skill was cancelled";
    return outcome;
  }
  if (!accept_flags.fail_code.empty()) {
    cancel_task();
    outcome.code = accept_flags.fail_code;
    outcome.message = accept_flags.fail_message;
    return outcome;
  }

  auto result_future = task->result();
  if (!result_future.valid()) {
    outcome.code = "skill.internal_error";
    outcome.message = "the action result is unavailable";
    return outcome;
  }
  WaitFlags result_flags;
  poll_until_ready(result_future, renew_lease, is_cancelled, renew, cancel_task, result_flags);

  try {
    const auto result = result_future.get();
    if (!result_flags.fail_code.empty()) {
      outcome.code = result_flags.fail_code;
      outcome.message = result_flags.fail_message;
      return outcome;
    }
    if (result_flags.cancel_requested ||
      result.code == rclcpp_action::ResultCode::CANCELED)
    {
      outcome.code = "skill.cancelled";
      outcome.message = "the skill was cancelled";
      return outcome;
    }
    if (!result.result) {
      outcome.code = "skill.internal_error";
      outcome.message = "the action returned no result";
      return outcome;
    }
    outcome.success =
      result.code == rclcpp_action::ResultCode::SUCCEEDED && result.result->success;
    outcome.code = result.result->code;
    outcome.message = result.result->message;
    return outcome;
  } catch (const std::exception & error) {
    outcome.code = result_flags.fail_code.empty() ? std::string("skill.internal_error") :
      result_flags.fail_code;
    outcome.message = result_flags.fail_code.empty() ? error.what() : result_flags.fail_message;
    return outcome;
  }
}

template<typename T>
T arg(const nlohmann::json & args, const char * key)
{
  const auto it = args.find(key);
  if (it == args.end()) {
    throw chaos::Rejected("skill_args.missing",
      std::string("argument '") + key + "' is required");
  }
  return it->get<T>();
}

/// The robot state as the payload of the "observe" skill.
nlohmann::json state_json(const chaos_interfaces::msg::RobotState & state)
{
  return {
    {"stamp_sec", state.stamp.sec},
    {"stamp_nanosec", state.stamp.nanosec},
    {"asset_id", state.asset_id},
    {"model", state.model},
    {"operational_state", state.operational_state},
    {"connected", state.connected},
    {"ready", state.ready},
    {"pose_valid", state.pose_valid},
    {"pose", {
        {"frame_id", state.pose.header.frame_id},
        {"x", state.pose.pose.position.x},
        {"y", state.pose.pose.position.y},
        {"z", state.pose.pose.position.z},
        {"qx", state.pose.pose.orientation.x},
        {"qy", state.pose.pose.orientation.y},
        {"qz", state.pose.pose.orientation.z},
        {"qw", state.pose.pose.orientation.w},
      }},
    {"twist", {
        {"frame_id", state.twist.header.frame_id},
        {"linear_x", state.twist.twist.linear.x},
        {"linear_y", state.twist.twist.linear.y},
        {"linear_z", state.twist.twist.linear.z},
        {"angular_z", state.twist.twist.angular.z},
      }},
    {"battery_percentage", state.battery_percentage},
    {"detail", state.detail},
  };
}

/// The base capability a token binds to.
///
/// The binding is the truth about what a token reaches; the vocabulary
/// declares the same thing. A mismatch is refused, so the declaration in the
/// vocabulary can never drift away from the dispatch.
std::optional<Capability> capability_of(const std::string & token)
{
  if (token == "takeoff" || token == "land" || token == "stop" || token == "hold") {
    return Capability::Motion;
  }
  if (token == "navigate_to" || token == "navigate_waypoint") {
    return Capability::Navigation;
  }
  if (token == "observe") {
    return Capability::Sensor;
  }
  if (token == "announce") {
    return Capability::Communication;
  }
  return std::nullopt;
}

/// Releases the busy flag when the executor leaves a skill, on every path.
class ReservationGuard
{
public:
  explicit ReservationGuard(Executor * executor) :executor_(executor) {}
  ~ReservationGuard() {executor_->release_reservation();}
  ReservationGuard(const ReservationGuard &) = delete;
  ReservationGuard & operator=(const ReservationGuard &) = delete;

private:
  Executor * executor_;
};

}  // namespace

Executor::Executor(
  std::shared_ptr<chaos_sdk::Robot> robot, Vocabulary vocab, std::string initial_hub,
  std::string navigation_frame, std::shared_ptr<CapabilityPorts> ports)
: robot_(std::move(robot)), ports_(std::move(ports)), vocab_(std::move(vocab)),
  navigation_frame_(std::move(navigation_frame)), hub_(std::move(initial_hub))
{
  if (!robot_) {
    throw chaos::Rejected("skill_exec.invalid", "executor requires a robot client");
  }
  if (!vocab_.is_hub(hub_)) {
    throw chaos::Rejected("skill_exec.undeclared_hub",
      "initial hub '" + hub_ + "' is not in the vocabulary");
  }
}

std::string Executor::current_hub() const
{
  const std::lock_guard<std::mutex> guard(state_mutex_);
  return hub_;
}

void Executor::set_hub(const std::string & hub)
{
  const std::lock_guard<std::mutex> guard(state_mutex_);
  if (!vocab_.is_hub(hub)) {
    throw chaos::Rejected("skill_exec.undeclared_hub",
      "hub '" + hub + "' is not in the vocabulary");
  }
  hub_ = hub;
}

void Executor::request_cancel()
{
  const std::lock_guard<std::mutex> guard(state_mutex_);
  cancel_requested_ = true;
}

bool Executor::busy() const
{
  const std::lock_guard<std::mutex> guard(state_mutex_);
  return busy_;
}

bool Executor::ensure_lease(std::string & code, std::string & message)
{
  {
    const std::lock_guard<std::mutex> guard(state_mutex_);
    if (lease_acquired_) {
      return true;
    }
  }
  try {
    auto future = robot_->acquire("chaos_skill", kLeaseDuration.count());
    const auto response = future.get();
    if (!response.success) {
      code = response.code;
      message = response.message;
      return false;
    }
  } catch (const chaos::Rejected & error) {
    code = error.code();
    message = error.message();
    return false;
  } catch (const std::exception & error) {
    // acquire() stores a TimeoutError in the future. Leaving it uncaught would
    // escape a detached action thread and abort the process.
    code = "skill.lease_failed";
    message = error.what();
    return false;
  }
  const std::lock_guard<std::mutex> guard(state_mutex_);
  lease_acquired_ = true;
  return true;
}

bool Executor::renew_lease(std::string & code, std::string & message)
{
  try {
    const auto response = robot_->renew(static_cast<double>(kLeaseDuration.count())).get();
    if (!response.success) {
      code = response.code.empty() ? "skill.lease_failed" : response.code;
      message = response.message;
      return false;
    }
    return true;
  } catch (const chaos::Rejected & error) {
    code = error.code();
    message = error.message();
    return false;
  } catch (const std::exception & error) {
    code = "skill.lease_failed";
    message = error.what();
    return false;
  }
}

bool Executor::cancellation_requested() const
{
  const std::lock_guard<std::mutex> guard(state_mutex_);
  return cancel_requested_;
}

void Executor::release_lease()
{
  {
    const std::lock_guard<std::mutex> guard(state_mutex_);
    if (!lease_acquired_) {
      return;
    }
    lease_acquired_ = false;
  }
  try {
    robot_->release().get();
  } catch (const std::exception &) {
    // A failed release is logged by the SDK; the lease expires on its own.
  }
}

void Executor::release_reservation()
{
  const std::lock_guard<std::mutex> guard(state_mutex_);
  busy_ = false;
  active_lease_token_.clear();
  active_token_.clear();
  active_source_.clear();
}

geometry_msgs::msg::PoseStamped Executor::parse_nav_target(const nlohmann::json & args) const
{
  geometry_msgs::msg::PoseStamped target;
  target.header.frame_id = args.value("frame_id",
    navigation_frame_.empty() ? robot_->base_frame() : navigation_frame_);
  const double x = arg<double>(args, "x");
  const double y = arg<double>(args, "y");
  const double z = args.value("z", 0.0);
  if (!std::isfinite(x) || !std::isfinite(y) || !std::isfinite(z)) {
    throw chaos::Rejected("skill_args.invalid", "navigation target coordinates must be finite");
  }
  target.pose.position.x = x;
  target.pose.position.y = y;
  target.pose.position.z = z;
  if (args.contains("qw")) {
    const double qx = args.value("qx", 0.0);
    const double qy = args.value("qy", 0.0);
    const double qz = args.value("qz", 0.0);
    const double qw = args.value("qw", 1.0);
    if (!std::isfinite(qx) || !std::isfinite(qy) || !std::isfinite(qz) || !std::isfinite(qw)) {
      throw chaos::Rejected("skill_args.invalid", "navigation target quaternion must be finite");
    }
    target.pose.orientation.x = qx;
    target.pose.orientation.y = qy;
    target.pose.orientation.z = qz;
    target.pose.orientation.w = qw;
  } else {
    const double yaw = args.value("yaw", 0.0);
    if (!std::isfinite(yaw)) {
      throw chaos::Rejected("skill_args.invalid", "navigation target yaw must be finite");
    }
    target.pose.orientation.w = std::cos(yaw / 2.0);
    target.pose.orientation.z = std::sin(yaw / 2.0);
  }
  return target;
}

bool Executor::try_update_inflight(
  const std::string & token, const nlohmann::json & arguments,
  const SkillOrigin & origin, SkillOutcome & outcome)
{
  const auto * def = vocab_.find(token);
  if (!def || !def->allow_inflight_update) {
    return false;
  }
  {
    const std::lock_guard<std::mutex> guard(state_mutex_);
    if (!busy_ || cancel_requested_ || token != active_token_) {
      return false;
    }
    // Only the source that started the running skill (with the same lease
    // ownership) may update its target in flight; any other peer gets busy.
    if (active_source_.empty() || origin.source != active_source_ ||
      origin.control_token != active_lease_token_)
    {
      return false;
    }
    outcome.hub_state = hub_;
  }

  const auto ttl = start_ttl(origin.deadline_ns);
  if (ttl.expired) {
    outcome.success = false;
    outcome.code = "skill.expired";
    outcome.message = "the in-flight update expired before it was applied";
    return true;
  }

  geometry_msgs::msg::PoseStamped target;
  try {
    target = parse_nav_target(arguments);
  } catch (const chaos::Rejected & error) {
    outcome.success = false;
    outcome.code = error.code();
    outcome.message = error.message();
    return true;
  } catch (const std::exception & error) {
    outcome.success = false;
    outcome.code = "skill_args.invalid";
    outcome.message = error.what();
    return true;
  }

  {
    const std::lock_guard<std::mutex> guard(state_mutex_);
    if (!busy_ || cancel_requested_ || token != active_token_ ||
      origin.source != active_source_ || origin.control_token != active_lease_token_)
    {
      return false;
    }
    inflight_nav_target_ = target;
    ++inflight_nav_revision_;
    outcome.hub_state = hub_;
  }

  if (ports_ && ports_->has_planner_bridge()) {
    std::string code;
    std::string message;
    if (!ports_->publish_planner_goal(target, code, message)) {
      outcome.success = false;
      outcome.code = code;
      outcome.message = message;
      return true;
    }
  }

  outcome.success = true;
  outcome.code = "skill.updated_inflight";
  outcome.message = "updated active navigation target in flight";
  return true;
}

SkillOutcome Executor::execute(
  const std::string & token, const nlohmann::json & arguments,
  const FeedbackFn & on_feedback, const SkillOrigin & origin)
{
  SkillOutcome outcome;

  const auto * def = vocab_.find(token);
  if (!def) {
    outcome.code = "skill.unknown_token";
    outcome.message = "unknown skill token '" + token + "'";
    outcome.hub_state = current_hub();
    return outcome;
  }

  // One skill runs at a time. The reservation is taken before the lease and
  // before the dispatch, so two callers can never both pass the check.
  // "stop" is the exception: it cancels the skill that holds the reservation
  // and stops on that skill's lease, instead of waiting behind it.
  bool interrupting = false;
  std::string held_token;
  {
    const std::lock_guard<std::mutex> guard(state_mutex_);
    outcome.hub_state = hub_;
    if (busy_) {
      if (token != "stop") {
        outcome.code = "skill.busy";
        outcome.message = "another skill is already running";
        return outcome;
      }
      cancel_requested_ = true;
      interrupting = true;
      held_token = active_lease_token_;
    } else {
      busy_ = true;
      cancel_requested_ = false;
      active_lease_token_ = origin.control_token;
      active_token_ = token;
      active_source_ = origin.source;
    }
  }
  if (interrupting) {
    // Do not take the reservation and do not write the exit hub. The skill
    // that is still running owns both; it leaves on the cancel path.
    if (ports_ && ports_->has_planner_bridge()) {
      ports_->cancel_planner();
    }
    try {
      return run_stop_motion(on_feedback, held_token);
    } catch (const std::exception & error) {
      outcome.code = "skill.stop_failed";
      outcome.message = error.what();
      outcome.hub_state = current_hub();
      return outcome;
    }
  }
  const ReservationGuard reservation(this);

  const auto bound = capability_of(token);
  if (!bound) {
    outcome.code = "skill.unimplemented";
    outcome.message = "token '" + token + "' has no binding to a base capability";
    return outcome;
  }
  if (*bound != def->capability) {
    outcome.code = "skill.capability_mismatch";
    outcome.message = "skill '" + token + "' is declared as '" +
      std::string(to_string(def->capability)) + "' but binds to '" +
      std::string(to_string(*bound)) + "'";
    return outcome;
  }

  const auto entry_hub = current_hub();
  // The hub precondition binds a planning decision. A direct operator
  // command is not a planning decision: the hub is the state machine of the
  // planning layer and must not veto it.
  if (origin.enforce_hub) {
    if (auto err = vocab_.check_entry(token, entry_hub)) {
      outcome.code = "skill.hub_mismatch";
      outcome.message = *err;
      return outcome;
    }
  }
  // A caller that already holds the lease runs the skill with its own token.
  // The runtime admits one lease holder, so the skill layer must not take a
  // second one, and it must not release the lease of the caller either.
  const bool owns_lease = origin.control_token.empty();
  const auto ttl = start_ttl(origin.deadline_ns);
  if (ttl.expired) {
    outcome.code = "skill.expired";
    outcome.message = "the request expired before the goal was sent";
    return outcome;
  }
  if (owns_lease && def->needs_lease && !ensure_lease(outcome.code, outcome.message)) {
    return outcome;
  }
  const std::string control_token = origin.control_token;
  const bool renew = owns_lease && def->needs_lease;

  try {
    if (token == "navigate_to") {
      outcome = run_navigate(arguments, on_feedback, control_token, ttl.seconds, renew);
    } else if (token == "navigate_waypoint") {
      outcome = run_navigate_waypoint(arguments, on_feedback, control_token, ttl.seconds, renew);
    } else if (token == "takeoff") {
      outcome = run_takeoff(arguments, on_feedback, control_token, ttl.seconds, renew);
    } else if (token == "land") {
      outcome = run_land(on_feedback, control_token, ttl.seconds, renew);
    } else if (token == "hold") {
      outcome = run_hold(on_feedback);
    } else if (token == "stop") {
      outcome = run_stop_motion(on_feedback, control_token);
    } else if (token == "observe") {
      outcome = run_observe(arguments);
    } else if (token == "announce") {
      outcome = run_announce(arguments, origin);
    }
  } catch (const chaos::Rejected & e) {
    outcome.code = e.code();
    outcome.message = e.message();
  } catch (const std::exception & e) {
    outcome.code = "skill.internal_error";
    outcome.message = e.what();
  }

  if (outcome.success) {
    // A direct command is allowed to skip the hub precondition, but that must
    // not record the vocabulary's exit hub: the asset never entered through
    // the declared hub, so the declared exit would be a lie.
    const bool entry_was_legal = !vocab_.check_entry(token, entry_hub).has_value();
    if (origin.enforce_hub || entry_was_legal) {
      if (auto hub = vocab_.exit_hub(token, entry_hub)) {
        const std::lock_guard<std::mutex> guard(state_mutex_);
        hub_ = *hub;
      }
    }
    outcome.hub_state = current_hub();
  } else {
    outcome.hub_state = entry_hub;
  }
  if (owns_lease && def->needs_lease) {
    release_lease();
  }
  return outcome;
}

SkillOutcome Executor::run_navigate(
  const nlohmann::json & args, const FeedbackFn & on_feedback,
  const std::string & control_token, const std::optional<double> & goal_ttl,
  bool renew)
{
  SkillOutcome outcome;
  outcome.hub_state = current_hub();

  const geometry_msgs::msg::PoseStamped target = parse_nav_target(args);

  auto acceptance = robot_->navigate(
    target,
    [on_feedback, this](chaos_interfaces::action::NavigatePose::Feedback fb) {
      if (on_feedback) {
        on_feedback({current_hub(), fb.progress, "navigate_to"});
      }
    },
    goal_ttl,
    control_token.empty() ? std::nullopt : std::optional<std::string>(control_token));
  outcome = consume_action<chaos_sdk::Robot::NavigationTask>(
    std::move(acceptance), renew, "navigate goal was rejected",
    [this]() {return cancellation_requested();},
    [this](std::string & code, std::string & message) {return renew_lease(code, message);});
  outcome.hub_state = current_hub();
  return outcome;
}

SkillOutcome Executor::run_navigate_waypoint(
  const nlohmann::json & args, const FeedbackFn & on_feedback,
  const std::string & control_token, const std::optional<double> & goal_ttl,
  bool renew)
{
  SkillOutcome outcome;
  outcome.hub_state = current_hub();

  const geometry_msgs::msg::PoseStamped initial_target = parse_nav_target(args);
  {
    const std::lock_guard<std::mutex> guard(state_mutex_);
    inflight_nav_target_ = initial_target;
    inflight_nav_revision_ = 1;
  }
  const std::optional<std::string> opt_token =
    control_token.empty() ? std::nullopt : std::optional<std::string>(control_token);

  auto target_yaw = [](const geometry_msgs::msg::PoseStamped & p) {
    const auto & q = p.pose.orientation;
    return std::atan2(2.0 * (q.w * q.z + q.x * q.y), 1.0 - 2.0 * (q.y * q.y + q.z * q.z));
  };
  auto wrap_rad = [](double a) {
    constexpr double kPi = 3.14159265358979323846;
    while (a > kPi) {
      a -= 2.0 * kPi;
    }
    while (a < -kPi) {
      a += 2.0 * kPi;
    }
    return a;
  };

  if (ports_ && ports_->has_planner_bridge()) {
    if (robot_->base_frame().empty()) {
      try {
        (void)robot_->describe().get();
      } catch (const std::exception & error) {
        outcome.code = "skill.describe_failed";
        outcome.message = error.what();
        return outcome;
      }
    }
    if (!ports_->publish_planner_goal(initial_target, outcome.code, outcome.message)) {
      return outcome;
    }

    const double max_linear_mps = std::clamp(args.value("max_linear_mps", 0.30), 0.01, 2.0);
    const double max_angular_rps = std::clamp(args.value("max_angular_rps", 0.50), 0.01, 3.0);
    const double xy_tolerance = std::max(0.05, args.value("xy_tolerance", 0.25));
    const double yaw_tolerance = std::max(0.05, args.value("yaw_tolerance", 0.20));
    const double timeout_s = std::max(0.5, args.value("timeout_s", 60.0));
    const double twist_stale_s = std::max(0.05, args.value("twist_stale_s", 0.30));
    const double velocity_valid_s = std::clamp(args.value("velocity_valid_s", 0.25), 0.05, 0.30);

    auto goal_started = std::chrono::steady_clock::now();
    auto next_renew = goal_started + kLeaseRenewAfter;
    auto next_feedback = goal_started;
    std::uint64_t seen_rev = 1;
    geometry_msgs::msg::PoseStamped current_target = initial_target;
    double baseline_dist = 0.0;
    int settle_ticks = 0;

    auto send_zero = [&]() {
      try {
        robot_->velocity(0.0, 0.0, 0.0, 0.0, 0.15, std::nullopt, opt_token);
      } catch (const std::exception &) {
      }
    };

    while (true) {
      if (cancellation_requested()) {
        ports_->cancel_planner();
        send_zero();
        outcome.code = "skill.cancelled";
        outcome.message = "the skill was cancelled";
        outcome.hub_state = current_hub();
        return outcome;
      }

      const auto now = std::chrono::steady_clock::now();
      if (renew && now >= next_renew) {
        std::string code;
        std::string message;
        if (!renew_lease(code, message)) {
          ports_->cancel_planner();
          outcome.code = code;
          outcome.message = message;
          outcome.hub_state = current_hub();
          return outcome;
        }
        next_renew = now + kLeaseRenewAfter;
      }

      {
        const std::lock_guard<std::mutex> guard(state_mutex_);
        if (inflight_nav_revision_ != seen_rev) {
          seen_rev = inflight_nav_revision_;
          current_target = inflight_nav_target_;
          goal_started = now;
          baseline_dist = 0.0;
          settle_ticks = 0;
        }
      }

      bool have_pose = false;
      double px = 0.0;
      double py = 0.0;
      double pyaw = 0.0;
      const auto ppose = ports_->read_planner_pose();
      if (ppose.valid) {
        have_pose = true;
        px = ppose.x;
        py = ppose.y;
        pyaw = ppose.yaw;
      } else if (const auto st = robot_->state(); st && st->pose_valid) {
        have_pose = true;
        px = st->pose.pose.position.x;
        py = st->pose.pose.position.y;
        const auto & q = st->pose.pose.orientation;
        pyaw = std::atan2(2.0 * (q.w * q.z + q.x * q.y), 1.0 - 2.0 * (q.y * q.y + q.z * q.z));
      }

      double progress = 0.0;
      if (have_pose) {
        const double dist_xy = std::hypot(
          current_target.pose.position.x - px,
          current_target.pose.position.y - py);
        const double dyaw = wrap_rad(target_yaw(current_target) - pyaw);
        if (baseline_dist <= 1e-3) {
          baseline_dist = std::max(dist_xy, xy_tolerance);
        }
        progress = std::clamp(1.0 - dist_xy / baseline_dist, 0.0, 0.99);
        if (dist_xy <= xy_tolerance && std::fabs(dyaw) <= yaw_tolerance) {
          ++settle_ticks;
          if (settle_ticks >= 3) {
            ports_->cancel_planner();
            send_zero();
            outcome.success = true;
            outcome.code = "OK";
            outcome.message = "reached waypoint";
            outcome.hub_state = current_hub();
            return outcome;
          }
        } else {
          settle_ticks = 0;
        }
      }

      const auto twist = ports_->read_planner_twist();
      const auto now_mono_ns = std::chrono::duration_cast<std::chrono::nanoseconds>(
        now.time_since_epoch()).count();
      const double twist_age_s = twist.valid ?
        static_cast<double>(now_mono_ns - twist.received_mono_ns) / 1e9 : 1e9;
      if (twist.valid && twist_age_s >= -0.05 && twist_age_s <= twist_stale_s) {
        double vx = twist.linear_x;
        double vy = twist.linear_y;
        const double v_norm = std::hypot(vx, vy);
        if (v_norm > max_linear_mps) {
          const double scale = max_linear_mps / v_norm;
          vx *= scale;
          vy *= scale;
        }
        const double wz = std::clamp(twist.angular_z, -max_angular_rps, max_angular_rps);
        try {
          robot_->velocity(vx, vy, 0.0, wz, velocity_valid_s, std::nullopt, opt_token);
        } catch (const std::exception & error) {
          ports_->cancel_planner();
          outcome.code = "skill.velocity_failed";
          outcome.message = error.what();
          outcome.hub_state = current_hub();
          return outcome;
        }
      }

      if (on_feedback && now >= next_feedback) {
        on_feedback({current_hub(), static_cast<float>(progress), "navigate_waypoint"});
        next_feedback = now + std::chrono::milliseconds(200);
      }

      if (std::chrono::duration<double>(now - goal_started).count() > timeout_s) {
        ports_->cancel_planner();
        send_zero();
        outcome.code = "nav.timeout";
        outcome.message = "waypoint navigation timed out";
        outcome.hub_state = current_hub();
        return outcome;
      }

      std::this_thread::sleep_for(std::chrono::milliseconds(50));
    }
  }

  // Fallback when no external planner bridge is configured (e.g. mock runtime
  // with built-in /navigation/to_pose action server): re-dispatch on revision
  // updates while holding the same lease.
  auto next_renew = std::chrono::steady_clock::now() + kLeaseRenewAfter;
  while (true) {
    geometry_msgs::msg::PoseStamped target;
    std::uint64_t rev = 0;
    {
      const std::lock_guard<std::mutex> guard(state_mutex_);
      target = inflight_nav_target_;
      rev = inflight_nav_revision_;
    }

    auto acceptance = robot_->navigate(
      target,
      [on_feedback, this](chaos_interfaces::action::NavigatePose::Feedback fb) {
        if (on_feedback) {
          on_feedback({current_hub(), fb.progress, "navigate_waypoint"});
        }
      },
      goal_ttl,
      opt_token);

    WaitFlags accept_flags;
    poll_until_ready(
      acceptance, renew, [this]() {return cancellation_requested();},
      [this](std::string & code, std::string & message) {return renew_lease(code, message);},
      [] {}, accept_flags);

    std::shared_ptr<chaos_sdk::Robot::NavigationTask> task;
    try {
      task = acceptance.get();
    } catch (const std::exception & error) {
      outcome.code = "skill.internal_error";
      outcome.message = error.what();
      return outcome;
    }
    if (!task) {
      outcome.code = "skill.goal_rejected";
      outcome.message = "navigate_waypoint goal was rejected";
      return outcome;
    }
    if (accept_flags.cancel_requested || cancellation_requested()) {
      try {task->cancel();} catch (const std::exception &) {}
      outcome.code = "skill.cancelled";
      outcome.message = "the skill was cancelled";
      return outcome;
    }
    if (!accept_flags.fail_code.empty()) {
      try {task->cancel();} catch (const std::exception &) {}
      outcome.code = accept_flags.fail_code;
      outcome.message = accept_flags.fail_message;
      return outcome;
    }

    auto result_future = task->result();
    bool superseded = false;
    while (result_future.wait_for(std::chrono::milliseconds(50)) != std::future_status::ready) {
      if (cancellation_requested()) {
        try {task->cancel();} catch (const std::exception &) {}
        result_future.wait_for(std::chrono::milliseconds(500));
        outcome.code = "skill.cancelled";
        outcome.message = "the skill was cancelled";
        return outcome;
      }
      {
        const std::lock_guard<std::mutex> guard(state_mutex_);
        if (inflight_nav_revision_ != rev) {
          superseded = true;
        }
      }
      if (superseded) {
        try {task->cancel();} catch (const std::exception &) {}
        result_future.wait_for(std::chrono::milliseconds(500));
        break;
      }
      if (renew && std::chrono::steady_clock::now() >= next_renew) {
        std::string code;
        std::string message;
        if (!renew_lease(code, message)) {
          try {task->cancel();} catch (const std::exception &) {}
          outcome.code = code;
          outcome.message = message;
          return outcome;
        }
        next_renew = std::chrono::steady_clock::now() + kLeaseRenewAfter;
      }
    }
    if (superseded) {
      continue;
    }

    try {
      const auto result = result_future.get();
      if (result.code == rclcpp_action::ResultCode::CANCELED) {
        outcome.code = "skill.cancelled";
        outcome.message = "the skill was cancelled";
        return outcome;
      }
      if (!result.result) {
        outcome.code = "skill.internal_error";
        outcome.message = "the action returned no result";
        return outcome;
      }
      outcome.success =
        result.code == rclcpp_action::ResultCode::SUCCEEDED && result.result->success;
      outcome.code = result.result->code;
      outcome.message = result.result->message;
      outcome.hub_state = current_hub();
      return outcome;
    } catch (const std::exception & error) {
      outcome.code = "skill.internal_error";
      outcome.message = error.what();
      return outcome;
    }
  }
}

SkillOutcome Executor::run_takeoff(
  const nlohmann::json & args, const FeedbackFn & on_feedback,
  const std::string & control_token, const std::optional<double> & goal_ttl,
  bool renew)
{
  SkillOutcome outcome;
  outcome.hub_state = current_hub();
  const double altitude = arg<double>(args, "altitude_m");

  auto acceptance = robot_->takeoff(
    altitude,
    [on_feedback, this](chaos_interfaces::action::Flight::Feedback fb) {
      if (on_feedback) {
        on_feedback({current_hub(), fb.progress, "takeoff"});
      }
    },
    goal_ttl,
    control_token.empty() ? std::nullopt : std::optional<std::string>(control_token));
  outcome = consume_action<chaos_sdk::Robot::FlightTask>(
    std::move(acceptance), renew, "takeoff goal was rejected",
    [this]() {return cancellation_requested();},
    [this](std::string & code, std::string & message) {return renew_lease(code, message);});
  outcome.hub_state = current_hub();
  return outcome;
}

SkillOutcome Executor::run_land(
  const FeedbackFn & on_feedback, const std::string & control_token,
  const std::optional<double> & goal_ttl, bool renew)
{
  SkillOutcome outcome;
  outcome.hub_state = current_hub();

  auto acceptance = robot_->land(
    [on_feedback, this](chaos_interfaces::action::Flight::Feedback fb) {
      if (on_feedback) {
        on_feedback({current_hub(), fb.progress, "land"});
      }
    },
    goal_ttl,
    control_token.empty() ? std::nullopt : std::optional<std::string>(control_token));
  outcome = consume_action<chaos_sdk::Robot::FlightTask>(
    std::move(acceptance), renew, "land goal was rejected",
    [this]() {return cancellation_requested();},
    [this](std::string & code, std::string & message) {return renew_lease(code, message);});
  outcome.hub_state = current_hub();
  return outcome;
}

SkillOutcome Executor::run_hold(const FeedbackFn & /*on_feedback*/)
{
  // "hold" is the passive skill: keep the current hub until the next token.
  // It never needs a lease and always succeeds.
  SkillOutcome outcome;
  outcome.success = true;
  outcome.hub_state = current_hub();
  return outcome;
}

SkillOutcome Executor::run_stop_motion(
  const FeedbackFn & /*on_feedback*/, const std::string & control_token)
{
  SkillOutcome outcome;
  outcome.hub_state = current_hub();
  const auto response = robot_->stop(
    std::nullopt, std::nullopt,
    control_token.empty() ? std::nullopt : std::optional<std::string>(control_token)).get();
  outcome.success = response.success;
  outcome.code = response.code;
  outcome.message = response.message;
  return outcome;
}

SkillOutcome Executor::run_observe(const nlohmann::json & args)
{
  SkillOutcome outcome;
  outcome.hub_state = current_hub();

  const auto state = robot_->state();
  if (!state) {
    outcome.code = "skill.no_state";
    outcome.message = "the asset has not reported a state yet";
    return outcome;
  }

  nlohmann::json payload = nlohmann::json::object();
  payload["state"] = state_json(*state);

  nlohmann::json aux = nlohmann::json::object();
  if (ports_) {
    std::vector<std::string> streams = ports_->aux_streams();
    if (args.contains("streams")) {
      if (!args["streams"].is_array()) {
        outcome.code = "skill_args.invalid";
        outcome.message = "argument 'streams' must be an array of stream names";
        return outcome;
      }
      streams.clear();
      for (const auto & name : args["streams"]) {
        if (!name.is_string()) {
          outcome.code = "skill_args.invalid";
          outcome.message = "argument 'streams' must be an array of stream names";
          return outcome;
        }
        streams.push_back(name.get<std::string>());
      }
    }
    for (const auto & stream : streams) {
      const auto reading = ports_->read_aux(stream);
      aux[stream] = {
        {"valid", reading.valid},
        {"frame_id", reading.frame_id},
        {"stamp_ns", reading.stamp_ns},
      };
    }
  }
  payload["aux"] = aux;

  outcome.success = true;
  outcome.payload = payload;
  return outcome;
}

SkillOutcome Executor::run_announce(
  const nlohmann::json & args, const SkillOrigin & origin)
{
  SkillOutcome outcome;
  outcome.hub_state = current_hub();

  if (!ports_) {
    outcome.code = "skill.no_ports";
    outcome.message = "this deployment has no communication channel";
    return outcome;
  }

  const auto topic = args.value("topic", std::string{"status"});
  std::string payload_json;
  if (args.contains("payload_json")) {
    if (!args["payload_json"].is_string()) {
      outcome.code = "skill_args.invalid";
      outcome.message = "argument 'payload_json' must be a JSON-encoded string";
      return outcome;
    }
    payload_json = args["payload_json"].get<std::string>();
  } else if (args.contains("payload")) {
    payload_json = args["payload"].dump();
  } else {
    payload_json = nlohmann::json::object().dump();
  }

  std::string code;
  std::string message;
  if (!ports_->announce(topic, payload_json, origin, code, message)) {
    outcome.code = code.empty() ? "skill.announce_failed" : code;
    outcome.message = message;
    return outcome;
  }

  outcome.success = true;
  outcome.payload = {
    {"topic", topic},
    {"bytes", static_cast<std::int64_t>(payload_json.size())},
  };
  return outcome;
}

}  // namespace chaos_skill
