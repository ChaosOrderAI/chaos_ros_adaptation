"""Tests for the LAN WebGL 3D Semantic Map & Live FAST-LIVO2 Visualizer HTTP server."""

import json
from pathlib import Path
import struct
import threading
from urllib.error import HTTPError
from urllib.request import Request, urlopen

import numpy as np

from go2_semantic_map.core.scene_graph import write_pcd_xyzrgb
from go2_semantic_map.web.demo_scene import generate_demo_scene
from go2_semantic_map.web.live_livo_bridge import LiveLivoAccumulator
from go2_semantic_map.web.server import MapStore, create_server


def test_web_server_api_endpoints(tmp_path: Path) -> None:
    maps_root = tmp_path / "maps"
    generate_demo_scene(maps_root / "demo_office")

    # Also test raw FAST-LIVO2 PCD discovery
    fake_livo_log = tmp_path / "livo_log"
    (fake_livo_log / "pcd").mkdir(parents=True)
    pts = np.random.default_rng(1).uniform(-2.0, 2.0, size=(300, 3))
    rgb = np.full((300, 3), 180, dtype=np.uint8)
    write_pcd_xyzrgb(fake_livo_log / "pcd" / "all_downsampled_points.pcd", pts, rgb)

    live = LiveLivoAccumulator(voxel_m=0.05, max_points=50_000)
    live.ros_connected = True

    store = MapStore(maps_root=maps_root, fast_livo_log_dir=fake_livo_log)
    server = create_server("127.0.0.1", 0, store, live=live)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()

    base = f"http://127.0.0.1:{port}"
    try:
        # 1. Static HTML & JS
        with urlopen(f"{base}/") as r:
            assert r.status == 200
            html = r.read().decode("utf-8")
            assert "FAST-LIVO2" in html

        with urlopen(f"{base}/static/app.js") as r:
            assert r.status == 200
            assert len(r.read()) > 1000

        # 2. Discover semantic maps + raw FAST-LIVO2 PCD
        with urlopen(f"{base}/api/maps") as r:
            data = json.loads(r.read().decode("utf-8"))
            ids = [m["id"] for m in data["maps"]]
            assert "demo_office" in ids
            assert "fast_livo2_latest_downsampled" in ids

        # 3. Raw FAST-LIVO2 PCD scene_graph + binary cloud
        with urlopen(f"{base}/api/maps/fast_livo2_latest_downsampled/cloud?kind=semantic") as r:
            blob = r.read()
            n = struct.unpack("<I", blob[:4])[0]
            assert n == 300

        # 4. Semantic map scene graph payload + binary clouds + query + crops + projections
        with urlopen(f"{base}/api/maps/demo_office/scene_graph") as r:
            sg = json.loads(r.read().decode("utf-8"))
            assert len(sg["objects"]) == 10
            assert len(sg["structures"]) == 2
            assert sg["_ui"]["has_semantic_cloud"] is True
            assert sg["_ui"]["has_background_cloud"] is True
            assert len(sg["_ui"]["projection_images"]) == 3

        for kind in ("semantic", "bg"):
            with urlopen(f"{base}/api/maps/demo_office/cloud?kind={kind}&max_points=50000") as r:
                blob = r.read()
                n = struct.unpack("<I", blob[:4])[0]
                assert n > 1000
                assert len(blob) == 4 + n * 12 + n * 3

        with urlopen(f"{base}/api/maps/demo_office/query?q=fire%20extinguisher") as r:
            qres = json.loads(r.read().decode("utf-8"))
            assert len(qres["results"]) >= 1
            assert qres["results"][0]["label"] == "fire extinguisher"

        with urlopen(f"{base}/api/maps/demo_office/crops/obj_0002.jpg") as r:
            assert r.status == 200
            assert len(r.read()) > 500

        with urlopen(f"{base}/api/maps/demo_office/projections/proj_0000.png") as r:
            assert r.status == 200
            assert len(r.read()) > 500

        # 5. Live FAST-LIVO2 incremental streaming API
        scan1 = np.random.default_rng(10).uniform(0.0, 2.0, size=(200, 3)).astype(np.float32)
        rgb1 = np.full((200, 3), 220, dtype=np.uint8)
        live.push_cloud(scan1, rgb1, is_rgb=True)
        live.push_odom((1.2, -0.5, 0.35), (1.0, 0.0, 0.0, 0.0))
        live.push_image(np.full((240, 320, 3), 100, dtype=np.uint8), "rgb_img")

        with urlopen(f"{base}/api/live/state") as r:
            st = json.loads(r.read().decode("utf-8"))
            assert st["ros_connected"] is True
            assert st["active"] is True
            assert st["auto_source"] == "rgb"
            assert st["rgb_points"] > 0
            assert st["has_image"] is True
            assert st["pose"]["x"] == 1.2

        # Full fetch (since=0) -> reset=1
        with urlopen(f"{base}/api/live/cloud?source=auto&since=0") as r:
            b1 = r.read()
            reset1, seq1, n1 = struct.unpack("<III", b1[:12])
            assert reset1 == 1 and seq1 == 1 and n1 > 0
            assert len(b1) == 12 + n1 * 12 + n1 * 3

        # Incremental fetch after second scan -> reset=0, only new chunk
        scan2 = np.random.default_rng(11).uniform(2.0, 4.0, size=(150, 3)).astype(np.float32)
        rgb2 = np.full((150, 3), 150, dtype=np.uint8)
        live.push_cloud(scan2, rgb2, is_rgb=True)
        with urlopen(f"{base}/api/live/cloud?source=auto&since={seq1}") as r:
            b2 = r.read()
            reset2, seq2, n2 = struct.unpack("<III", b2[:12])
            assert reset2 == 0 and seq2 == 2 and n2 > 0

        # Live camera image endpoint
        with urlopen(f"{base}/api/live/image.jpg") as r:
            assert r.status == 200
            assert len(r.read()) > 500

        # Clear live buffer
        req = Request(f"{base}/api/live/clear", method="POST")
        with urlopen(req) as r:
            assert json.loads(r.read().decode("utf-8"))["ok"] is True

        with urlopen(f"{base}/api/live/cloud?source=auto&since={seq2}") as r:
            b3 = r.read()
            reset3, _seq3, n3 = struct.unpack("<III", b3[:12])
            assert reset3 == 1 and n3 == 0

        # 6. Path traversal must be rejected
        try:
            urlopen(f"{base}/api/maps/demo_office/crops/..%2Fsemantic_map.json")
            raise AssertionError("Expected HTTPError for traversal attempt")
        except HTTPError as err:
            assert err.code == 404

        # 7. Invalid integer query parameters must return 400 instead of crashing
        for bad_url in (
            f"{base}/api/live/frame?since=abc",
            f"{base}/api/live/cloud?since=bad",
            f"{base}/api/maps/demo_office/cloud?max_points=xyz",
            f"{base}/api/maps/demo_office/query?q=chair&top_k=nan",
        ):
            try:
                urlopen(bad_url)
                raise AssertionError(f"Expected 400 HTTPError for {bad_url}")
            except HTTPError as err:
                assert err.code == 400
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2.0)
