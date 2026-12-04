"""手部/腿部侧栏实时指标（动作次数、幅度、速度变化比）的算法契约。

侧栏显示的是“累计到当前时刻、用最终评分同一套算法重算”的值，
因此这里校验：同一份动作记录下，逐帧运行值与最终评分结果一致。
"""

from __future__ import annotations

from collections import deque

import pytest

from app.modules.providers.hand_motion import (
    ActionDetector,
    ActionEvent,
    HandMotionModule,
    _analyze_amplitude,
    _analyze_speed,
    _running_live_metrics,
)
from app.modules.providers.leg_motion import (
    _analyze_amplitude as leg_analyze_amplitude,
    _analyze_speed as leg_analyze_speed,
    _running_live_metrics as leg_running_live_metrics,
)

SIDES = ("left", "right")
TASKS = ("finger_opposition", "hand_alternation", "fist_clenching")


def _intervals_to_times(intervals: list[float]) -> list[float]:
    """把相邻动作间隔展开成动作完成时刻。"""
    times: list[float] = []
    current = 0.0
    for interval in intervals:
        current += interval
        times.append(current)
    return times


def _hand_state(
    opp_intervals: list[float],
    opp_amps: list[float],
    alt_intervals: list[float],
    alt_amps: list[float],
    fist_intervals: list[float],
    fist_amps: list[float],
) -> dict:
    """构造与推理循环同形状的手部状态（只保留评分与实时指标用到的字段）。"""
    opp_times = _intervals_to_times(opp_intervals)
    opp_records = [
        {"start_time": time - 0.5, "end_time": time} for time in opp_times
    ]
    alt_times = _intervals_to_times(alt_intervals)
    alt_records = [{"time": time, "signal": 0.4} for time in alt_times]
    fist_detector = ActionDetector()
    fist_detector.action_records = [
        ActionEvent(index, time, 0.2, amplitude)
        for index, (time, amplitude) in enumerate(
            zip(_intervals_to_times(fist_intervals), fist_amps)
        )
    ]
    return {
        "opp": {"records": opp_records, "count": len(opp_records),
                "state": "OPEN"},
        "alt": {"records": alt_records, "count": len(alt_records),
                "cur_sign": 0},
        "fist": fist_detector,
        "fist_posture": False,
        "last_valid_signal": 1.0,
        "amp_opp": opp_amps,
        "amp_alt": alt_amps,
        "amp_fist": fist_amps,
        "signal_buf": deque(),
        "time_buf": deque(),
    }


def test_hand_live_metrics_match_final_scoring():
    state = _hand_state(
        opp_intervals=[1.0, 1.0, 1.0, 3.0, 3.0, 3.0],
        opp_amps=[1.0, 0.98, 0.95, 0.7, 0.6, 0.55],
        alt_intervals=[1.6, 1.5, 1.5, 2.4, 2.5, 2.6],
        alt_amps=[0.9, 0.88, 0.85, 0.8, 0.78, 0.75],
        fist_intervals=[0.8, 0.8, 0.9, 1.6, 1.7, 1.8],
        fist_amps=[1.0, 0.96, 0.9, 0.86, 0.8, 0.72],
    )
    module = HandMotionModule()

    live = module._live_hand_metrics(state)
    final, _warnings = module._score_hand_state(state, "Left")

    for task in TASKS:
        assert live[task]["speed_ratio"] == pytest.approx(
            final[task]["left"]["speed_ratio"], abs=1e-3
        )
        assert (
            live[task]["amplitude_decrease_level"]
            == final[task]["left"]["amplitude_decrease_level"]
        )
        assert 0.0 < live[task]["amplitude"] <= 1.0


def test_hand_live_metrics_start_empty():
    live = HandMotionModule()._live_hand_metrics(_hand_state([], [], [], [], [], []))

    for task in TASKS:
        assert live[task]["amplitude"] is None
        assert live[task]["speed_ratio"] == 1.0
        assert live[task]["amplitude_decrease_level"] == 0
        assert live[task]["slow_level"] == 0


def test_hand_live_metrics_grow_with_actions():
    """累计值随动作增加而更新：幅度比围绕峰值、速度比可低于 1。"""
    early = _hand_state([1.0], [0.5], [1.0], [0.5], [1.0], [0.5])
    later = _hand_state(
        [1.0, 1.0, 1.0, 2.0], [0.5, 1.0, 0.5, 0.5], [1.0] * 4, [0.5] * 4,
        [1.0] * 4, [0.5] * 4,
    )

    early_metrics = HandMotionModule()._live_hand_metrics(early)
    later_metrics = HandMotionModule()._live_hand_metrics(later)

    assert early_metrics["finger_opposition"]["amplitude"] == pytest.approx(1.0)
    assert later_metrics["finger_opposition"]["amplitude"] < 1.0
    assert later_metrics["finger_opposition"]["speed_ratio"] < 1.0


def test_leg_live_metrics_match_scoring_helpers():
    records = [
        {"time": time, "amplitude": amplitude}
        for time, amplitude in zip(
            _intervals_to_times([1.0, 1.0, 1.0, 2.5, 2.6, 2.7]),
            [0.9, 0.88, 0.86, 0.7, 0.68, 0.66],
        )
    ]
    amplitudes = [record["amplitude"] for record in records]

    live = leg_running_live_metrics(records, amplitudes)

    assert live["speed_ratio"] == pytest.approx(
        round(leg_analyze_speed(records)["speed_ratio"], 3)
    )
    assert live["amplitude_decrease_level"] == (
        leg_analyze_amplitude(amplitudes)["amplitude_decrease"]
    )
    assert live["amplitude"] == pytest.approx(
        sum(amplitudes) / len(amplitudes) / max(amplitudes), abs=1e-4
    )


def test_leg_live_metrics_start_empty():
    live = leg_running_live_metrics([], [])

    assert live["amplitude"] is None
    assert live["speed_ratio"] == 1.0
    assert live["amplitude_decrease_level"] == 0


def test_amplitude_ratio_uses_running_peak():
    assert _running_live_metrics([1.0, 1.0], [], [0.9])["amplitude"] == 1.0
    assert _running_live_metrics([1.0, 0.5], [], [0.9])["amplitude"] == 0.75
    assert _running_live_metrics([], [], [0.9])["amplitude"] is None


def test_hand_speed_ratio_matches_speed_thresholds():
    """速度变化比与分级同源：比值 0.5 在 [0.9, 0.8, 0.6, 0.4] 下为 3 级。"""
    durations = [1.0, 1.0, 2.0, 2.0]

    assert _analyze_speed(durations, [0.9, 0.8, 0.6, 0.4])["speed_ratio"] == 0.5
    assert _analyze_speed(durations, [0.9, 0.8, 0.6, 0.4])["slow_level"] == 3
    assert _running_live_metrics([], durations, [0.9, 0.8, 0.6, 0.4])[
        "speed_ratio"
    ] == 0.5


def test_amplitude_level_matches_final_helper():
    amplitudes = [1.0, 1.0, 1.0, 1.0, 0.5, 0.5]

    assert _analyze_amplitude(amplitudes)["amplitude_decrease"] == 2
    assert _running_live_metrics(amplitudes, [], [0.9])[
        "amplitude_decrease_level"
    ] == 2
