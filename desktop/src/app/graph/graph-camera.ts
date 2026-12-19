'use client';

/**
 * 三维投影：把世界坐标 (x, y, z) 投到屏幕。
 *
 * 采用"倾斜视角"：默认俯角约 30°，绕 y 轴旋转，支持拖拽调整。
 * 链首层在上（z 正），链尾层在下（z 负），形成莲藕式的双层结构。
 *
 * 投影公式（先绕 Y 轴旋转 yaw，再按俯角 pitch 压扁）：
 *   rx = x·cos(yaw) + z·sin(yaw)
 *   rz = -x·sin(yaw) + z·cos(yaw)
 *   sx = rx
 *   sy = y·cos(pitch) - rz·sin(pitch)
 *   depth = rz·cos(pitch) + y·sin(pitch)   （用于排序和透视缩放）
 */

export interface Camera {
  /** 绕 Y 轴旋转角度（弧度） */
  yaw: number;
  /** 俯角（弧度）：0 = 正对，π/2 = 俯视 */
  pitch: number;
  /** 缩放 */
  zoom: number;
  /** 平移 */
  panX: number;
  panY: number;
}

export const DEFAULT_CAMERA: Camera = {
  yaw: 0.35,
  pitch: 0.55,
  zoom: 1,
  panX: 0,
  panY: 0,
};

export interface Projected {
  sx: number;
  sy: number;
  /** 深度：越大越靠近观察者 */
  depth: number;
}

export function project(x: number, y: number, z: number, cam: Camera, cx: number, cy: number): Projected {
  const cosY = Math.cos(cam.yaw);
  const sinY = Math.sin(cam.yaw);
  const cosP = Math.cos(cam.pitch);
  const sinP = Math.sin(cam.pitch);

  // 绕 Y 轴旋转：x 与 z 混合
  const rx = x * cosY + z * sinY;
  const rz = -x * sinY + z * cosY;

  // 俯角：y 与 rz 混合
  const sy = y * cosP - rz * sinP;
  const depth = rz * cosP + y * sinP;

  return {
    sx: cx + (rx - cx) * cam.zoom + cam.panX,
    sy: cy + (sy - cy) * cam.zoom + cam.panY,
    depth,
  };
}

/** 屏幕坐标 → 世界平面坐标（只反投影到 z=0 平面，用于拖拽） */
export function unproject(sx: number, sy: number, cam: Camera, cx: number, cy: number): { x: number; y: number } {
  const cosY = Math.cos(cam.yaw);
  const sinY = Math.sin(cam.yaw);
  const cosP = Math.cos(cam.pitch);
  const sinP = Math.sin(cam.pitch);

  const rx = (sx - cx - cam.panX) / cam.zoom + cx;
  const syy = (sy - cy - cam.panY) / cam.zoom + cy;

  // 反解 z=0 平面：rz = -x·sinY, sy = y·cosP - rz·sinP = y·cosP + x·sinY·sinP
  // rx = x·cosY
  const x = rx / (cosY || 1e-6);
  const y = (syy - x * sinY * sinP) / (cosP || 1e-6);
  return { x, y };
}

/**
 * 屏幕坐标 → 指定深度平面（z = 常数）上的世界坐标。
 * 拖拽链首/链尾时必须用节点自己所在层的平面反投影，
 * 否则鼠标和节点之间会差一个固定偏移，拖起来"跳"。
 */
export function unprojectAtDepth(
  sx: number,
  sy: number,
  z: number,
  cam: Camera,
  cx: number,
  cy: number
): { x: number; y: number } {
  const cosY = Math.cos(cam.yaw);
  const sinY = Math.sin(cam.yaw);
  const cosP = Math.cos(cam.pitch);
  const sinP = Math.sin(cam.pitch);

  const rx = (sx - cx - cam.panX) / cam.zoom + cx;
  const syy = (sy - cy - cam.panY) / cam.zoom + cy;

  // 已知 z：rz = -x·sinY + z·cosY，rx = x·cosY + z·sinY
  const x = (rx - z * sinY) / (cosY || 1e-6);
  // sy = y·cosP - rz·sinP
  const rz = -x * sinY + z * cosY;
  const y = (syy + rz * sinP) / (cosP || 1e-6);
  return { x, y };
}

/** 深度排序：远的先画 */
export function sortByDepth<T>(items: T[], depthOf: (item: T) => number): T[] {
  return items.slice().sort((a, b) => depthOf(a) - depthOf(b));
}
