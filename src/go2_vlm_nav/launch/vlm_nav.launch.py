from pathlib import Path

from ament_index_python.packages import get_package_share_directory
from launch import LaunchDescription
from launch.actions import DeclareLaunchArgument
from launch.conditions import IfCondition
from launch.substitutions import LaunchConfiguration
from launch_ros.actions import Node
from launch_ros.parameter_descriptions import ParameterValue


def generate_launch_description():
    vlm_share = Path(get_package_share_directory('go2_vlm_nav'))
    skill_share = Path(get_package_share_directory('chaos_skill'))
    livo_share = Path(get_package_share_directory('fast_livo2'))

    vocab_json = (skill_share / 'config' / 'go2_vlm_vocabulary.json').read_text()
    prompt_path = str(vlm_share / 'config' / 'prompts' / 'system_gemma4_nav.txt')
    cam_yaml = str(livo_share / 'config' / 'camera_go2_front.yaml')
    livo_yaml = str(livo_share / 'config' / 'lingao_mid360.yaml')

    asset_id = LaunchConfiguration('asset_id')
    robot_ns = LaunchConfiguration('robot_ns')
    launch_skill_server = LaunchConfiguration('launch_skill_server')
    vlm_endpoint = LaunchConfiguration('vlm_endpoint')
    vlm_model = LaunchConfiguration('vlm_model')
    decision_rate_hz = LaunchConfiguration('decision_rate_hz')
    record_dataset = LaunchConfiguration('record_dataset_jsonl')
    dataset_output_dir = LaunchConfiguration('dataset_output_dir')
    initial_instruction = LaunchConfiguration('initial_instruction')
    planner_cmd_vel_topic = LaunchConfiguration('planner_cmd_vel_topic')
    publish_direct_goal = LaunchConfiguration('publish_direct_goal')

    skill_server = Node(
        package='chaos_skill',
        executable='chaos_skill_server',
        name='chaos_skill_server',
        namespace=robot_ns,
        output='screen',
        condition=IfCondition(launch_skill_server),
        parameters=[{
            'asset_id': asset_id,
            'namespace': robot_ns,
            'vocabulary_json': vocab_json,
            'initial_hub': 'idle',
            'navigation_frame': 'odom',
            'planner_goal_topic': '/goal_pose',
            'planner_cmd_vel_topic': planner_cmd_vel_topic,
            'planner_pose_topic': '/body_pose',
            'planner_cancel_topic': '/initial_path',
        }],
    )

    vlm_nav = Node(
        package='go2_vlm_nav',
        executable='vlm_navigator_node',
        name='vlm_navigator',
        output='screen',
        parameters=[
            str(vlm_share / 'config' / 'vlm_nav.yaml'),
            {
                'asset_id': asset_id,
                'camera_calib_yaml': cam_yaml,
                'livo_calib_yaml': livo_yaml,
                'system_prompt_file': prompt_path,
                'vlm_endpoint': vlm_endpoint,
                'vlm_model': vlm_model,
                'decision_rate_hz': ParameterValue(decision_rate_hz, value_type=float),
                'record_dataset_jsonl': ParameterValue(record_dataset, value_type=bool),
                'dataset_output_dir': dataset_output_dir,
                'initial_instruction': initial_instruction,
                'publish_direct_goal': ParameterValue(publish_direct_goal, value_type=bool),
            },
        ],
    )

    return LaunchDescription([
        DeclareLaunchArgument('asset_id', default_value='dog_001'),
        DeclareLaunchArgument('robot_ns', default_value='/robots/dog_001'),
        DeclareLaunchArgument('launch_skill_server', default_value='true'),
        DeclareLaunchArgument('vlm_endpoint', default_value='http://127.0.0.1:8081'),
        DeclareLaunchArgument('vlm_model', default_value='gemma-4-e4b'),
        DeclareLaunchArgument('decision_rate_hz', default_value='1.5'),
        DeclareLaunchArgument('record_dataset_jsonl', default_value='false'),
        DeclareLaunchArgument('dataset_output_dir', default_value='log/vlm_dataset'),
        DeclareLaunchArgument('initial_instruction', default_value=''),
        DeclareLaunchArgument('planner_cmd_vel_topic', default_value='/planner/cmd_vel'),
        DeclareLaunchArgument('publish_direct_goal', default_value='false'),
        skill_server,
        vlm_nav,
    ])
