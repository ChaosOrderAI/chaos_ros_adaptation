"""LAN-accessible HTTP server for the WebGL 3D Semantic Map & Live FAST-LIVO2 Visualizer.

Uses Python standard library ThreadingHTTPServer (zero external web dependencies, works offline on robot LAN).

Usage:
  .venv-semantic/bin/python -m go2_semantic_map.web.server \
      --maps-root maps/semantic --host 0.0.0.0 --port 8080
"""

from __future__ import annotations

import argparse
from datetime import datetime
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import mimetypes
from pathlib import Path
import socket
import struct
import subprocess
import threading
from typing import Any
from urllib.parse import parse_qs, unquote, urlparse

import numpy as np
import yaml

from ..core.online_worker import OnlinePanopticConfig, OnlinePanopticWorker
from ..core.panoptic_map import PanopticMapConfig, semantic_rgb
from ..core.query import SemanticQueryEngine
from ..core.scene_graph import SemanticSceneGraph, label_to_rgb
from .live_livo_bridge import LiveLivoAccumulator, Ros2LiveLivoBridge
from .urdf_api import DEFAULT_MOUNTS, get_urdf_model_payload, update_lingao_mounts


STATIC_DIR = Path(__file__).resolve().parent / "static"


def _read_pcd_xyzrgb(path: Path, max_points: int = 1_200_000) -> tuple[np.ndarray, np.ndarray]:
    """Read binary or ASCII PCD and return (Nx3 float32 XYZ, Nx3 uint8 RGB)."""
    with path.open("rb") as f:
        header: dict[str, list[str]] = {}
        while True:
            raw = f.readline()
            if not raw:
                raise ValueError(f"Missing DATA line in PCD: {path}")
            line = raw.decode("ascii", errors="replace").strip()
            if not line or line.startswith("#"):
                continue
            parts = line.split()
            key = parts[0].upper()
            header[key] = parts[1:]
            if key == "DATA":
                break
        data_offset = f.tell()

        fields = header["FIELDS"]
        sizes = [int(s) for s in header["SIZE"]]
        types = header["TYPE"]
        counts = [int(c) for c in header.get("COUNT", ["1"] * len(fields))]
        n_points = int(header["POINTS"][0])
        mode = header["DATA"][0].lower()

        if n_points == 0:
            return np.empty((0, 3), dtype=np.float32), np.empty((0, 3), dtype=np.uint8)

        if mode == "binary":
            type_map = {
                ("F", 4): np.float32,
                ("F", 8): np.float64,
                ("I", 1): np.int8,
                ("I", 2): np.int16,
                ("I", 4): np.int32,
                ("U", 1): np.uint8,
                ("U", 2): np.uint16,
                ("U", 4): np.uint32,
            }
            dt_fields = []
            for name, sz, tp, cnt in zip(fields, sizes, types, counts):
                np_tp = type_map[(tp.upper(), sz)]
                dt_fields.append((name, np_tp) if cnt == 1 else (name, np_tp, (cnt,)))
            dtype = np.dtype(dt_fields)
            f.seek(data_offset)
            arr = np.frombuffer(f.read(n_points * dtype.itemsize), dtype=dtype, count=n_points)
            pts = np.column_stack([arr["x"], arr["y"], arr["z"]]).astype(np.float32)

            if "rgb" in fields:
                rgb_field = arr["rgb"]
                packed = rgb_field.view(np.uint32) if rgb_field.dtype == np.float32 else rgb_field.astype(np.uint32)
                r = ((packed >> 16) & 0xFF).astype(np.uint8)
                g = ((packed >> 8) & 0xFF).astype(np.uint8)
                b = (packed & 0xFF).astype(np.uint8)
                rgb = np.column_stack([r, g, b])
            elif "rgba" in fields:
                rgba_field = arr["rgba"]
                packed = rgba_field.view(np.uint32) if rgba_field.dtype == np.float32 else rgba_field.astype(np.uint32)
                r = ((packed >> 16) & 0xFF).astype(np.uint8)
                g = ((packed >> 8) & 0xFF).astype(np.uint8)
                b = (packed & 0xFF).astype(np.uint8)
                rgb = np.column_stack([r, g, b])
            elif "intensity" in fields:
                inten = arr["intensity"].astype(np.float32)
                lo, hi = float(np.percentile(inten, 2)), float(np.percentile(inten, 98))
                norm = np.clip((inten - lo) / max(hi - lo, 1e-3), 0.0, 1.0)
                val = (70 + norm * 165).astype(np.uint8)
                rgb = np.column_stack([val, val, np.minimum(255, val + 15)])
            else:
                z = pts[:, 2]
                lo, hi = float(np.percentile(z, 2)), float(np.percentile(z, 98))
                norm = np.clip((z - lo) / max(hi - lo, 1e-3), 0.0, 1.0)
                val = (75 + norm * 140).astype(np.uint8)
                rgb = np.column_stack([val, val, np.minimum(255, val + 12)])
        elif mode == "ascii":
            ix, iy, iz = fields.index("x"), fields.index("y"), fields.index("z")
            pts_list = []
            for raw in f:
                vals = raw.decode("ascii", errors="replace").split()
                if len(vals) > max(ix, iy, iz):
                    pts_list.append((float(vals[ix]), float(vals[iy]), float(vals[iz])))
            pts = np.asarray(pts_list, dtype=np.float32)
            rgb = np.full((pts.shape[0], 3), 130, dtype=np.uint8)
        else:
            raise ValueError(f"Unsupported PCD DATA mode: {mode}")

    finite = np.all(np.isfinite(pts), axis=1)
    pts = pts[finite]
    rgb = rgb[finite]

    if max_points > 0 and pts.shape[0] > max_points:
        idx = np.linspace(0, pts.shape[0] - 1, max_points, dtype=np.int64)
        pts = pts[idx]
        rgb = rgb[idx]
    return np.ascontiguousarray(pts, dtype=np.float32), np.ascontiguousarray(rgb, dtype=np.uint8)


def _pack_cloud_binary(pts: np.ndarray, rgb: np.ndarray) -> bytes:
    """Pack point cloud as [uint32 N][float32 N*3 XYZ][uint8 N*3 RGB] little-endian."""
    n = int(pts.shape[0])
    return struct.pack("<I", n) + pts.astype("<f4", copy=False).tobytes() + rgb.astype(np.uint8, copy=False).tobytes()


class MapStore:
    """Thread-safe registry of semantic map sessions + raw FAST-LIVO2 PCDs + cached binary clouds."""

    def __init__(
        self,
        maps_root: Path | None = None,
        single_map_dir: Path | None = None,
        bg_pcd_override: Path | None = None,
        proj_dir_override: Path | None = None,
        fast_livo_log_dir: Path | None = None,
        use_clip: bool = False,
        clip_model: str = "MobileCLIP-S2",
        clip_pretrained: str = "datacompdr",
    ) -> None:
        self.maps_root = maps_root
        self.single_map_dir = single_map_dir
        self.bg_pcd_override = bg_pcd_override
        self.proj_dir_override = proj_dir_override
        self.fast_livo_log_dir = (
            fast_livo_log_dir if fast_livo_log_dir is not None else (Path.home() / ".ros" / "fast_livo2" / "Log")
        )
        self.use_clip = use_clip
        self.clip_model = clip_model
        self.clip_pretrained = clip_pretrained

        self._lock = threading.Lock()
        self._text_encoder = None
        self._cloud_cache: dict[tuple[str, float, str, int], bytes] = {}

    def _discover_raw_livo_pcds(self) -> dict[str, Path]:
        raw: dict[str, Path] = {}
        pcd_dir = self.fast_livo_log_dir / "pcd"
        if pcd_dir.exists():
            for fname, map_id in (
                ("hybrid_dense_map.pcd", "fast_livo2_hybrid_360_rgb"),
                ("all_downsampled_points.pcd", "fast_livo2_latest_downsampled"),
                ("all_raw_points.pcd", "fast_livo2_latest_raw"),
            ):
                p = pcd_dir / fname
                if p.is_file() and p.stat().st_size > 128:
                    raw[map_id] = p
        return raw

    def discover_maps(self) -> dict[str, Path]:
        found: dict[str, Path] = {}
        if self.single_map_dir and (self.single_map_dir / "semantic_map.json").exists():
            found[self.single_map_dir.name] = self.single_map_dir
        if self.maps_root and self.maps_root.exists():
            if (self.maps_root / "semantic_map.json").exists():
                found[self.maps_root.name] = self.maps_root
            for child in sorted(self.maps_root.iterdir()):
                if child.is_dir() and (child / "semantic_map.json").exists():
                    found[child.name] = child
        return found

    def get_map_dir(self, map_id: str) -> Path | None:
        return self.discover_maps().get(map_id)

    def get_raw_pcd(self, map_id: str) -> Path | None:
        return self._discover_raw_livo_pcds().get(map_id)

    def _get_text_encoder(self):
        if not self.use_clip:
            return None
        with self._lock:
            if self._text_encoder is None:
                from ..perception.yoloe_torch import OpenClipEmbedder

                embedder = OpenClipEmbedder(model_name=self.clip_model, pretrained=self.clip_pretrained)
                self._text_encoder = embedder.encode_text
            return self._text_encoder

    def _resolve_bg_pcd(self, map_dir: Path) -> Path | None:
        if self.bg_pcd_override and self.bg_pcd_override.exists():
            return self.bg_pcd_override
        for name in ("hybrid_dense_map.pcd", "raw_rgb.pcd", "all_raw_points.pcd", "background.pcd", "all_downsampled_points.pcd"):
            cand = map_dir / name
            if cand.exists():
                return cand
        return None

    def _resolve_proj_dir(self, map_dir: Path) -> Path | None:
        if self.proj_dir_override and self.proj_dir_override.exists():
            return self.proj_dir_override
        cand = map_dir / "proj_verify"
        return cand if cand.exists() else None

    def list_all_sessions(self) -> list[dict[str, Any]]:
        sem_items: list[tuple[float, dict[str, Any]]] = []
        for mid, mdir in self.discover_maps().items():
            sg_file = mdir / "semantic_map.json"
            meta: dict[str, Any] = {}
            mtime = sg_file.stat().st_mtime if sg_file.exists() else 0.0
            try:
                raw = json.loads(sg_file.read_text(encoding="utf-8"))
                mode = raw.get("source", {}).get("mode", "")
                meta = {
                    "objects": len(raw.get("objects", [])),
                    "structures": len(raw.get("structures", [])),
                    "edges": len(raw.get("edges", [])),
                    "created_at": raw.get("created_at", ""),
                    "mode": mode,
                }
                # Rank real scenes above synthetic demo scenes
                if mode == "demo":
                    mtime *= 0.5
            except Exception:
                pass
            sem_items.append((mtime, {"id": mid, **meta}))

        # Newest real semantic map first!
        sem_items.sort(key=lambda x: x[0], reverse=True)
        items = [x[1] for x in sem_items]

        # Raw FAST-LIVO2 saved PCDs listed after semantic maps
        for mid, pcd_path in self._discover_raw_livo_pcds().items():
            items.append(
                {
                    "id": mid,
                    "objects": 0,
                    "structures": 0,
                    "edges": 0,
                    "created_at": "",
                    "mode": "fast_livo2_pcd",
                    "size_mb": round(pcd_path.stat().st_size / (1024 * 1024), 2),
                }
            )
        return items

    def load_scene_graph_payload(self, map_id: str) -> dict[str, Any] | None:
        raw_pcd = self.get_raw_pcd(map_id)
        if raw_pcd is not None:
            return {
                "schema_version": "1.0",
                "frame_id": "odom",
                "created_at": "",
                "source": {"slam": "fast_livo2", "mode": "fast_livo2_pcd", "pcd": str(raw_pcd)},
                "objects": [],
                "structures": [],
                "regions": [],
                "edges": [],
                "_ui": {
                    "map_id": map_id,
                    "has_semantic_cloud": True,
                    "has_background_cloud": False,
                    "has_clip_query": False,
                    "label_colors": {},
                    "projection_images": [],
                },
            }

        mdir = self.get_map_dir(map_id)
        if mdir is None:
            return None
        sg = SemanticSceneGraph.load(mdir)
        payload = sg.to_dict()

        colors: dict[str, list[int]] = {}
        for o in payload.get("objects", []):
            colors[o["label"]] = list(semantic_rgb(o["label"]))
        for s in payload.get("structures", []):
            colors[s["label"]] = list(semantic_rgb(s["label"]))

        proj_dir = self._resolve_proj_dir(mdir)
        proj_files = sorted(p.name for p in proj_dir.glob("*.png")) if proj_dir else []
        mode_str = str(payload.get("source", {}).get("mode", ""))
        payload["_ui"] = {
            "map_id": map_id,
            "has_semantic_cloud": (mdir / "semantic_cloud.pcd").exists(),
            "has_panoptic_cloud": (mdir / "panoptic_cloud.pcd").exists(),
            "is_dense_3d": mode_str.endswith("3d_panoptic"),
            "has_background_cloud": self._resolve_bg_pcd(mdir) is not None,
            "has_clip_query": self.use_clip,
            "label_colors": colors,
            "projection_images": proj_files,
        }
        return payload

    def load_cloud_binary(self, map_id: str, kind: str, max_points: int = 1_200_000) -> bytes | None:
        raw_pcd = self.get_raw_pcd(map_id)
        if raw_pcd is not None:
            if kind != "semantic":
                return _pack_cloud_binary(np.empty((0, 3), dtype=np.float32), np.empty((0, 3), dtype=np.uint8))
            pcd = raw_pcd
        else:
            mdir = self.get_map_dir(map_id)
            if mdir is None:
                return None
            if kind == "panoptic":
                cand = mdir / "panoptic_cloud.pcd"
                pcd = cand if cand.exists() else (mdir / "semantic_cloud.pcd")
            elif kind == "semantic":
                pcd = mdir / "semantic_cloud.pcd"
            else:
                pcd = self._resolve_bg_pcd(mdir)

        if pcd is None or not pcd.exists():
            return _pack_cloud_binary(np.empty((0, 3), dtype=np.float32), np.empty((0, 3), dtype=np.uint8))

        mtime = pcd.stat().st_mtime
        cache_key = (str(pcd.resolve()), mtime, kind, max_points)
        with self._lock:
            cached = self._cloud_cache.get(cache_key)
        if cached is not None:
            return cached

        pts, rgb = _read_pcd_xyzrgb(pcd, max_points=max_points)
        blob = _pack_cloud_binary(pts, rgb)
        with self._lock:
            if len(self._cloud_cache) >= 3:
                oldest_key = next(iter(self._cloud_cache))
                self._cloud_cache.pop(oldest_key, None)
            self._cloud_cache[cache_key] = blob
        return blob

    def query(self, map_id: str, text: str, top_k: int = 8) -> list[dict[str, Any]] | None:
        if self.get_raw_pcd(map_id) is not None:
            return []
        mdir = self.get_map_dir(map_id)
        if mdir is None:
            return None
        sg = SemanticSceneGraph.load(mdir)
        engine = SemanticQueryEngine(sg, text_encoder=self._get_text_encoder())
        results = engine.query(text, top_k=top_k)
        return [r.__dict__ for r in results]


def _safe_child(base: Path, filename: str) -> Path | None:
    if not filename or "/" in filename or "\\" in filename or ".." in filename:
        return None
    target = (base / filename).resolve()
    try:
        target.relative_to(base.resolve())
    except ValueError:
        return None
    return target if target.is_file() else None


def _parse_int_arg(
    qs: dict[str, list[str]],
    key: str,
    default: int,
    min_val: int | None = None,
    max_val: int | None = None,
) -> int:
    raw = qs.get(key, [str(default)])[0]
    val = int(raw)
    if min_val is not None and val < min_val:
        val = min_val
    if max_val is not None and val > max_val:
        val = max_val
    return val


def make_handler(store: MapStore, live: LiveLivoAccumulator | None = None):
    class SemanticWebHandler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            pass

        def _send_bytes(self, body: bytes, content_type: str, status: int = HTTPStatus.OK) -> None:
            try:
                self.send_response(status)
                self.send_header("Content-Type", content_type)
                self.send_header("Content-Length", str(len(body)))
                self.send_header("Cache-Control", "no-cache")
                self.end_headers()
                self.wfile.write(body)
            except (BrokenPipeError, ConnectionResetError):
                # Browser aborted stale poll/image request; ignore quietly.
                pass

        def _send_json(self, obj: Any, status: int = HTTPStatus.OK) -> None:
            body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
            self._send_bytes(body, "application/json; charset=utf-8", status=status)

        def do_POST(self) -> None:  # noqa: N802
            parsed = urlparse(self.path)
            path = unquote(parsed.path)
            if path == "/api/live/clear":
                if live is not None:
                    live.clear()
                self._send_json({"ok": True})
                return
            if path == "/api/live/save_pcd":
                n_saved = 0
                if live is not None:
                    out_p = store.fast_livo_log_dir / "pcd" / "hybrid_dense_map.pcd"
                    n_saved = live.save_hybrid_pcd(out_p)
                self._send_json({"ok": True, "points": n_saved})
                return
            if path == "/api/live/save_semantic":
                if live is None or live.online_worker is None:
                    self._send_json({"ok": False, "error": "在线 3D 分割未启用"}, status=HTTPStatus.BAD_REQUEST)
                    return
                content_len = int(self.headers.get("Content-Length", "0") or "0")
                req_data: dict[str, Any] = {}
                if content_len > 0:
                    try:
                        req_data = json.loads(self.rfile.read(content_len).decode("utf-8"))
                    except Exception:
                        req_data = {}
                raw_name = str(req_data.get("name", "")).strip()
                safe_name = "".join(c for c in raw_name if c.isalnum() or c in ("_", "-"))
                if not safe_name:
                    safe_name = f"live_online_{datetime.now().strftime('%H%M%S')}"
                root_dir = store.maps_root if store.maps_root is not None else Path("maps/semantic")
                res = live.online_worker.export_semantic_map(root_dir / safe_name)
                self._send_json(res, status=HTTPStatus.OK if res.get("ok") else HTTPStatus.BAD_REQUEST)
                return
            if path == "/api/live/goal":
                if live is None:
                    self._send_json({"ok": False, "error": "ROS bridge inactive"}, status=HTTPStatus.BAD_REQUEST)
                    return
                content_len = int(self.headers.get("Content-Length", "0") or "0")
                try:
                    req = json.loads(self.rfile.read(content_len).decode("utf-8")) if content_len > 0 else {}
                    gx = float(req.get("x", 0.0))
                    gy = float(req.get("y", 0.0))
                    gz = float(req.get("z", 0.0))
                    gframe = str(req.get("frame_id", "map"))
                except Exception as exc:
                    self._send_json({"ok": False, "error": str(exc)}, status=HTTPStatus.BAD_REQUEST)
                    return
                live.enqueue_goal(gx, gy, gz, gframe)
                self._send_json({"ok": True, "goal": [gx, gy, gz], "frame_id": gframe})
                return
            if path == "/api/live/cmd_vel":
                if live is None:
                    self._send_json({"ok": False, "error": "ROS bridge inactive"}, status=HTTPStatus.BAD_REQUEST)
                    return
                content_len = int(self.headers.get("Content-Length", "0") or "0")
                try:
                    req = json.loads(self.rfile.read(content_len).decode("utf-8")) if content_len > 0 else {}
                    vx = float(req.get("linear_x", 0.0))
                    vy = float(req.get("linear_y", 0.0))
                    wz = float(req.get("angular_z", 0.0))
                except Exception as exc:
                    self._send_json({"ok": False, "error": str(exc)}, status=HTTPStatus.BAD_REQUEST)
                    return
                vx, vy, wz = live.set_drive(vx, vy, wz)
                self._send_json({"ok": True, "linear_x": vx, "linear_y": vy, "angular_z": wz,
                                 "ttl_s": live.DRIVE_TTL_S})
                return
            if path == "/api/vlm/instruction":
                if live is None:
                    self._send_json({"ok": False, "error": "ROS bridge inactive"}, status=HTTPStatus.BAD_REQUEST)
                    return
                content_len = int(self.headers.get("Content-Length", "0") or "0")
                try:
                    req = json.loads(self.rfile.read(content_len).decode("utf-8")) if content_len > 0 else {}
                    instr = str(req.get("instruction", "")).strip()
                except Exception as exc:
                    self._send_json({"ok": False, "error": str(exc)}, status=HTTPStatus.BAD_REQUEST)
                    return
                if not instr:
                    self._send_json({"ok": False, "error": "empty instruction"}, status=HTTPStatus.BAD_REQUEST)
                    return
                live.enqueue_vlm_instruction(instr)
                self._send_json({"ok": True, "instruction": instr})
                return
            if path == "/api/urdf/update":
                content_len = int(self.headers.get("Content-Length", "0") or "0")
                try:
                    req = json.loads(self.rfile.read(content_len).decode("utf-8")) if content_len > 0 else {}
                    res = update_lingao_mounts(req, live=live)
                    self._send_json(res)
                except Exception as exc:
                    self._send_json({"ok": False, "error": str(exc)}, status=HTTPStatus.BAD_REQUEST)
                return
            if path == "/api/urdf/reset":
                try:
                    res = update_lingao_mounts({**DEFAULT_MOUNTS, "save": True, "republish": True}, live=live)
                    self._send_json(res)
                except Exception as exc:
                    self._send_json({"ok": False, "error": str(exc)}, status=HTTPStatus.BAD_REQUEST)
                return
            self._send_json({"error": "not found"}, status=HTTPStatus.NOT_FOUND)

        def do_GET(self) -> None:  # noqa: N802
            parsed = urlparse(self.path)
            path = unquote(parsed.path)
            qs = parse_qs(parsed.query)

            # Static UI routes
            if path in ("/", "/index.html"):
                self._serve_static("index.html")
                return
            if path.startswith("/static/"):
                self._serve_static(path[len("/static/"):])
                return

            # Live FAST-LIVO2 endpoints
            if path == "/api/live/frame":
                if live is None:
                    empty_st = b'{"ros_connected":false,"active":false}'
                    pad = (4 - (len(empty_st) % 4)) % 4
                    empty_st += b" " * pad
                    self._send_bytes(struct.pack("<IIII", len(empty_st), 1, 0, 0) + empty_st, "application/octet-stream")
                else:
                    source = qs.get("source", ["auto"])[0]
                    try:
                        since = _parse_int_arg(qs, "since", 0, min_val=0)
                    except ValueError:
                        self._send_json({"error": "invalid 'since' parameter"}, status=HTTPStatus.BAD_REQUEST)
                        return
                    self._send_bytes(live.get_frame_binary(source=source, since_seq=since), "application/octet-stream")
                return

            if path == "/api/live/state":
                if live is None:
                    self._send_json({"ros_connected": False, "active": False})
                else:
                    self._send_json(live.get_state())
                return

            if path == "/api/live/cloud":
                if live is None:
                    self._send_bytes(struct.pack("<III", 1, 0, 0), "application/octet-stream")
                else:
                    source = qs.get("source", ["auto"])[0]
                    try:
                        since = _parse_int_arg(qs, "since", 0, min_val=0)
                    except ValueError:
                        self._send_json({"error": "invalid 'since' parameter"}, status=HTTPStatus.BAD_REQUEST)
                        return
                    blob = live.get_cloud_binary(source=source, since_seq=since)
                    self._send_bytes(blob, "application/octet-stream")
                return

            if path == "/api/live/image.jpg":
                jpg = live.get_image_jpeg() if live is not None else None
                if jpg is None:
                    self._send_json({"error": "no live image yet"}, status=HTTPStatus.NOT_FOUND)
                else:
                    self._send_bytes(jpg, "image/jpeg")
                return

            if path == "/api/vlm/grounded.jpg":
                jpg = live.get_vlm_grounded_jpeg() if live is not None else None
                if jpg is None:
                    self._send_json({"error": "no grounded VLM image yet"}, status=HTTPStatus.NOT_FOUND)
                else:
                    self._send_bytes(jpg, "image/jpeg")
                return

            if path == "/api/urdf/model":
                try:
                    self._send_json(get_urdf_model_payload())
                except Exception as exc:
                    self._send_json({"error": str(exc)}, status=HTTPStatus.INTERNAL_SERVER_ERROR)
                return

            # Offline / saved map API routes
            if path == "/api/maps":
                self._send_json(
                    {
                        "maps": store.list_all_sessions(),
                        "clip_enabled": store.use_clip,
                        "live_ros_enabled": live is not None and live.ros_connected,
                    }
                )
                return

            if path.startswith("/api/maps/"):
                parts = path[len("/api/maps/"):].split("/")
                if len(parts) < 2:
                    self._send_json({"error": "invalid map route"}, status=HTTPStatus.BAD_REQUEST)
                    return
                map_id = parts[0]
                action = parts[1]

                if action == "scene_graph":
                    data = store.load_scene_graph_payload(map_id)
                    if data is None:
                        self._send_json({"error": f"map '{map_id}' not found"}, status=HTTPStatus.NOT_FOUND)
                    else:
                        self._send_json(data)
                    return

                if action == "cloud":
                    kind = qs.get("kind", ["semantic"])[0]
                    try:
                        max_pts = _parse_int_arg(qs, "max_points", 1200000, min_val=0, max_val=10000000)
                    except ValueError:
                        self._send_json({"error": "invalid 'max_points' parameter"}, status=HTTPStatus.BAD_REQUEST)
                        return
                    blob = store.load_cloud_binary(map_id, kind=kind, max_points=max_pts)
                    if blob is None:
                        self._send_json({"error": f"map '{map_id}' not found"}, status=HTTPStatus.NOT_FOUND)
                    else:
                        self._send_bytes(blob, "application/octet-stream")
                    return

                if action == "query":
                    q = qs.get("q", [""])[0]
                    try:
                        top_k = _parse_int_arg(qs, "top_k", 8, min_val=1, max_val=100)
                    except ValueError:
                        self._send_json({"error": "invalid 'top_k' parameter"}, status=HTTPStatus.BAD_REQUEST)
                        return
                    res = store.query(map_id, q, top_k=top_k)
                    if res is None:
                        self._send_json({"error": f"map '{map_id}' not found"}, status=HTTPStatus.NOT_FOUND)
                    else:
                        self._send_json({"query": q, "results": res})
                    return

                if action == "crops" and len(parts) == 3:
                    mdir = store.get_map_dir(map_id)
                    if mdir is None:
                        self._send_json({"error": "not found"}, status=HTTPStatus.NOT_FOUND)
                        return
                    target = _safe_child(mdir / "crops", parts[2])
                    if target is None:
                        self._send_json({"error": "crop not found"}, status=HTTPStatus.NOT_FOUND)
                        return
                    ctype = mimetypes.guess_type(target.name)[0] or "image/jpeg"
                    self._send_bytes(target.read_bytes(), ctype)
                    return

                if action == "projections" and len(parts) == 3:
                    mdir = store.get_map_dir(map_id)
                    if mdir is None:
                        self._send_json({"error": "not found"}, status=HTTPStatus.NOT_FOUND)
                        return
                    pdir = store._resolve_proj_dir(mdir)
                    if pdir is None:
                        self._send_json({"error": "no projection dir"}, status=HTTPStatus.NOT_FOUND)
                        return
                    target = _safe_child(pdir, parts[2])
                    if target is None:
                        self._send_json({"error": "projection not found"}, status=HTTPStatus.NOT_FOUND)
                        return
                    ctype = mimetypes.guess_type(target.name)[0] or "image/png"
                    self._send_bytes(target.read_bytes(), ctype)
                    return

            self._send_json({"error": "not found"}, status=HTTPStatus.NOT_FOUND)

        def _serve_static(self, filename: str) -> None:
            target = _safe_child(STATIC_DIR, filename)
            if target is None:
                self._send_json({"error": "static file not found"}, status=HTTPStatus.NOT_FOUND)
                return
            ctype = mimetypes.guess_type(target.name)[0] or "application/octet-stream"
            if ctype.startswith("text/") or ctype.endswith("javascript"):
                ctype += "; charset=utf-8"
            self._send_bytes(target.read_bytes(), ctype)

    return SemanticWebHandler


def _get_lan_ips() -> list[str]:
    ips: list[str] = []
    try:
        out = subprocess.check_output(["ip", "-4", "-o", "addr", "show"], text=True)
        for line in out.splitlines():
            parts = line.split()
            if len(parts) >= 4:
                ip = parts[3].split("/")[0]
                if not ip.startswith("127.") and not ip.startswith("172.17.") and not ip.startswith("198.18."):
                    ips.append(ip)
    except Exception:
        try:
            ips.append(socket.gethostbyname(socket.gethostname()))
        except Exception:
            pass
    return ips


def create_server(
    host: str,
    port: int,
    store: MapStore,
    live: LiveLivoAccumulator | None = None,
) -> ThreadingHTTPServer:
    ThreadingHTTPServer.allow_reuse_address = True
    return ThreadingHTTPServer((host, port), make_handler(store, live=live))


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="LAN WebGL 3D Semantic Map & Live FAST-LIVO2 Visualizer server.")
    parser.add_argument("--maps-root", default="maps/semantic", help="Parent directory of semantic map sessions.")
    parser.add_argument("--map-dir", default=None, help="Specific semantic map directory to serve.")
    parser.add_argument("--bg-pcd", default=None, help="Optional background global PCD (e.g. FAST-LIVO2 map).")
    parser.add_argument("--proj-dir", default=None, help="Optional Phase 0 projection verification PNG directory.")
    parser.add_argument("--host", default="0.0.0.0")
    parser.add_argument("--port", type=int, default=8080)
    parser.add_argument("--config", default="src/go2_semantic_map/config/semantic_map.yaml")
    parser.add_argument("--no-ros", action="store_true", help="Disable live ROS 2 FAST-LIVO2 subscriber.")
    parser.add_argument("--no-online-3d", action="store_true", help="Disable online real-time 3D semantic worker.")
    parser.add_argument("--online-preset", default=None, help="Override 3D preset for online mode (e.g. ptv3_scannet200).")
    parser.add_argument("--live-voxel", type=float, default=0.03, help="Voxel size (m) for live global map.")
    parser.add_argument("--live-max-points", type=int, default=1200000, help="Max live unique voxels kept in RAM.")
    parser.add_argument("--use-clip", action="store_true", help="Enable MobileCLIP text-embedding query API.")
    parser.add_argument("--clip-model", default="MobileCLIP-S2")
    parser.add_argument("--clip-pretrained", default="datacompdr")
    args = parser.parse_args(argv)

    cfg_data: dict[str, Any] = {}
    cfg_file = Path(args.config)
    if cfg_file.is_file():
        with cfg_file.open("r", encoding="utf-8") as f:
            cfg_data = yaml.safe_load(f) or {}

    maps_root_path = Path(args.maps_root) if args.maps_root else None
    store = MapStore(
        maps_root=maps_root_path,
        single_map_dir=Path(args.map_dir) if args.map_dir else None,
        bg_pcd_override=Path(args.bg_pcd) if args.bg_pcd else None,
        proj_dir_override=Path(args.proj_dir) if args.proj_dir else None,
        use_clip=args.use_clip,
        clip_model=args.clip_model,
        clip_pretrained=args.clip_pretrained,
    )

    p3d_cfg = cfg_data.get("perception_3d", {})
    pan_cfg_raw = cfg_data.get("panoptic", {})
    online_enabled = (not args.no_online_3d) and bool(p3d_cfg.get("online_enabled", True))
    live_acc = LiveLivoAccumulator(
        voxel_m=args.live_voxel,
        max_points=args.live_max_points,
        enable_online_streams=online_enabled,
    )
    if online_enabled:
        online_cfg = OnlinePanopticConfig(
            enabled=True,
            preset=str(args.online_preset or p3d_cfg.get("online_preset", "ptv3_scannet200")),
            submap_half_xy_m=float(p3d_cfg.get("online_submap_half_xy_m", 4.5)),
            submap_z_min_m=float(p3d_cfg.get("online_submap_z_min_m", -2.2)),
            submap_z_max_m=float(p3d_cfg.get("online_submap_z_max_m", 2.8)),
            min_interval_s=float(p3d_cfg.get("online_min_interval_s", 0.35)),
            panoptic_every_n=int(p3d_cfg.get("online_panoptic_every_n", 3)),
        )
        pan_cfg = PanopticMapConfig(
            voxel_size_m=float(pan_cfg_raw.get("voxel_size_m", args.live_voxel)),
            smooth_knn=5,
            thing_dbscan_eps_m=float(pan_cfg_raw.get("thing_dbscan_eps_m", 0.14)),
            thing_min_samples=int(pan_cfg_raw.get("thing_min_samples", 8)),
            thing_min_points=int(pan_cfg_raw.get("thing_min_points", 24)),
            thing_min_conf=float(pan_cfg_raw.get("thing_min_conf", 0.22)),
            feat_sim_thresh=float(pan_cfg_raw.get("feat_sim_thresh", 0.52)),
            ema_alpha=float(pan_cfg_raw.get("ema_alpha", 0.45)),
            max_voxels=int(pan_cfg_raw.get("online_max_voxels", 450_000)),
        )
        live_acc.online_worker = OnlinePanopticWorker(live_acc, cfg=online_cfg, pan_cfg=pan_cfg)

    ros_bridge: Ros2LiveLivoBridge | None = None
    if not args.no_ros:
        ros_bridge = Ros2LiveLivoBridge(live_acc, maps_root=maps_root_path)
        ros_bridge.start()

    server = create_server(args.host, args.port, store, live=live_acc)
    sessions = [s["id"] for s in store.list_all_sessions()]
    print(f"[semantic_map_web] Serving maps={sessions} live_ros={not args.no_ros} on {args.host}:{args.port}")
    for ip in _get_lan_ips():
        print(f"  -> Open on your PC: http://{ip}:{args.port}")
    print(f"  -> Localhost      : http://127.0.0.1:{args.port}")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\n[semantic_map_web] Stopped.")
    finally:
        if ros_bridge is not None:
            ros_bridge.stop()
        server.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
