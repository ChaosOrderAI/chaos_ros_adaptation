from glob import glob
from setuptools import find_packages, setup

package_name = 'go2_semantic_map'

setup(
    name=package_name,
    version='0.1.0',
    packages=find_packages(exclude=['test']),
    package_data={
        'go2_semantic_map': ['web/static/*'],
    },
    data_files=[
        ('share/ament_index/resource_index/packages', [f'resource/{package_name}']),
        (f'share/{package_name}', ['package.xml']),
        (f'share/{package_name}/config', glob('config/*.yaml')),
    ],
    install_requires=['setuptools'],
    extras_require={
        'offline': [
            'numpy>=1.26,<2.0',
            'scipy>=1.11',
            'pyyaml>=6.0',
            'pillow>=10.0',
            'rosbags>=0.10',
            'ultralytics>=8.3',
            'open-clip-torch>=2.29',
            'point-transformer-v3>=0.1.2',
        ],
        'dev': ['pytest>=7.4'],
    },
    zip_safe=True,
    maintainer='Chaos Robotics',
    maintainer_email='dev@chaos.local',
    description='Object-level 3D semantic mapping and scene graph engine for Go2 + FAST-LIVO2.',
    license='Apache-2.0',
    tests_require=['pytest'],
    entry_points={
        'console_scripts': [
            'verify_projection = go2_semantic_map.offline.verify_projection:main',
            'run_offline_semantic_map = go2_semantic_map.offline.run_offline_pipeline:main',
            'query_semantic_map = go2_semantic_map.offline.query_cli:main',
            'semantic_map_web = go2_semantic_map.web.server:main',
            'generate_demo_semantic_map = go2_semantic_map.web.demo_scene:main',
        ],
    },
)
