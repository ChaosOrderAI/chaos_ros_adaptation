cmake_minimum_required(VERSION 3.5)
project(lingao_bringup)

# Default to C99
if(NOT CMAKE_C_STANDARD)
  set(CMAKE_C_STANDARD 99)
endif()

# Default to C++14
if(NOT CMAKE_CXX_STANDARD)
  set(CMAKE_CXX_STANDARD 14)
endif()

if(CMAKE_COMPILER_IS_GNUCXX OR CMAKE_CXX_COMPILER_ID MATCHES "Clang")
  add_compile_options(-Wall -Wextra -Wpedantic)
endif()

# find dependencies
find_package(ament_cmake REQUIRED)
find_package(rclcpp REQUIRED)
find_package(lingao_base REQUIRED)

# msgs interfaces
find_package(lingao_msgs REQUIRED)

install(DIRECTORY launch params
  DESTINATION share/${PROJECT_NAME})

install(PROGRAMS scripts/lingao_frontier_explorer.py
  DESTINATION lib/${PROJECT_NAME})

ament_package()
