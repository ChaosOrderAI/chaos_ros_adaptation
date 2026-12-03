/* Go2 FAST-LIVO2 Live Mapping & 3D Semantic Map WebGL Visualizer (zero CDN deps). */
(() => {
  "use strict";

  // ==================== Minimal Column-Major Mat4 Math ====================
  function mat4Perspective(fovRad, aspect, near, far) {
    const f = 1.0 / Math.tan(fovRad * 0.5);
    const nf = 1.0 / (near - far);
    const out = new Float32Array(16);
    out[0] = f / aspect;
    out[5] = f;
    out[10] = (far + near) * nf;
    out[11] = -1.0;
    out[14] = 2.0 * far * near * nf;
    return out;
  }

  function mat4LookAt(eye, target, up) {
    let zx = eye[0] - target[0];
    let zy = eye[1] - target[1];
    let zz = eye[2] - target[2];
    let len = Math.hypot(zx, zy, zz) || 1.0;
    zx /= len; zy /= len; zz /= len;

    let xx = up[1] * zz - up[2] * zy;
    let xy = up[2] * zx - up[0] * zz;
    let xz = up[0] * zy - up[1] * zx;
    len = Math.hypot(xx, xy, xz);
    if (len < 1e-6) {
      xx = 1; xy = 0; xz = 0;
    } else {
      xx /= len; xy /= len; xz /= len;
    }

    const yx = zy * xz - zz * xy;
    const yy = zz * xx - zx * xz;
    const yz = zx * xy - zy * xx;

    const out = new Float32Array(16);
    out[0] = xx; out[4] = xy; out[8] = xz; out[12] = -(xx * eye[0] + xy * eye[1] + xz * eye[2]);
    out[1] = yx; out[5] = yy; out[9] = yz; out[13] = -(yx * eye[0] + yy * eye[1] + yz * eye[2]);
    out[2] = zx; out[6] = zy; out[10] = zz; out[14] = -(zx * eye[0] + zy * eye[1] + zz * eye[2]);
    out[3] = 0;  out[7] = 0;  out[11] = 0;  out[15] = 1;
    return out;
  }

  function mat4Mul(a, b) {
    const out = new Float32Array(16);
    for (let c = 0; c < 4; c++) {
      for (let r = 0; r < 4; r++) {
        out[c * 4 + r] =
          a[0 * 4 + r] * b[c * 4 + 0] +
          a[1 * 4 + r] * b[c * 4 + 1] +
          a[2 * 4 + r] * b[c * 4 + 2] +
          a[3 * 4 + r] * b[c * 4 + 3];
      }
    }
    return out;
  }

  function quatToRotMat(qw, qx, qy, qz) {
    const xx = qx * qx, yy = qy * qy, zz = qz * qz;
    const xy = qx * qy, xz = qx * qz, yz = qy * qz;
    const wx = qw * qx, wy = qw * qy, wz = qw * qz;
    return [
      [1 - 2 * (yy + zz), 2 * (xy - wz), 2 * (xz + wy)],
      [2 * (xy + wz), 1 - 2 * (xx + zz), 2 * (yz - wx)],
      [2 * (xz - wy), 2 * (yz + wx), 1 - 2 * (xx + yy)],
    ];
  }

  function mat4FromQuatTrans(qw, qx, qy, qz, tx, ty, tz) {
    const R = quatToRotMat(qw, qx, qy, qz);
    const m = new Float32Array(16);
    m[0] = R[0][0]; m[4] = R[0][1]; m[8]  = R[0][2]; m[12] = tx;
    m[1] = R[1][0]; m[5] = R[1][1]; m[9]  = R[1][2]; m[13] = ty;
    m[2] = R[2][0]; m[6] = R[2][1]; m[10] = R[2][2]; m[14] = tz;
    m[15] = 1.0;
    return m;
  }

  function mat4TransRotAxis(tx, ty, tz, axis, ang) {
    const c = Math.cos(ang), s = Math.sin(ang);
    const m = new Float32Array(16);
    m[12] = tx; m[13] = ty; m[14] = tz; m[15] = 1.0;
    if (axis === "x") {
      m[0] = 1; m[5] = c; m[9] = -s; m[6] = s; m[10] = c;
    } else if (axis === "y") {
      m[0] = c; m[8] = s; m[5] = 1; m[2] = -s; m[10] = c;
    } else {
      m[0] = c; m[4] = -s; m[1] = s; m[5] = c; m[10] = 1;
    }
    return m;
  }

  function mat4FromRpy(rx, ry, rz) {
    return mat4Mul(mat4TransRotAxis(0, 0, 0, "z", rz),
           mat4Mul(mat4TransRotAxis(0, 0, 0, "y", ry),
                   mat4TransRotAxis(0, 0, 0, "x", rx)));
  }

  function mat4InvRigid(m) {
    const inv = new Float32Array(16);
    inv[0] = m[0]; inv[4] = m[1]; inv[8]  = m[2];
    inv[1] = m[4]; inv[5] = m[5]; inv[9]  = m[6];
    inv[2] = m[8]; inv[6] = m[9]; inv[10] = m[10];
    const tx = m[12], ty = m[13], tz = m[14];
    inv[12] = -(m[0] * tx + m[1] * ty + m[2] * tz);
    inv[13] = -(m[4] * tx + m[5] * ty + m[6] * tz);
    inv[14] = -(m[8] * tx + m[9] * ty + m[10] * tz);
    inv[15] = 1.0;
    return inv;
  }

  function mat4TransformPt(m, p) {
    return [
      m[0] * p[0] + m[4] * p[1] + m[8]  * p[2] + m[12],
      m[1] * p[0] + m[5] * p[1] + m[9]  * p[2] + m[13],
      m[2] * p[0] + m[6] * p[1] + m[10] * p[2] + m[14],
    ];
  }

  function projectToScreen(mvp, p, width, height) {
    const x = mvp[0] * p[0] + mvp[4] * p[1] + mvp[8] * p[2] + mvp[12];
    const y = mvp[1] * p[0] + mvp[5] * p[1] + mvp[9] * p[2] + mvp[13];
    const z = mvp[2] * p[0] + mvp[6] * p[1] + mvp[10] * p[2] + mvp[14];
    const w = mvp[3] * p[0] + mvp[7] * p[1] + mvp[11] * p[2] + mvp[15];
    if (w <= 0.05) return null;
    const ndcX = x / w;
    const ndcY = y / w;
    const ndcZ = z / w;
    if (ndcZ < -1 || ndcZ > 1 || ndcX < -1.15 || ndcX > 1.15 || ndcY < -1.15 || ndcY > 1.15) return null;
    return {
      x: (ndcX * 0.5 + 0.5) * width,
      y: (1.0 - (ndcY * 0.5 + 0.5)) * height,
      depth: w,
    };
  }

  // ==================== WebGL Setup ====================
  const canvas = document.getElementById("glCanvas");
  const gl = canvas.getContext("webgl", { antialias: true, alpha: true });
  if (!gl) {
    document.getElementById("statusPill").textContent = "浏览器不支持 WebGL";
    return;
  }

  function compileShader(type, src) {
    const sh = gl.createShader(type);
    gl.shaderSource(sh, src);
    gl.compileShader(sh);
    if (!gl.getShaderParameter(sh, gl.COMPILE_STATUS)) {
      throw new Error(gl.getShaderInfoLog(sh) || "Shader compile error");
    }
    return sh;
  }

  function createProgram(vsSrc, fsSrc) {
    const prog = gl.createProgram();
    gl.attachShader(prog, compileShader(gl.VERTEX_SHADER, vsSrc));
    gl.attachShader(prog, compileShader(gl.FRAGMENT_SHADER, fsSrc));
    gl.linkProgram(prog);
    if (!gl.getProgramParameter(prog, gl.LINK_STATUS)) {
      throw new Error(gl.getProgramInfoLog(prog) || "Program link error");
    }
    return prog;
  }

  const ptProgram = createProgram(
    `
    attribute vec3 aPos;
    attribute vec3 aColor;
    uniform mat4 uMvp;
    uniform float uPointSize;
    uniform float uAlpha;
    uniform float uGain;
    varying vec3 vColor;
    varying float vAlpha;
    void main() {
      gl_Position = uMvp * vec4(aPos, 1.0);
      gl_PointSize = uPointSize;
      vColor = clamp(aColor * uGain, 0.0, 1.0);
      vAlpha = uAlpha;
    }
    `,
    `
    precision mediump float;
    varying vec3 vColor;
    varying float vAlpha;
    void main() {
      vec2 d = gl_PointCoord - vec2(0.5);
      if (dot(d, d) > 0.25) discard;
      gl_FragColor = vec4(vColor, vAlpha);
    }
    `
  );

  const lineProgram = createProgram(
    `
    attribute vec3 aPos;
    attribute vec3 aColor;
    uniform mat4 uMvp;
    varying vec3 vColor;
    void main() {
      gl_Position = uMvp * vec4(aPos, 1.0);
      vColor = aColor;
    }
    `,
    `
    precision mediump float;
    varying vec3 vColor;
    void main() {
      gl_FragColor = vec4(vColor, 1.0);
    }
    `
  );

  const ptLoc = {
    aPos: gl.getAttribLocation(ptProgram, "aPos"),
    aColor: gl.getAttribLocation(ptProgram, "aColor"),
    uMvp: gl.getUniformLocation(ptProgram, "uMvp"),
    uPointSize: gl.getUniformLocation(ptProgram, "uPointSize"),
    uAlpha: gl.getUniformLocation(ptProgram, "uAlpha"),
    uGain: gl.getUniformLocation(ptProgram, "uGain"),
  };

  const lineLoc = {
    aPos: gl.getAttribLocation(lineProgram, "aPos"),
    aColor: gl.getAttribLocation(lineProgram, "aColor"),
    uMvp: gl.getUniformLocation(lineProgram, "uMvp"),
  };

  // ==================== Dynamic GPU Point Cloud Buffer ====================
  class DynamicPointCloud {
    constructor(maxPts = 400000) {
      this.maxPts = maxPts;
      this.posArr = new Float32Array(maxPts * 3);
      this.colArr = new Float32Array(maxPts * 3);
      this.count = 0;
      this.posBuf = gl.createBuffer();
      this.colBuf = gl.createBuffer();
      gl.bindBuffer(gl.ARRAY_BUFFER, this.posBuf);
      gl.bufferData(gl.ARRAY_BUFFER, this.posArr.byteLength, gl.DYNAMIC_DRAW);
      gl.bindBuffer(gl.ARRAY_BUFFER, this.colBuf);
      gl.bufferData(gl.ARRAY_BUFFER, this.colArr.byteLength, gl.DYNAMIC_DRAW);
    }

    clear() {
      this.count = 0;
    }

    appendOrReplace(xyzF32, rgbU8, reset) {
      const nNew = xyzF32.length / 3;
      if (reset) this.count = 0;
      if (nNew === 0) return;

      if (this.count + nNew > this.maxPts) {
        // Shift old half out when exceeding GPU ring capacity
        const keep = Math.max(0, Math.min(this.count, this.maxPts - nNew));
        if (keep > 0) {
          const drop = this.count - keep;
          this.posArr.copyWithin(0, drop * 3, this.count * 3);
          this.colArr.copyWithin(0, drop * 3, this.count * 3);
        }
        this.count = keep;
        reset = true;
      }

      const take = Math.min(nNew, this.maxPts - this.count);
      const dst = this.count * 3;
      this.posArr.set(xyzF32.subarray(0, take * 3), dst);
      const inv255 = 1.0 / 255.0;
      for (let i = 0; i < take * 3; i++) {
        this.colArr[dst + i] = rgbU8[i] * inv255;
      }

      if (reset) {
        this.count += take;
        gl.bindBuffer(gl.ARRAY_BUFFER, this.posBuf);
        gl.bufferSubData(gl.ARRAY_BUFFER, 0, this.posArr.subarray(0, this.count * 3));
        gl.bindBuffer(gl.ARRAY_BUFFER, this.colBuf);
        gl.bufferSubData(gl.ARRAY_BUFFER, 0, this.colArr.subarray(0, this.count * 3));
      } else {
        gl.bindBuffer(gl.ARRAY_BUFFER, this.posBuf);
        gl.bufferSubData(gl.ARRAY_BUFFER, dst * 4, this.posArr.subarray(dst, dst + take * 3));
        gl.bindBuffer(gl.ARRAY_BUFFER, this.colBuf);
        gl.bufferSubData(gl.ARRAY_BUFFER, dst * 4, this.colArr.subarray(dst, dst + take * 3));
        this.count += take;
      }
    }
  }

  // ==================== App State ====================
  const state = {
    activeTab: "live", // "live" | "semantic" | "proj"
    mapId: null,
    scene: null,
    entityById: new Map(),
    filter: "all",
    selectedId: null,
    matchedIds: new Set(),
    projImages: [],
    projIndex: 0,
    clouds: {
      bg: { posBuf: gl.createBuffer(), colBuf: gl.createBuffer(), count: 0 },
      sem: { posBuf: gl.createBuffer(), colBuf: gl.createBuffer(), count: 0 },
      pan: { posBuf: gl.createBuffer(), colBuf: gl.createBuffer(), count: 0 },
      live: new DynamicPointCloud(1200000),
    },
    gridBuf: { posBuf: gl.createBuffer(), colBuf: gl.createBuffer(), count: 0 },
    overlayBuf: { posBuf: gl.createBuffer(), colBuf: gl.createBuffer(), count: 0 },
    liveLinesBuf: { posBuf: gl.createBuffer(), colBuf: gl.createBuffer(), count: 0 },
    live: {
      source: "auto",
      sinceSeq: 0,
      paused: false,
      follow: true,
      showPath: true,
      showBoxes: true,
      showVlm: true,
      preferVlmImg: true,
      ptSize: 2.5,
      lastImgSeq: 0,
      lastVlmImgSeq: 0,
      polling: false,
      pose: null,
      trunkPose: null,
      joints: null,
      path: [],
      plannedRoute: [],
      vlm: null,
      entities: [],
      semStep: -1,
      active: false,
    },
    cam: {
      target: [0.0, 0.0, 0.4],
      yaw: -0.75,
      pitch: 0.55,
      dist: 10.0,
      defaultTarget: [0.0, 0.0, 0.4],
      defaultDist: 10.0,
      flyAnim: null,
    },
    layers: {
      bgCloud: true,
      semCloud: false,
      panCloud: false,
      objects: true,
      structures: true,
      useObb: true,
      edges: false,
      standoff: false,
      labels: true,
      ptSize: 2.5,
      gain: 1.5,
    },
    lastMvp: null,
  };

  // ==================== Geometry Builders ====================
  function uploadLineBuffer(target, posArr, colArr) {
    gl.bindBuffer(gl.ARRAY_BUFFER, target.posBuf);
    gl.bufferData(gl.ARRAY_BUFFER, new Float32Array(posArr), gl.STATIC_DRAW);
    gl.bindBuffer(gl.ARRAY_BUFFER, target.colBuf);
    gl.bufferData(gl.ARRAY_BUFFER, new Float32Array(colArr), gl.STATIC_DRAW);
    target.count = posArr.length / 3;
  }

  const go2Urdf = { ready: false, vbos: {}, legs: [], defaultJoints: {} };
  const lingaoUrdf = {
    ready: false, vbos: {}, earthSpace: 0.055, wheels: [],
    mounts: {
      imu_mount_xyz: [0.14, 0.0, 0.24],
      imu_mount_rpy: [0.0, 0.436, 0.0],
      camera_mount_xyz: [0.16, 0.0, 0.15],
      camera_mount_rpy: [0.0, 0.0, 0.0],
    },
  };

  function currentGridFloorZ() {
    if (state.activeTab === "live") {
      const urdfSel = document.getElementById("urdfModelSelect")?.value || "lingao";
      if (urdfSel === "lingao") {
        const imuZ = lingaoUrdf.mounts?.imu_mount_xyz?.[2] ?? 0.24;
        const earth = lingaoUrdf.earthSpace ?? 0.055;
        return -(earth + imuZ);
      }
    }
    return -0.01;
  }

  function buildMetricGrid(halfExtent = 20, step = 1.0, zFloor = null) {
    const zg = zFloor != null ? zFloor : currentGridFloorZ();
    const pos = [];
    const col = [];
    const pushLine = (a, b, c) => {
      pos.push(a[0], a[1], a[2], b[0], b[1], b[2]);
      col.push(c[0], c[1], c[2], c[0], c[1], c[2]);
    };
    const cMinor = [0.15, 0.19, 0.25];
    const cMajor = [0.23, 0.29, 0.37];
    for (let i = -halfExtent; i <= halfExtent; i++) {
      const v = i * step;
      const c = i % 5 === 0 ? cMajor : cMinor;
      pushLine([v, -halfExtent * step, zg], [v, halfExtent * step, zg], c);
      pushLine([-halfExtent * step, v, zg], [halfExtent * step, v, zg], c);
    }
    const za = zg + 0.02;
    pushLine([0, 0, za], [1.2, 0, za], [0.95, 0.25, 0.25]);
    pushLine([0, 0, za], [0, 1.2, za], [0.25, 0.90, 0.35]);
    pushLine([0, 0, za], [0, 0, za + 1.20], [0.25, 0.55, 0.98]);
    uploadLineBuffer(state.gridBuf, pos, col);
  }

  function computeLingaoFrames() {
    const im = lingaoUrdf.mounts?.imu_mount_xyz || [0.14, 0.0, 0.24];
    const ir = lingaoUrdf.mounts?.imu_mount_rpy || [0.0, 0.436, 0.0];
    const cm = lingaoUrdf.mounts?.camera_mount_xyz || [0.16, 0.0, 0.15];
    const cr = lingaoUrdf.mounts?.camera_mount_rpy || [0.0, 0.0, 0.0];

    const T_base_imu = mat4Mul(
      mat4TransRotAxis(im[0], im[1], im[2], "z", 0),
      mat4FromRpy(ir[0], ir[1], ir[2])
    );
    const T_base_cam = mat4Mul(
      mat4TransRotAxis(cm[0], cm[1], cm[2], "z", 0),
      mat4FromRpy(cr[0], cr[1], cr[2])
    );

    const bp = state.live.pose;
    let T_base, T_imu;
    if (bp) {
      // FAST-LIVO2 /aft_mapped_to_init is T_odom_imu (the pitched Mid-360 IMU in gravity-aligned odom).
      // Recover the flat chassis frame via T_odom_base = T_odom_imu * inv(T_base_imu)!
      T_imu = mat4FromQuatTrans(bp.qw, bp.qx, bp.qy, bp.qz, bp.x, bp.y, bp.z);
      T_base = mat4Mul(T_imu, mat4InvRigid(T_base_imu));
    } else {
      // Idle preview: flat chassis on ground, tilted LiDAR on top.
      T_base = mat4TransRotAxis(0, 0, -(im[2] || 0.24), "z", 0);
      T_imu = mat4Mul(T_base, T_base_imu);
    }
    const T_cam = mat4Mul(T_base, T_base_cam);
    return { T_base, T_imu, T_cam };
  }

  function rebuildLiveLines() {
    const pos = [];
    const col = [];
    const pushLine = (a, b, c) => {
      pos.push(a[0], a[1], a[2], b[0], b[1], b[2]);
      col.push(c[0], c[1], c[2], c[0], c[1], c[2]);
    };

    // Trajectory polyline
    if (state.live.showPath && state.live.path.length >= 2) {
      const cPath = [0.20, 0.86, 1.0];
      for (let i = 1; i < state.live.path.length; i++) {
        pushLine(state.live.path[i - 1], state.live.path[i], cPath);
      }
    }

    // Robot pose triad + camera frustum pyramid
    const p = state.live.pose;
    const urdfSel = document.getElementById("urdfModelSelect")?.value || "lingao";
    if (urdfSel === "lingao" && (p || lingaoUrdf.ready)) {
      const { T_base, T_cam } = computeLingaoFrames();
      const oBase = [T_base[12], T_base[13], T_base[14]];
      pushLine(oBase, mat4TransformPt(T_base, [0.55, 0, 0]), [1.0, 0.25, 0.25]);
      pushLine(oBase, mat4TransformPt(T_base, [0, 0.40, 0]), [0.25, 0.95, 0.35]);
      pushLine(oBase, mat4TransformPt(T_base, [0, 0, 0.40]), [0.30, 0.60, 1.0]);

      // Horizontal 37° x 31° front Hikrobot camera FOV frustum in amber
      const oCam = [T_cam[12], T_cam[13], T_cam[14]];
      const cF = [0.98, 0.78, 0.18];
      const f1 = mat4TransformPt(T_cam, [0.65, 0.22, 0.18]);
      const f2 = mat4TransformPt(T_cam, [0.65, -0.22, 0.18]);
      const f3 = mat4TransformPt(T_cam, [0.65, -0.22, -0.18]);
      const f4 = mat4TransformPt(T_cam, [0.65, 0.22, -0.18]);
      pushLine(oCam, f1, cF); pushLine(oCam, f2, cF); pushLine(oCam, f3, cF); pushLine(oCam, f4, cF);
      pushLine(f1, f2, cF); pushLine(f2, f3, cF); pushLine(f3, f4, cF); pushLine(f4, f1, cF);
    } else if (p) {
      const R = quatToRotMat(p.qw, p.qx, p.qy, p.qz);
      const o = [p.x, p.y, p.z];
      const toW = (v) => [
        o[0] + R[0][0] * v[0] + R[0][1] * v[1] + R[0][2] * v[2],
        o[1] + R[1][0] * v[0] + R[1][1] * v[1] + R[1][2] * v[2],
        o[2] + R[2][0] * v[0] + R[2][1] * v[1] + R[2][2] * v[2],
      ];
      // Robot body axes (0.55 m)
      pushLine(o, toW([0.65, 0, 0]), [1.0, 0.25, 0.25]);
      pushLine(o, toW([0, 0.45, 0]), [0.25, 0.95, 0.35]);
      pushLine(o, toW([0, 0, 0.45]), [0.30, 0.60, 1.0]);

      // Small forward FOV frustum indicator in amber
      const cF = [0.98, 0.78, 0.18];
      const f1 = toW([0.55, 0.24, 0.18]);
      const f2 = toW([0.55, -0.24, 0.18]);
      const f3 = toW([0.55, -0.24, -0.18]);
      const f4 = toW([0.55, 0.24, -0.18]);
      pushLine(o, f1, cF); pushLine(o, f2, cF); pushLine(o, f3, cF); pushLine(o, f4, cF);
      pushLine(f1, f2, cF); pushLine(f2, f3, cF); pushLine(f3, f4, cF); pushLine(f4, f1, cF);
    }

    // Live 3D object & landmark bounding boxes
    if (state.live.showBoxes && state.live.entities.length > 0) {
      for (const ent of state.live.entities) {
        const c255 = ent.color || [56, 189, 248];
        const rgb = [c255[0] / 255, c255[1] / 255, c255[2] / 255];
        const corners = ent.yaw_obb ? obbCorners(ent.yaw_obb) : aabbCorners(ent.aabb);
        boxEdgesFromCorners(corners, pos, col, rgb);
      }
    }

    // Gemma4 VLM 3D waypoints, sightline ray, and planner /initial_path route
    if (state.live.showVlm) {
      const route = state.live.plannedRoute || [];
      if (route.length >= 2) {
        const cRoute = [1.0, 0.62, 0.14];
        for (let i = 1; i < route.length; i++) {
          pushLine(route[i - 1], route[i], cRoute);
        }
      }
      const vlm = state.live.vlm;
      if (vlm && !vlm.stop && !vlm.done && Array.isArray(vlm.safe_wp_odom) && vlm.safe_wp_odom.length >= 4) {
        const [sx, sy, sz, syaw] = vlm.safe_wp_odom;
        const orig = Array.isArray(vlm.origin_odom) && vlm.origin_odom.length >= 3
          ? vlm.origin_odom
          : (p ? [p.x, p.y, p.z] : [sx, sy, sz]);
        // Cyan sightline from p(t_img) to safe waypoint
        pushLine(orig, [sx, sy, sz], [0.22, 0.88, 1.0]);

        // Bright green diamond + vertical beacon + heading arrow at safe_wp_odom
        const cSafe = [0.18, 0.96, 0.42];
        const r = 0.22;
        const d0 = [sx + r, sy, sz], d1 = [sx, sy + r, sz], d2 = [sx - r, sy, sz], d3 = [sx, sy - r, sz];
        pushLine(d0, d1, cSafe); pushLine(d1, d2, cSafe); pushLine(d2, d3, cSafe); pushLine(d3, d0, cSafe);
        pushLine([sx, sy, sz], [sx, sy, sz + 0.55], cSafe);
        pushLine([sx, sy, sz + 0.04], [sx + 0.48 * Math.cos(syaw), sy + 0.48 * Math.sin(syaw), sz + 0.04], cSafe);

        // Red diamond at raw VLM proposal when clamped or pulled back before wall
        if ((vlm.was_clamped || vlm.was_pulled_back) && Array.isArray(vlm.raw_wp_odom) && vlm.raw_wp_odom.length >= 3) {
          const [rx, ry, rz] = vlm.raw_wp_odom;
          const cRaw = [1.0, 0.28, 0.28];
          const rr = 0.16;
          pushLine([rx + rr, ry, rz], [rx, ry + rr, rz], cRaw);
          pushLine([rx, ry + rr, rz], [rx - rr, ry, rz], cRaw);
          pushLine([rx - rr, ry, rz], [rx, ry - rr, rz], cRaw);
          pushLine([rx, ry - rr, rz], [rx + rr, ry, rz], cRaw);
          pushLine([sx, sy, sz], [rx, ry, rz], [0.95, 0.38, 0.38]);
        }
      }
    }

    uploadLineBuffer(state.liveLinesBuf, pos, col);
  }

  function boxEdgesFromCorners(corners, pos, col, rgb) {
    const pairs = [
      [0, 1], [1, 2], [2, 3], [3, 0],
      [4, 5], [5, 6], [6, 7], [7, 4],
      [0, 4], [1, 5], [2, 6], [3, 7],
    ];
    for (const [i, j] of pairs) {
      const a = corners[i];
      const b = corners[j];
      pos.push(a[0], a[1], a[2], b[0], b[1], b[2]);
      col.push(rgb[0], rgb[1], rgb[2], rgb[0], rgb[1], rgb[2]);
    }
  }

  function aabbCorners(aabb) {
    const [x0, y0, z0] = aabb.min;
    const [x1, y1, z1] = aabb.max;
    return [
      [x0, y0, z0], [x1, y0, z0], [x1, y1, z0], [x0, y1, z0],
      [x0, y0, z1], [x1, y0, z1], [x1, y1, z1], [x0, y1, z1],
    ];
  }

  function obbCorners(obb) {
    const [cx, cy, cz] = obb.center;
    const [hx, hy, hz] = [obb.extent[0] * 0.5, obb.extent[1] * 0.5, obb.extent[2] * 0.5];
    const c = Math.cos(obb.yaw_rad);
    const s = Math.sin(obb.yaw_rad);
    const local = [
      [-hx, -hy, -hz], [hx, -hy, -hz], [hx, hy, -hz], [-hx, hy, -hz],
      [-hx, -hy, hz], [hx, -hy, hz], [hx, hy, hz], [-hx, hy, hz],
    ];
    return local.map(([lx, ly, lz]) => [cx + c * lx - s * ly, cy + s * lx + c * ly, cz + lz]);
  }

  function getLabelColor01(label) {
    const map = state.scene?._ui?.label_colors || {};
    const rgb = map[label] || [56, 189, 248];
    return [rgb[0] / 255, rgb[1] / 255, rgb[2] / 255];
  }

  const ZH_LABELS = {
    chair: "椅子 chair",
    table: "桌子 table",
    desk: "办公桌 desk",
    sofa: "沙发 sofa",
    cabinet: "柜子 cabinet",
    shelf: "货架 shelf",
    "trash can": "垃圾桶 trash can",
    box: "箱子 box",
    cart: "推车 cart",
    monitor: "显示器 monitor",
    "fire extinguisher": "灭火器 extinguisher",
    "red toolbox": "工具箱 toolbox",
    sign: "标识牌 sign",
    backpack: "背包 backpack",
    bottle: "瓶子 bottle",
    "potted plant": "绿植 plant",
    floor: "地面 floor",
    stairs: "楼梯 stairs",
    wall: "墙面 wall",
    door: "门 door",
    window: "窗户 window",
    pillar: "柱子 pillar",
    corridor: "走廊 corridor",
    ramp: "坡道 ramp",
    ceiling: "天花板 ceiling",
    bed: "床 bed",
    printer: "打印机 printer",
    refrigerator: "冰箱 refrigerator",
    whiteboard: "白板 whiteboard",
    sink: "水槽 sink",
    toilet: "马桶 toilet",
    "ceiling light": "顶灯 light",
    curtain: "窗帘 curtain",
    counter: "台面 counter",
    furniture: "家具 furniture",
  };

  function escapeHtml(str) {
    return String(str ?? "")
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;")
      .replace(/'/g, "&#39;");
  }

  function displayLabel(lbl) {
    return ZH_LABELS[lbl] || lbl;
  }

  function getLabelCss(label) {
    const map = state.scene?._ui?.label_colors || {};
    const rgb = map[label] || [56, 189, 248];
    return `rgb(${rgb[0]}, ${rgb[1]}, ${rgb[2]})`;
  }

  function rebuildOverlayLines() {
    if (!state.scene) {
      uploadLineBuffer(state.overlayBuf, [], []);
      return;
    }
    const pos = [];
    const col = [];
    const pushLine = (a, b, c) => {
      pos.push(a[0], a[1], a[2], b[0], b[1], b[2]);
      col.push(c[0], c[1], c[2], c[0], c[1], c[2]);
    };

    if (state.layers.objects) {
      for (const obj of state.scene.objects || []) {
        let rgb = getLabelColor01(obj.label);
        if (obj.id === state.selectedId) rgb = [0.98, 0.85, 0.15];
        else if (state.matchedIds.has(obj.id)) rgb = [0.22, 0.80, 1.0];

        const corners = state.layers.useObb && obj.yaw_obb ? obbCorners(obj.yaw_obb) : aabbCorners(obj.aabb);
        boxEdgesFromCorners(corners, pos, col, rgb);

        if (state.layers.standoff && obj.nav_standoff_pose) {
          const sp = obj.nav_standoff_pose;
          const z = 0.05;
          const sc = obj.id === state.selectedId ? [0.20, 0.98, 0.45] : [0.15, 0.72, 0.38];
          const r = 0.16;
          const p0 = [sp.x + r, sp.y, z];
          const p1 = [sp.x, sp.y + r, z];
          const p2 = [sp.x - r, sp.y, z];
          const p3 = [sp.x, sp.y - r, z];
          pushLine(p0, p1, sc); pushLine(p1, p2, sc); pushLine(p2, p3, sc); pushLine(p3, p0, sc);
          const tip = [sp.x + 0.45 * Math.cos(sp.yaw_rad), sp.y + 0.45 * Math.sin(sp.yaw_rad), z];
          pushLine([sp.x, sp.y, z], tip, sc);
        }
      }
    }

    if (state.layers.structures) {
      const stuffRoomLabels = new Set(["floor", "wall", "ceiling"]);
      for (const st of state.scene.structures || []) {
        if (stuffRoomLabels.has(st.label) && st.id !== state.selectedId) continue;
        let rgb = [0.68, 0.55, 0.96];
        if (st.id === state.selectedId) rgb = [0.98, 0.85, 0.15];
        boxEdgesFromCorners(aabbCorners(st.aabb), pos, col, rgb);
      }
    }

    if (state.layers.edges) {
      const relColors = {
        on: [0.98, 0.72, 0.18],
        next_to: [0.20, 0.82, 0.95],
        near: [0.58, 0.45, 0.88],
      };
      for (const edge of state.scene.edges || []) {
        const a = state.entityById.get(edge.source);
        const b = state.entityById.get(edge.target);
        if (!a || !b) continue;
        const c = relColors[edge.relation] || [0.6, 0.6, 0.6];
        pushLine(a.centroid, b.centroid, c);
      }
    }

    uploadLineBuffer(state.overlayBuf, pos, col);
  }

  // ==================== Live FAST-LIVO2 Polling Loop (10+ Hz Single-Roundtrip) ====================
  const utf8Dec = new TextDecoder("utf-8");

  async function pollLiveOnce() {
    if (state.live.polling || state.activeTab !== "live") return;
    if (state.live.paused) return;
    state.live.polling = true;
    try {
      const url = `/api/live/frame?source=${encodeURIComponent(state.live.source)}&since=${state.live.sinceSeq}`;
      const fResp = await fetch(url);
      if (!fResp.ok) return;
      const ab = await fResp.arrayBuffer();
      if (ab.byteLength < 16) return;

      const dv = new DataView(ab);
      const jsonLen = dv.getUint32(0, true);
      const reset = dv.getUint32(4, true) !== 0;
      const latestSeq = dv.getUint32(8, true);
      const n = dv.getUint32(12, true);

      const st = JSON.parse(utf8Dec.decode(new Uint8Array(ab, 16, jsonLen)));

      document.getElementById("lmRos").textContent = st.ros_connected ? "已连接 (ROS 2)" : "未连接";
      document.getElementById("lmState").textContent = st.active
        ? `建图中 (${st.auto_source.toUpperCase()})`
        : "等待 FAST-LIVO2 话题...";
      document.getElementById("lmHz").textContent = `${(st.hz || 0).toFixed(1)} Hz`;
      document.getElementById("lmRgbPts").textContent = `${((st.rgb_points || 0) / 1000).toFixed(1)}k`;
      document.getElementById("lmLidarPts").textContent = `${((st.lidar_points || 0) / 1000).toFixed(1)}k`;
      document.getElementById("lmPathLen").textContent = `${(st.path || []).length} (KF ${st.saved_keyframes || 0})`;

      state.live.active = !!st.active;
      const o3d = st.online_3d || {};
      const semStateEl = document.getElementById("lmSemState");
      const semObjsEl = document.getElementById("lmSemObjs");
      if (semStateEl) {
        semStateEl.textContent = o3d.online_3d_active
          ? `${o3d.online_3d_model || "PTv3"} · ${Math.round(o3d.sem_latency_ms || 0)} ms`
          : (st.online_3d_enabled ? "就绪 (等待扫描)" : "已关闭");
      }
      if (semObjsEl) {
        semObjsEl.textContent = `${o3d.sem_objects || 0} 物体 / ${o3d.sem_structures || 0} 结构`;
      }
      if (Array.isArray(st.live_entities) && (o3d.sem_steps ?? 0) !== state.live.semStep) {
        state.live.semStep = o3d.sem_steps ?? 0;
        state.live.entities = st.live_entities;
        if (state.activeTab === "live") rebuildLiveLabels();
      }

      if (st.pose) {
        state.live.pose = st.pose;
        const urdfSel = document.getElementById("urdfModelSelect")?.value || "lingao";
        if (urdfSel === "lingao") {
          const { T_base } = computeLingaoFrames();
          const bx = T_base[12], by = T_base[13], bz = T_base[14];
          const byaw = Math.atan2(T_base[1], T_base[0]);
          document.getElementById("lmPose").textContent =
            `[${bx.toFixed(2)}, ${by.toFixed(2)}, ${bz.toFixed(2)}] m`;
          document.getElementById("lmYaw").textContent = `${((byaw * 180) / Math.PI).toFixed(1)}°`;
          if (state.live.follow && !dragMode) {
            state.cam.target = [bx, by, bz + 0.08];
          }
        } else {
          document.getElementById("lmPose").textContent =
            `[${st.pose.x.toFixed(2)}, ${st.pose.y.toFixed(2)}, ${st.pose.z.toFixed(2)}] m`;
          document.getElementById("lmYaw").textContent = `${((st.pose.yaw_rad * 180) / Math.PI).toFixed(1)}°`;
          if (state.live.follow && !dragMode) {
            state.cam.target = [st.pose.x, st.pose.y, st.pose.z];
          }
        }
      }
      if (st.trunk_pose) state.live.trunkPose = st.trunk_pose;
      if (st.joints) state.live.joints = st.joints;
      state.live.path = st.path || [];
      state.live.plannedRoute = st.planned_route || [];
      if (st.vlm) {
        state.live.vlm = st.vlm;
        updateVlmPanel(st.vlm);
      }
      rebuildLiveLines();

      if (!state.live.paused) {
        const ptsOffset = 16 + jsonLen;
        if (n > 0 || reset) {
          const xyz = new Float32Array(ab, ptsOffset, n * 3);
          const rgb = new Uint8Array(ab, ptsOffset + n * 12, n * 3);
          state.clouds.live.appendOrReplace(xyz, rgb, reset);
        }
        state.live.sinceSeq = latestSeq;

        if (state.live.preferVlmImg && st.has_vlm_img && st.vlm_img_seq !== state.live.lastVlmImgSeq) {
          state.live.lastVlmImgSeq = st.vlm_img_seq;
          const imgEl = document.getElementById("liveCamImg");
          const emptyEl = document.getElementById("liveCamEmpty");
          imgEl.src = `/api/vlm/grounded.jpg?seq=${st.vlm_img_seq}`;
          imgEl.classList.remove("hidden");
          emptyEl.classList.add("hidden");
          document.getElementById("liveImgSrc").textContent = `vlm_grounded (#${st.vlm_img_seq})`;
        } else if ((!state.live.preferVlmImg || !st.has_vlm_img) && st.has_image && st.image_seq !== state.live.lastImgSeq) {
          state.live.lastImgSeq = st.image_seq;
          const imgEl = document.getElementById("liveCamImg");
          const emptyEl = document.getElementById("liveCamEmpty");
          imgEl.src = `/api/live/image.jpg?seq=${st.image_seq}`;
          imgEl.classList.remove("hidden");
          emptyEl.classList.add("hidden");
          document.getElementById("liveImgSrc").textContent = st.image_source || "live";
        }
      }

      document.getElementById("statusPill").textContent = st.active
        ? `LIVE · ${(st.hz || 0).toFixed(1)} Hz · ${(state.clouds.live.count / 1000).toFixed(1)}k pts`
        : `LIVE 待机 · ROS2 ${st.ros_connected ? "就绪" : "未启"}`;
    } catch (_err) {
      // ignore transient poll failures
    } finally {
      state.live.polling = false;
    }
  }

  setInterval(pollLiveOnce, 85);

  // ==================== Offline Binary Cloud Loader ====================
  async function loadCloud(mapId, kind, targetBuf) {
    targetBuf.count = 0;
    const resp = await fetch(`/api/maps/${encodeURIComponent(mapId)}/cloud?kind=${kind}&max_points=1200000`);
    if (!resp.ok) return 0;
    const ab = await resp.arrayBuffer();
    if (ab.byteLength < 4) return 0;
    const dv = new DataView(ab);
    const n = dv.getUint32(0, true);
    if (n === 0 || ab.byteLength < 4 + n * 15) return 0;

    const xyzBytes = n * 12;
    const xyz = new Float32Array(ab, 4, n * 3);
    const rgbU8 = new Uint8Array(ab, 4 + xyzBytes, n * 3);
    const rgbF32 = new Float32Array(n * 3);
    const scale = 1.0 / 255.0;
    for (let i = 0; i < n * 3; i++) {
      rgbF32[i] = rgbU8[i] * scale;
    }

    gl.bindBuffer(gl.ARRAY_BUFFER, targetBuf.posBuf);
    gl.bufferData(gl.ARRAY_BUFFER, xyz, gl.STATIC_DRAW);
    gl.bindBuffer(gl.ARRAY_BUFFER, targetBuf.colBuf);
    gl.bufferData(gl.ARRAY_BUFFER, rgbF32, gl.STATIC_DRAW);
    targetBuf.count = n;
    return n;
  }

  // ==================== Semantic UI Rendering ====================
  const labelLayer = document.getElementById("labelLayer");
  const labelElements = new Map();

  function rebuildLabels() {
    labelLayer.innerHTML = "";
    labelElements.clear();
    if (!state.scene) return;

    const all = [
      ...(state.scene.objects || []).map((o) => ({ ...o, _kind: "object" })),
      ...(state.scene.structures || []).map((s) => ({ ...s, _kind: "structure" })),
    ];
    for (const ent of all) {
      const el = document.createElement("div");
      el.className = "label-tag";
      el.dataset.id = ent.id;
      el.innerHTML = `<span class="label-dot" style="background:${getLabelCss(ent.label)}"></span>${escapeHtml(displayLabel(ent.label))}`;
      el.addEventListener("click", (ev) => {
        ev.stopPropagation();
        selectEntity(ent.id, true);
      });
      labelLayer.appendChild(el);
      labelElements.set(ent.id, { el, ent });
    }
  }

  function rebuildLiveLabels() {
    if (state.activeTab !== "live") return;
    labelLayer.innerHTML = "";
    labelElements.clear();
    for (const ent of state.live.entities || []) {
      const el = document.createElement("div");
      el.className = "label-tag";
      const c = ent.color || [56, 189, 248];
      const css = `rgb(${c[0]}, ${c[1]}, ${c[2]})`;
      el.innerHTML = `<span class="label-dot" style="background:${css}"></span>${escapeHtml(displayLabel(ent.label))}`;
      labelLayer.appendChild(el);
      labelElements.set(ent.id, { el, ent: { ...ent, _kind: ent.kind || "object" } });
    }
  }

  function updateLabelPositions(mvp, width, height) {
    if (state.activeTab === "live") {
      if (!state.live.showBoxes || !state.live.entities.length) {
        labelLayer.style.display = "none";
        return;
      }
      labelLayer.style.display = "block";
      for (const [, { el, ent }] of labelElements.entries()) {
        const topZ = ent.aabb ? ent.aabb.max[2] + 0.14 : ent.centroid[2] + 0.3;
        const scr = projectToScreen(mvp, [ent.centroid[0], ent.centroid[1], topZ], width, height);
        if (!scr || scr.depth > 18.0) {
          el.style.display = "none";
          continue;
        }
        el.style.display = "block";
        el.style.left = `${scr.x.toFixed(1)}px`;
        el.style.top = `${scr.y.toFixed(1)}px`;
      }
      return;
    }
    if (state.activeTab !== "semantic" || !state.layers.labels) {
      labelLayer.style.display = "none";
      return;
    }
    labelLayer.style.display = "block";

    const stuffRoomLabels = new Set(["floor", "wall", "ceiling"]);
    for (const [id, { el, ent }] of labelElements.entries()) {
      if (ent._kind === "structure" && stuffRoomLabels.has(ent.label) && id !== state.selectedId) {
        el.style.display = "none";
        continue;
      }
      const visibleKind =
        (ent._kind === "object" && state.layers.objects) ||
        (ent._kind === "structure" && state.layers.structures);
      if (!visibleKind) {
        el.style.display = "none";
        continue;
      }
      const topZ = ent.aabb ? ent.aabb.max[2] + 0.14 : ent.centroid[2] + 0.3;
      const scr = projectToScreen(mvp, [ent.centroid[0], ent.centroid[1], topZ], width, height);
      if (!scr) {
        el.style.display = "none";
        continue;
      }
      el.style.display = "block";
      el.style.left = `${scr.x.toFixed(1)}px`;
      el.style.top = `${scr.y.toFixed(1)}px`;
      el.classList.toggle("selected", id === state.selectedId);
      el.classList.toggle("matched", state.matchedIds.has(id));
    }
  }

  function renderEntityList() {
    const container = document.getElementById("entityList");
    container.innerHTML = "";
    if (!state.scene) return;

    const rows = [];
    if (state.filter === "all" || state.filter === "object") {
      for (const o of state.scene.objects || []) rows.push({ ...o, _kind: "object" });
    }
    if (state.filter === "all" || state.filter === "structure") {
      for (const s of state.scene.structures || []) rows.push({ ...s, _kind: "structure" });
    }

    if (!rows.length) {
      container.innerHTML = `<div class="inspector-empty">当前为纯点云地图，尚未运行 3D 语义分割。</div>`;
      return;
    }

    for (const ent of rows) {
      const div = document.createElement("div");
      div.className = "entity-row";
      if (ent.id === state.selectedId) div.classList.add("selected");
      if (state.matchedIds.has(ent.id)) div.classList.add("matched");
      div.innerHTML = `
        <div class="entity-left">
          <span class="label-dot" style="background:${getLabelCss(ent.label)}"></span>
          <span class="entity-name">${escapeHtml(displayLabel(ent.label))}</span>
        </div>
        <span class="entity-meta">${escapeHtml(ent.id)} · obs ${Number(ent.observations)}</span>
      `;
      div.addEventListener("click", () => selectEntity(ent.id, true));
      container.appendChild(div);
    }
  }

  function renderInspector() {
    const body = document.getElementById("inspectorBody");
    const ent = state.selectedId ? state.entityById.get(state.selectedId) : null;
    if (!ent) {
      body.className = "inspector-empty";
      body.textContent = "点击 3D 场景中的物体或右侧列表查看详情";
      return;
    }
    body.className = "";
    const ext = [
      (ent.aabb.max[0] - ent.aabb.min[0]).toFixed(2),
      (ent.aabb.max[1] - ent.aabb.min[1]).toFixed(2),
      (ent.aabb.max[2] - ent.aabb.min[2]).toFixed(2),
    ];
    const cStr = ent.centroid.map((v) => v.toFixed(2)).join(", ");
    const sp = ent.nav_standoff_pose
      ? `(${ent.nav_standoff_pose.x.toFixed(2)}, ${ent.nav_standoff_pose.y.toFixed(2)}, yaw=${ent.nav_standoff_pose.yaw_rad.toFixed(2)})`
      : "—";

    const cropHtml = ent.best_crop
      ? `<img class="crop-preview" src="/api/maps/${encodeURIComponent(state.mapId)}/${encodeURI(ent.best_crop)}" alt="${escapeHtml(ent.label)}" />`
      : "";

    const edges = (state.scene.edges || []).filter((e) => e.source === ent.id || e.target === ent.id);
    const edgesHtml = edges.length
      ? `<div style="margin-top:4px;color:var(--muted);font-size:11.5px;">空间关系边 (${edges.length})</div>
         <div class="edge-chips">${edges
           .map((e) => {
             const otherId = e.source === ent.id ? e.target : e.source;
             const other = state.entityById.get(otherId);
             const dir = e.source === ent.id ? `${escapeHtml(e.relation)} →` : `← ${escapeHtml(e.relation)}`;
             return `<span class="edge-chip" data-jump="${escapeHtml(otherId)}">${dir} ${escapeHtml(other ? other.label : otherId)} (${Number(e.distance_m)}m)</span>`;
           })
           .join("")}</div>`
      : "";

    body.innerHTML = `
      ${cropHtml}
      <div class="kv-grid">
        <span class="k">ID / 类别</span><span class="v">${escapeHtml(ent.id)} (${escapeHtml(ent.label)})</span>
        <span class="k">分组 / 观测</span><span class="v">${escapeHtml(ent._kind)} · obs=${Number(ent.observations)} · conf=${(ent.confidence ?? 1).toFixed(2)}</span>
        <span class="k">中心点 (map)</span><span class="v">[${cStr}] m</span>
        <span class="k">尺寸 (LxWxH)</span><span class="v">${ext.join(" × ")} m</span>
        <span class="k">导航接近点</span><span class="v">${escapeHtml(sp)}</span>
      </div>
      ${edgesHtml}
    `;

    body.querySelectorAll("[data-jump]").forEach((chip) => {
      chip.addEventListener("click", () => selectEntity(chip.dataset.jump, true));
    });
  }

  function selectEntity(id, flyTo = false) {
    state.selectedId = id;
    rebuildOverlayLines();
    renderEntityList();
    renderInspector();
    if (flyTo && id) {
      const ent = state.entityById.get(id);
      if (ent) {
        const ext = Math.max(
          ent.aabb.max[0] - ent.aabb.min[0],
          ent.aabb.max[1] - ent.aabb.min[1],
          ent.aabb.max[2] - ent.aabb.min[2],
          0.8
        );
        startFlyTo(ent.centroid, Math.max(3.2, ext * 3.0));
      }
    }
  }

  function startFlyTo(target, dist) {
    state.cam.flyAnim = {
      startT: performance.now(),
      dur: 420,
      fromTarget: [...state.cam.target],
      toTarget: [...target],
      fromDist: state.cam.dist,
      toDist: dist,
    };
  }

  function updateProjGallery() {
    const imgEl = document.getElementById("projImg");
    const emptyEl = document.getElementById("projEmpty");
    const counter = document.getElementById("projCounter");
    const list = state.projImages;
    if (!list.length) {
      imgEl.classList.add("hidden");
      emptyEl.classList.remove("hidden");
      counter.textContent = "0 / 0";
      return;
    }
    imgEl.classList.remove("hidden");
    emptyEl.classList.add("hidden");
    state.projIndex = ((state.projIndex % list.length) + list.length) % list.length;
    const fname = list[state.projIndex];
    imgEl.src = `/api/maps/${encodeURIComponent(state.mapId)}/projections/${encodeURIComponent(fname)}`;
    counter.textContent = `${state.projIndex + 1} / ${list.length} (${fname})`;
  }

  async function loadMapList(selectId = null) {
    const resp = await fetch("/api/maps");
    const data = await resp.json();
    const sel = document.getElementById("mapSelect");
    sel.innerHTML = "";
    const maps = data.maps || [];
    if (!maps.length) return;
    for (const m of maps) {
      const opt = document.createElement("option");
      opt.value = m.id;
      opt.textContent =
        m.mode === "fast_livo2_pcd"
          ? `[FAST-LIVO2 PCD] ${m.id} (${m.size_mb ?? "?"} MB)`
          : `${m.id} (${m.objects ?? 0} obj / ${m.structures ?? 0} struct)`;
      sel.appendChild(opt);
    }
    const chosen = selectId && maps.some((m) => m.id === selectId) ? selectId : maps[0].id;
    sel.value = chosen;
    await loadMap(chosen);
  }

  async function loadMap(mapId) {
    state.mapId = mapId;
    state.selectedId = null;
    state.matchedIds.clear();
    document.getElementById("queryResults").innerHTML = "";

    const sgResp = await fetch(`/api/maps/${encodeURIComponent(mapId)}/scene_graph`);
    const scene = await sgResp.json();
    state.scene = scene;
    state.entityById.clear();
    for (const o of scene.objects || []) state.entityById.set(o.id, { ...o, _kind: "object" });
    for (const s of scene.structures || []) state.entityById.set(s.id, { ...s, _kind: "structure" });

    state.projImages = scene._ui?.projection_images || [];
    state.projIndex = 0;
    updateProjGallery();

    const pts = [...state.entityById.values()].map((e) => e.centroid);
    if (pts.length) {
      let minX = Infinity, minY = Infinity, minZ = Infinity;
      let maxX = -Infinity, maxY = -Infinity, maxZ = -Infinity;
      for (const p of pts) {
        minX = Math.min(minX, p[0]); maxX = Math.max(maxX, p[0]);
        minY = Math.min(minY, p[1]); maxY = Math.max(maxY, p[1]);
        minZ = Math.min(minZ, p[2]); maxZ = Math.max(maxZ, p[2]);
      }
      const center = [(minX + maxX) * 0.5, (minY + maxY) * 0.5, Math.max(0.4, (minZ + maxZ) * 0.5)];
      const span = Math.max(Math.hypot(maxX - minX, maxY - minY), 4.0);
      state.cam.defaultTarget = center;
      state.cam.defaultDist = span * 1.35;
      if (state.activeTab === "semantic") {
        state.cam.target = [...center];
        state.cam.dist = state.cam.defaultDist;
      }
    }

    rebuildOverlayLines();
    rebuildLabels();
    renderEntityList();
    renderInspector();

    const hasPan = !!scene._ui?.has_panoptic_cloud;
    const isDense3d = !!scene._ui?.is_dense_3d;
    const panWrap = document.getElementById("chkPanCloud")?.parentElement;
    if (panWrap) panWrap.classList.toggle("hidden", !hasPan);

    // On dense 3D panoptic maps, default to showing full-scene semantic cloud cleanly (no Z-fighting)
    if (isDense3d) {
      state.layers.bgCloud = false;
      state.layers.semCloud = true;
      state.layers.panCloud = false;
      document.getElementById("chkBgCloud").checked = false;
      document.getElementById("chkSemCloud").checked = true;
      const chkPan = document.getElementById("chkPanCloud");
      if (chkPan) chkPan.checked = false;
    }

    const [bgN, semN, panN] = await Promise.all([
      loadCloud(mapId, "bg", state.clouds.bg),
      loadCloud(mapId, "semantic", state.clouds.sem),
      hasPan ? loadCloud(mapId, "panoptic", state.clouds.pan) : Promise.resolve(0),
    ]);

    if (state.activeTab === "semantic") {
      const clipBadge = scene._ui?.has_clip_query ? "CLIP ON" : "Lexical";
      const ptsShown = Math.max(bgN, semN, panN);
      document.getElementById("statusPill").textContent =
        `${mapId} · 物体 ${scene.objects.length} · 结构 ${scene.structures.length} · 点云 ${(ptsShown / 1000).toFixed(1)}k · ${clipBadge}`;
    }
  }

  async function runQuery() {
    if (!state.mapId) return;
    const q = document.getElementById("queryInput").value.trim();
    const box = document.getElementById("queryResults");
    state.matchedIds.clear();
    if (!q) {
      box.innerHTML = "";
      rebuildOverlayLines();
      renderEntityList();
      return;
    }
    const resp = await fetch(`/api/maps/${encodeURIComponent(state.mapId)}/query?q=${encodeURIComponent(q)}&top_k=8`);
    const data = await resp.json();
    const results = data.results || [];
    box.innerHTML = "";
    if (!results.length) {
      const emptyDiv = document.createElement("div");
      emptyDiv.className = "inspector-empty";
      emptyDiv.textContent = `未找到匹配 "${q}" 的物体`;
      box.appendChild(emptyDiv);
    } else {
      for (const r of results) {
        state.matchedIds.add(r.object_id);
        const item = document.createElement("div");
        item.className = "query-item";
        item.innerHTML = `
          <span><strong>${escapeHtml(r.label)}</strong> <span class="entity-meta">(${escapeHtml(r.object_id)})</span></span>
          <span class="query-score">${(r.score * 100).toFixed(0)}%</span>
        `;
        item.addEventListener("click", () => selectEntity(r.object_id, true));
        box.appendChild(item);
      }
      selectEntity(results[0].object_id, true);
    }
    rebuildOverlayLines();
    renderEntityList();
  }

  // ==================== Tab Switching ====================
  function switchTab(tab) {
    state.activeTab = tab;
    document.getElementById("tabLive").classList.toggle("active", tab === "live");
    document.getElementById("tab3d").classList.toggle("active", tab === "semantic");
    document.getElementById("tabProj").classList.toggle("active", tab === "proj");

    document.getElementById("view3d").classList.toggle("hidden", tab === "proj");
    document.getElementById("viewProj").classList.toggle("hidden", tab !== "proj");

    document.getElementById("liveBar").classList.toggle("hidden", tab !== "live");
    document.getElementById("layerBar").classList.toggle("hidden", tab !== "semantic");
    document.getElementById("sidebarLive").classList.toggle("hidden", tab !== "live");
    document.getElementById("sidebarSemantic").classList.toggle("hidden", tab === "live");
    document.getElementById("mapSelectWrap").classList.toggle("hidden", tab === "live");

    if (tab === "proj") {
      updateProjGallery();
    } else if (tab === "semantic") {
      buildMetricGrid(20, 1.0);
      rebuildLabels();
      if (!state.scene) loadMapList();
      else {
        state.cam.target = [...state.cam.defaultTarget];
        state.cam.dist = state.cam.defaultDist;
      }
    } else if (tab === "live") {
      buildMetricGrid(20, 1.0);
      rebuildLiveLabels();
      pollLiveOnce();
    }
  }

  // ==================== Mouse Orbit / Pan / Zoom & Picking ====================
  let dragMode = null;
  let lastX = 0;
  let lastY = 0;
  let downX = 0;
  let downY = 0;

  canvas.addEventListener("contextmenu", (e) => e.preventDefault());
  canvas.addEventListener("mousedown", (e) => {
    state.cam.flyAnim = null;
    downX = lastX = e.clientX;
    downY = lastY = e.clientY;
    dragMode = e.button === 2 || e.shiftKey ? "pan" : "orbit";
  });

  window.addEventListener("mousemove", (e) => {
    if (!dragMode) return;
    const dx = e.clientX - lastX;
    const dy = e.clientY - lastY;
    lastX = e.clientX;
    lastY = e.clientY;

    if (dragMode === "orbit") {
      state.cam.yaw -= dx * 0.0065;
      state.cam.pitch = Math.max(-1.48, Math.min(1.52, state.cam.pitch + dy * 0.0065));
    } else if (dragMode === "pan") {
      if (state.activeTab === "live" && state.live.follow) {
        state.live.follow = false;
        document.getElementById("chkLiveFollow").checked = false;
      }
      const panScale = state.cam.dist * 0.0014;
      const rightX = -Math.sin(state.cam.yaw);
      const rightY = Math.cos(state.cam.yaw);
      const fwdX = -Math.cos(state.cam.yaw);
      const fwdY = -Math.sin(state.cam.yaw);
      state.cam.target[0] += (-dx * rightX + dy * fwdX) * panScale;
      state.cam.target[1] += (-dx * rightY + dy * fwdY) * panScale;
    }
  });

  window.addEventListener("mouseup", (e) => {
    if (!dragMode) return;
    const moved = Math.hypot(e.clientX - downX, e.clientY - downY);
    dragMode = null;
    if (moved < 5 && state.activeTab === "semantic" && state.lastMvp && state.scene) {
      const rect = canvas.getBoundingClientRect();
      const mx = e.clientX - rect.left;
      const my = e.clientY - rect.top;
      let bestId = null;
      let bestDist = 38;
      for (const [id, ent] of state.entityById.entries()) {
        const scr = projectToScreen(state.lastMvp, ent.centroid, rect.width, rect.height);
        if (!scr) continue;
        const d = Math.hypot(scr.x - mx, scr.y - my);
        if (d < bestDist) {
          bestDist = d;
          bestId = id;
        }
      }
      if (bestId) selectEntity(bestId, false);
    }
  });

  canvas.addEventListener(
    "wheel",
    (e) => {
      e.preventDefault();
      state.cam.flyAnim = null;
      const factor = Math.exp(e.deltaY * 0.0012);
      state.cam.dist = Math.max(0.8, Math.min(150.0, state.cam.dist * factor));
    },
    { passive: false }
  );

  // ==================== Event Bindings ====================
  document.getElementById("tabLive").addEventListener("click", () => switchTab("live"));
  document.getElementById("tab3d").addEventListener("click", () => switchTab("semantic"));
  document.getElementById("tabProj").addEventListener("click", () => switchTab("proj"));

  document.getElementById("mapSelect").addEventListener("change", (e) => loadMap(e.target.value));
  document.getElementById("reloadBtn").addEventListener("click", () => loadMapList(state.mapId));

  document.getElementById("liveSourceSelect").addEventListener("change", (e) => {
    state.live.source = e.target.value;
    state.live.sinceSeq = 0;
    state.clouds.live.clear();
    pollLiveOnce();
  });
  const chkLiveBoxesEl = document.getElementById("chkLiveBoxes");
  if (chkLiveBoxesEl) {
    chkLiveBoxesEl.addEventListener("change", (e) => {
      state.live.showBoxes = e.target.checked;
      rebuildLiveLines();
    });
  }
  const chkLiveVlmEl = document.getElementById("chkLiveVlm");
  if (chkLiveVlmEl) {
    chkLiveVlmEl.addEventListener("change", (e) => {
      state.live.showVlm = e.target.checked;
      rebuildLiveLines();
    });
  }
  const chkPreferVlmImgEl = document.getElementById("chkPreferVlmImg");
  if (chkPreferVlmImgEl) {
    chkPreferVlmImgEl.addEventListener("change", (e) => {
      state.live.preferVlmImg = e.target.checked;
      state.live.lastImgSeq = 0;
      state.live.lastVlmImgSeq = 0;
    });
  }

  function updateVlmPanel(vlm) {
    const badge = document.getElementById("vlmGateBadge");
    if (!badge) return;
    const code = vlm.gate_code || "";
    badge.textContent = code || "运行中";
    badge.className = "vlm-badge " + (
      vlm.stop || code.includes("stop") || code.includes("blocked") || code.includes("cliff")
        ? "stop"
        : (
          vlm.was_pulled_back ||
          vlm.was_clamped ||
          code.includes("stale") ||
          code.includes("wait") ||
          code.includes("thinking")
            ? "warn"
            : "ok"
        )
    );
    document.getElementById("vlmCurInstr").textContent = vlm.instruction || "—";
    document.getElementById("vlmLatency").textContent =
      vlm.vlm_latency_ms != null ? `${vlm.vlm_latency_ms} ms (#${vlm.seq || 0})` : "—";
    if (Array.isArray(vlm.raw_wp_base) && vlm.raw_wp_base.length >= 3) {
      document.getElementById("vlmRawWp").textContent =
        `[${vlm.raw_wp_base[0].toFixed(2)}, ${vlm.raw_wp_base[1].toFixed(2)}, ${(vlm.raw_wp_base[2] * 180 / Math.PI).toFixed(0)}°]`;
    }
    if (Array.isArray(vlm.safe_wp_base) && vlm.safe_wp_base.length >= 3) {
      document.getElementById("vlmSafeWp").textContent =
        `[${vlm.safe_wp_base[0].toFixed(2)}, ${vlm.safe_wp_base[1].toFixed(2)}, ${(vlm.safe_wp_base[2] * 180 / Math.PI).toFixed(0)}°]`;
    }
    document.getElementById("vlmReason").textContent = vlm.reason || "—";
  }

  async function sendVlmInstruction(text) {
    const instr = String(text || "").trim();
    if (!instr) return;
    try {
      const resp = await fetch("/api/vlm/instruction", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ instruction: instr }),
      });
      const res = await resp.json();
      if (res.ok) {
        document.getElementById("vlmCurInstr").textContent = instr;
        document.getElementById("statusPill").textContent = `已下发 VLM 指令: ${instr}`;
      }
    } catch (_e) {
      document.getElementById("statusPill").textContent = "下发 VLM 指令失败";
    }
  }

  const vlmSendBtn = document.getElementById("vlmSendBtn");
  const vlmInstrInput = document.getElementById("vlmInstrInput");
  const vlmStopBtn = document.getElementById("vlmStopBtn");
  if (vlmSendBtn && vlmInstrInput) {
    vlmSendBtn.addEventListener("click", () => sendVlmInstruction(vlmInstrInput.value));
    vlmInstrInput.addEventListener("keydown", (e) => {
      if (e.key === "Enter") sendVlmInstruction(vlmInstrInput.value);
    });
  }
  if (vlmStopBtn) {
    vlmStopBtn.addEventListener("click", () => sendVlmInstruction("急停"));
  }
  document.querySelectorAll(".vlm-preset").forEach((btn) => {
    btn.addEventListener("click", () => {
      const txt = btn.dataset.instr || "";
      if (vlmInstrInput) vlmInstrInput.value = txt;
      sendVlmInstruction(txt);
    });
  });
  const liveSaveSemBtn = document.getElementById("liveSaveSemBtn");
  if (liveSaveSemBtn) {
    liveSaveSemBtn.addEventListener("click", async () => {
      liveSaveSemBtn.disabled = true;
      const origTxt = liveSaveSemBtn.textContent;
      liveSaveSemBtn.textContent = "保存中...";
      try {
        const resp = await fetch("/api/live/save_semantic", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: "{}",
        });
        const res = await resp.json();
        if (res.ok) {
          document.getElementById("statusPill").textContent =
            `已保存 3D 语义图: ${res.map_id} (${res.objects} 物体)`;
          await loadMapList(res.map_id);
        } else {
          document.getElementById("statusPill").textContent = `保存失败: ${res.error || "未知错误"}`;
        }
      } catch (_e) {
        document.getElementById("statusPill").textContent = "保存请求失败";
      } finally {
        liveSaveSemBtn.disabled = false;
        liveSaveSemBtn.textContent = origTxt;
      }
    });
  }
  document.getElementById("chkLiveFollow").addEventListener("change", (e) => {
    state.live.follow = e.target.checked;
  });
  document.getElementById("chkLivePath").addEventListener("change", (e) => {
    state.live.showPath = e.target.checked;
    rebuildLiveLines();
  });
  document.getElementById("livePtSizeRange").addEventListener("input", (e) => {
    state.live.ptSize = parseFloat(e.target.value);
  });
  document.getElementById("livePauseBtn").addEventListener("click", (e) => {
    state.live.paused = !state.live.paused;
    e.target.textContent = state.live.paused ? "继续" : "暂停";
  });
  document.getElementById("liveClearBtn").addEventListener("click", async () => {
    await fetch("/api/live/clear", { method: "POST" });
    state.clouds.live.clear();
    state.live.sinceSeq = 0;
    state.live.path = [];
    state.live.entities = [];
    state.live.semStep = -1;
    rebuildLiveLabels();
    rebuildLiveLines();
  });

  document.getElementById("projPrev").addEventListener("click", () => { state.projIndex--; updateProjGallery(); });
  document.getElementById("projNext").addEventListener("click", () => { state.projIndex++; updateProjGallery(); });

  document.getElementById("camPersp").addEventListener("click", () => {
    state.cam.pitch = 0.55;
    state.cam.yaw = -0.75;
  });
  document.getElementById("camTop").addEventListener("click", () => {
    state.cam.pitch = 1.50;
    state.cam.yaw = -Math.PI * 0.5;
  });
  document.getElementById("camReset").addEventListener("click", () => {
    state.cam.yaw = -0.75;
    state.cam.pitch = 0.55;
    if (state.activeTab === "live") {
      const p = state.live.pose ? [state.live.pose.x, state.live.pose.y, state.live.pose.z] : [0, 0, 0.4];
      startFlyTo(p, 10.0);
    } else {
      startFlyTo(state.cam.defaultTarget, state.cam.defaultDist);
    }
  });

  document.getElementById("queryBtn").addEventListener("click", runQuery);
  document.getElementById("queryInput").addEventListener("keydown", (e) => {
    if (e.key === "Enter") runQuery();
  });
  document.getElementById("clearQueryBtn").addEventListener("click", () => {
    document.getElementById("queryInput").value = "";
    runQuery();
  });

  document.querySelectorAll(".pill").forEach((pill) => {
    pill.addEventListener("click", () => {
      document.querySelectorAll(".pill").forEach((p) => p.classList.remove("active"));
      pill.classList.add("active");
      state.filter = pill.dataset.filter;
      renderEntityList();
    });
  });

  const bindLayer = (id, key, rebuildLines = false) => {
    document.getElementById(id).addEventListener("change", (e) => {
      state.layers[key] = e.target.checked;
      if (rebuildLines) rebuildOverlayLines();
    });
  };
  bindLayer("chkBgCloud", "bgCloud");
  bindLayer("chkSemCloud", "semCloud");
  const chkPanEl = document.getElementById("chkPanCloud");
  if (chkPanEl) {
    chkPanEl.addEventListener("change", (e) => {
      state.layers.panCloud = e.target.checked;
      if (e.target.checked && state.scene?._ui?.is_dense_3d) {
        state.layers.semCloud = false;
        state.layers.bgCloud = false;
        document.getElementById("chkSemCloud").checked = false;
        document.getElementById("chkBgCloud").checked = false;
      }
    });
  }
  document.getElementById("chkSemCloud").addEventListener("change", (e) => {
    if (e.target.checked && state.scene?._ui?.is_dense_3d) {
      state.layers.panCloud = false;
      state.layers.bgCloud = false;
      if (chkPanEl) chkPanEl.checked = false;
      document.getElementById("chkBgCloud").checked = false;
    }
  });
  document.getElementById("chkBgCloud").addEventListener("change", (e) => {
    if (e.target.checked && state.scene?._ui?.is_dense_3d) {
      state.layers.panCloud = false;
      state.layers.semCloud = false;
      if (chkPanEl) chkPanEl.checked = false;
      document.getElementById("chkSemCloud").checked = false;
    }
  });
  bindLayer("chkObjects", "objects", true);
  bindLayer("chkStructures", "structures", true);
  bindLayer("chkObb", "useObb", true);
  bindLayer("chkEdges", "edges", true);
  bindLayer("chkStandoff", "standoff", true);
  bindLayer("chkLabels", "labels");

  document.getElementById("ptSizeRange").addEventListener("input", (e) => {
    state.layers.ptSize = parseFloat(e.target.value);
  });
  const gainEl = document.getElementById("gainRange");
  if (gainEl) {
    gainEl.addEventListener("input", (e) => {
      state.layers.gain = parseFloat(e.target.value);
    });
  }

  // ==================== Render Loop ====================
  function drawPoints(buf, mvp, ptSize, alpha, gain = 1.0) {
    if (buf.count === 0) return;
    gl.useProgram(ptProgram);
    gl.uniformMatrix4fv(ptLoc.uMvp, false, mvp);
    gl.uniform1f(ptLoc.uPointSize, ptSize);
    gl.uniform1f(ptLoc.uAlpha, alpha);
    gl.uniform1f(ptLoc.uGain, gain);

    gl.bindBuffer(gl.ARRAY_BUFFER, buf.posBuf);
    gl.enableVertexAttribArray(ptLoc.aPos);
    gl.vertexAttribPointer(ptLoc.aPos, 3, gl.FLOAT, false, 0, 0);

    gl.bindBuffer(gl.ARRAY_BUFFER, buf.colBuf);
    gl.enableVertexAttribArray(ptLoc.aColor);
    gl.vertexAttribPointer(ptLoc.aColor, 3, gl.FLOAT, false, 0, 0);

    gl.drawArrays(gl.POINTS, 0, buf.count);
  }

  function drawLines(buf, mvp) {
    if (buf.count === 0) return;
    gl.useProgram(lineProgram);
    gl.uniformMatrix4fv(lineLoc.uMvp, false, mvp);

    gl.bindBuffer(gl.ARRAY_BUFFER, buf.posBuf);
    gl.enableVertexAttribArray(lineLoc.aPos);
    gl.vertexAttribPointer(lineLoc.aPos, 3, gl.FLOAT, false, 0, 0);

    gl.bindBuffer(gl.ARRAY_BUFFER, buf.colBuf);
    gl.enableVertexAttribArray(lineLoc.aColor);
    gl.vertexAttribPointer(lineLoc.aColor, 3, gl.FLOAT, false, 0, 0);

    gl.drawArrays(gl.LINES, 0, buf.count);
  }

  function renderFrame(now) {
    const dpr = Math.min(window.devicePixelRatio || 1, 2);
    const cssW = canvas.clientWidth || 1;
    const cssH = canvas.clientHeight || 1;
    const w = Math.floor(cssW * dpr);
    const h = Math.floor(cssH * dpr);
    if (canvas.width !== w || canvas.height !== h) {
      canvas.width = w;
      canvas.height = h;
    }

    if (state.cam.flyAnim) {
      const a = state.cam.flyAnim;
      const t = Math.min(1, (now - a.startT) / a.dur);
      const ease = 1 - Math.pow(1 - t, 3);
      for (let i = 0; i < 3; i++) {
        state.cam.target[i] = a.fromTarget[i] + (a.toTarget[i] - a.fromTarget[i]) * ease;
      }
      state.cam.dist = a.fromDist + (a.toDist - a.fromDist) * ease;
      if (t >= 1) state.cam.flyAnim = null;
    }

    gl.viewport(0, 0, w, h);
    gl.clearColor(0.055, 0.067, 0.090, 1.0);
    gl.clear(gl.COLOR_BUFFER_BIT | gl.DEPTH_BUFFER_BIT);
    gl.enable(gl.DEPTH_TEST);
    gl.depthFunc(gl.LEQUAL);
    gl.enable(gl.BLEND);
    gl.blendFunc(gl.SRC_ALPHA, gl.ONE_MINUS_SRC_ALPHA);

    const cp = Math.cos(state.cam.pitch);
    const eye = [
      state.cam.target[0] + state.cam.dist * cp * Math.cos(state.cam.yaw),
      state.cam.target[1] + state.cam.dist * cp * Math.sin(state.cam.yaw),
      state.cam.target[2] + state.cam.dist * Math.sin(state.cam.pitch),
    ];

    const proj = mat4Perspective((48 * Math.PI) / 180, cssW / cssH, 0.1, 300.0);
    const view = mat4LookAt(eye, state.cam.target, [0, 0, 1]);
    const mvp = mat4Mul(proj, view);
    state.lastMvp = mvp;

    drawLines(state.gridBuf, mvp);
    if (state.activeTab === "live") {
      const liveGain =
        state.live.source === "semantic" || state.live.source === "panoptic" ? 1.05 : 1.35;
      drawPoints(state.clouds.live, mvp, Math.max(1.5, state.live.ptSize * dpr), 0.98, liveGain);
      const urdfSel = document.getElementById("urdfModelSelect")?.value || "lingao";
      if (urdfSel === "lingao") drawLingaoRobot(mvp);
      else if (urdfSel === "go2") drawGo2Robot(mvp);
      drawLines(state.liveLinesBuf, mvp);
    } else if (state.activeTab === "semantic") {
      if (state.layers.panCloud && state.clouds.pan.count > 0) {
        drawPoints(state.clouds.pan, mvp, Math.max(1.5, state.layers.ptSize * dpr * 1.08), 0.98, 1.05);
      } else {
        if (state.layers.bgCloud) {
          drawPoints(state.clouds.bg, mvp, Math.max(1.5, state.layers.ptSize * dpr), 1.0, state.layers.gain);
        }
        if (state.layers.semCloud || (state.clouds.bg.count === 0 && state.clouds.pan.count === 0)) {
          drawPoints(state.clouds.sem, mvp, Math.max(1.5, state.layers.ptSize * dpr * 1.08), 0.98, 1.05);
        }
      }
      drawLines(state.overlayBuf, mvp);
    }

    updateLabelPositions(mvp, cssW, cssH);
    requestAnimationFrame(renderFrame);
  }

  // ==================== Articulated Unitree Go2 & Lingao URDF Mesh Renderer ====================
  function b64ToBytes(b64) {
    const bin = atob(b64);
    const u8 = new Uint8Array(bin.length);
    for (let i = 0; i < bin.length; i++) u8[i] = bin.charCodeAt(i);
    return u8;
  }

  async function loadGo2Urdf() {
    try {
      const resp = await fetch("/static/go2_urdf_meshes.json");
      if (!resp.ok) return;
      const data = await resp.json();
      for (const [k, m] of Object.entries(data.meshes || {})) {
        const posBytes = b64ToBytes(m.pos_b64);
        const posF32 = new Float32Array(posBytes.buffer, posBytes.byteOffset, m.verts * 3);
        const colU8 = b64ToBytes(m.col_b64);
        const colF32 = new Float32Array(colU8.length);
        for (let i = 0; i < colU8.length; i++) colF32[i] = colU8[i] / 255.0;

        const posBuf = gl.createBuffer();
        gl.bindBuffer(gl.ARRAY_BUFFER, posBuf);
        gl.bufferData(gl.ARRAY_BUFFER, posF32, gl.STATIC_DRAW);
        const colBuf = gl.createBuffer();
        gl.bindBuffer(gl.ARRAY_BUFFER, colBuf);
        gl.bufferData(gl.ARRAY_BUFFER, colF32, gl.STATIC_DRAW);
        go2Urdf.vbos[k] = { posBuf, colBuf, count: m.verts };
      }
      go2Urdf.legs = data.legs || [];
      go2Urdf.defaultJoints = data.default_joints || {};
      go2Urdf.ready = true;
    } catch (_e) {
      // ignore if URDF mesh bundle absent
    }
  }

  function drawMeshVbo(vbo, mvpMat) {
    if (!vbo || vbo.count === 0) return;
    gl.bindBuffer(gl.ARRAY_BUFFER, vbo.posBuf);
    gl.vertexAttribPointer(lineLoc.aPos, 3, gl.FLOAT, false, 0, 0);
    gl.bindBuffer(gl.ARRAY_BUFFER, vbo.colBuf);
    gl.vertexAttribPointer(lineLoc.aColor, 3, gl.FLOAT, false, 0, 0);
    gl.uniformMatrix4fv(lineLoc.uMvp, false, mvpMat);
    gl.drawArrays(gl.TRIANGLES, 0, vbo.count);
  }

  function drawGo2Robot(mvp) {
    if (!go2Urdf.ready) return;
    let tp = state.live.trunkPose;
    if (!tp && state.live.pose) {
      // Derive trunk pose from IMU base_link pose via base_to_trunk (-0.311, -0.02329, -0.10588)
      const bp = state.live.pose;
      const R = quatToRotMat(bp.qw, bp.qx, bp.qy, bp.qz);
      const o = [-0.311, -0.02329, -0.10588];
      tp = {
        x: bp.x + R[0][0] * o[0] + R[0][1] * o[1] + R[0][2] * o[2],
        y: bp.y + R[1][0] * o[0] + R[1][1] * o[1] + R[1][2] * o[2],
        z: bp.z + R[2][0] * o[0] + R[2][1] * o[1] + R[2][2] * o[2],
        qw: bp.qw, qx: bp.qx, qy: bp.qy, qz: bp.qz,
      };
    }
    if (!tp) return;

    gl.useProgram(lineProgram);
    gl.enableVertexAttribArray(lineLoc.aPos);
    gl.enableVertexAttribArray(lineLoc.aColor);

    const T_trunk = mat4FromQuatTrans(tp.qw, tp.qx, tp.qy, tp.qz, tp.x, tp.y, tp.z);
    drawMeshVbo(go2Urdf.vbos.trunk, mat4Mul(mvp, T_trunk));

    const jMap = state.live.joints || {};
    const defJ = go2Urdf.defaultJoints;
    for (const leg of go2Urdf.legs) {
      const pfx = leg.prefix;
      const qHip = jMap[pfx + "_hip_joint"] ?? defJ[pfx + "_hip_joint"] ?? 0.0;
      const qThigh = jMap[pfx + "_thigh_joint"] ?? defJ[pfx + "_thigh_joint"] ?? 0.8;
      const qCalf = jMap[pfx + "_calf_joint"] ?? defJ[pfx + "_calf_joint"] ?? -1.5;

      const T_hip = mat4Mul(T_trunk, mat4TransRotAxis(leg.hip_pos[0], leg.hip_pos[1], leg.hip_pos[2], "x", qHip));
      const T_hip_vis = mat4Mul(T_hip, mat4FromRpy(leg.hip_rpy[0], leg.hip_rpy[1], leg.hip_rpy[2]));
      drawMeshVbo(go2Urdf.vbos.hip, mat4Mul(mvp, T_hip_vis));

      const T_thigh = mat4Mul(T_hip, mat4TransRotAxis(0, leg.thigh_y, 0, "y", qThigh));
      drawMeshVbo(go2Urdf.vbos[leg.thigh_mesh], mat4Mul(mvp, T_thigh));

      const T_calf = mat4Mul(T_thigh, mat4TransRotAxis(0, 0, -0.213, "y", qCalf));
      drawMeshVbo(go2Urdf.vbos[leg.calf_mesh], mat4Mul(mvp, T_calf));
    }
  }

  buildMetricGrid(20, 1.0);
  loadGo2Urdf();

  async function loadLingaoUrdf() {
    try {
      const [meshResp, modelResp] = await Promise.all([
        fetch("/static/lingao_urdf_meshes.json"),
        fetch("/api/urdf/model"),
      ]);
      if (meshResp.ok) {
        const data = await meshResp.json();
        for (const [k, m] of Object.entries(data.meshes || {})) {
          const posBytes = b64ToBytes(m.pos_b64);
          const posF32 = new Float32Array(posBytes.buffer, posBytes.byteOffset, m.verts * 3);
          const colU8 = b64ToBytes(m.col_b64);
          const colF32 = new Float32Array(colU8.length);
          for (let i = 0; i < colU8.length; i++) colF32[i] = colU8[i] / 255.0;
          const posBuf = gl.createBuffer();
          gl.bindBuffer(gl.ARRAY_BUFFER, posBuf);
          gl.bufferData(gl.ARRAY_BUFFER, posF32, gl.STATIC_DRAW);
          const colBuf = gl.createBuffer();
          gl.bindBuffer(gl.ARRAY_BUFFER, colBuf);
          gl.bufferData(gl.ARRAY_BUFFER, colF32, gl.STATIC_DRAW);
          lingaoUrdf.vbos[k] = { posBuf, colBuf, count: m.verts };
        }
        lingaoUrdf.earthSpace = data.earth_space ?? 0.055;
        lingaoUrdf.wheels = data.wheels || [];
        lingaoUrdf.ready = true;
      }
      if (modelResp.ok) {
        const mdl = await modelResp.json();
        if (mdl.mounts) {
          lingaoUrdf.mounts = mdl.mounts;
          syncUrdfInputs(mdl.mounts);
        }
      }
      buildMetricGrid(20, 1.0);
      rebuildLiveLines();
    } catch (_e) {
      // ignore if Lingao mesh bundle absent
    }
  }

  function syncUrdfInputs(mounts) {
    const set = (id, v) => { const el = document.getElementById(id); if (el) el.value = v; };
    const im = mounts.imu_mount_xyz || [0.12, 0, 0.14];
    const ir = mounts.imu_mount_rpy || [0, 0, 0];
    const cm = mounts.camera_mount_xyz || [0.20, 0, 0.12];
    const cr = mounts.camera_mount_rpy || [0, 0, 0];
    set("imuX", im[0]); set("imuY", im[1]); set("imuZ", im[2]);
    set("imuR", ir[0]); set("imuP", ir[1]); set("imuYaw", ir[2]);
    set("camX", cm[0]); set("camY", cm[1]); set("camZ", cm[2]);
    set("camR", cr[0]); set("camP", cr[1]); set("camYaw", cr[2]);
  }

  function readUrdfInputs() {
    const num = (id, d) => { const v = parseFloat(document.getElementById(id)?.value); return Number.isFinite(v) ? v : d; };
    return {
      imu_mount_xyz: [num("imuX", 0.12), num("imuY", 0.0), num("imuZ", 0.14)],
      imu_mount_rpy: [num("imuR", 0.0), num("imuP", 0.0), num("imuYaw", 0.0)],
      camera_mount_xyz: [num("camX", 0.20), num("camY", 0.0), num("camZ", 0.12)],
      camera_mount_rpy: [num("camR", 0.0), num("camP", 0.0), num("camYaw", 0.0)],
    };
  }

  function drawLingaoRobot(mvp) {
    if (!lingaoUrdf.ready) return;
    gl.useProgram(lineProgram);
    gl.enableVertexAttribArray(lineLoc.aPos);
    gl.enableVertexAttribArray(lineLoc.aColor);

    const { T_base, T_imu, T_cam } = computeLingaoFrames();
    drawMeshVbo(lingaoUrdf.vbos.base, mat4Mul(mvp, T_base));

    for (const w of lingaoUrdf.wheels) {
      const T_w = mat4Mul(
        T_base,
        mat4Mul(mat4TransRotAxis(w.xyz[0], w.xyz[1], w.xyz[2], "z", 0),
                mat4FromRpy(w.rpy[0], w.rpy[1], w.rpy[2]))
      );
      drawMeshVbo(lingaoUrdf.vbos.wheel, mat4Mul(mvp, T_w));
    }

    drawMeshVbo(lingaoUrdf.vbos.imu_sensor, mat4Mul(mvp, T_imu));
    drawMeshVbo(lingaoUrdf.vbos.cam_sensor, mat4Mul(mvp, T_cam));
  }

  document.getElementById("urdfModelSelect")?.addEventListener("change", () => {
    buildMetricGrid(20, 1.0);
    rebuildLiveLines();
  });

  for (const id of ["imuX","imuY","imuZ","imuR","imuP","imuYaw","camX","camY","camZ","camR","camP","camYaw"]) {
    document.getElementById(id)?.addEventListener("input", () => {
      lingaoUrdf.mounts = readUrdfInputs();
      buildMetricGrid(20, 1.0);
      rebuildLiveLines();
      const st = document.getElementById("urdfStatus");
      if (st) st.textContent = "已实时预览（未保存）";
    });
  }

  document.getElementById("urdfSaveBtn")?.addEventListener("click", async () => {
    const st = document.getElementById("urdfStatus");
    try {
      const payload = { ...readUrdfInputs(), save: true, republish: true };
      const resp = await fetch("/api/urdf/update", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(payload),
      });
      const res = await resp.json();
      if (!resp.ok || !res.ok) throw new Error(res.error || "保存失败");
      lingaoUrdf.mounts = res.mounts;
      if (st) st.textContent = "已保存到 lingao_sensors.xacro 并校验通过";
    } catch (err) {
      if (st) st.textContent = "保存失败: " + err.message;
    }
  });

  document.getElementById("urdfResetBtn")?.addEventListener("click", async () => {
    const st = document.getElementById("urdfStatus");
    try {
      const resp = await fetch("/api/urdf/reset", { method: "POST" });
      const res = await resp.json();
      if (!resp.ok || !res.ok) throw new Error(res.error || "重置失败");
      lingaoUrdf.mounts = res.mounts;
      syncUrdfInputs(res.mounts);
      if (st) st.textContent = "已重置为默认安装位置";
    } catch (err) {
      if (st) st.textContent = "重置失败: " + err.message;
    }
  });

  loadLingaoUrdf();

  async function postGoal(x, y, z) {
    document.getElementById("goalX").value = x;
    document.getElementById("goalY").value = y;
    document.getElementById("goalZ").value = z;
    await fetch("/api/live/goal", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ x: Number(x), y: Number(y), z: Number(z), frame_id: "map" }),
    });
  }
  const sendGoalBtn = document.getElementById("sendGoalBtn");
  if (sendGoalBtn) {
    sendGoalBtn.addEventListener("click", () => {
      postGoal(
        document.getElementById("goalX").value,
        document.getElementById("goalY").value,
        document.getElementById("goalZ").value
      );
    });
  }
  // ---- Manual drive: hold button / WASD to move; resend at 10 Hz (server watchdog stops on silence) ----
  (function setupDrive() {
    const speedEl = document.getElementById("driveSpeed");
    let cur = { x: 0, w: 0 }, timer = null;
    const send = () => fetch("/api/live/cmd_vel", {
      method: "POST", headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ linear_x: cur.x, angular_z: cur.w }),
    }).catch(() => {});
    const drive = (ux, uw) => {
      const v = speedEl ? parseFloat(speedEl.value) : 0.3;
      cur = { x: ux * v, w: uw * Math.min(1.0, v * 2) };
      if (!timer) timer = setInterval(send, 100);
      send();
    };
    const stop = () => {
      if (timer) { clearInterval(timer); timer = null; }
      cur = { x: 0, w: 0 };
      send();
    };
    document.querySelectorAll(".drive-btn").forEach((b) => {
      const go = (e) => { e.preventDefault(); drive(parseFloat(b.dataset.vx), parseFloat(b.dataset.wz)); };
      b.addEventListener("pointerdown", go);
      ["pointerup", "pointerleave", "pointercancel"].forEach((ev) => b.addEventListener(ev, stop));
    });
    const keys = { w: [1, 0], s: [-1, 0], a: [0, 1], d: [0, -1], q: [1, 1], e: [1, -1] };
    const held = new Set();
    const upd = () => {
      let ux = 0, uw = 0;
      held.forEach((k) => { ux += keys[k][0]; uw += keys[k][1]; });
      if (held.size) drive(Math.sign(ux), Math.sign(uw)); else stop();
    };
    window.addEventListener("keydown", (e) => {
      if (/INPUT|TEXTAREA|SELECT/.test((e.target.tagName || ""))) return;
      const k = e.key.toLowerCase();
      if (e.key === " ") { held.clear(); stop(); return; }
      if (keys[k] && !held.has(k)) { held.add(k); upd(); }
    });
    window.addEventListener("keyup", (e) => {
      const k = e.key.toLowerCase();
      if (held.delete(k)) upd();
    });
    window.addEventListener("blur", () => { held.clear(); stop(); });
  })();
  const goal2FBtn = document.getElementById("goal2FBtn");
  if (goal2FBtn) goal2FBtn.addEventListener("click", () => postGoal(6.8, 0.0, 1.12));
  const goal1FBtn = document.getElementById("goal1FBtn");
  if (goal1FBtn) goal1FBtn.addEventListener("click", () => postGoal(0.0, 0.0, 0.0));
  (async () => {
    await loadMapList();
    try {
      const st = await (await fetch("/api/live/state")).json();
      if (st && st.active) {
        switchTab("live");
      } else {
        switchTab("semantic");
      }
    } catch (_e) {
      switchTab("semantic");
    }
  })();
  requestAnimationFrame(renderFrame);
})();
