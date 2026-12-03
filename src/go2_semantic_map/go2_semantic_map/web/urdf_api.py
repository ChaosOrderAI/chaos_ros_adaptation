"""URDF / Xacro inspection and modification API for the Lingao Web Visualizer."""

from __future__ import annotations

import math
from pathlib import Path
import re
import shutil
import subprocess
from typing import Any
import xml.etree.ElementTree as ET


DEFAULT_MOUNTS: dict[str, list[float]] = {
    "imu_mount_xyz": [0.14, 0.0, 0.24],
    "imu_mount_rpy": [0.0, 0.436, 0.0],
    "camera_mount_xyz": [0.16, 0.0, 0.15],
    "camera_mount_rpy": [0.0, 0.0, 0.0],
}


def _repo_root() -> Path:
    return Path(__file__).resolve().parents[4]


def _xacro_paths() -> tuple[Path, Path | None]:
    root = _repo_root()
    src = root / "src/lingao_ros/lingao_description/urdf/lingao_sensors.xacro"
    inst = root / "install/lingao_description/share/lingao_description/urdf/lingao_sensors.xacro"
    return src, (inst if inst.is_file() else None)


def _parse_vec3(raw: Any, name: str) -> list[float]:
    if not isinstance(raw, (list, tuple)) or len(raw) != 3:
        raise ValueError(f"{name} must be a 3-element array [x, y, z]")
    out: list[float] = []
    for item in raw:
        val = float(item)
        if not math.isfinite(val):
            raise ValueError(f"{name} must contain finite numbers")
        out.append(round(val, 6))
    return out


def _fmt_vec3(vec: list[float]) -> str:
    return " ".join(f"{v:g}" for v in vec)


def read_mounts(xacro_path: Path | None = None) -> dict[str, list[float]]:
    src, _ = _xacro_paths()
    path = xacro_path or src
    text = path.read_text(encoding="utf-8")
    mounts = {k: list(v) for k, v in DEFAULT_MOUNTS.items()}
    for key in mounts:
        m = re.search(rf'<xacro:arg\s+name="{key}"\s+default="([^"]+)"\s*/?>', text)
        if m:
            parts = [float(x) for x in m.group(1).split()]
            if len(parts) == 3 and all(math.isfinite(x) for x in parts):
                mounts[key] = parts
    return mounts


def expand_urdf(xacro_path: Path | None = None) -> str:
    src, _ = _xacro_paths()
    path = xacro_path or src
    if shutil.which("xacro"):
        res = subprocess.run(["xacro", str(path)], capture_output=True, text=True, timeout=10)
        if res.returncode == 0 and res.stdout.strip():
            return res.stdout
    return path.read_text(encoding="utf-8")


def parse_urdf_summary(urdf_xml: str) -> tuple[list[str], list[dict[str, Any]]]:
    root = ET.fromstring(urdf_xml)
    links = [el.attrib["name"] for el in root.findall("link") if "name" in el.attrib]
    joints: list[dict[str, Any]] = []
    for j in root.findall("joint"):
        parent_el = j.find("parent")
        child_el = j.find("child")
        origin_el = j.find("origin")
        xyz = [float(x) for x in origin_el.attrib.get("xyz", "0 0 0").split()] if origin_el is not None else [0.0, 0.0, 0.0]
        rpy = [float(x) for x in origin_el.attrib.get("rpy", "0 0 0").split()] if origin_el is not None else [0.0, 0.0, 0.0]
        joints.append({
            "name": j.attrib.get("name", ""),
            "type": j.attrib.get("type", "fixed"),
            "parent": parent_el.attrib.get("link", "") if parent_el is not None else "",
            "child": child_el.attrib.get("link", "") if child_el is not None else "",
            "xyz": xyz,
            "rpy": rpy,
        })
    return links, joints


def get_urdf_model_payload() -> dict[str, Any]:
    src, _ = _xacro_paths()
    if not src.is_file():
        raise FileNotFoundError(f"lingao_sensors.xacro not found: {src}")
    mounts = read_mounts(src)
    urdf_xml = expand_urdf(src)
    links, joints = parse_urdf_summary(urdf_xml)
    return {
        "model": "lingao",
        "xacro_path": str(src),
        "mounts": mounts,
        "links": links,
        "joints": joints,
        "urdf_xml": urdf_xml,
    }


def update_lingao_mounts(payload: dict[str, Any], live: Any = None) -> dict[str, Any]:
    src, inst = _xacro_paths()
    if not src.is_file():
        raise FileNotFoundError(f"lingao_sensors.xacro not found: {src}")
    current = read_mounts(src)
    updated: dict[str, list[float]] = {}
    for key in DEFAULT_MOUNTS:
        updated[key] = _parse_vec3(payload[key], key) if key in payload else current[key]

    original_text = src.read_text(encoding="utf-8")
    new_text = original_text
    for key, vec in updated.items():
        pattern = rf'(<xacro:arg\s+name="{key}"\s+default=")([^"]+)("\s*/?>)'
        if not re.search(pattern, new_text):
            raise ValueError(f"Missing xacro:arg '{key}' in {src}")
        new_text = re.sub(pattern, rf"\g<1>{_fmt_vec3(vec)}\g<3>", new_text, count=1)

    save = bool(payload.get("save", True))
    if save:
        src.write_text(new_text, encoding="utf-8")
        try:
            urdf_xml = expand_urdf(src)
            if shutil.which("check_urdf"):
                chk = subprocess.run(["check_urdf", "-"], input=urdf_xml, capture_output=True, text=True, timeout=10)
                if chk.returncode != 0:
                    raise ValueError(f"check_urdf failed: {chk.stderr or chk.stdout}")
        except Exception:
            src.write_text(original_text, encoding="utf-8")
            raise
        if inst is not None:
            inst.write_text(new_text, encoding="utf-8")
    else:
        urdf_xml = expand_urdf(src)

    links, joints = parse_urdf_summary(urdf_xml)
    republished = False
    if bool(payload.get("republish", True)) and live is not None and hasattr(live, "publish_static_mounts"):
        republished = bool(live.publish_static_mounts(updated))

    return {
        "ok": True,
        "saved": save,
        "republished": republished,
        "mounts": updated,
        "links": links,
        "joints": joints,
        "urdf_xml": urdf_xml,
    }
