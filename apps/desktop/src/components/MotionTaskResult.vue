<script setup lang="ts">
import { Activity, CircleAlert, ScanLine, Video } from "@lucide/vue";
import { computed, ref, watch } from "vue";

import { assessmentOutputUrl } from "@/services/api";
import type { ModuleResult } from "@/types/domain";
import { formatMetric, formatRate, TASK_NAMES } from "@/utils/clinicalMetrics";

interface SideResult {
  status?: string;
  score?: number | string | null;
  detected_actions?: number;
  required_actions?: number;
  pauses?: number;
  speed_ratio?: number;
  amplitude_decrease_level?: number;
  rate_metrics_reliable?: boolean;
  reasons?: string[];
}

type Tasks = Record<string, Partial<Record<"left" | "right", SideResult>>>;

interface SegmentResult {
  segment_id: string;
  label?: string;
  task_type?: string;
  side?: "left" | "right" | null;
  start_s?: number | null;
  end_s?: number | null;
  tasks?: Tasks;
}

interface AnnotatedVideo {
  segment_id: string;
  task_type?: string;
  side?: "left" | "right" | null;
  label?: string;
  artifact_index: number;
  media_type?: string;
  telemetry?: TelemetryFrame[];
}

type SideKey = "left" | "right";

/** 后端只在动作完成时写入的累计指标（幅度/速度变化比） */
interface LiveMetricSet {
  amplitude?: number | null;
  amplitude_decrease_level?: number | null;
  speed_ratio?: number | null;
  slow_level?: number | null;
}

interface TelemetryFrame {
  frame_index?: number;
  time_s: number;
  hands?: Record<string, Record<string, { count?: number; state?: string } | boolean>>;
  sides?: Record<string, { count?: number; lift?: number; state?: string }>;
  metrics?: {
    hands?: Record<string, Record<string, LiveMetricSet>>;
    sides?: Record<string, LiveMetricSet>;
  };
}

const props = defineProps<{
  assessmentId: string;
  moduleId: string;
  result: ModuleResult;
}>();
const sideKeys = ["left", "right"] as const;
const segments = computed(() => {
  const value = props.result.result_data.segments;
  return Array.isArray(value) ? (value as SegmentResult[]) : [];
});
/** 分段模式：每个任务取 task_type 匹配分段的结果（无匹配回退当前分段），
    使评分区与不分段模式一致（三任务卡片完整显示）。 */
const tasks = computed(() => {
  if (!segments.value.length) {
    const value = props.result.result_data.tasks;
    return value && typeof value === "object" && !Array.isArray(value)
      ? (value as Tasks)
      : {};
  }
  const fallback = selectedSegment.value?.tasks ?? {};
  const merged: Tasks = {};
  for (const taskKey of [
    "finger_opposition",
    "hand_alternation",
    "fist_clenching",
  ]) {
    const matchedSides: Partial<Record<"left" | "right", SideResult>> = {};
    for (const segment of segments.value) {
      if (segment.task_type === taskKey) {
        Object.assign(matchedSides, segment.tasks?.[taskKey] ?? {});
      }
    }
    merged[taskKey] = Object.keys(matchedSides).length
      ? matchedSides
      : fallback[taskKey] ?? {};
  }
  return merged;
});
const videos = computed(() => {
  const visualization = props.result.result_data.visualization;
  if (!visualization || typeof visualization !== "object") return [];
  const value = (visualization as Record<string, unknown>).annotated_videos;
  return Array.isArray(value) ? (value as AnnotatedVideo[]) : [];
});
const selectedSegmentId = ref("");
const selectedSegment = computed(
  () =>
    segments.value.find((s) => s.segment_id === selectedSegmentId.value) ??
    segments.value[0],
);
watch(
  segments,
  (value) => {
    if (
      !value.some((s) => s.segment_id === selectedSegmentId.value)
    ) {
      selectedSegmentId.value = value[0]?.segment_id ?? "";
    }
  },
  { immediate: true },
);
/** 分段模式下按 segment_id 匹配视频；无分段时取第一个（或多视频下拉） */
const selectedVideoIndex = ref(0);
const selectedVideo = computed(() => {
  if (segments.value.length) {
    return (
      videos.value.find(
        (v) => v.segment_id === selectedSegment.value?.segment_id,
      ) ?? videos.value[0]
    );
  }
  return videos.value[selectedVideoIndex.value] ?? videos.value[0];
});
watch(
  videos,
  (value) => {
    if (selectedVideoIndex.value >= value.length) {
      selectedVideoIndex.value = 0;
    }
  },
  { immediate: true },
);
const videoUrl = computed(() =>
  selectedVideo.value
    ? assessmentOutputUrl(
        props.assessmentId,
        props.moduleId,
        selectedVideo.value.artifact_index,
      )
    : "",
);
const taskKeys = computed(() => Object.keys(tasks.value));
/** 一段视频承载多个任务时（手部不分段），由用户选择侧栏展示哪个任务。 */
const taskSwitcherVisible = computed(
  () => !segments.value.length && videos.value.length <= 1 && taskKeys.value.length > 1,
);
const manualTaskKey = ref("");
watch(
  taskKeys,
  (keys) => {
    if (!keys.includes(manualTaskKey.value)) manualTaskKey.value = keys[0] ?? "";
  },
  { immediate: true },
);
const activeTaskKey = computed(() => {
  if (taskSwitcherVisible.value && tasks.value[manualTaskKey.value]) {
    return manualTaskKey.value;
  }
  const segmentTask = selectedSegment.value?.task_type;
  if (segmentTask && tasks.value[segmentTask]) return segmentTask;
  const videoTask = selectedVideo.value?.segment_id;
  const explicitVideoTask = selectedVideo.value?.task_type;
  if (explicitVideoTask && tasks.value[explicitVideoTask]) return explicitVideoTask;
  if (videoTask && tasks.value[videoTask]) return videoTask;
  return Object.keys(tasks.value)[0] ?? "";
});
const activeTask = computed(() =>
  selectedSegment.value?.tasks?.[activeTaskKey.value]
  ?? tasks.value[activeTaskKey.value]
  ?? {},
);
const displayedSideKeys = computed(() =>
  selectedSegment.value?.side || selectedVideo.value?.side
    ? [selectedSegment.value?.side ?? selectedVideo.value?.side!]
    : [...sideKeys],
);
const currentTime = ref(0);
const finalScoreVisible = ref(false);
const currentFrameIndex = computed(() => {
  const frames = selectedVideo.value?.telemetry ?? [];
  if (!frames.length) return -1;
  let low = 0;
  let high = frames.length - 1;
  while (low < high) {
    const middle = Math.ceil((low + high) / 2);
    if (frames[middle].time_s <= currentTime.value) low = middle;
    else high = middle - 1;
  }
  return low;
});
const currentTelemetry = computed(() => {
  const frames = selectedVideo.value?.telemetry ?? [];
  return currentFrameIndex.value < 0
    ? undefined
    : frames[currentFrameIndex.value];
});
/** 幅度/速度变化比只在动作完成时写入帧数据，向前回溯最近一条即为当前值。 */
const currentMetrics = computed(() => {
  const frames = selectedVideo.value?.telemetry ?? [];
  for (let index = currentFrameIndex.value; index >= 0; index -= 1) {
    const metrics = frames[index]?.metrics;
    if (metrics) return metrics;
  }
  return undefined;
});
const STATE_LABELS: Record<string, string> = {
  OPEN: "张开",
  TOUCH: "接触",
  UNKNOWN: "未识别",
  TURNING: "轮替中",
  READY: "就绪",
  CLENCHED: "握紧",
  LIFTED: "抬起",
};
function liveSide(side: SideKey): { count?: number; lift?: number; state?: string } | undefined {
  const frame = currentTelemetry.value;
  if (!frame) return undefined;
  if (frame.sides) return frame.sides[side];
  const hand = frame.hands?.[side];
  const task = hand?.[activeTaskKey.value];
  return task && typeof task === "object"
    ? (task as { count?: number; lift?: number; state?: string })
    : undefined;
}
function liveMetrics(side: SideKey): LiveMetricSet | undefined {
  const metrics = currentMetrics.value;
  if (!metrics) return undefined;
  if (metrics.sides) return metrics.sides[side];
  return metrics.hands?.[side]?.[activeTaskKey.value];
}
function actionCount(side: SideKey) {
  return liveSide(side)?.count ?? activeTask.value[side]?.detected_actions ?? 0;
}
function requiredActions(side: SideKey) {
  return activeTask.value[side]?.required_actions ?? "—";
}
function amplitudePercent(side: SideKey) {
  const value = liveMetrics(side)?.amplitude;
  return typeof value === "number" ? formatRate(value) : "—";
}
function amplitudeBadge(side: SideKey) {
  const level = liveMetrics(side)?.amplitude_decrease_level
    ?? activeTask.value[side]?.amplitude_decrease_level;
  return typeof level === "number" && level > 0 ? `衰减 ${level} 级` : "";
}
function speedRatioValue(side: SideKey) {
  const value = liveMetrics(side)?.speed_ratio
    ?? activeTask.value[side]?.speed_ratio;
  return formatMetric(value);
}
function liveState(side: SideKey) {
  const raw = liveSide(side)?.state;
  if (!raw) return "—";
  return STATE_LABELS[raw] ?? raw;
}
const sidePrefix = computed(() => {
  const side = selectedSegment.value?.side ?? selectedVideo.value?.side;
  if (!side) return "";
  const left = side === "left";
  if (props.moduleId === "leg-motion") return left ? "左侧 · " : "右侧 · ";
  return left ? "左手 · " : "右手 · ";
});
const metricRows = computed(() => [
  {
    key: "count",
    label: "动作次数",
    value: (side: SideKey) => `${actionCount(side)} / ${requiredActions(side)}`,
    badge: () => "",
  },
  {
    key: "amplitude",
    label: "幅度",
    value: (side: SideKey) => amplitudePercent(side),
    badge: (side: SideKey) => amplitudeBadge(side),
  },
  {
    key: "speed",
    label: "速度变化比",
    value: (side: SideKey) => speedRatioValue(side),
    badge: () => "",
  },
  {
    key: "state",
    label: "当前状态",
    value: (side: SideKey) => liveState(side),
    badge: () => "",
  },
]);
function finalMetricValues(
  key: "pauses" | "speed_ratio" | "amplitude_decrease_level",
  formatted = false,
) {
  return displayedSideKeys.value
    .map((side) => {
      const value = activeTask.value[side]?.[key];
      return formatted ? formatMetric(value) : (value ?? "—");
    })
    .join(" / ");
}
function updateVideoTime(event: Event) {
  currentTime.value = (event.currentTarget as HTMLVideoElement).currentTime;
}
function startVideo() {
  finalScoreVisible.value = false;
}
function finishVideo(event: Event) {
  updateVideoTime(event);
  finalScoreVisible.value = true;
}
watch(videoUrl, () => {
  currentTime.value = 0;
  finalScoreVisible.value = false;
});
</script>

<template>
  <div class="motion-task-result">

    <div v-if="videos.length" class="motion-result-focus">
    <section class="pose-video-panel motion-video-panel">
      <header class="result-panel-heading">
        <div>
          <span class="panel-icon"><Video :size="17" /></span>
          <div>
            <strong>动作标注视频</strong>
            <small>
              {{
                segments.length
                  ? "每个分段独立识别，视频按分段输出"
                  : "关键点骨架与逐帧任务状态已写入画面"
              }}
            </small>
          </div>
        </div>
        <!-- 分段模式：按分段切换 -->
        <select
          v-if="segments.length > 1"
          v-model="selectedSegmentId"
          class="segment-select"
        >
          <option
            v-for="segment in segments"
            :key="segment.segment_id"
            :value="segment.segment_id"
          >
            {{ segment.label || segment.segment_id }}
          </option>
        </select>
        <!-- 非分段多视频（腿部多任务）：按视频切换 -->
        <select
          v-else-if="videos.length > 1"
          v-model="selectedVideoIndex"
          class="segment-select"
        >
          <option
            v-for="(video, index) in videos"
            :key="video.segment_id"
            :value="index"
          >
            {{ video.label || video.segment_id }}
          </option>
        </select>
      </header>
      <div v-if="videoUrl" class="pose-video-frame">
        <video
          :key="videoUrl"
          controls
          preload="metadata"
          :src="videoUrl"
          @play="startVideo"
          @timeupdate="updateVideoTime"
          @seeked="updateVideoTime"
          @ended="finishVideo"
        />
        <span class="video-mode-badge">
          <ScanLine :size="13" /> MediaPipe + RealSense
        </span>
      </div>
    </section>
    <aside class="motion-live-score-panel">
      <header>
        <span><Activity :size="17" /></span>
        <div>
          <small>{{ finalScoreVisible ? "回放结束 · 数值与评分表一致" : "视频回放中 · 指标随画面更新" }}</small>
          <strong>{{ sidePrefix }}{{ TASK_NAMES[activeTaskKey] ?? activeTaskKey }}</strong>
        </div>
      </header>
      <label v-if="taskSwitcherVisible" class="panel-task-select">
        <span>侧栏任务</span>
        <select v-model="manualTaskKey">
          <option v-for="key in taskKeys" :key="key" :value="key">
            {{ TASK_NAMES[key] ?? key }}
          </option>
        </select>
      </label>
      <div v-if="finalScoreVisible" class="score-reveal-banner">
        <span class="live-dot" />本动作评分已显示
      </div>
      <div v-if="finalScoreVisible" class="motion-live-score-sides score-reveal" :class="{ 'single-side': displayedSideKeys.length === 1 }">
        <section v-for="side in displayedSideKeys" :key="side">
          <span>{{ side === "left" ? "左侧" : "右侧" }}</span>
          <strong>{{ activeTask[side]?.score ?? "—" }}<small>/ 4</small></strong>
          <em :class="activeTask[side]?.status === 'COMPLETE' ? 'complete' : 'incomplete'">
            {{ actionCount(side) }} / {{ requiredActions(side) }} 次
          </em>
        </section>
      </div>
      <section class="motion-live-metrics" :class="{ unavailable: !currentMetrics }">
        <header>
          <span class="live-dot" />
          <span>实时指标</span>
          <strong>Frame {{ currentTelemetry?.frame_index ?? "—" }} · {{ formatMetric(currentTime, 1) }} s</strong>
        </header>
        <div class="motion-live-metric-grid" :class="{ 'single-side': displayedSideKeys.length === 1 }">
          <span class="metric-cell metric-head" />
          <span
            v-for="side in displayedSideKeys"
            :key="`head-${side}`"
            class="metric-cell metric-head"
          >
            {{ side === "left" ? "左侧" : "右侧" }}
          </span>
          <template v-for="row in metricRows" :key="row.key">
            <span class="metric-cell metric-label">{{ row.label }}</span>
            <span
              v-for="side in displayedSideKeys"
              :key="`${row.key}-${side}`"
              class="metric-cell metric-value"
            >
              {{ row.value(side) }}
              <em v-if="row.badge(side)">{{ row.badge(side) }}</em>
            </span>
          </template>
        </div>
        <small v-if="!currentMetrics" class="metric-hint">本次结果没有逐帧指标，上方为最终评分值。</small>
      </section>
      <dl v-if="finalScoreVisible" class="motion-current-metrics score-reveal">
        <div><dt>停顿次数</dt><dd>{{ finalMetricValues("pauses") }}</dd></div>
      </dl>
      <p>{{ finalScoreVisible ? "回放结束，逐帧指标已收敛为评分表中的同一数值。" : "动作次数、幅度与速度变化比按当前播放位置实时累计。" }}</p>
    </aside>
    </div>
    <div
      v-else-if="result.result_data.visualization"
      class="visualization-unavailable"
    >
      <Video :size="28" />
      <strong>本次结果没有标注视频</strong>
      <p>新执行的评估会生成；旧任务仍可查看已保存的评分指标。</p>
    </div>

    <!-- 分段模式：当前分段信息条 -->
    <div v-if="selectedSegment" class="segment-info-bar">
      <span>{{ selectedSegment.label || selectedSegment.segment_id }}</span>
      <small>
        {{ selectedSegment.task_type || "手部动作" }} ·
        {{ formatMetric(selectedSegment.start_s, 2) }}–{{ formatMetric(selectedSegment.end_s, 2) }} s
      </small>
    </div>

    <details class="all-score-details">
      <summary>查看全部动作评分明细</summary>
    <div class="motion-task-grid">
      <article v-for="(sides, taskKey) in tasks" :key="taskKey">
        <header>
          <span><Activity :size="16" /></span>
          <div>
            <strong>{{ TASK_NAMES[taskKey] ?? taskKey }}</strong>
            <small>左右侧独立评分</small>
          </div>
        </header>
        <div class="side-comparison">
          <section v-for="side in sideKeys" :key="side">
            <div class="side-score-heading">
              <span>{{ side === "left" ? "左侧" : "右侧" }}</span>
              <strong>{{ sides[side]?.score ?? "—" }}<small>/ 4</small></strong>
            </div>
            <dl>
              <div>
                <dt>动作完成</dt>
                <dd>
                  {{ sides[side]?.detected_actions ?? 0 }} /
                  {{ sides[side]?.required_actions ?? "—" }} 次
                </dd>
              </div>
              <div><dt>停顿次数</dt><dd>{{ sides[side]?.pauses ?? "—" }}</dd></div>
              <div><dt>速度变化比</dt><dd>{{ formatMetric(sides[side]?.speed_ratio) }}</dd></div>
              <div><dt>幅度递减等级</dt><dd>{{ sides[side]?.amplitude_decrease_level ?? "—" }}</dd></div>
            </dl>
            <span v-if="sides[side]?.rate_metrics_reliable === false" class="metrics-unreliable">
              动作数不足，速度/幅度未参与评分
            </span>
            <span
              class="completion-state"
              :class="sides[side]?.status === 'COMPLETE' ? 'complete' : 'incomplete'"
            >
              {{ sides[side]?.status === "COMPLETE" ? "采集完整" : "采集不完整" }}
            </span>
          </section>
        </div>
      </article>
    </div>
    </details>

    <ul v-if="result.warnings.length" class="result-warnings">
      <li v-for="warning in result.warnings" :key="warning">
        <CircleAlert :size="14" />{{ warning }}
      </li>
    </ul>
  </div>
</template>
