"""
腿部运动分析推理模块 (MDS-UPDRS 3.7 / 3.8)
==========================================
集成两个腿部动作评分器；支持合并视频分段、左右侧独立视频和旧版双侧视频：
- 脚趾拍地 (Toe Tapping)  — MDS-UPDRS 3.7
- 腿部灵活性 (Leg Agility) — MDS-UPDRS 3.8

无头模式：不产生 OpenCV 窗口，每个视频片段生成 VP8/WebM 标注视频。
"""

from __future__ import annotations

import csv
import json
import math
import logging
import tempfile
from collections import deque
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import numpy as np

from app.modules.base import (
    InferenceModule,
    ModuleUnavailableError,
    ProgressCallback,
)
from app.modules.mediapipe_compat import prepare_legacy_solutions
from app.modules.video_annotation import (
    AnnotatedVideoWriter,
    draw_leg_skeleton,
)
from app.schemas.modules import (
    InputSlotDescriptor,
    InferenceRequest,
    ModelModuleDescriptor,
    ModuleResult,
)

logger = logging.getLogger(__name__)

# 速度阶梯（末 1/3 平均速度 / 首 1/3 平均速度），由 30 个分段与院士标准
# 评分联合拟合得到（约束：首档 ≤0.95、末档 ≥0.2、跨度 ≥0.3），整体 MAE 0.93→0.57。
SPEED_THRESHOLDS_TOE = [0.95, 0.9, 0.7, 0.6]
SPEED_THRESHOLDS_AGILITY = [0.95, 0.4, 0.3, 0.2]
SPEED_THRESHOLDS = SPEED_THRESHOLDS_TOE  # 兼容旧引用
# 幅度相对衰减阈值（拟合值）：后一半 < 0.5 → 2 级，前后半均 < 0.5 → 3 级，
# 后一半 < 0.95 → 1 级。
AMP_MILD_RATIO = 0.95
AMP_MODERATE_RATIO = 0.5
# 动作数低于该值时速度/幅度子分不可靠（与手部模块一致）
MIN_ACTIONS_FOR_RATE_METRICS = 5

# ===== 绝对严重度（动作频率）=====
ABSOLUTE_RATE_REFERENCE = {
    "toe_tapping": 2.4,
    "leg_agility": 1.6,
}
ABSOLUTE_RATE_CUTS = (0.10, 0.35, 0.80)

TASK_SPEED_THRESHOLDS = {
    "toe_tapping": SPEED_THRESHOLDS_TOE,
    "leg_agility": SPEED_THRESHOLDS_AGILITY,
}
_INCOMPLETE_FLAG = "INCOMPLETE"
LEG_TASK_TYPES = frozenset({"toe_tapping", "leg_agility"})


def _parse_leg_segment_manifest(path: Path) -> Tuple[List[Dict[str, Any]], Optional[tuple]]:
    """读取腿部合并视频的动作×侧别分段清单。"""
    crop_region = None
    if path.suffix.lower() == ".json":
        payload = json.loads(path.read_text(encoding="utf-8-sig"))
        rows = payload.get("segments", []) if isinstance(payload, dict) else payload
        raw_crop = payload.get("crop_region") if isinstance(payload, dict) else None
        if raw_crop is not None:
            if not isinstance(raw_crop, (list, tuple)) or len(raw_crop) != 4:
                raise ValueError("crop_region 必须是 [x, y, w, h]")
            crop_region = tuple(int(value) for value in raw_crop)
    else:
        with path.open("r", newline="", encoding="utf-8-sig") as handle:
            rows = list(csv.DictReader(handle))
    if not isinstance(rows, list):
        raise ValueError("segments 必须是数组")
    if path.suffix.lower() == ".csv":
        crop_fields = ("crop_x", "crop_y", "crop_w", "crop_h")
        crops: set[tuple[int, int, int, int]] = set()
        for row in rows:
            supplied = [row.get(field) not in (None, "") for field in crop_fields]
            if any(supplied) and not all(supplied):
                raise ValueError("CSV 裁剪区域必须同时包含 crop_x/crop_y/crop_w/crop_h")
            if all(supplied):
                crops.add(tuple(int(row[field]) for field in crop_fields))
        if len(crops) > 1:
            raise ValueError("CSV 中各片段的裁剪区域不一致")
        if crops:
            crop_region = next(iter(crops))
    if crop_region is not None:
        x, y, width, height = crop_region
        if x < 0 or y < 0 or width <= 0 or height <= 0:
            raise ValueError("裁剪区域必须满足 x/y≥0 且宽高>0")
    segments: List[Dict[str, Any]] = []
    ids: set[str] = set()
    task_sides: set[tuple[str, str]] = set()
    for index, row in enumerate(rows, start=1):
        if not isinstance(row, dict):
            raise ValueError(f"第 {index} 个分段不是对象")
        task_type = str(row.get("task_type", "")).strip().lower()
        side = str(row.get("side", "")).strip().lower()
        if task_type not in LEG_TASK_TYPES:
            continue
        if side not in {"left", "right"}:
            raise ValueError(f"第 {index} 个腿部分段必须选择 left/right")
        start_s = float(row.get("start_s", -1))
        end_s = float(row.get("end_s", -1))
        if (
            not math.isfinite(start_s)
            or not math.isfinite(end_s)
            or start_s < 0
            or end_s <= start_s
        ):
            raise ValueError(f"第 {index} 个腿部分段时间范围无效")
        segment_id = str(row.get("segment_id", "")).strip()
        if not segment_id or segment_id in ids:
            raise ValueError(f"第 {index} 个腿部分段 ID 为空或重复：{segment_id}")
        if (task_type, side) in task_sides:
            raise ValueError(f"{task_type}/{side} 存在多个片段，当前每项只支持一个片段")
        ids.add(segment_id)
        task_sides.add((task_type, side))
        segments.append({
            "segment_id": segment_id,
            "label": str(row.get("label", task_type)).strip(),
            "task_type": task_type,
            "side": side,
            "start_s": start_s,
            "end_s": end_s,
        })
    if not segments:
        raise ValueError("分段清单中没有腿部动作片段")
    segments.sort(key=lambda item: item["start_s"])
    for previous, current in zip(segments, segments[1:]):
        if current["start_s"] < previous["end_s"]:
            raise ValueError(
                f"片段 {previous['segment_id']} 与 {current['segment_id']} 时间重叠"
            )
    return segments, crop_region
VIDEO_SUFFIXES = frozenset(
    {".bag", ".avi", ".mp4", ".mov", ".mkv", ".webm", ".m4v"}
)


def _parse_crop_manifest(
    path: Path, expected_task: str
) -> tuple[int, int, int, int]:
    """Read a task-specific spatial ROI from a segmentation manifest."""
    crop: tuple[int, int, int, int] | None = None
    task_types: set[str] = set()
    if path.suffix.lower() == ".json":
        payload = json.loads(path.read_text(encoding="utf-8-sig"))
        if not isinstance(payload, dict):
            raise ValueError("腿部裁剪清单必须是分割页生成的 JSON 对象")
        raw_crop = payload.get("crop_region")
        rows = payload.get("segments", [])
        if isinstance(rows, list):
            task_types = {
                str(row.get("task_type", "")).strip().lower()
                for row in rows
                if isinstance(row, dict)
            }
        if raw_crop is not None:
            if not isinstance(raw_crop, (list, tuple)) or len(raw_crop) != 4:
                raise ValueError("crop_region 必须是 [x, y, w, h]")
            crop = tuple(int(value) for value in raw_crop)
    else:
        with path.open("r", newline="", encoding="utf-8-sig") as handle:
            rows = list(csv.DictReader(handle))
        task_types = {
            str(row.get("task_type", "")).strip().lower() for row in rows
        }
        crop_fields = ("crop_x", "crop_y", "crop_w", "crop_h")
        crops: set[tuple[int, int, int, int]] = set()
        for row in rows:
            supplied = [row.get(field) not in (None, "") for field in crop_fields]
            if any(supplied) and not all(supplied):
                raise ValueError("CSV 裁剪区域必须同时包含 crop_x/crop_y/crop_w/crop_h")
            if all(supplied):
                crops.add(tuple(int(row[field]) for field in crop_fields))
        if len(crops) > 1:
            raise ValueError("CSV 中各片段的裁剪区域不一致")
        if crops:
            crop = next(iter(crops))

    if expected_task not in task_types:
        raise ValueError(f"清单中没有 task_type={expected_task} 的片段")
    if crop is None:
        raise ValueError("清单中没有保存画面裁剪区域")
    x, y, width, height = crop
    if x < 0 or y < 0 or width <= 0 or height <= 0:
        raise ValueError("裁剪区域必须满足 x/y≥0 且宽高>0")
    return crop

# MediaPipe Pose landmark indices
NOSE = 0
LEFT_FOOT_INDEX = 31
RIGHT_FOOT_INDEX = 32
LEFT_ANKLE = 27
RIGHT_ANKLE = 28


def _side_indices(side: str) -> dict:
    if side == "Left":
        return {"foot_index": LEFT_FOOT_INDEX, "ankle": LEFT_ANKLE}
    return {"foot_index": RIGHT_FOOT_INDEX, "ankle": RIGHT_ANKLE}


# ============================================================================
# Shared scoring helpers
# ============================================================================

def _analyze_pauses(records: List[Dict], pause_threshold: float,
                    freeze_threshold: float) -> Dict:
    pauses: List[float] = []
    for i in range(1, len(records)):
        gap = records[i].get("time", 0.0) - records[i - 1].get("time", 0.0)
        if gap > pause_threshold:
            pauses.append(gap)
    total = len(pauses)
    freezes = sum(1 for p in pauses if p >= freeze_threshold)
    return {"total_pauses": total, "long_freezes": freezes}


def _analyze_speed(records: List[Dict],
                   thresholds=None) -> Dict:
    """速度变化比：首 1/3 平均速度 vs 末 1/3 平均速度。"""
    if len(records) < 2:
        return {"slow_level": 0, "speed_ratio": 1.0}
    speeds: List[float] = []
    for i in range(1, len(records)):
        dur = records[i]["time"] - records[i - 1]["time"]
        if dur > 0:
            speeds.append(1.0 / dur)
    if len(speeds) < 2:
        return {"slow_level": 0, "speed_ratio": 1.0}
    third = max(1, len(speeds) // 3)
    first_avg = sum(speeds[:third]) / third
    last_avg = sum(speeds[-third:]) / third
    ratio = last_avg / first_avg if first_avg > 0 else 1.0
    level = 0
    for i, t in enumerate(thresholds or SPEED_THRESHOLDS_TOE):
        if ratio < t:
            level = i + 1
    return {"slow_level": level, "speed_ratio": ratio}


def _analyze_amplitude(amplitudes: List[float],
                       absolute_min=None,
                       relative_min=(0.9, 0.7)) -> Dict:
    """幅度衰减分级：以**起始幅度**为基准，按前后半段平均判定。

    - 3 级：前一半平均幅度不足起始幅度 70%（一开始就衰减）
    - 2 级：后一半平均幅度不足起始幅度 70%（中后期明显衰减）
    - 1 级：后一半平均幅度不足起始幅度 90%（仅末期轻度衰减）

    基准取前两次动作的较大者，而不是全序列峰值：旧实现用全局峰值时，
    只要最大幅度出现在后半段（幅度变大），前一半相对峰值必然偏小，就会
    被误判成「一开始就衰减」（3 级）。与手部模块口径一致。
    """
    mild, moderate = relative_min
    valid = [a for a in amplitudes if a is not None and a > 0]
    if not valid:
        return {"amplitude_decrease": 0}
    n = len(valid)
    relative = 0
    if n >= 4:
        base = float(np.max(valid[:2]))
        if base > 0:
            ratios = [a / base for a in valid]
            half = n // 2
            first_avg = sum(ratios[:half]) / half
            last_avg = sum(ratios[half:]) / (n - half)
            if last_avg < moderate and first_avg < moderate:
                relative = 3
            elif last_avg < moderate:
                relative = 2
            elif last_avg < mild:
                relative = 1

    absolute = 0
    if absolute_min is not None:
        severe, mild = absolute_min
        median_amp = float(np.median(valid))
        if median_amp < severe:
            absolute = 3
        elif median_amp < mild:
            absolute = 2
    return {"amplitude_decrease": max(relative, absolute)}


def _amplitude_ratio(amplitudes: List[float]) -> Optional[float]:
    """当前平均幅度相对序列峰值的比例（1.0 表示达到峰值）。"""
    valid = [a for a in amplitudes if a is not None and a > 0]
    if not valid:
        return None
    peak = float(np.max(valid))
    if peak <= 0:
        return None
    return float(np.mean(valid)) / peak


def _running_live_metrics(records: List[Dict],
                          amplitudes: List[float],
                          thresholds=None,
                          relative_min=(0.9, 0.7)) -> Dict[str, Any]:
    """逐帧运行值：与最终评分共用 _analyze_speed/_analyze_amplitude。

    播放器侧栏实时展示幅度与速度变化比，回放结束时的数字与最终
    评分一致（同一套判定函数、同一份动作记录）。
    """
    speed = _analyze_speed(records, thresholds)
    ratio = _amplitude_ratio(amplitudes)
    return {
        "amplitude": None if ratio is None else round(ratio, 4),
        "amplitude_decrease_level": _analyze_amplitude(
            amplitudes, relative_min=relative_min
        )["amplitude_decrease"],
        "speed_ratio": round(speed["speed_ratio"], 3),
        "slow_level": speed["slow_level"],
    }


def _mds_updrs_score(pause_analysis: Dict, speed_analysis: Dict,
                     amplitude_analysis: Dict,
                     action_count: Optional[int] = None,
                     min_actions: int = 5) -> Tuple[int, List[str]]:
    total_pauses = pause_analysis["total_pauses"]
    long_freezes = pause_analysis["long_freezes"]
    slow_level = speed_analysis["slow_level"]
    amp_decrease = amplitude_analysis["amplitude_decrease"]

    # 动作数过少时速度/幅度子分不可靠，强制为 0（与手部模块一致）
    rate_metrics_reliable = action_count is None or action_count >= min_actions
    if not rate_metrics_reliable:
        slow_level = 0
        amp_decrease = 0

    if total_pauses == 0:
        pause_sub = 0
    elif total_pauses <= 2:
        pause_sub = 1
    elif total_pauses <= 5 and long_freezes == 0:
        pause_sub = 2
    else:
        # >5 次停顿，或 3-5 次但存在冻结（freezing）
        pause_sub = 3

    # 取三项子分最大值（与手部模块口径一致）
    score = max(pause_sub, slow_level, amp_decrease)

    reasons: List[str] = []
    if not rate_metrics_reliable:
        reasons.append(
            f"动作数不足 {min_actions} 次，速度与幅度指标不参与评分"
        )
    if score == 0:
        reasons.append("Normal: No problems detected")
    else:
        if total_pauses == 0:
            reasons.append("No pauses detected")
        elif total_pauses <= 2:
            reasons.append(f"1-2 hesitations/arrests ({total_pauses} pauses)")
        elif 3 <= total_pauses <= 5:
            reasons.append(f"3-5 arrests ({total_pauses} pauses)")
        else:
            reasons.append(f">5 arrests or freezing ({total_pauses} pauses)")

        labels = ["Normal speed", "Slight slowing", "Mild slowing",
                  "Moderate slowing", "Severe slowing"]
        reasons.append(labels[min(slow_level, 4)])

        amp_labels = [
            "Normal amplitude", "Amplitude decreases near end",
            "Amplitude decreases halfway", "Amplitude decreases from start",
        ]
        reasons.append(amp_labels[min(amp_decrease, 3)])

    return score, reasons


def _build_task_result(score, reasons, action_count, required,
                       pauses, speed_ratio, amp_decrease,
                       metrics_reliable: bool = True) -> Dict:
    complete = action_count >= required
    return {
        "status": "COMPLETE" if complete else _INCOMPLETE_FLAG,
        "detected_actions": action_count,
        "required_actions": required,
        "score": score,
        "reasons": reasons,
        "pauses": pauses,
        "speed_ratio": round(speed_ratio, 3),
        "amplitude_decrease_level": amp_decrease,
        "rate_metrics_reliable": metrics_reliable,
    }


# ============================================================================
# Per-task processing (single video → per-side scores)
# ============================================================================

class _TaskConfig:
    """Config for one leg task."""

    def __init__(
        self,
        task_id: str,
        slot_key: str,
        task_display: str,
        mds_item: str,
        target_landmark: str,  # "foot_index" or "ankle"
        up_th_2d: float,
        down_th_2d: float,
        up_th_3d: float,
        down_th_3d: float,
        debounce: float,
        pause_threshold: float,
        freeze_threshold: float,
        calibration_frames: int,
        crop_region=None,
    ):
        self.task_id = task_id
        self.slot_key = slot_key
        self.task_display = task_display
        self.mds_item = mds_item
        self.target_landmark = target_landmark
        self.up_th_2d = up_th_2d
        self.down_th_2d = down_th_2d
        self.up_th_3d = up_th_3d
        self.down_th_3d = down_th_3d
        self.debounce = debounce
        self.pause_threshold = pause_threshold
        self.freeze_threshold = freeze_threshold
        self.calibration_frames = calibration_frames
        self.crop_region = crop_region


def _process_one_task(
    cfg: _TaskConfig,
    video_path: Path,
    required_actions: int,
    pose_conf: Tuple[float, float, int],
    progress: ProgressCallback | None = None,
    output_dir: Path | None = None,
    target_side: str | None = None,
    segment_start_s: float | None = None,
    segment_end_s: float | None = None,
) -> Tuple[Dict, List[str], Dict, Optional[Path]]:
    """Process one video for one task.

    Returns (per_side_results, warnings, quality, annotated_video_path).
    """

    import pyrealsense2 as rs
    import mediapipe as mp
    import cv2
    prepare_legacy_solutions()

    if not video_path.exists():
        raise ModuleUnavailableError(f"输入文件不存在：{video_path}")

    suffix = video_path.suffix.lower()
    is_bag = suffix == ".bag"
    min_det, min_trk, model_cx = pose_conf

    # ---- open video source ----
    def _open_source():
        """打开视频源，返回 (read_fn, probe_fn, cleanup, nominal_fps, depth_intrinsics)。

        read_fn 返回 (完整帧, depth_frame|None, 时间戳秒, is_rgb)：
        RealSense 帧为 RGB 视图（零拷贝），普通视频为 BGR。
        probe_fn 只取帧时间戳（不做 align/numpy），用于快速测帧率。
        """
        if is_bag:
            pipeline = rs.pipeline()
            config = rs.config()
            rs.config.enable_device_from_file(
                config, str(video_path), repeat_playback=False,
            )
            profile = pipeline.start(config)
            # 非实时播放：尽快送出所有帧，避免处理速度拖慢播放器
            # 导致丢帧/卡顿（wait_for_frames 超时被误判为结束）
            try:
                profile.get_device().as_playback().set_real_time(False)
            except Exception:
                pass
            align = rs.align(rs.stream.color)
            depth_profile = profile.get_stream(rs.stream.depth)
            di = depth_profile.as_video_stream_profile().get_intrinsics()
            color_profile = profile.get_stream(rs.stream.color)
            nominal_fps = color_profile.as_video_stream_profile().fps()
            try:
                ff = pipeline.wait_for_frames(timeout_ms=5000)
                af = align.process(ff)
                ad = af.get_depth_frame()
                if ad:
                    di = (
                        ad.get_profile()
                        .as_video_stream_profile()
                        .get_intrinsics()
                    )
            except Exception:
                pass

            def _read():
                try:
                    frames = pipeline.wait_for_frames(timeout_ms=5000)
                except RuntimeError:
                    return None
                ts = frames.get_timestamp() / 1000.0
                af = align.process(frames)
                df = af.get_depth_frame()
                cf = af.get_color_frame()
                if not df or not cf:
                    return None
                # RealSense 原生 RGB：返回视图（必要时转连续，
                # MediaPipe 要求 c_contiguous；连续时零拷贝）
                ci = np.ascontiguousarray(np.asanyarray(cf.get_data()))
                if cfg.crop_region:
                    x, y, w, h = cfg.crop_region
                    frame_h, frame_w = ci.shape[:2]
                    if x + w > frame_w or y + h > frame_h:
                        raise ValueError(
                            f"裁剪区域超出视频画面：{cfg.crop_region}，画面={frame_w}x{frame_h}"
                        )
                    ci = ci[y:y + h, x:x + w]
                return ci, df, ts, True

            def _probe():
                """只取帧时间戳，跳过 align/numpy（测帧率用）。"""
                try:
                    frames = pipeline.wait_for_frames(timeout_ms=5000)
                except RuntimeError:
                    return None
                if (
                    frames.get_depth_frame() is None
                    or frames.get_color_frame() is None
                ):
                    return None
                return frames.get_timestamp() / 1000.0

            def _cleanup():
                pipeline.stop()

            return _read, _probe, _cleanup, nominal_fps, di

        cap = cv2.VideoCapture(str(video_path))
        nominal_fps = cap.get(cv2.CAP_PROP_FPS) or 30.0

        def _read():
            ok, frame = cap.read()
            if not ok:
                return None
            if cfg.crop_region:
                x, y, w, h = cfg.crop_region
                frame_h, frame_w = frame.shape[:2]
                if x + w > frame_w or y + h > frame_h:
                    raise ValueError(
                        f"裁剪区域超出视频画面：{cfg.crop_region}，画面={frame_w}x{frame_h}"
                    )
                frame = frame[y:y + h, x:x + w]
            return frame, None, cap.get(cv2.CAP_PROP_POS_MSEC) / 1000.0, False

        def _probe():
            """只推进帧位置取时间戳，不解码图像（测帧率用）。"""
            if not cap.grab():
                return None
            return cap.get(cv2.CAP_PROP_POS_MSEC) / 1000.0

        def _cleanup():
            cap.release()

        return _read, _probe, _cleanup, nominal_fps, None

    # ---- 探测实际帧率（按帧时间戳计算） ----
    # 探测只取时间戳（不做 align/numpy），开销远小于正式处理。
    _, probe_fn, probe_cleanup, nominal_fps, _ = _open_source()
    first_ts: Optional[float] = None
    last_ts: Optional[float] = None
    probe_count = 0
    try:
        while True:
            ts = probe_fn()
            if ts is None:
                break
            if first_ts is None:
                first_ts = ts
            last_ts = ts
            probe_count += 1
    finally:
        probe_cleanup()

    fps = nominal_fps
    if (
        probe_count > 2
        and first_ts is not None
        and last_ts is not None
        and last_ts > first_ts
    ):
        measured_fps = (probe_count - 1) / (last_ts - first_ts)
        if 1.0 <= measured_fps <= 240.0:
            fps = measured_fps
    logger.info(
        "腿部模块 [%s] 帧率探测：标称 %.2f fps，实际 %.2f fps，%d 帧",
        cfg.task_display, nominal_fps, fps, probe_count,
    )

    read_fn, _, cleanup, _, depth_intrinsics = _open_source()

    def _get_3d(x_norm, y_norm, depth_frame):
        if depth_intrinsics is None or depth_frame is None:
            return None
        if cfg.crop_region:
            ox, oy, cw, ch = cfg.crop_region
            px = int(x_norm * cw) + ox
            py = int(y_norm * ch) + oy
        else:
            px = int(x_norm * depth_intrinsics.width)
            py = int(y_norm * depth_intrinsics.height)
        if 0 <= px < depth_intrinsics.width and 0 <= py < depth_intrinsics.height:
            try:
                d = depth_frame.get_distance(px, py)
                if 0.1 < d < 3.0:
                    return rs.rs2_deproject_pixel_to_point(
                        depth_intrinsics, [px, py], d,
                    )
            except Exception:
                pass
        return None

    # ---- MediaPipe Pose ----
    mp_pose = mp.solutions.pose
    pose = mp_pose.Pose(
        static_image_mode=False,
        min_detection_confidence=min_det,
        min_tracking_confidence=min_trk,
        model_complexity=model_cx,
    )

    # ---- per-side state ----
    baseline: Dict[str, Optional[float]] = {"Left": None, "Right": None}
    baseline_samples: Dict[str, deque] = {
        "Left": deque(maxlen=50), "Right": deque(maxlen=50),
    }
    records: Dict[str, List[Dict]] = {"Left": [], "Right": []}
    count: Dict[str, int] = {"Left": 0, "Right": 0}
    ready: Dict[str, bool] = {"Left": True, "Right": True}
    last_count_time: Dict[str, float] = {"Left": 0.0, "Right": 0.0}
    amplitudes: Dict[str, List[float]] = {"Left": [], "Right": []}
    last_lift: Dict[str, float] = {"Left": 0.0, "Right": 0.0}
    telemetry: List[Dict[str, Any]] = []
    # 最近一次写入的实时指标，用于仅在变化时记录
    last_live_metrics: Dict[str, Any] = {}

    # ---- annotated video output ----
    annotated_video_dir = output_dir / "videos" if output_dir else None
    video_writer = None
    annotated_video_path: Optional[Path] = None
    input_stem = video_path.stem

    try:
        frame_idx = 0
        processed_frame_idx = 0
        first_timestamp: Optional[float] = None
        while True:
            ret = read_fn()
            if ret is None:
                break
            color_image, depth_frame, timestamp, is_rgb = ret
            frame_idx += 1
            if first_timestamp is None:
                first_timestamp = timestamp
            source_time = timestamp - first_timestamp
            if segment_start_s is not None and source_time < segment_start_s:
                continue
            if segment_end_s is not None and source_time > segment_end_s:
                break
            processed_frame_idx += 1

            if is_rgb:
                rgb = (
                    color_image
                    if color_image.flags.c_contiguous
                    else np.ascontiguousarray(color_image)
                )
            else:
                rgb = cv2.cvtColor(color_image, cv2.COLOR_BGR2RGB)
            rgb.flags.writeable = False
            pose_result = pose.process(rgb)
            rgb.flags.writeable = True

            if pose_result.pose_landmarks:
                p_lm = pose_result.pose_landmarks

                for side in ("Left", "Right"):
                    si = _side_indices(side)
                    nose_lm = p_lm.landmark[NOSE]
                    target_lm = p_lm.landmark[si[cfg.target_landmark]]

                    nose_3d = _get_3d(nose_lm.x, nose_lm.y, depth_frame)
                    target_3d = _get_3d(target_lm.x, target_lm.y, depth_frame)

                    if nose_3d and target_3d:
                        raw = target_3d[1] - nose_3d[1]
                    else:
                        raw = (1.0 - target_lm.y) - (1.0 - nose_lm.y)
                    # 始终使用 2D 阈值（与原程序保持一致）
                    up_th = cfg.up_th_2d
                    down_th = cfg.down_th_2d

                    # dynamic baseline calibration
                    if processed_frame_idx <= cfg.calibration_frames:
                        baseline_samples[side].append(raw)
                        if len(baseline_samples[side]) >= 10:
                            s = sorted(baseline_samples[side])
                            baseline[side] = s[len(s) // 2]
                        elif baseline[side] is None:
                            baseline[side] = raw
                    else:
                        baseline[side] = (baseline[side] or raw) * 0.95 + raw * 0.05

                    base = baseline[side] or raw
                    lift = raw - base
                    last_lift[side] = lift

                    if lift > up_th and ready[side]:
                        if timestamp - last_count_time[side] > cfg.debounce:
                            count[side] += 1
                            last_count_time[side] = timestamp
                            ready[side] = False
                            records[side].append({
                                "time": timestamp,
                                "amplitude": abs(lift),
                            })
                            amplitudes[side].append(abs(lift))
                    if lift < down_th:
                        ready[side] = True

            # ---- annotated video ----
            if video_writer is None and annotated_video_dir is not None:
                video_writer = AnnotatedVideoWriter(
                    annotated_video_dir / f"{input_stem}_{cfg.task_id}{f'_{target_side}' if target_side else ''}_annotated.webm",
                    fps,
                    (color_image.shape[1], color_image.shape[0]),
                )
                if video_writer.opened:
                    annotated_video_path = video_writer.path
            if video_writer is not None and video_writer.opened:
                annotated = (
                    color_image
                    if not is_rgb
                    else cv2.cvtColor(color_image, cv2.COLOR_RGB2BGR)
                )
                if pose_result.pose_landmarks:
                    highlight = [
                        _side_indices(side)[cfg.target_landmark]
                        for side in ("Left", "Right")
                        if target_side is None or side.lower() == target_side
                    ]
                    draw_leg_skeleton(
                        annotated,
                        pose_result.pose_landmarks.landmark,
                        highlight=highlight,
                    )
                # 仅保留腿部骨架与目标点。计数、抬起状态和评分在
                # 播放器侧栏显示，不再覆盖视频主体。
                live_metrics = {
                    side.lower(): _running_live_metrics(
                        records[side], amplitudes[side],
                        TASK_SPEED_THRESHOLDS.get(cfg.task_id),
                        (AMP_MILD_RATIO, AMP_MODERATE_RATIO),
                    )
                    for side in ("Left", "Right")
                }
                frame_telemetry = {
                    "frame_index": processed_frame_idx,
                    "time_s": max(0.0, source_time - float(segment_start_s or 0.0)),
                    "sides": {
                        side.lower(): {
                            "count": count[side],
                            "lift": last_lift[side],
                            "state": "READY" if ready[side] else "LIFTED",
                        }
                        for side in ("Left", "Right")
                    },
                }
                # 幅度与速度变化比只在动作完成时变化，逐帧重复会成倍放大
                # 结果 JSON；仅在变化时写入，前端向前回溯最近一条即可。
                if live_metrics != last_live_metrics:
                    frame_telemetry["metrics"] = {"sides": live_metrics}
                    last_live_metrics.clear()
                    last_live_metrics.update(live_metrics)
                telemetry.append(frame_telemetry)
                video_writer.write(annotated)

            if progress and processed_frame_idx % 30 == 0:
                progress(0.5, f"[{cfg.task_display}] 已处理 {processed_frame_idx} 帧...")

        # ---- scoring ----
        warnings: List[str] = []
        per_side: Dict[str, Dict] = {}

        for side in ("Left", "Right"):
            sl = side.lower()
            if target_side is not None and sl != target_side:
                continue
            pa = _analyze_pauses(records[side], cfg.pause_threshold, cfg.freeze_threshold)
            ladder = TASK_SPEED_THRESHOLDS.get(cfg.task_id)
            sp = _analyze_speed(records[side], ladder)
            am = _analyze_amplitude(
                amplitudes.get(side, []),
                relative_min=(AMP_MILD_RATIO, AMP_MODERATE_RATIO),
            )
            score, reasons = _mds_updrs_score(
                pa, sp, am,
                action_count=count[side],
                min_actions=MIN_ACTIONS_FOR_RATE_METRICS,
            )
            absolute_level = 0
            rate_hz = 0.0
            ref_rate = ABSOLUTE_RATE_REFERENCE.get(cfg.task_id)
            duration_s = (
                (segment_end_s - segment_start_s)
                if (segment_start_s is not None and segment_end_s is not None)
                else (processed_frame_idx / fps if fps else 0.0)
            )
            if ref_rate and duration_s > 0 and count[side] > 0:
                rate_hz = count[side] / duration_s
                deficit = max(0.0, 1.0 - rate_hz / ref_rate)
                for index, cut in enumerate(ABSOLUTE_RATE_CUTS):
                    if deficit >= cut:
                        absolute_level = index + 1
                absolute_level = min(absolute_level, 3)
            per_side[sl] = _build_task_result(
                score, reasons, count[side], required_actions,
                pa["total_pauses"], sp["speed_ratio"], am["amplitude_decrease"],
                metrics_reliable=(
                    count[side] >= MIN_ACTIONS_FOR_RATE_METRICS
                ),
            )
            per_side[sl]["rate_hz"] = round(rate_hz, 3)
            per_side[sl]["absolute_rate_level"] = absolute_level
            if absolute_level > (per_side[sl].get("score") or 0):
                per_side[sl]["score"] = absolute_level
                per_side[sl]["reasons"].append(
                    f"动作频率 {rate_hz:.2f} Hz 低于参考 {ref_rate:.1f} Hz"
                    f" → {absolute_level} 级"
                )
            if count[side] < required_actions:
                warnings.append(
                    f"{side} {cfg.task_display}动作不足：仅检测到 {count[side]} 次"
                    f"（需 {required_actions} 次）"
                )

        quality = {"total_frames": processed_frame_idx, "fps": fps, "telemetry": telemetry}

        return per_side, warnings, quality, annotated_video_path

    finally:
        if video_writer is not None:
            video_writer.close()
        cleanup()
        pose.close()


# ============================================================================
# InferenceModule
# ============================================================================

class LegMotionModule(InferenceModule):
    """Leg motion analysis with mutually exclusive combined and independent modes."""

    REQUIRED_ACTIONS = 10

    MIN_DETECTION_CONFIDENCE = 0.60
    MIN_TRACKING_CONFIDENCE = 0.60
    MODEL_COMPLEXITY = 1

    CROP_REGION = None

    # ---- per-task configs ----

    TOE_TAPPING = "toe_tapping"
    LEG_AGILITY = "leg_agility"

    TASK_CONFIGS = {
        TOE_TAPPING: dict(
            task_display="脚趾拍地",
            mds_item="3.7",
            target_landmark="foot_index",
            up_th_2d=0.005,
            down_th_2d=0.005,
            up_th_3d=0.02,
            down_th_3d=0.005,
            debounce=0.1,
            pause_threshold=1.5,
            freeze_threshold=3.0,
            calibration_frames=30,
        ),
        LEG_AGILITY: dict(
            task_display="抬腿灵活性",
            mds_item="3.8",
            target_landmark="ankle",
            up_th_2d=0.013,
            down_th_2d=0.013,
            up_th_3d=0.05,
            down_th_3d=0.01,
            debounce=0.1,
            pause_threshold=1.5,
            freeze_threshold=3.0,
            calibration_frames=30,
        ),
    }

    # ------------------------------------------------------------------

    @staticmethod
    def _output_dir(request: InferenceRequest) -> Path:
        configured = request.parameters.get("output_dir")
        if configured:
            return Path(str(configured)).resolve()
        return (
            Path(tempfile.gettempdir())
            / "medvision_leg_motion"
            / request.assessment_id
        ).resolve()

    def descriptor(self) -> ModelModuleDescriptor:
        return ModelModuleDescriptor(
            id="leg-motion",
            display_name="腿部运动分析",
            category="leg",
            description=(
                "基于 MediaPipe Pose 的腿部双任务评分："
                "脚趾拍地（MDS-UPDRS 3.7）和抬腿灵活性（3.8），左右侧分别采集评分。"
            ),
            status="ready",
            status_detail=(
                "已集成两个腿部动作评分器。"
                "可使用完整视频分段、左右侧独立视频或旧版双侧视频。"
            ),
            input_kinds=["realsense_bag", "video"],
            input_slots=[
                InputSlotDescriptor(
                    key="leg_video",
                    label="腿部动作完整视频",
                    description=(
                        "一段包含左右侧脚趾拍地和抬腿动作的完整视频；"
                        "通过分段清单指定每段动作与执行侧。"
                    ),
                    accepted_kinds=["realsense_bag", "video"],
                    required=False,
                    multiple=False,
                ),
                InputSlotDescriptor(
                    key="leg_segment_manifest",
                    label="腿部动作分段清单",
                    description=(
                        "视频分割页导出的 CSV/JSON；每段选择脚趾拍地/抬腿及左侧/右侧。"
                    ),
                    accepted_kinds=["tabular"],
                    required=False,
                    multiple=False,
                ),
                *[
                    InputSlotDescriptor(
                        key=f"{task_id}_{side}_video",
                        label=f"{task_label}（{'左侧' if side == 'left' else '右侧'}）",
                        description="独立视频模式：每个动作的左右侧分别上传。",
                        accepted_kinds=["realsense_bag", "video"],
                        required=False,
                        multiple=False,
                    )
                    for task_id, task_label in (
                        (self.TOE_TAPPING, "脚趾拍地"),
                        (self.LEG_AGILITY, "抬腿灵活性"),
                    )
                    for side in ("left", "right")
                ],
                *[
                    InputSlotDescriptor(
                        key=f"{task_id}_video",
                        label=f"{task_label}（旧版双侧视频）",
                        description="兼容原有评估记录；一个视频分析该动作的左右两侧。",
                        accepted_kinds=["realsense_bag", "video"],
                        required=False,
                        multiple=False,
                    )
                    for task_id, task_label in (
                        (self.TOE_TAPPING, "脚趾拍地"),
                        (self.LEG_AGILITY, "抬腿灵活性"),
                    )
                ],
                *[
                    InputSlotDescriptor(
                        key=f"{task_id}_manifest",
                        label=f"{task_label}裁剪清单",
                        description="独立视频模式可选；提供时按清单中的裁剪区域分析。",
                        accepted_kinds=["tabular"],
                        required=False,
                        multiple=False,
                    )
                    for task_id, task_label in (
                        (self.TOE_TAPPING, "脚趾拍地"),
                        (self.LEG_AGILITY, "抬腿灵活性"),
                    )
                ],
            ],
            output_capabilities=[
                "mds_updrs_scores",
                "per_task_scores",
                "pause_analysis",
                "speed_analysis",
                "amplitude_analysis",
            ],
            model_version="1.0.0",
        )

    def validate(self, request: InferenceRequest) -> list[str]:
        issues: list[str] = []

        # 新采集使用一段合并视频+动作/侧别清单；旧输入继续兼容。
        video_slots = {
            "leg_video",
            "toe_tapping_left_video", "toe_tapping_right_video",
            "leg_agility_left_video", "leg_agility_right_video",
            "toe_tapping_video", "leg_agility_video",
        }
        combined_present = bool(request.inputs.get("leg_video"))
        if combined_present:
            if not request.inputs.get("leg_segment_manifest"):
                issues.append("缺少必需输入槽：leg_segment_manifest")
            if any(
                request.inputs.get(slot) for slot in video_slots - {"leg_video"}
            ):
                issues.append("完整视频模式不能同时上传独立任务视频")
            if any(
                request.inputs.get(slot)
                for slot in ("toe_tapping_manifest", "leg_agility_manifest")
            ):
                issues.append("完整视频模式不能同时上传独立任务裁剪清单")
        else:
            if request.inputs.get("leg_segment_manifest"):
                issues.append("leg_segment_manifest 必须与 leg_video 配对")
            legacy_mode = any(
                request.inputs.get(f"{task_id}_video")
                for task_id in (self.TOE_TAPPING, self.LEG_AGILITY)
            )
            side_mode = any(
                request.inputs.get(f"{task_id}_{side}_video")
                for task_id in (self.TOE_TAPPING, self.LEG_AGILITY)
                for side in ("left", "right")
            )
            if legacy_mode and side_mode:
                issues.append("旧版双侧视频与左右侧独立视频模式不能混用")
            for task_id in (self.TOE_TAPPING, self.LEG_AGILITY):
                legacy_present = bool(request.inputs.get(f"{task_id}_video"))
                side_present = any(
                    request.inputs.get(f"{task_id}_{side}_video")
                    for side in ("left", "right")
                )
                if legacy_present and side_present:
                    issues.append(f"{task_id} 旧版双侧视频不能与独立左右侧视频混用")
                for side in ("left", "right"):
                    side_key = f"{task_id}_{side}_video"
                    if not legacy_present and not request.inputs.get(side_key):
                        issues.append(f"缺少必需输入槽：{side_key}")
        manifest_tasks = {
            "toe_tapping_manifest": self.TOE_TAPPING,
            "leg_agility_manifest": self.LEG_AGILITY,
        }
        allowed_manifests = set(manifest_tasks) | {"leg_segment_manifest"}
        for slot_key, artifacts in request.inputs.items():
            if slot_key not in video_slots | allowed_manifests:
                issues.append(f"未知输入槽：{slot_key}")
                continue
            if len(artifacts) > 1:
                issues.append(f"{slot_key} 只允许一个文件，收到 {len(artifacts)} 个")
            for a in artifacts:
                if not a.path.exists():
                    issues.append(f"文件不存在：{a.path}")
                elif slot_key in video_slots and a.path.suffix.lower() not in VIDEO_SUFFIXES:
                    issues.append(f"不支持的视频格式：{a.path.suffix}")
                elif slot_key in allowed_manifests:
                    if a.path.suffix.lower() not in {".csv", ".json"}:
                        issues.append(f"裁剪清单只支持 CSV/JSON：{a.path.suffix}")
                    else:
                        try:
                            if slot_key == "leg_segment_manifest":
                                _parse_leg_segment_manifest(a.path)
                            else:
                                _parse_crop_manifest(a.path, manifest_tasks[slot_key])
                        except (OSError, ValueError, json.JSONDecodeError) as error:
                            issues.append(f"{slot_key} 无效：{error}")

        try:
            import pyrealsense2  # noqa: F401
        except ImportError:
            issues.append("缺少 pyrealsense2 库。")
        try:
            import mediapipe  # noqa: F401
            prepare_legacy_solutions()
        except ImportError:
            issues.append("缺少 mediapipe 库。")
        except RuntimeError as error:
            issues.append(str(error))

        return issues

    def infer(
        self,
        request: InferenceRequest,
        progress: ProgressCallback | None = None,
    ) -> ModuleResult:
        if not request.inputs:
            raise ModuleUnavailableError("没有可用的输入槽。")

        output_dir = self._output_dir(request)
        output_artifacts: List[str] = []
        annotated_videos: List[Dict[str, Any]] = []

        pose_conf = (
            self.MIN_DETECTION_CONFIDENCE,
            self.MIN_TRACKING_CONFIDENCE,
            self.MODEL_COMPLEXITY,
        )

        all_tasks: Dict[str, Dict] = {
            self.TOE_TAPPING: {},
            self.LEG_AGILITY: {},
        }
        all_warnings: List[str] = []
        all_quality: Dict[str, Dict] = {}

        combined_video = request.inputs.get("leg_video")
        combined_segments: List[Dict[str, Any]] = []
        combined_crop = None
        if combined_video and request.inputs.get("leg_segment_manifest"):
            combined_segments, combined_crop = _parse_leg_segment_manifest(
                request.inputs["leg_segment_manifest"][0].path
            )

        # ---- process each slot independently ----
        for task_id, task_kwargs in self.TASK_CONFIGS.items():
            manifest_slot = f"{task_id}_manifest"
            crop_region = combined_crop
            if not combined_video:
                if request.inputs.get(manifest_slot):
                    crop_region = _parse_crop_manifest(
                        request.inputs[manifest_slot][0].path, task_id
                    )
                else:
                    all_warnings.append(
                        f"{task_kwargs['task_display']}未提供裁剪清单，按完整画面评估。"
                    )
            elif combined_crop is None:
                all_warnings.append(
                    f"{task_kwargs['task_display']}未提供裁剪清单，按完整画面评估。"
                )

            legacy_slot = f"{task_id}_video"
            if combined_video:
                input_specs = [
                    (
                        "leg_video", segment["side"], segment["start_s"],
                        segment["end_s"], segment,
                    )
                    for segment in combined_segments
                    if segment["task_type"] == task_id
                ]
            elif request.inputs.get(legacy_slot):
                input_specs = [(legacy_slot, None, None, None, None)]
            else:
                input_specs = [
                    (f"{task_id}_left_video", "left", None, None, None),
                    (f"{task_id}_right_video", "right", None, None, None),
                ]

            for slot_key, target_side, segment_start, segment_end, segment_meta in input_specs:
                if not request.inputs.get(slot_key):
                    all_warnings.append(f"缺少 {slot_key}，跳过该侧评分。")
                    continue
                video_path = Path(str(request.inputs[slot_key][0].path))
                cfg = _TaskConfig(
                    task_id=task_id,
                    slot_key=slot_key,
                    task_display=task_kwargs["task_display"],
                    mds_item=task_kwargs["mds_item"],
                    target_landmark=task_kwargs["target_landmark"],
                    up_th_2d=task_kwargs["up_th_2d"],
                    down_th_2d=task_kwargs["down_th_2d"],
                    up_th_3d=task_kwargs["up_th_3d"],
                    down_th_3d=task_kwargs["down_th_3d"],
                    debounce=task_kwargs["debounce"],
                    pause_threshold=task_kwargs["pause_threshold"],
                    freeze_threshold=task_kwargs["freeze_threshold"],
                    calibration_frames=task_kwargs["calibration_frames"],
                    crop_region=crop_region,
                )
                logger.info(
                    "腿部模块 [%s/%s] 开始处理: %s",
                    task_kwargs["task_display"], target_side or "双侧", video_path,
                )
                per_side, warnings, quality, annotated_video = _process_one_task(
                    cfg, video_path, self.REQUIRED_ACTIONS, pose_conf,
                    progress=progress,
                    output_dir=output_dir,
                    target_side=target_side,
                    segment_start_s=segment_start,
                    segment_end_s=segment_end,
                )
                all_tasks[task_id].update(per_side)
                all_warnings.extend(warnings)
                quality_key = (
                    segment_meta["segment_id"] if segment_meta
                    else (f"{task_id}_{target_side}" if target_side else task_id)
                )
                all_quality[quality_key] = quality
                if annotated_video is not None and annotated_video.is_file():
                    annotated_videos.append(
                        {
                            "segment_id": quality_key,
                            "task_type": task_id,
                            "side": target_side,
                            "label": segment_meta["label"] if segment_meta else (
                                f"{'左侧' if target_side == 'left' else '右侧'}{task_kwargs['task_display']}"
                                if target_side else task_kwargs["task_display"]
                            ),
                            "artifact_index": len(output_artifacts),
                            "media_type": "video/webm",
                            "telemetry": quality.get("telemetry", []),
                        }
                    )
                    output_artifacts.append(str(annotated_video.resolve()))

            for side in ("left", "right"):
                all_tasks[task_id].setdefault(side, {
                    "status": _INCOMPLETE_FLAG,
                    "detected_actions": 0,
                    "required_actions": self.REQUIRED_ACTIONS,
                    "score": 0,
                    "reasons": ["No data: side-specific video input missing"],
                    "pauses": 0,
                    "speed_ratio": 1.0,
                    "amplitude_decrease_level": 0,
                })

        # ---- flatten metrics ----
        metrics: Dict[str, Any] = {}
        for task_id, sides in all_tasks.items():
            for side, result in sides.items():
                prefix = f"{task_id}_{side}"
                metrics[f"{prefix}_status"] = result["status"]
                metrics[f"{prefix}_score"] = result["score"]
                metrics[f"{prefix}_pauses"] = result["pauses"]
                metrics[f"{prefix}_speed_ratio"] = result["speed_ratio"]

        scores: Dict[str, Any] = {}
        for side in ("left", "right"):
            for task_id in (self.TOE_TAPPING, self.LEG_AGILITY):
                r = all_tasks[task_id][side]
                scores[f"{side}_{task_id}"] = r["score"]

        # summary
        tt_l = all_tasks[self.TOE_TAPPING]["left"].get("score", "?")
        tt_r = all_tasks[self.TOE_TAPPING]["right"].get("score", "?")
        la_l = all_tasks[self.LEG_AGILITY]["left"].get("score", "?")
        la_r = all_tasks[self.LEG_AGILITY]["right"].get("score", "?")

        return ModuleResult(
            module_id="leg-motion",
            module_version="1.0.0",
            summary=(
                f"腿部双任务评分完成。"
                f"脚趾拍地 L/R={tt_l}/{tt_r}，"
                f"抬腿 L/R={la_l}/{la_r}"
            ),
            quality=all_quality,
            metrics=metrics,
            scores=scores,
            result_data={
                "tasks": all_tasks,
                "visualization": {
                    "type": "annotated_pose_video",
                    "annotated_videos": annotated_videos,
                    "availability": (
                        "ready" if annotated_videos else "unavailable"
                    ),
                },
            },
            output_artifacts=output_artifacts,
            warnings=all_warnings,
        )
