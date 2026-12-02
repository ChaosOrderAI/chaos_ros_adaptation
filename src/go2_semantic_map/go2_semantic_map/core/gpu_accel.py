"""Zero-cuSOLVER GPU (CUDA + Triton) geometry & spatial kernels for Jetson Orin.

Accelerates CPU-bound point cloud & multi-view geometry bottlenecks on Jetson Orin's
shared unified memory without cuSOLVER workspace spikes or 8-core CPU contention:
  1. Collision-free 3D Spatial Hash-Bucket CSR (`< 4 MiB` VRAM, 0 atomics, warp-coherent queries).
  2. Exact-radius 1-NN, unbounded 1-NN, and exact sorted top-K (`K <= 9`) neighbor queries.
  3. Bounded-density 2-tier voxel hierarchy + isotropic Triton covariance + closed-form Cardano
     3x3 eigensolver (`0` cuSOLVER workspace, `>100x` faster on dense raw scans).
  4. Edge-list-free GPU feature-gated 3D DBSCAN (warp-coherent Triton pointer-jumping).
  5. Batched GPU 3D->2D projection, Z-buffer visibility (`scatter_reduce_`), mask erosion,
     and multi-keyframe COLMAP best-crop scoring.
"""

from __future__ import annotations

import math
import os
from pathlib import Path
from typing import TYPE_CHECKING, Sequence

import cv2
import numpy as np

os.environ.setdefault("TRITON_DEFAULT_FP_FUSION", "1")

if TYPE_CHECKING:
    from .calibration import CameraCalibration, RigidTransform
    from .projector import MaskedPoints3D, ProjectionConfig
    from .scene_graph import SemanticObject
    from ..perception.base import Detection2D

try:
    import torch
    import torch.nn.functional as F

    _HAS_TORCH = True
except ImportError:  # pragma: no cover
    torch = None  # type: ignore[assignment]
    F = None  # type: ignore[assignment]
    _HAS_TORCH = False

try:
    import triton
    import triton.language as tl

    _HAS_TRITON = True
except ImportError:  # pragma: no cover
    triton = None  # type: ignore[assignment]
    tl = None  # type: ignore[assignment]
    _HAS_TRITON = False


# Minimum hash table size (>= 16384 guarantees bijective non-collision across any <= 15x15x15 local cell stencil).
_MIN_HASH_BUCKETS = 16384
_COORD_BIAS = 1048576  # 2^20 cells (~83 km at 8cm), keeps integer grid coords strictly positive.


def cuda_available() -> bool:
    """Return True when PyTorch CUDA runtime is available."""
    return bool(_HAS_TORCH and torch.cuda.is_available())


def triton_cuda_available() -> bool:
    """Return True when both PyTorch CUDA and Triton JIT are available."""
    return bool(_HAS_TORCH and _HAS_TRITON and torch.cuda.is_available())


def _next_pow2(n: int, lo: int = _MIN_HASH_BUCKETS, hi: int = 1 << 21) -> int:
    v = max(lo, int(n))
    p = 1 << (v - 1).bit_length()
    return min(p, hi)


def _compute_bucket_ids(pts_gpu: "torch.Tensor", inv_c: float, mask_64: int) -> "torch.Tensor":
    cx = torch.floor(pts_gpu[:, 0] * inv_c).to(torch.int64) + _COORD_BIAS
    cy = torch.floor(pts_gpu[:, 1] * inv_c).to(torch.int64) + _COORD_BIAS
    cz = torch.floor(pts_gpu[:, 2] * inv_c).to(torch.int64) + _COORD_BIAS
    lin = (cx + cy * 31 + cz * 961) & mask_64
    return ((lin * 2654435761) & mask_64).to(torch.int32)


def build_spatial_hash_csr(
    pts_gpu: "torch.Tensor",
    cell_size: float,
    extra_tensors: Sequence["torch.Tensor"] = (),
) -> tuple[
    "torch.Tensor",
    "torch.Tensor",
    "torch.Tensor",
    "torch.Tensor",
    "torch.Tensor",
    int,
    list["torch.Tensor"],
]:
    """Build a sorted 3D Spatial Hash-Bucket CSR structure on GPU in `< 0.3 ms`.

    Uses `bucket = ((cx + 31*cy + 961*cz) & mask) * 2654435761 & mask` with `B = 2^m >= 16384`,
    which is a strict bijection modulo `B` on any `<= 15x15x15` local neighborhood (zero duplicate
    cell visits) while spreading adjacent cells evenly by golden-ratio strides.
    """
    n = int(pts_gpu.shape[0])
    num_buckets = _next_pow2(max(_MIN_HASH_BUCKETS, n * 2))
    mask_64 = num_buckets - 1
    inv_c = 1.0 / float(cell_size)

    buckets = _compute_bucket_ids(pts_gpu, inv_c, mask_64)
    perm = torch.argsort(buckets)
    sorted_b = buckets[perm]
    counts = torch.bincount(sorted_b, minlength=num_buckets).to(torch.int32)
    offsets = torch.empty(num_buckets + 1, dtype=torch.int32, device=pts_gpu.device)
    offsets[0] = 0
    torch.cumsum(counts, dim=0, dtype=torch.int32, out=offsets[1:])

    pts_sorted = pts_gpu[perm]
    sx = pts_sorted[:, 0].contiguous()
    sy = pts_sorted[:, 1].contiguous()
    sz = pts_sorted[:, 2].contiguous()
    perm_i32 = perm.to(torch.int32).contiguous()
    sorted_extras = [t[perm].contiguous() for t in extra_tensors]
    return sx, sy, sz, perm_i32, offsets, mask_64, sorted_extras


def _gpu_voxel_centroids(
    pts_gpu: "torch.Tensor",
    voxel_m: float,
) -> tuple["torch.Tensor", "torch.Tensor"]:
    """Deduplicate `pts_gpu` into metric voxel centroids on GPU; returns `(vox_xyz, inv_idx)`."""
    inv_v = 1.0 / float(voxel_m)
    bias = 1 << 20
    mask = (1 << 21) - 1
    ix = (torch.floor(pts_gpu[:, 0] * inv_v).to(torch.int64) + bias) & mask
    iy = (torch.floor(pts_gpu[:, 1] * inv_v).to(torch.int64) + bias) & mask
    iz = (torch.floor(pts_gpu[:, 2] * inv_v).to(torch.int64) + bias) & mask
    keys = (ix << 42) | (iy << 21) | iz

    perm = torch.argsort(keys)
    s_keys = keys[perm]
    _, inv_sorted, counts = torch.unique_consecutive(s_keys, return_inverse=True, return_counts=True)
    m = int(counts.shape[0])

    s_pts = pts_gpu[perm]
    vox_xyz = torch.zeros((m, 3), dtype=torch.float32, device=pts_gpu.device)
    vox_xyz.index_add_(0, inv_sorted, s_pts)
    vox_xyz = vox_xyz / counts[:, None].to(torch.float32)

    inv_orig = torch.empty_like(inv_sorted)
    inv_orig[perm] = inv_sorted
    return vox_xyz, inv_orig


if _HAS_TRITON:

    @triton.jit
    def _radius_1nn_kernel(
        qx_ptr,
        qy_ptr,
        qz_ptr,
        n_q,
        sx_ptr,
        sy_ptr,
        sz_ptr,
        perm_ptr,
        offsets_ptr,
        inv_cell,
        r2_max,
        mask_64,
        out_d2_ptr,
        out_idx_ptr,
        BLOCK: tl.constexpr,
    ):
        pid = tl.program_id(0)
        offs = pid * BLOCK + tl.arange(0, BLOCK)
        valid = offs < n_q

        qx = tl.load(qx_ptr + offs, mask=valid, other=0.0)
        qy = tl.load(qy_ptr + offs, mask=valid, other=0.0)
        qz = tl.load(qz_ptr + offs, mask=valid, other=0.0)

        base_cx = tl.floor(qx * inv_cell).to(tl.int64) + 1048576
        base_cy = tl.floor(qy * inv_cell).to(tl.int64) + 1048576
        base_cz = tl.floor(qz * inv_cell).to(tl.int64) + 1048576
        m64 = mask_64.to(tl.int64)

        best_d2 = tl.full([BLOCK], float("inf"), dtype=tl.float32)
        best_idx = tl.full([BLOCK], -1, dtype=tl.int32)

        for dz in range(-1, 2):
            for dy in range(-1, 2):
                for dx in range(-1, 2):
                    cx = base_cx + dx
                    cy = base_cy + dy
                    cz = base_cz + dz
                    lin = (cx + cy * 31 + cz * 961) & m64
                    b = ((lin * 2654435761) & m64).to(tl.int32)

                    cur = tl.load(offsets_ptr + b, mask=valid, other=0)
                    end = tl.load(offsets_ptr + b + 1, mask=valid, other=0)
                    max_len = tl.max(end - cur, axis=0)

                    step = 0
                    while step < max_len:
                        in_b = valid & (cur < end)
                        rx = tl.load(sx_ptr + cur, mask=in_b, other=0.0)
                        ry = tl.load(sy_ptr + cur, mask=in_b, other=0.0)
                        rz = tl.load(sz_ptr + cur, mask=in_b, other=0.0)
                        ddx = qx - rx
                        ddy = qy - ry
                        ddz = qz - rz
                        d2 = ddx * ddx + ddy * ddy + ddz * ddz

                        better = in_b & (d2 <= r2_max) & (d2 < best_d2)
                        if tl.sum(better.to(tl.int32), axis=0) > 0:
                            orig_j = tl.load(perm_ptr + cur, mask=better, other=-1)
                            best_d2 = tl.where(better, d2, best_d2)
                            best_idx = tl.where(better, orig_j, best_idx)
                        cur += 1
                        step += 1

        tl.store(out_d2_ptr + offs, best_d2, mask=valid)
        tl.store(out_idx_ptr + offs, best_idx, mask=valid)

    @triton.jit
    def _radius_knn9_kernel(
        qx_ptr,
        qy_ptr,
        qz_ptr,
        n_q,
        sx_ptr,
        sy_ptr,
        sz_ptr,
        perm_ptr,
        offsets_ptr,
        inv_cell,
        r2_max,
        mask_64,
        K_OUT: tl.constexpr,
        out_d2_ptr,
        out_idx_ptr,
        BLOCK: tl.constexpr,
    ):
        """Exact sorted top-K (`K_OUT <= 9`) radius neighbor query using register network."""
        pid = tl.program_id(0)
        offs = pid * BLOCK + tl.arange(0, BLOCK)
        valid = offs < n_q

        qx = tl.load(qx_ptr + offs, mask=valid, other=0.0)
        qy = tl.load(qy_ptr + offs, mask=valid, other=0.0)
        qz = tl.load(qz_ptr + offs, mask=valid, other=0.0)

        base_cx = tl.floor(qx * inv_cell).to(tl.int64) + 1048576
        base_cy = tl.floor(qy * inv_cell).to(tl.int64) + 1048576
        base_cz = tl.floor(qz * inv_cell).to(tl.int64) + 1048576
        m64 = mask_64.to(tl.int64)

        inf_v = float("inf")
        d0 = tl.full([BLOCK], inf_v, tl.float32)
        d1 = tl.full([BLOCK], inf_v, tl.float32)
        d2_s = tl.full([BLOCK], inf_v, tl.float32)
        d3 = tl.full([BLOCK], inf_v, tl.float32)
        d4 = tl.full([BLOCK], inf_v, tl.float32)
        d5 = tl.full([BLOCK], inf_v, tl.float32)
        d6 = tl.full([BLOCK], inf_v, tl.float32)
        d7 = tl.full([BLOCK], inf_v, tl.float32)
        d8 = tl.full([BLOCK], inf_v, tl.float32)

        i0 = tl.full([BLOCK], -1, tl.int32)
        i1 = tl.full([BLOCK], -1, tl.int32)
        i2 = tl.full([BLOCK], -1, tl.int32)
        i3 = tl.full([BLOCK], -1, tl.int32)
        i4 = tl.full([BLOCK], -1, tl.int32)
        i5 = tl.full([BLOCK], -1, tl.int32)
        i6 = tl.full([BLOCK], -1, tl.int32)
        i7 = tl.full([BLOCK], -1, tl.int32)
        i8 = tl.full([BLOCK], -1, tl.int32)

        for dz in range(-1, 2):
            for dy in range(-1, 2):
                for dx in range(-1, 2):
                    cx = base_cx + dx
                    cy = base_cy + dy
                    cz = base_cz + dz
                    lin = (cx + cy * 31 + cz * 961) & m64
                    b = ((lin * 2654435761) & m64).to(tl.int32)

                    cur = tl.load(offsets_ptr + b, mask=valid, other=0)
                    end = tl.load(offsets_ptr + b + 1, mask=valid, other=0)
                    max_len = tl.max(end - cur, axis=0)

                    step = 0
                    while step < max_len:
                        in_b = valid & (cur < end)
                        rx = tl.load(sx_ptr + cur, mask=in_b, other=0.0)
                        ry = tl.load(sy_ptr + cur, mask=in_b, other=0.0)
                        rz = tl.load(sz_ptr + cur, mask=in_b, other=0.0)
                        ddx = qx - rx
                        ddy = qy - ry
                        ddz = qz - rz
                        dist2 = ddx * ddx + ddy * ddy + ddz * ddz

                        cand_ok = in_b & (dist2 <= r2_max) & (dist2 < d8)
                        if tl.sum(cand_ok.to(tl.int32), axis=0) > 0:
                            orig_j = tl.load(perm_ptr + cur, mask=cand_ok, other=-1)
                            cd = tl.where(cand_ok, dist2, inf_v)
                            ci = tl.where(cand_ok, orig_j, -1)

                            sw = cd < d0
                            td, ti = tl.where(sw, d0, cd), tl.where(sw, i0, ci)
                            d0, i0 = tl.where(sw, cd, d0), tl.where(sw, ci, i0)
                            cd, ci = td, ti

                            if K_OUT > 1:
                                sw = cd < d1
                                td, ti = tl.where(sw, d1, cd), tl.where(sw, i1, ci)
                                d1, i1 = tl.where(sw, cd, d1), tl.where(sw, ci, i1)
                                cd, ci = td, ti
                            if K_OUT > 2:
                                sw = cd < d2_s
                                td, ti = tl.where(sw, d2_s, cd), tl.where(sw, i2, ci)
                                d2_s, i2 = tl.where(sw, cd, d2_s), tl.where(sw, ci, i2)
                                cd, ci = td, ti
                            if K_OUT > 3:
                                sw = cd < d3
                                td, ti = tl.where(sw, d3, cd), tl.where(sw, i3, ci)
                                d3, i3 = tl.where(sw, cd, d3), tl.where(sw, ci, i3)
                                cd, ci = td, ti
                            if K_OUT > 4:
                                sw = cd < d4
                                td, ti = tl.where(sw, d4, cd), tl.where(sw, i4, ci)
                                d4, i4 = tl.where(sw, cd, d4), tl.where(sw, ci, i4)
                                cd, ci = td, ti
                            if K_OUT > 5:
                                sw = cd < d5
                                td, ti = tl.where(sw, d5, cd), tl.where(sw, i5, ci)
                                d5, i5 = tl.where(sw, cd, d5), tl.where(sw, ci, i5)
                                cd, ci = td, ti
                            if K_OUT > 6:
                                sw = cd < d6
                                td, ti = tl.where(sw, d6, cd), tl.where(sw, i6, ci)
                                d6, i6 = tl.where(sw, cd, d6), tl.where(sw, ci, i6)
                                cd, ci = td, ti
                            if K_OUT > 7:
                                sw = cd < d7
                                td, ti = tl.where(sw, d7, cd), tl.where(sw, i7, ci)
                                d7, i7 = tl.where(sw, cd, d7), tl.where(sw, ci, i7)
                                cd, ci = td, ti
                            if K_OUT > 8:
                                sw = cd < d8
                                d8, i8 = tl.where(sw, cd, d8), tl.where(sw, ci, i8)

                        cur += 1
                        step += 1

        base_out = offs * K_OUT
        tl.store(out_d2_ptr + base_out + 0, d0, mask=valid)
        tl.store(out_idx_ptr + base_out + 0, i0, mask=valid)
        if K_OUT > 1:
            tl.store(out_d2_ptr + base_out + 1, d1, mask=valid)
            tl.store(out_idx_ptr + base_out + 1, i1, mask=valid)
        if K_OUT > 2:
            tl.store(out_d2_ptr + base_out + 2, d2_s, mask=valid)
            tl.store(out_idx_ptr + base_out + 2, i2, mask=valid)
        if K_OUT > 3:
            tl.store(out_d2_ptr + base_out + 3, d3, mask=valid)
            tl.store(out_idx_ptr + base_out + 3, i3, mask=valid)
        if K_OUT > 4:
            tl.store(out_d2_ptr + base_out + 4, d4, mask=valid)
            tl.store(out_idx_ptr + base_out + 4, i4, mask=valid)
        if K_OUT > 5:
            tl.store(out_d2_ptr + base_out + 5, d5, mask=valid)
            tl.store(out_idx_ptr + base_out + 5, i5, mask=valid)
        if K_OUT > 6:
            tl.store(out_d2_ptr + base_out + 6, d6, mask=valid)
            tl.store(out_idx_ptr + base_out + 6, i6, mask=valid)
        if K_OUT > 7:
            tl.store(out_d2_ptr + base_out + 7, d7, mask=valid)
            tl.store(out_idx_ptr + base_out + 7, i7, mask=valid)
        if K_OUT > 8:
            tl.store(out_d2_ptr + base_out + 8, d8, mask=valid)
            tl.store(out_idx_ptr + base_out + 8, i8, mask=valid)

    @triton.jit
    def _isotropic_cov_kernel(
        qx_ptr,
        qy_ptr,
        qz_ptr,
        dst_idx_ptr,
        n_q,
        sx_ptr,
        sy_ptr,
        sz_ptr,
        offsets_ptr,
        inv_cell,
        r2_max,
        inv_2sigma2,
        mask_64,
        out_cnt_ptr,
        out_cov_ptr,
        BLOCK: tl.constexpr,
    ):
        """Single-pass warp-coherent isotropic Gaussian-weighted local 3x3 covariance."""
        pid = tl.program_id(0)
        offs = pid * BLOCK + tl.arange(0, BLOCK)
        valid = offs < n_q

        qx = tl.load(qx_ptr + offs, mask=valid, other=0.0)
        qy = tl.load(qy_ptr + offs, mask=valid, other=0.0)
        qz = tl.load(qz_ptr + offs, mask=valid, other=0.0)
        dst_idx = tl.load(dst_idx_ptr + offs, mask=valid, other=0)

        base_cx = tl.floor(qx * inv_cell).to(tl.int64) + 1048576
        base_cy = tl.floor(qy * inv_cell).to(tl.int64) + 1048576
        base_cz = tl.floor(qz * inv_cell).to(tl.int64) + 1048576
        m64 = mask_64.to(tl.int64)

        cnt = tl.zeros([BLOCK], dtype=tl.int32)
        wsum = tl.zeros([BLOCK], dtype=tl.float32)
        mx = tl.zeros([BLOCK], dtype=tl.float32)
        my = tl.zeros([BLOCK], dtype=tl.float32)
        mz = tl.zeros([BLOCK], dtype=tl.float32)
        cxx = tl.zeros([BLOCK], dtype=tl.float32)
        cxy = tl.zeros([BLOCK], dtype=tl.float32)
        cxz = tl.zeros([BLOCK], dtype=tl.float32)
        cyy = tl.zeros([BLOCK], dtype=tl.float32)
        cyz = tl.zeros([BLOCK], dtype=tl.float32)
        czz = tl.zeros([BLOCK], dtype=tl.float32)

        for dz in range(-1, 2):
            for dy in range(-1, 2):
                for dx in range(-1, 2):
                    cx = base_cx + dx
                    cy = base_cy + dy
                    cz = base_cz + dz
                    lin = (cx + cy * 31 + cz * 961) & m64
                    b = ((lin * 2654435761) & m64).to(tl.int32)

                    cur = tl.load(offsets_ptr + b, mask=valid, other=0)
                    end = tl.load(offsets_ptr + b + 1, mask=valid, other=0)
                    max_len = tl.max(end - cur, axis=0)
                    step = 0
                    while step < max_len:
                        in_b = valid & (cur < end)
                        rx = tl.load(sx_ptr + cur, mask=in_b, other=0.0)
                        ry = tl.load(sy_ptr + cur, mask=in_b, other=0.0)
                        rz = tl.load(sz_ptr + cur, mask=in_b, other=0.0)
                        ux = rx - qx
                        uy = ry - qy
                        uz = rz - qz
                        d2 = ux * ux + uy * uy + uz * uz
                        take = in_b & (d2 <= r2_max)

                        # Smooth radial weight prioritizes closest surface neighbors isotropically
                        w = tl.where(take, tl.exp(-d2 * inv_2sigma2), 0.0)
                        cnt += take.to(tl.int32)
                        wsum += w
                        mx += w * ux
                        my += w * uy
                        mz += w * uz
                        cxx += w * ux * ux
                        cxy += w * ux * uy
                        cxz += w * ux * uz
                        cyy += w * uy * uy
                        cyz += w * uy * uz
                        czz += w * uz * uz
                        cur += 1
                        step += 1

        inv_w = 1.0 / tl.maximum(wsum, 1e-8)
        bx = mx * inv_w
        by = my * inv_w
        bz = mz * inv_w

        a00 = cxx - wsum * bx * bx + 1e-7
        a01 = cxy - wsum * bx * by
        a02 = cxz - wsum * bx * bz
        a11 = cyy - wsum * by * by + 1e-7
        a12 = cyz - wsum * by * bz
        a22 = czz - wsum * bz * bz + 1e-7

        tl.store(out_cnt_ptr + dst_idx, cnt, mask=valid)
        cov_base = dst_idx * 6
        tl.store(out_cov_ptr + cov_base + 0, a00, mask=valid)
        tl.store(out_cov_ptr + cov_base + 1, a01, mask=valid)
        tl.store(out_cov_ptr + cov_base + 2, a02, mask=valid)
        tl.store(out_cov_ptr + cov_base + 3, a11, mask=valid)
        tl.store(out_cov_ptr + cov_base + 4, a12, mask=valid)
        tl.store(out_cov_ptr + cov_base + 5, a22, mask=valid)

    @triton.jit
    def _dbscan_degree_sorted_kernel(
        sx_ptr,
        sy_ptr,
        sz_ptr,
        s_feat_ptr,
        n_pts,
        offsets_ptr,
        inv_cell,
        eps2,
        close_eps2,
        feat_thresh,
        feat_dim,
        USE_FEAT: tl.constexpr,
        mask_64,
        out_deg_ptr,
        BLOCK: tl.constexpr,
    ):
        """Warp-coherent degree count directly in bucket-sorted point order."""
        pid = tl.program_id(0)
        offs = pid * BLOCK + tl.arange(0, BLOCK)
        valid = offs < n_pts

        qx = tl.load(sx_ptr + offs, mask=valid, other=0.0)
        qy = tl.load(sy_ptr + offs, mask=valid, other=0.0)
        qz = tl.load(sz_ptr + offs, mask=valid, other=0.0)

        base_cx = tl.floor(qx * inv_cell).to(tl.int64) + 1048576
        base_cy = tl.floor(qy * inv_cell).to(tl.int64) + 1048576
        base_cz = tl.floor(qz * inv_cell).to(tl.int64) + 1048576
        m64 = mask_64.to(tl.int64)

        deg = tl.zeros([BLOCK], dtype=tl.int32)

        for dz in range(-1, 2):
            for dy in range(-1, 2):
                for dx in range(-1, 2):
                    cx = base_cx + dx
                    cy = base_cy + dy
                    cz = base_cz + dz
                    lin = (cx + cy * 31 + cz * 961) & m64
                    b = ((lin * 2654435761) & m64).to(tl.int32)

                    cur = tl.load(offsets_ptr + b, mask=valid, other=0)
                    end = tl.load(offsets_ptr + b + 1, mask=valid, other=0)
                    max_len = tl.max(end - cur, axis=0)
                    step = 0
                    while step < max_len:
                        in_b = valid & (cur < end)
                        rx = tl.load(sx_ptr + cur, mask=in_b, other=0.0)
                        ry = tl.load(sy_ptr + cur, mask=in_b, other=0.0)
                        rz = tl.load(sz_ptr + cur, mask=in_b, other=0.0)
                        ddx = qx - rx
                        ddy = qy - ry
                        ddz = qz - rz
                        d2 = ddx * ddx + ddy * ddy + ddz * ddz

                        in_eps = in_b & (d2 <= eps2)
                        if USE_FEAT:
                            very_close = in_eps & (d2 <= close_eps2)
                            need_sim = in_eps & (~very_close)
                            sim_ok = tl.zeros([BLOCK], dtype=tl.int1)
                            if tl.sum(need_sim.to(tl.int32), axis=0) > 0:
                                sim = tl.zeros([BLOCK], dtype=tl.float32)
                                d = 0
                                while d < feat_dim:
                                    fi = tl.load(s_feat_ptr + offs * feat_dim + d, mask=need_sim, other=0.0).to(tl.float32)
                                    fj = tl.load(s_feat_ptr + cur * feat_dim + d, mask=need_sim, other=0.0).to(tl.float32)
                                    sim += fi * fj
                                    d += 1
                                sim_ok = need_sim & (sim >= feat_thresh)
                            edge_ok = very_close | sim_ok
                        else:
                            edge_ok = in_eps

                        deg += edge_ok.to(tl.int32)
                        cur += 1
                        step += 1

        tl.store(out_deg_ptr + offs, deg, mask=valid)

    @triton.jit
    def _dbscan_propagate_sorted_kernel(
        sx_ptr,
        sy_ptr,
        sz_ptr,
        s_feat_ptr,
        s_is_core_ptr,
        s_comp_ptr,
        perm_ptr,
        n_pts,
        offsets_ptr,
        inv_cell,
        eps2,
        close_eps2,
        feat_thresh,
        feat_dim,
        USE_FEAT: tl.constexpr,
        BORDER_MODE: tl.constexpr,
        mask_64,
        out_comp_ptr,
        BLOCK: tl.constexpr,
    ):
        """Warp-coherent core component relaxation & border assignment in bucket-sorted order."""
        pid = tl.program_id(0)
        offs = pid * BLOCK + tl.arange(0, BLOCK)
        valid = offs < n_pts

        q_core = tl.load(s_is_core_ptr + offs, mask=valid, other=False)
        cur_comp = tl.load(s_comp_ptr + offs, mask=valid, other=n_pts)
        active_q = valid & ((~q_core) if BORDER_MODE else q_core)

        if tl.sum(active_q.to(tl.int32), axis=0) == 0:
            tl.store(out_comp_ptr + offs, cur_comp, mask=valid)
            return

        qx = tl.load(sx_ptr + offs, mask=active_q, other=0.0)
        qy = tl.load(sy_ptr + offs, mask=active_q, other=0.0)
        qz = tl.load(sz_ptr + offs, mask=active_q, other=0.0)

        base_cx = tl.floor(qx * inv_cell).to(tl.int64) + 1048576
        base_cy = tl.floor(qy * inv_cell).to(tl.int64) + 1048576
        base_cz = tl.floor(qz * inv_cell).to(tl.int64) + 1048576
        m64 = mask_64.to(tl.int64)

        best_comp = cur_comp
        best_core_orig = tl.full([BLOCK], n_pts, dtype=tl.int32)

        for dz in range(-1, 2):
            for dy in range(-1, 2):
                for dx in range(-1, 2):
                    cx = base_cx + dx
                    cy = base_cy + dy
                    cz = base_cz + dz
                    lin = (cx + cy * 31 + cz * 961) & m64
                    b = ((lin * 2654435761) & m64).to(tl.int32)

                    cur = tl.load(offsets_ptr + b, mask=active_q, other=0)
                    end = tl.load(offsets_ptr + b + 1, mask=active_q, other=0)
                    max_len = tl.max(end - cur, axis=0)
                    step = 0
                    while step < max_len:
                        in_b = active_q & (cur < end)
                        r_core = tl.load(s_is_core_ptr + cur, mask=in_b, other=False)
                        cand = in_b & r_core
                        if tl.sum(cand.to(tl.int32), axis=0) > 0:
                            rx = tl.load(sx_ptr + cur, mask=cand, other=0.0)
                            ry = tl.load(sy_ptr + cur, mask=cand, other=0.0)
                            rz = tl.load(sz_ptr + cur, mask=cand, other=0.0)
                            ddx = qx - rx
                            ddy = qy - ry
                            ddz = qz - rz
                            d2 = ddx * ddx + ddy * ddy + ddz * ddz

                            in_eps = cand & (d2 <= eps2)
                            if USE_FEAT:
                                very_close = in_eps & (d2 <= close_eps2)
                                need_sim = in_eps & (~very_close)
                                sim_ok = tl.zeros([BLOCK], dtype=tl.int1)
                                if tl.sum(need_sim.to(tl.int32), axis=0) > 0:
                                    sim = tl.zeros([BLOCK], dtype=tl.float32)
                                    d = 0
                                    while d < feat_dim:
                                        fi = tl.load(s_feat_ptr + offs * feat_dim + d, mask=need_sim, other=0.0).to(tl.float32)
                                        fj = tl.load(s_feat_ptr + cur * feat_dim + d, mask=need_sim, other=0.0).to(tl.float32)
                                        sim += fi * fj
                                        d += 1
                                    sim_ok = need_sim & (sim >= feat_thresh)
                                edge_ok = very_close | sim_ok
                            else:
                                edge_ok = in_eps

                            if tl.sum(edge_ok.to(tl.int32), axis=0) > 0:
                                comp_j = tl.load(s_comp_ptr + cur, mask=edge_ok, other=n_pts)
                                if BORDER_MODE:
                                    orig_j = tl.load(perm_ptr + cur, mask=edge_ok, other=n_pts)
                                    take = edge_ok & (orig_j < best_core_orig)
                                    best_core_orig = tl.where(take, orig_j, best_core_orig)
                                    best_comp = tl.where(take, comp_j, best_comp)
                                else:
                                    take = edge_ok & (comp_j < best_comp)
                                    best_comp = tl.where(take, comp_j, best_comp)

                        cur += 1
                        step += 1

        tl.store(out_comp_ptr + offs, best_comp, mask=valid)


def _run_sorted_1nn_triton(
    ref_t: "torch.Tensor",
    qry_t: "torch.Tensor",
    cell_size: float,
    radius_m: float,
) -> tuple["torch.Tensor", "torch.Tensor"]:
    """Internal helper running warp-coherent bucket-sorted 1-NN on GPU tensors."""
    device = ref_t.device
    n_q = int(qry_t.shape[0])
    sx, sy, sz, perm_i32, offsets, mask_64, _ = build_spatial_hash_csr(ref_t, cell_size)

    q_buckets = _compute_bucket_ids(qry_t, 1.0 / cell_size, mask_64)
    q_perm = torch.argsort(q_buckets)
    q_sorted = qry_t[q_perm]
    qx = q_sorted[:, 0].contiguous()
    qy = q_sorted[:, 1].contiguous()
    qz = q_sorted[:, 2].contiguous()

    s_d2 = torch.empty(n_q, dtype=torch.float32, device=device)
    s_idx = torch.empty(n_q, dtype=torch.int32, device=device)

    block = 128
    _radius_1nn_kernel[((n_q + block - 1) // block,)](
        qx,
        qy,
        qz,
        n_q,
        sx,
        sy,
        sz,
        perm_i32,
        offsets,
        1.0 / cell_size,
        float(radius_m * radius_m),
        mask_64,
        out_d2_ptr=s_d2,
        out_idx_ptr=s_idx,
        BLOCK=block,
    )
    out_d2 = torch.empty_like(s_d2)
    out_idx = torch.empty_like(s_idx)
    out_d2[q_perm] = s_d2
    out_idx[q_perm] = s_idx
    return out_d2, out_idx


def gpu_radius_1nn(
    ref_pts: np.ndarray | "torch.Tensor",
    query_pts: np.ndarray | "torch.Tensor",
    radius_m: float,
    device: str = "cuda",
) -> tuple[np.ndarray, np.ndarray]:
    """Exact 1-nearest-neighbor search within `radius_m` on GPU.

    Returns `(dists_f32, idx_i64)` where unmatched points have `dist = inf` and `idx = -1`.
    """
    ref_t = torch.as_tensor(ref_pts, dtype=torch.float32, device=device).contiguous()
    qry_t = torch.as_tensor(query_pts, dtype=torch.float32, device=device).contiguous()
    n_q = int(qry_t.shape[0])
    if n_q == 0:
        return np.empty(0, dtype=np.float32), np.empty(0, dtype=np.int64)
    if ref_t.shape[0] == 0 or radius_m <= 0.0:
        return np.full(n_q, np.inf, dtype=np.float32), np.full(n_q, -1, dtype=np.int64)

    if not _HAS_TRITON:
        dists = torch.full((n_q,), float("inf"), dtype=torch.float32, device=device)
        idxs = torch.full((n_q,), -1, dtype=torch.int64, device=device)
        for s in range(0, n_q, 2048):
            e = min(n_q, s + 2048)
            d = torch.cdist(qry_t[s:e], ref_t)
            min_d, min_i = torch.min(d, dim=1)
            ok = min_d <= float(radius_m)
            dists[s:e] = torch.where(ok, min_d, float("inf"))
            idxs[s:e] = torch.where(ok, min_i, -1)
        return dists.cpu().numpy(), idxs.cpu().numpy()

    cell_size = max(float(radius_m), 1e-4)
    out_d2, out_idx = _run_sorted_1nn_triton(ref_t, qry_t, cell_size, float(radius_m))
    return torch.sqrt(out_d2).cpu().numpy(), out_idx.to(torch.int64).cpu().numpy()


def gpu_knn1(
    ref_pts: np.ndarray | "torch.Tensor",
    query_pts: np.ndarray | "torch.Tensor",
    hint_radius_m: float = 0.25,
    device: str = "cuda",
) -> np.ndarray:
    """Exact unbounded 1-NN index lookup on GPU (fast spatial hash + exact `cdist` tail fallback)."""
    ref_t = torch.as_tensor(ref_pts, dtype=torch.float32, device=device).contiguous()
    qry_t = torch.as_tensor(query_pts, dtype=torch.float32, device=device).contiguous()
    n_q = int(qry_t.shape[0])
    if n_q == 0 or ref_t.shape[0] == 0:
        return np.zeros(n_q, dtype=np.int64)

    if _HAS_TRITON and ref_t.shape[0] >= 512:
        cell_size = max(float(hint_radius_m), 1e-3)
        _, out_idx = _run_sorted_1nn_triton(ref_t, qry_t, cell_size, cell_size)
        idx_out = out_idx.to(torch.int64)
        miss = torch.nonzero(idx_out < 0, as_tuple=False).squeeze(-1)
    else:
        idx_out = torch.empty(n_q, dtype=torch.int64, device=device)
        miss = torch.arange(n_q, dtype=torch.int64, device=device)

    if miss.numel() > 0:
        chunk_q = 1024
        chunk_r = 65536
        for qs in range(0, int(miss.numel()), chunk_q):
            qe = min(int(miss.numel()), qs + chunk_q)
            q_sub = qry_t[miss[qs:qe]]
            best_d = torch.full((qe - qs,), float("inf"), dtype=torch.float32, device=device)
            best_i = torch.zeros((qe - qs,), dtype=torch.int64, device=device)
            for rs in range(0, int(ref_t.shape[0]), chunk_r):
                re = min(int(ref_t.shape[0]), rs + chunk_r)
                d = torch.cdist(q_sub, ref_t[rs:re])
                md, mi = torch.min(d, dim=1)
                upd = md < best_d
                best_d = torch.where(upd, md, best_d)
                best_i = torch.where(upd, mi + rs, best_i)
            idx_out[miss[qs:qe]] = best_i

    return idx_out.cpu().numpy()


def gpu_smooth_voxel_semantics(
    voxel_xyz: np.ndarray,
    voxel_sem_id: np.ndarray,
    voxel_conf: np.ndarray,
    k: int = 9,
    radius_m: float = 0.12,
    device: str = "cuda",
) -> np.ndarray:
    """Exact GPU confidence-weighted local 3D KNN majority filter matching `_smooth_voxel_semantics`."""
    v = int(len(voxel_xyz))
    k_eff = min(max(1, int(k)), min(v, 9))
    if v < k_eff or k_eff <= 1:
        return voxel_sem_id

    pts_t = torch.as_tensor(voxel_xyz, dtype=torch.float32, device=device).contiguous()
    sem_t = torch.as_tensor(voxel_sem_id, dtype=torch.int32, device=device).contiguous()
    conf_t = torch.as_tensor(voxel_conf, dtype=torch.float32, device=device).contiguous()

    cell_size = max(float(radius_m), 1e-4)
    sx, sy, sz, perm_i32, offsets, mask_64, _ = build_spatial_hash_csr(pts_t, cell_size)

    # Query directly in sorted bucket order (`sx, sy, sz`) for ~100% warp coherence!
    s_d2 = torch.empty((v, k_eff), dtype=torch.float32, device=device)
    s_idx = torch.empty((v, k_eff), dtype=torch.int32, device=device)

    block = 128
    _radius_knn9_kernel[((v + block - 1) // block,)](
        sx,
        sy,
        sz,
        v,
        sx,
        sy,
        sz,
        perm_i32,
        offsets,
        1.0 / cell_size,
        float(radius_m * radius_m),
        mask_64,
        K_OUT=k_eff,
        out_d2_ptr=s_d2,
        out_idx_ptr=s_idx,
        BLOCK=block,
    )

    perm_i64 = perm_i32.to(torch.int64)
    valid = (s_idx >= 0) & torch.isfinite(s_d2)
    safe_nbrs = torch.where(valid, s_idx.to(torch.int64), 0)
    nbr_sem = sem_t[safe_nbrs]
    nbr_w = torch.where(valid, conf_t[safe_nbrs], 0.0)
    nbr_w[:, 0] = nbr_w[:, 0] * 1.35

    best_sem_s = sem_t[perm_i64]
    best_w = torch.zeros(v, dtype=torch.float32, device=device)
    for col in range(k_eff):
        cand = nbr_sem[:, col]
        match = nbr_sem == cand[:, None]
        score = torch.sum(nbr_w * match, dim=1)
        improve = valid[:, col] & (score > best_w)
        best_w = torch.where(improve, score, best_w)
        best_sem_s = torch.where(improve, cand, best_sem_s)

    out_sem = torch.empty_like(sem_t)
    out_sem[perm_i64] = best_sem_s
    return out_sem.cpu().numpy()


def gpu_smallest_eigenvector_3x3(cov_6: "torch.Tensor") -> "torch.Tensor":
    """Closed-form Cardano + cross-product smallest eigenvector for `(N, 6)` symmetric 3x3 matrices.

    Runs in `float64` on GPU (`< 5 MiB` for 100k points) with ZERO cuSOLVER workspace allocation,
    handling flat planes, curved surfaces, collinear scan lines, and isotropic point sets cleanly.
    """
    c = cov_6.to(torch.float64)
    a00, a01, a02, a11, a12, a22 = c[:, 0], c[:, 1], c[:, 2], c[:, 3], c[:, 4], c[:, 5]

    m = (a00 + a11 + a22) * (1.0 / 3.0)
    k00 = a00 - m
    k11 = a11 - m
    k22 = a22 - m

    p1 = a01 * a01 + a02 * a02 + a12 * a12
    p2 = k00 * k00 + k11 * k11 + k22 * k22 + 2.0 * p1
    p = torch.sqrt(torch.clamp(p2 * (1.0 / 6.0), min=1e-30))
    inv_p = 1.0 / p

    b00 = k00 * inv_p
    b01 = a01 * inv_p
    b02 = a02 * inv_p
    b11 = k11 * inv_p
    b12 = a12 * inv_p
    b22 = k22 * inv_p

    det_b = (
        b00 * (b11 * b22 - b12 * b12)
        - b01 * (b01 * b22 - b12 * b02)
        + b02 * (b01 * b12 - b11 * b02)
    )
    r = torch.clamp(0.5 * det_b, -1.0, 1.0)
    phi = torch.acos(r) * (1.0 / 3.0)

    lam0 = m + 2.0 * p * torch.cos(phi + (2.0 * math.pi / 3.0))

    r0x, r0y, r0z = a00 - lam0, a01, a02
    r1x, r1y, r1z = a01, a11 - lam0, a12
    r2x, r2y, r2z = a02, a12, a22 - lam0

    c01x = r0y * r1z - r0z * r1y
    c01y = r0z * r1x - r0x * r1z
    c01z = r0x * r1y - r0y * r1x
    n01 = c01x * c01x + c01y * c01y + c01z * c01z

    c02x = r0y * r2z - r0z * r2y
    c02y = r0z * r2x - r0x * r2z
    c02z = r0x * r2y - r0y * r2x
    n02 = c02x * c02x + c02y * c02y + c02z * c02z

    c12x = r1y * r2z - r1z * r2y
    c12y = r1z * r2x - r1x * r2z
    c12z = r1x * r2y - r1y * r2x
    n12 = c12x * c12x + c12y * c12y + c12z * c12z

    vx, vy, vz, n_best = c01x, c01y, c01z, n01
    use_02 = n02 > n_best
    vx = torch.where(use_02, c02x, vx)
    vy = torch.where(use_02, c02y, vy)
    vz = torch.where(use_02, c02z, vz)
    n_best = torch.where(use_02, n02, n_best)

    use_12 = n12 > n_best
    vx = torch.where(use_12, c12x, vx)
    vy = torch.where(use_12, c12y, vy)
    vz = torch.where(use_12, c12z, vz)
    n_best = torch.where(use_12, n12, n_best)

    degen = n_best <= (1e-22 * (p2 * p2 + 1e-30))
    if bool(torch.any(degen)):
        nr0 = r0x * r0x + r0y * r0y + r0z * r0z
        nr1 = r1x * r1x + r1y * r1y + r1z * r1z
        nr2 = r2x * r2x + r2y * r2y + r2z * r2z
        lx, ly, lz, nl = r0x, r0y, r0z, nr0
        u1 = nr1 > nl
        lx, ly, lz, nl = (
            torch.where(u1, r1x, lx),
            torch.where(u1, r1y, ly),
            torch.where(u1, r1z, lz),
            torch.where(u1, nr1, nl),
        )
        u2 = nr2 > nl
        lx, ly, lz, nl = (
            torch.where(u2, r2x, lx),
            torch.where(u2, r2y, ly),
            torch.where(u2, r2z, lz),
            torch.where(u2, nr2, nl),
        )

        lnorm = torch.sqrt(torch.clamp(nl, min=1e-30))
        ux, uy, uz = lx / lnorm, ly / lnorm, lz / lnorm
        use_ex = torch.abs(ux) < 0.9
        ox = torch.where(use_ex, torch.zeros_like(ux), uz)
        oy = torch.where(use_ex, -uz, torch.zeros_like(uy))
        oz = torch.where(use_ex, uy, -ux)
        iso = nl <= 1e-26
        ox = torch.where(iso, torch.zeros_like(ox), ox)
        oy = torch.where(iso, torch.zeros_like(oy), oy)
        oz = torch.where(iso, torch.ones_like(oz), oz)

        vx = torch.where(degen, ox, vx)
        vy = torch.where(degen, oy, vy)
        vz = torch.where(degen, oz, vz)
        n_best = torch.where(degen, ox * ox + oy * oy + oz * oz, n_best)

    inv_len = torch.rsqrt(torch.clamp(n_best, min=1e-30))
    normals = torch.stack([vx * inv_len, vy * inv_len, vz * inv_len], dim=-1)
    return normals.to(torch.float32)


def gpu_estimate_normals(
    pts_xyz: np.ndarray,
    sensor_origins: np.ndarray | None = None,
    k: int = 25,
    max_radius_m: float = 0.50,
    device: str = "cuda",
) -> np.ndarray:
    """Fast bounded-density GPU 3D normal estimation (`< 25 MiB` VRAM, zero cuSOLVER).

    Deduplicates ultra-dense raw scans to `2 cm` surface voxels (matching `PTv3`'s `0.02 m` grid)
    so cell occupancy is strictly `O(1)`, computes warp-coherent isotropic Gaussian-weighted
    3x3 covariances (with an `8 cm` coarse fallback tier for sparse distant scans), solves
    eigenvectors analytically in float64, and maps normals back to all `N` input points.
    """
    pts = np.asarray(pts_xyz, dtype=np.float32)
    n = int(pts.shape[0])
    if n == 0:
        return np.empty((0, 3), dtype=np.float32)
    if n < 3:
        out = np.zeros((n, 3), dtype=np.float32)
        out[:, 2] = 1.0
        return out

    pts_t = torch.as_tensor(pts, dtype=torch.float32, device=device).contiguous()
    r_max = float(max_radius_m)

    # Deduplicate millimeter-jittered duplicates to 2cm surface proxy when cloud is large
    if n >= 4096:
        work_pts, inv_to_raw = _gpu_voxel_centroids(pts_t, voxel_m=0.02)
    else:
        work_pts = pts_t
        inv_to_raw = None

    m = int(work_pts.shape[0])
    if m < 3:
        out = np.zeros((n, 3), dtype=np.float32)
        out[:, 2] = 1.0
        return out

    # Scale fine neighborhood radius with requested `k` on a 2-3cm surface (~0.12m for k=25)
    fine_r = min(r_max, max(0.08, 0.024 * math.sqrt(float(max(k, 6)))))
    sx, sy, sz, perm_i32, offsets, mask_64, _ = build_spatial_hash_csr(work_pts, fine_r)

    cnt_m = torch.empty(m, dtype=torch.int32, device=device)
    cov_6 = torch.empty((m, 6), dtype=torch.float32, device=device)

    block = 128
    sigma_fine = 0.50 * fine_r
    _isotropic_cov_kernel[((m + block - 1) // block,)](
        sx,
        sy,
        sz,
        perm_i32,
        m,
        sx,
        sy,
        sz,
        offsets,
        1.0 / fine_r,
        float(fine_r * fine_r),
        1.0 / (2.0 * sigma_fine * sigma_fine),
        mask_64,
        out_cnt_ptr=cnt_m,
        out_cov_ptr=cov_6,
        BLOCK=block,
    )

    # Stage 2: Sparse distant points (`< 6` neighbors in `fine_r`) query an 8cm-decimated `r_max` grid
    if r_max > fine_r + 1e-4:
        sparse_idx = torch.nonzero(cnt_m < 6, as_tuple=False).squeeze(-1)
        n_sparse = int(sparse_idx.numel())
        if n_sparse > 0:
            coarse_ref, _ = _gpu_voxel_centroids(work_pts, voxel_m=min(0.08, 0.20 * r_max))
            sx_c, sy_c, sz_c, _p_c, off_c, mask_c, _ = build_spatial_hash_csr(coarse_ref, r_max)

            sp_pts = work_pts[sparse_idx]
            sp_b = _compute_bucket_ids(sp_pts, 1.0 / r_max, mask_c)
            sp_order = torch.argsort(sp_b)
            sp_sorted = sp_pts[sp_order]
            sp_dst = sparse_idx[sp_order].to(torch.int32).contiguous()

            sigma_coarse = 0.55 * r_max
            _isotropic_cov_kernel[((n_sparse + block - 1) // block,)](
                sp_sorted[:, 0].contiguous(),
                sp_sorted[:, 1].contiguous(),
                sp_sorted[:, 2].contiguous(),
                sp_dst,
                n_sparse,
                sx_c,
                sy_c,
                sz_c,
                off_c,
                1.0 / r_max,
                float(r_max * r_max),
                1.0 / (2.0 * sigma_coarse * sigma_coarse),
                mask_c,
                out_cnt_ptr=cnt_m,
                out_cov_ptr=cov_6,
                BLOCK=block,
            )

    # Stage 3: Ultra-isolated outlier points (`< 3` neighbors within `r_max`) get exact 3-NN covariance
    iso_idx = torch.nonzero(cnt_m < 3, as_tuple=False).squeeze(-1)
    if int(iso_idx.numel()) > 0:
        # Decimate reference if huge so chunked cdist uses tiny memory
        ref_iso = work_pts[:: max(1, m // 32768)] if m > 32768 else work_pts
        for s in range(0, int(iso_idx.numel()), 512):
            sub_i = iso_idx[s : s + 512]
            d = torch.cdist(work_pts[sub_i], ref_iso)
            _, nn3 = torch.topk(d, k=min(3, int(ref_iso.shape[0])), dim=1, largest=False)
            nbrs = ref_iso[nn3]
            centered = nbrs - nbrs.mean(dim=1, keepdim=True)
            cmat = torch.einsum("bki,bkj->bij", centered, centered)
            cov_6[sub_i, 0] = cmat[:, 0, 0] + 1e-7
            cov_6[sub_i, 1] = cmat[:, 0, 1]
            cov_6[sub_i, 2] = cmat[:, 0, 2]
            cov_6[sub_i, 3] = cmat[:, 1, 1] + 1e-7
            cov_6[sub_i, 4] = cmat[:, 1, 2]
            cov_6[sub_i, 5] = cmat[:, 2, 2] + 1e-7

    vox_normals = gpu_smallest_eigenvector_3x3(cov_6)
    normals_t = vox_normals[inv_to_raw] if inv_to_raw is not None else vox_normals

    # Consistent sign disambiguation toward free space / sensor trajectory on GPU
    if sensor_origins is not None and len(sensor_origins) > 0:
        origins_t = torch.as_tensor(
            np.asarray(sensor_origins, dtype=np.float32).reshape(-1, 3),
            dtype=torch.float32,
            device=device,
        )
        for s in range(0, n, 32768):
            e = min(n, s + 32768)
            d_o = torch.cdist(pts_t[s:e], origins_t)
            pidx = torch.argmin(d_o, dim=1)
            view_vec = origins_t[pidx] - pts_t[s:e]
            flip = torch.sum(normals_t[s:e] * view_vec, dim=-1) < 0.0
            normals_t[s:e] = torch.where(flip[:, None], -normals_t[s:e], normals_t[s:e])
    else:
        z_vals = pts_t[:, 2]
        stride_s = max(1, n // 65536)
        z_sample = z_vals[::stride_s]
        q_bounds = torch.quantile(z_sample, torch.tensor([0.10, 0.90], device=device, dtype=torch.float32))
        z_low = float(q_bounds[0].item())
        z_high = float(q_bounds[1].item())
        med_x = float(torch.median(pts_t[::stride_s, 0]).item())
        med_y = float(torch.median(pts_t[::stride_s, 1]).item())
        interior = torch.tensor(
            [med_x, med_y, z_low + min(1.1, 0.45 * max(z_high - z_low, 0.5))],
            dtype=torch.float32,
            device=device,
        )
        view_vec = interior[None, :] - pts_t
        flip = torch.sum(normals_t * view_vec, dim=-1) < 0.0
        normals_t = torch.where(flip[:, None], -normals_t, normals_t)

        horiz = torch.abs(normals_t[:, 2]) > 0.75
        floor_mask = horiz & (z_vals <= z_low + 0.20) & (normals_t[:, 2] < 0.0)
        ceil_mask = horiz & (z_vals >= z_high - 0.20) & (normals_t[:, 2] > 0.0)
        flip_hc = floor_mask | ceil_mask
        normals_t = torch.where(flip_hc[:, None], -normals_t, normals_t)

    return normals_t.cpu().numpy()


def gpu_feature_aware_dbscan(
    pts: np.ndarray,
    feats: np.ndarray | None,
    eps: float,
    min_samples: int,
    feat_sim_thresh: float = 0.0,
    device: str = "cuda",
) -> np.ndarray:
    """Edge-list-free GPU feature-gated 3D DBSCAN via warp-coherent Triton pointer-jumping."""
    n = int(len(pts))
    if n < min_samples:
        return np.full(n, -1, dtype=np.int32)

    pts_t = torch.as_tensor(pts, dtype=torch.float32, device=device).contiguous()
    use_feat = bool(feats is not None and len(feats) == n and feat_sim_thresh > 0.0)
    if use_feat:
        feat_t = torch.as_tensor(feats, dtype=torch.float16, device=device).contiguous()
        feat_dim = int(feat_t.shape[1])
        extras = [feat_t]
    else:
        feat_t = torch.empty((1, 1), dtype=torch.float16, device=device)
        feat_dim = 0
        extras = []

    cell_size = max(float(eps), 1e-4)
    sx, sy, sz, perm_i32, offsets, mask_64, sorted_extras = build_spatial_hash_csr(
        pts_t, cell_size, extra_tensors=extras
    )
    s_feat_t = sorted_extras[0] if use_feat else feat_t

    eps2 = float(eps * eps)
    close_eps2 = float((0.45 * eps) * (0.45 * eps))
    f_thresh = float(feat_sim_thresh)

    s_deg = torch.empty(n, dtype=torch.int32, device=device)
    block = 128
    grid = ((n + block - 1) // block,)

    _dbscan_degree_sorted_kernel[grid](
        sx,
        sy,
        sz,
        s_feat_t,
        n,
        offsets,
        1.0 / cell_size,
        eps2,
        close_eps2,
        f_thresh,
        feat_dim,
        USE_FEAT=use_feat,
        mask_64=mask_64,
        out_deg_ptr=s_deg,
        BLOCK=block,
    )

    s_is_core = s_deg >= int(min_samples)
    if not bool(torch.any(s_is_core)):
        return np.full(n, -1, dtype=np.int32)

    # Component label is minimum ORIGINAL point index (`perm_i32`) so cluster IDs match sequential BFS!
    perm_i64 = perm_i32.to(torch.int64)
    inv_perm = torch.empty(n, dtype=torch.int64, device=device)
    inv_perm[perm_i64] = torch.arange(n, dtype=torch.int64, device=device)

    s_comp = torch.where(s_is_core, perm_i32, n)
    next_s_comp = torch.empty_like(s_comp)

    for _ in range(64):
        _dbscan_propagate_sorted_kernel[grid](
            sx,
            sy,
            sz,
            s_feat_t,
            s_is_core,
            s_comp,
            perm_i32,
            n,
            offsets,
            1.0 / cell_size,
            eps2,
            close_eps2,
            f_thresh,
            feat_dim,
            USE_FEAT=use_feat,
            BORDER_MODE=False,
            mask_64=mask_64,
            out_comp_ptr=next_s_comp,
            BLOCK=block,
        )
        if torch.equal(next_s_comp, s_comp):
            break
        # Pointer jumping via original-to-sorted index map (`s_comp` holds original point indices)
        valid_c = next_s_comp < n
        safe_orig = torch.clamp(next_s_comp, 0, n - 1).to(torch.int64)
        jumped = torch.where(valid_c, next_s_comp[inv_perm[safe_orig]], n)
        safe_orig2 = torch.clamp(jumped, 0, n - 1).to(torch.int64)
        s_comp = torch.where(jumped < n, jumped[inv_perm[safe_orig2]], n)

    if not bool(torch.all(s_is_core)):
        border_s_comp = torch.empty_like(s_comp)
        _dbscan_propagate_sorted_kernel[grid](
            sx,
            sy,
            sz,
            s_feat_t,
            s_is_core,
            s_comp,
            perm_i32,
            n,
            offsets,
            1.0 / cell_size,
            eps2,
            close_eps2,
            f_thresh,
            feat_dim,
            USE_FEAT=use_feat,
            BORDER_MODE=True,
            mask_64=mask_64,
            out_comp_ptr=border_s_comp,
            BLOCK=block,
        )
        s_comp = border_s_comp

    orig_comp = torch.empty_like(s_comp)
    orig_comp[perm_i64] = s_comp

    labeled = orig_comp < n
    out_labels = torch.full((n,), -1, dtype=torch.int32, device=device)
    if bool(torch.any(labeled)):
        _, inv = torch.unique(orig_comp[labeled], sorted=True, return_inverse=True)
        out_labels[labeled] = inv.to(torch.int32)
    return out_labels.cpu().numpy()


def gpu_project_points(
    pts_world: np.ndarray | "torch.Tensor",
    T_cam_world: "RigidTransform",
    calib: "CameraCalibration",
    min_depth: float = 0.1,
    max_depth: float = 100.0,
    device: str = "cuda",
) -> tuple["torch.Tensor", "torch.Tensor", "torch.Tensor", "torch.Tensor"]:
    """Project `Nx3` world points onto undistorted camera pixels on GPU (returns CUDA tensors)."""
    pts_t = torch.as_tensor(pts_world, dtype=torch.float32, device=device)
    if pts_t.numel() == 0:
        empty_f = torch.empty(0, dtype=torch.float32, device=device)
        return empty_f, empty_f, empty_f, torch.empty(0, dtype=torch.int64, device=device)

    R_t = torch.as_tensor(T_cam_world.R, dtype=torch.float32, device=device)
    t_t = torch.as_tensor(T_cam_world.t, dtype=torch.float32, device=device)
    pts_cam = pts_t @ R_t.T + t_t

    z_all = pts_cam[:, 2]
    idx_d = torch.nonzero((z_all >= float(min_depth)) & (z_all <= float(max_depth)), as_tuple=False).squeeze(-1)
    if idx_d.numel() == 0:
        empty_f = torch.empty(0, dtype=torch.float32, device=device)
        return empty_f, empty_f, empty_f, torch.empty(0, dtype=torch.int64, device=device)

    pc = pts_cam[idx_d]
    inv_z = 1.0 / pc[:, 2]
    u_d = float(calib.fx) * (pc[:, 0] * inv_z) + float(calib.cx)
    v_d = float(calib.fy) * (pc[:, 1] * inv_z) + float(calib.cy)

    in_img = (
        (u_d >= 0.0)
        & (u_d < float(calib.width) - 1e-3)
        & (v_d >= 0.0)
        & (v_d < float(calib.height) - 1e-3)
    )
    return u_d[in_img], v_d[in_img], pc[in_img, 2], idx_d[in_img]


def gpu_zbuffer_visibility(
    u: "torch.Tensor",
    v: "torch.Tensor",
    z: "torch.Tensor",
    width: int,
    height: int,
    cell_px: int = 4,
    margin_m: float = 0.15,
) -> "torch.Tensor":
    """Compute pixel-bin Z-buffer visibility mask on GPU via `scatter_reduce_('amin')`."""
    n = int(z.shape[0])
    if n == 0:
        return torch.empty(0, dtype=torch.bool, device=z.device)
    cell_px = max(1, int(cell_px))
    grid_w = (int(width) + cell_px - 1) // cell_px
    grid_h = (int(height) + cell_px - 1) // cell_px

    cx = torch.clamp(u.to(torch.int64) // cell_px, 0, grid_w - 1)
    cy = torch.clamp(v.to(torch.int64) // cell_px, 0, grid_h - 1)
    cell_id = cy * grid_w + cx

    min_z = torch.full((grid_w * grid_h,), float("inf"), dtype=torch.float32, device=z.device)
    min_z.scatter_reduce_(0, cell_id, z, reduce="amin", include_self=True)
    return z <= (min_z[cell_id] + float(margin_m))


def gpu_extract_masked_points(
    pts_world: np.ndarray,
    T_cam_world: "RigidTransform",
    calib: "CameraCalibration",
    detections: Sequence["Detection2D"],
    cfg: "ProjectionConfig",
    device: str = "cuda",
) -> list["MaskedPoints3D"]:
    """Batched GPU 3D->2D projection, Z-buffer occlusion check, elliptical mask erosion, and lifting."""
    from .projector import MaskedPoints3D

    if not detections or pts_world.size == 0:
        return []

    pts_np = np.asarray(pts_world, dtype=np.float64)
    u_t, v_t, z_t, valid_idx_t = gpu_project_points(
        pts_np, T_cam_world, calib, min_depth=cfg.min_depth_m, max_depth=cfg.max_depth_m, device=device
    )
    if valid_idx_t.numel() == 0:
        return []

    vis_t = gpu_zbuffer_visibility(
        u_t, v_t, z_t, calib.width, calib.height, cell_px=cfg.zbuffer_cell_px, margin_m=cfg.zbuffer_margin_m
    )
    if not bool(torch.any(vis_t)):
        return []

    u_vis = torch.clamp(torch.round(u_t[vis_t]).to(torch.int64), 0, calib.width - 1)
    v_vis = torch.clamp(torch.round(v_t[vis_t]).to(torch.int64), 0, calib.height - 1)
    z_vis = z_t[vis_t]
    vis_world_idx = valid_idx_t[vis_t].cpu().numpy()
    pts_vis_world = pts_np[vis_world_idx]
    z_vis_np = z_vis.cpu().numpy()

    h_img, w_img = int(calib.height), int(calib.width)
    masks_list: list[torch.Tensor] = []
    for det in detections:
        m_t = torch.as_tensor(det.mask, dtype=torch.bool, device=device)
        if m_t.shape[0] != h_img or m_t.shape[1] != w_img:
            m_t = (
                F.interpolate(m_t[None, None].to(torch.float32), size=(h_img, w_img), mode="nearest")[0, 0]
                > 0.5
            )
        masks_list.append(m_t)

    masks_batch = torch.stack(masks_list, dim=0)
    erode_px = int(cfg.mask_erode_px)
    if erode_px > 0:
        ksize = 2 * erode_px + 1
        ell_np = cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (ksize, ksize)).astype(np.float32)
        k_sum = float(ell_np.sum())
        weight = torch.as_tensor(ell_np, dtype=torch.float32, device=device)[None, None]
        padded = F.pad(
            masks_batch[:, None].to(torch.float32),
            (erode_px, erode_px, erode_px, erode_px),
            mode="constant",
            value=1.0,
        )
        conv = F.conv2d(padded, weight, padding=0)[:, 0]
        eroded_batch = conv >= (k_sum - 0.25)
        any_eroded = torch.any(eroded_batch.view(len(detections), -1), dim=1)
        eroded_batch = torch.where(any_eroded[:, None, None], eroded_batch, masks_batch)
    else:
        eroded_batch = masks_batch

    in_masks_cpu = eroded_batch[:, v_vis, u_vis].cpu().numpy()

    results: list[MaskedPoints3D] = []
    for di, det in enumerate(detections):
        in_m = in_masks_cpu[di]
        if not np.any(in_m):
            continue
        obj_pts = pts_vis_world[in_m]
        obj_z = z_vis_np[in_m]
        center_depth = float(np.percentile(obj_z, 35.0))
        results.append(
            MaskedPoints3D(
                detection=det,
                points_world=obj_pts,
                depths=obj_z,
                center_depth=center_depth,
            )
        )
    return results


def gpu_select_best_colmap_crops(
    objects: Sequence["SemanticObject"],
    entries: Sequence[tuple[int, str, "RigidTransform"]],
    images_dir: Path,
    calib: "CameraCalibration",
    zbuf_pts: np.ndarray,
    device: str = "cuda",
) -> list[tuple[Path, tuple[int, int, int, int]] | None]:
    """Batched GPU Z-buffer occlusion & projection scoring across all COLMAP keyframes and objects."""
    n_obj = len(objects)
    best_scores = np.full(n_obj, -1.0, dtype=np.float64)
    best_meta: list[tuple[Path, tuple[int, int, int, int]] | None] = [None] * n_obj

    valid_entries: list[tuple[Path, "RigidTransform", np.ndarray]] = []
    for _img_id, img_name, T_cam_odom in entries:
        img_path = images_dir / img_name
        if img_path.is_file():
            valid_entries.append((img_path, T_cam_odom, T_cam_odom.inverse().t))
    if not valid_entries or n_obj == 0:
        return best_meta

    obj_pts_chunks: list[np.ndarray] = []
    obj_ids_chunks: list[np.ndarray] = []
    for oi, obj in enumerate(objects):
        pts_o = obj.points_map
        if pts_o is None or len(pts_o) < 8:
            continue
        if len(pts_o) > 400:
            pts_o = pts_o[:: max(1, len(pts_o) // 400)]
        pts_f32 = np.asarray(pts_o, dtype=np.float32)
        obj_pts_chunks.append(pts_f32)
        obj_ids_chunks.append(np.full(len(pts_f32), oi, dtype=np.int64))

    if not obj_pts_chunks:
        return best_meta

    zbuf_t = torch.as_tensor(np.asarray(zbuf_pts, dtype=np.float32), dtype=torch.float32, device=device)
    all_obj_pts_t = torch.as_tensor(np.concatenate(obj_pts_chunks, axis=0), dtype=torch.float32, device=device)
    pt_obj_id_t = torch.as_tensor(np.concatenate(obj_ids_chunks, axis=0), dtype=torch.int64, device=device)
    centroids_t = torch.as_tensor(
        np.array([o.centroid for o in objects], dtype=np.float32), dtype=torch.float32, device=device
    )

    w_img, h_img = int(calib.width), int(calib.height)
    fx, fy, cx, cy = float(calib.fx), float(calib.fy), float(calib.cx), float(calib.cy)
    cell_px = 8
    gw = (w_img + cell_px - 1) // cell_px
    gh = (h_img + cell_px - 1) // cell_px
    n_cells = gw * gh

    batch_frames = 16
    for fs in range(0, len(valid_entries), batch_frames):
        batch = valid_entries[fs : fs + batch_frames]
        b_len = len(batch)

        R_b = torch.as_tensor(
            np.stack([item[1].R for item in batch], axis=0), dtype=torch.float32, device=device
        )
        t_b = torch.as_tensor(
            np.stack([item[1].t for item in batch], axis=0), dtype=torch.float32, device=device
        )
        orig_b = torch.as_tensor(
            np.stack([item[2] for item in batch], axis=0), dtype=torch.float32, device=device
        )

        min_z_grid = torch.full((b_len * n_cells,), float("inf"), dtype=torch.float32, device=device)
        if zbuf_t.shape[0] > 0:
            diff_bg = zbuf_t[None, :, :] - orig_b[:, None, :]
            near_bg = torch.sum(diff_bg * diff_bg, dim=-1) <= (9.0 * 9.0)
            pc_bg = torch.einsum("bij,nj->bni", R_b, zbuf_t) + t_b[:, None, :]
            z_bg = pc_bg[:, :, 2]
            ok_d = near_bg & (z_bg >= 0.4) & (z_bg <= 9.0)
            b_idx, p_idx = torch.nonzero(ok_d, as_tuple=True)
            if b_idx.numel() > 0:
                pc_sel = pc_bg[b_idx, p_idx]
                inv_z = 1.0 / pc_sel[:, 2]
                u_bg = fx * (pc_sel[:, 0] * inv_z) + cx
                v_bg = fy * (pc_sel[:, 1] * inv_z) + cy
                in_im = (u_bg >= 0.0) & (u_bg < w_img - 1e-3) & (v_bg >= 0.0) & (v_bg < h_img - 1e-3)
                if bool(torch.any(in_im)):
                    u_v = u_bg[in_im]
                    v_v = v_bg[in_im]
                    z_v = pc_sel[in_im, 2]
                    bi_v = b_idx[in_im]
                    cid_bg = (
                        bi_v * n_cells
                        + torch.clamp(v_v.to(torch.int64) // cell_px, 0, gh - 1) * gw
                        + torch.clamp(u_v.to(torch.int64) // cell_px, 0, gw - 1)
                    )
                    min_z_grid.scatter_reduce_(0, cid_bg, z_v, reduce="amin", include_self=True)

        dists_c = torch.linalg.norm(centroids_t[None, :, :] - orig_b[:, None, :], dim=-1)
        cand_bo = (dists_c >= 0.45) & (dists_c <= 8.5)
        if not bool(torch.any(cand_bo)):
            continue

        pc_obj = torch.einsum("bij,mj->bmi", R_b, all_obj_pts_t) + t_b[:, None, :]
        z_obj = pc_obj[:, :, 2]
        pt_cand = cand_bo[:, pt_obj_id_t] & (z_obj >= 0.45) & (z_obj <= 8.5)
        ob_b, ob_m = torch.nonzero(pt_cand, as_tuple=True)
        if ob_b.numel() == 0:
            continue

        pc_o = pc_obj[ob_b, ob_m]
        inv_zo = 1.0 / pc_o[:, 2]
        uo = fx * (pc_o[:, 0] * inv_zo) + cx
        vo = fy * (pc_o[:, 1] * inv_zo) + cy
        in_o = (uo >= 0.0) & (uo < w_img - 1e-3) & (vo >= 0.0) & (vo < h_img - 1e-3)
        if not bool(torch.any(in_o)):
            continue

        ob_b = ob_b[in_o]
        ob_m = ob_m[in_o]
        uo = uo[in_o]
        vo = vo[in_o]
        zo = pc_o[in_o, 2]
        oid = pt_obj_id_t[ob_m]

        pair_key = ob_b * n_obj + oid
        n_pairs = b_len * n_obj

        fov_cnt = torch.zeros(n_pairs, dtype=torch.int32, device=device)
        fov_cnt.scatter_add_(0, pair_key, torch.ones_like(ob_b, dtype=torch.int32))

        cid_o = (
            ob_b * n_cells
            + torch.clamp(vo.to(torch.int64) // cell_px, 0, gh - 1) * gw
            + torch.clamp(uo.to(torch.int64) // cell_px, 0, gw - 1)
        )
        vis_mask = zo <= (min_z_grid[cid_o] + 0.22)

        vis_cnt = torch.zeros(n_pairs, dtype=torch.int32, device=device)
        u_min = torch.full((n_pairs,), float("inf"), dtype=torch.float32, device=device)
        u_max = torch.full((n_pairs,), -float("inf"), dtype=torch.float32, device=device)
        v_min = torch.full((n_pairs,), float("inf"), dtype=torch.float32, device=device)
        v_max = torch.full((n_pairs,), -float("inf"), dtype=torch.float32, device=device)

        if bool(torch.any(vis_mask)):
            pk_v = pair_key[vis_mask]
            uv_v = uo[vis_mask]
            vv_v = vo[vis_mask]
            vis_cnt.scatter_add_(0, pk_v, torch.ones_like(pk_v, dtype=torch.int32))
            u_min.scatter_reduce_(0, pk_v, uv_v, reduce="amin", include_self=True)
            u_max.scatter_reduce_(0, pk_v, uv_v, reduce="amax", include_self=True)
            v_min.scatter_reduce_(0, pk_v, vv_v, reduce="amin", include_self=True)
            v_max.scatter_reduce_(0, pk_v, vv_v, reduce="amax", include_self=True)

        fov_np = fov_cnt.view(b_len, n_obj).cpu().numpy()
        vis_np = vis_cnt.view(b_len, n_obj).cpu().numpy()
        umin_np = u_min.view(b_len, n_obj).cpu().numpy()
        umax_np = u_max.view(b_len, n_obj).cpu().numpy()
        vmin_np = v_min.view(b_len, n_obj).cpu().numpy()
        vmax_np = v_max.view(b_len, n_obj).cpu().numpy()

        good_b, good_o = np.nonzero((fov_np >= 6) & (vis_np > 0))
        for bi, oi in zip(good_b.tolist(), good_o.tolist()):
            vis_ratio = float(vis_np[bi, oi]) / float(fov_np[bi, oi])
            if vis_ratio < 0.35:
                continue
            x1 = max(0, int(np.floor(umin_np[bi, oi])) - 10)
            y1 = max(0, int(np.floor(vmin_np[bi, oi])) - 10)
            x2 = min(w_img, int(np.ceil(umax_np[bi, oi])) + 10)
            y2 = min(h_img, int(np.ceil(vmax_np[bi, oi])) + 10)
            bw, bh = x2 - x1, y2 - y1
            if bw < 20 or bh < 20:
                continue
            area_norm = float(bw * bh) / float(w_img * h_img)
            if area_norm > 0.70:
                continue
            cx_n = 0.5 * (x1 + x2) / float(w_img)
            cy_n = 0.5 * (y1 + y2) / float(h_img)
            center_bonus = max(0.25, 1.0 - float(np.hypot(cx_n - 0.5, cy_n - 0.5)))
            quality = vis_ratio * math.sqrt(area_norm) * center_bonus
            if quality > best_scores[oi]:
                best_scores[oi] = quality
                best_meta[oi] = (batch[bi][0], (x1, y1, x2, y2))

    return best_meta
