cmake_minimum_required(VERSION 3.20)
project(go2_vlm_nav LANGUAGES CXX)

set(CMAKE_CXX_STANDARD 17)
set(CMAKE_CXX_STANDARD_REQUIRED ON)
set(CMAKE_POSITION_INDEPENDENT_CODE ON)

find_package(ament_cmake REQUIRED)
find_package(rclcpp REQUIRED)
find_package(std_msgs REQUIRED)
find_package(geometry_msgs REQUIRED)
find_package(nav_msgs REQUIRED)
find_package(sensor_msgs REQUIRED)
find_package(visualization_msgs REQUIRED)
find_package(tf2_ros REQUIRED)
find_package(cv_bridge REQUIRED)
find_package(OpenCV REQUIRED COMPONENTS core imgproc imgcodecs calib3d)
find_package(Eigen3 REQUIRED)
find_package(nlohmann_json REQUIRED)
find_package(yaml-cpp REQUIRED)
find_package(chaos_interfaces REQUIRED)
find_package(chaos_agent REQUIRED)
find_package(chaos_skill REQUIRED)
find_package(Threads REQUIRED)

add_library(go2_vlm_nav_core SHARED
  src/pose_sync_buffer.cpp
  src/safety_gate.cpp
  src/visual_grounding.cpp
  src/memory_summarizer.cpp
  src/dataset_recorder.cpp)
target_include_directories(go2_vlm_nav_core PUBLIC
  $<BUILD_INTERFACE:${CMAKE_CURRENT_SOURCE_DIR}/include>
  $<INSTALL_INTERFACE:include>
  ${OpenCV_INCLUDE_DIRS})
target_link_libraries(go2_vlm_nav_core PUBLIC
  Eigen3::Eigen
  nlohmann_json::nlohmann_json
  yaml-cpp
  ${OpenCV_LIBS}
  Threads::Threads)

add_library(go2_vlm_nav_ros SHARED
  src/vlm_navigator_node.cpp)
target_include_directories(go2_vlm_nav_ros PUBLIC
  $<BUILD_INTERFACE:${CMAKE_CURRENT_SOURCE_DIR}/include>
  $<INSTALL_INTERFACE:include>)
target_link_libraries(go2_vlm_nav_ros PUBLIC
  go2_vlm_nav_core
  chaos_agent::chaos_agent
  cv_bridge::cv_bridge
  rclcpp::rclcpp
  tf2_ros::tf2_ros
  chaos_interfaces::chaos_interfaces__rosidl_typesupport_cpp
  geometry_msgs::geometry_msgs__rosidl_typesupport_cpp
  nav_msgs::nav_msgs__rosidl_typesupport_cpp
  sensor_msgs::sensor_msgs__rosidl_typesupport_cpp
  std_msgs::std_msgs__rosidl_typesupport_cpp
  visualization_msgs::visualization_msgs__rosidl_typesupport_cpp)

add_executable(vlm_navigator_node src/vlm_navigator_main.cpp)
target_link_libraries(vlm_navigator_node PRIVATE
  go2_vlm_nav_ros
  rclcpp::rclcpp)

install(TARGETS go2_vlm_nav_core go2_vlm_nav_ros
  EXPORT export_go2_vlm_nav
  ARCHIVE DESTINATION lib
  LIBRARY DESTINATION lib
  RUNTIME DESTINATION bin)
install(TARGETS vlm_navigator_node DESTINATION lib/${PROJECT_NAME})
install(DIRECTORY include/ DESTINATION include)
install(DIRECTORY config launch DESTINATION share/${PROJECT_NAME})

if(BUILD_TESTING)
  find_package(ament_cmake_gtest REQUIRED)
  find_package(chaos_sdk REQUIRED)

  ament_add_gtest(test_pose_sync_and_gate test/test_pose_sync_and_gate.cpp)
  target_link_libraries(test_pose_sync_and_gate go2_vlm_nav_core)
  target_compile_definitions(test_pose_sync_and_gate PRIVATE
    REPO_SOURCE_DIR="${CMAKE_CURRENT_SOURCE_DIR}/../..")

  ament_add_gtest(test_vlm_e2e_closed_loop test/test_vlm_e2e_closed_loop.cpp)
  target_link_libraries(test_vlm_e2e_closed_loop
    go2_vlm_nav_ros
    chaos_skill::chaos_skill
    chaos_sdk::chaos_sdk)
  set_tests_properties(test_vlm_e2e_closed_loop PROPERTIES
    TIMEOUT 90
    ENVIRONMENT "ROS_DOMAIN_ID=191")
endif()

ament_export_targets(export_go2_vlm_nav HAS_LIBRARY_TARGET)
ament_export_dependencies(
  rclcpp std_msgs geometry_msgs nav_msgs sensor_msgs visualization_msgs
  tf2_ros cv_bridge Eigen3 nlohmann_json chaos_interfaces chaos_agent chaos_skill)

ament_package()
