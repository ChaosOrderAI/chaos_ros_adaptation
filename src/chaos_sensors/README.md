# chaos_sensors

The single sensor management package of the chaos platform.

It owns everything the platform itself maintains on the sensor side:

| executable | role |
|---|---|
| `mock_sensor` | Synthetic streams for `mode: mock` assets; never touches hardware |
| `sensor_monitor` | Per-asset stream health, diagnostics and `sensors/description` |
| `at600_split_node` | IRay AT600 dual-spectrum capture (raw V4L2, kernel timestamps) and left/right split |
| `thermal_fusion_node` | Fuses thermal and visible streams (`blend`, `detail`, `side_by_side`, `thermal_color`) with optional homography warp |
| `thermal_register_calib` | Estimates visible -> thermal SIFT+RANSAC homography and writes a ROS 2 parameter file |
| `thermal_cloud_node` | Time-aligns thermal frames with `/aft_mapped_to_init` + `/cloud_registered` and publishes 3D thermal point clouds (`/cloud_registered_thermal`) |
| `trigger_pair_node` | Pairs externally triggered camera frames with the sync board's trigger edges and republishes them stamped with the trigger time |
| `chaos_time_sync_node` | Sync board client: PTP-like clock exchange, trigger/IMU reports, `/board/*` topics and diagnostics |

## Layout

```
chaos_sensors/
├── include/chaos_sensors/     shared headers: health, sensor config, QoS, stamps
├── src/                       the executables above
├── config/                    per-node parameter defaults
├── launch/                    time_sync.launch.py, trigger_pair.launch.py, thermal_fusion.launch.py
├── docs/                      time_sync.md, trigger_pair.md (protocol, wiring, diagnostics)
└── catalog/                   one entry per supported sensor model (see catalog/sensors.yaml)

../vendor/                     third-party drivers, sibling of this package (see ../vendor/README.md)
```

## Maintenance rules

- **Our acquisition code lives here.** A new first-party sensor node is a new
  executable in this package, not a new top-level package.
- **Third-party drivers stay separate packages under `../vendor/`.** They keep
  their own `package.xml`, LICENSE and upstream history. They live outside any
  package directory so a plain recursive `colcon build` discovers them
  naturally — nesting them inside this package forced a second `--base-paths`
  hack and made standard builds silently skip the lidar driver.
  `../vendor/manifest.yaml` pins URL + commit + license + local patches.
- **Updates are manifest-driven.** `../vendor/scripts/update_vendor.py <name>`
  fetches the pinned revision, re-applies local patches, rebuilds that driver
  and runs its tests. `../vendor/scripts/check_vendor.py` verifies every
  vendored tree matches the manifest before a commit.
- **The catalog is the device table.** `catalog/sensors.yaml` names every
  supported model, its driver (ours or vendored/apt), the stream contract and
  the `time_sync` defaults. Adding a sensor is a catalog entry plus, when
  needed, one node.

## Documentation

- [docs/time_sync.md](docs/time_sync.md) — sync board protocol, wiring, diagnostics
- [docs/trigger_pair.md](docs/trigger_pair.md) — trigger pairing, Hikvision setup
- [../../docs/sensors.md](../../docs/sensors.md) — asset-side sensor contract (`time_sync`, `hosts.board`)
