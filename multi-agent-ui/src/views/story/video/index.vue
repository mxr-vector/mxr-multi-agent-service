<script setup lang="ts">
/**
 * 视频生成：对话式直接生成视频片段。
 *
 * 用户选择「文生视频」「首尾帧」或「参考图」模式，输入提示词直接提交生成；
 * 生成记录按用户持久化，页面以对话流展示历史，完成后的片段可播放/下载/删除。
 */
import { computed, nextTick, onMounted, onUnmounted, reactive, ref } from "vue";
import { ElMessage, ElMessageBox } from "element-plus";
import { Close, Plus, VideoCamera } from "@element-plus/icons-vue";
import { useDictStore } from "@/stores/dictStore";
import { formatDateTime } from "@/utils/format";
import { confirmDanger } from "@/utils/confirm";
import { saveBlobFile } from "@/utils/download";
import {
  storyAiApi,
  storyFileUrl,
  videoApi,
  videoGenerationApi,
  type StoryVideoGenerationCreatePayload,
  type StoryVideoGenerationMode,
  type StoryVideoGenerationVO,
} from "@/api/story";

const dictStore = useDictStore();
dictStore.ensureLoaded();

const PAGE_SIZE = 30;
const MAX_REFERENCES = 9;
const MAX_IMAGE_MB = 15;
const IMAGE_ACCEPT = "image/png,image/jpeg,image/webp";
const POLL_BASE_MS = 3000;
const POLL_MAX_MS = 30000;

const MODE_LABEL: Record<StoryVideoGenerationMode, string> = {
  text: "文生视频",
  first_last: "首尾帧模式",
  reference: "参考图模式",
};
const STATUS_LABEL: Record<string, string> = {
  queued: "排队中",
  generating: "生成中",
  done: "已完成",
  failed: "失败",
  cancelled: "已中止",
};
const STATUS_TAG: Record<string, "info" | "warning" | "success" | "danger"> = {
  queued: "info",
  generating: "warning",
  done: "success",
  failed: "danger",
  cancelled: "info",
};

const resolutionOptions = computed(() => dictStore.getOptions("video_resolution"));
const ratioOptions = computed(() => dictStore.getOptions("video_ratio"));

// 生成时长范围：0-45s 滑块，默认 30s
const DURATION_MIN = 0;
const DURATION_MAX = 45;
const DURATION_DEFAULT = 30;
const DURATION_MARKS: Record<number, string> = {
  0: "0s",
  15: "15s",
  30: "30s",
  45: "45s",
};

function formatDurationTooltip(value: number): string {
  return `${value}s`;
}

// —— 生成配置（缺省取模型管理 video 角色 extra） ——
const mode = ref<StoryVideoGenerationMode>("text");
const resolution = ref("480P");
const ratio = ref("adaptive");
const duration = ref<number>(DURATION_DEFAULT);
const modelName = ref("");
const supportsLastFrame = ref(true);

async function loadConfig() {
  try {
    const res = await videoApi.generationOptions();
    const options = res.data;
    if (!options) return;
    if (options.resolution) resolution.value = options.resolution;
    if (options.ratio) ratio.value = options.ratio;
    modelName.value = options.model;
    supportsLastFrame.value = options.supports_last_frame !== false;
  } catch {
    // 配置接口不可用时沿用默认规格，生成时由后端兜底
  }
}

// —— 对话历史 ——
const loading = ref(false);
const loadingMore = ref(false);
const items = ref<StoryVideoGenerationVO[]>([]);
const nextCursor = ref<string | null>(null);
const streamRef = ref<HTMLElement | null>(null);
const stoppingIds = reactive<Record<string, boolean>>({});
const downloadingIds = reactive<Record<string, boolean>>({});

function isActive(item?: StoryVideoGenerationVO | null): boolean {
  return Boolean(item && (item.status === "queued" || item.status === "generating"));
}

const activeItems = computed(() => items.value.filter((item) => isActive(item)));
const hasMore = computed(() => !!nextCursor.value);

const empty = computed(() => !loading.value && !items.value.length);

function isNearBottom(threshold = 140): boolean {
  const el = streamRef.value;
  if (!el) return true;
  return el.scrollHeight - el.scrollTop - el.clientHeight < threshold;
}

function scrollToBottom(force = false) {
  nextTick(() => {
    const el = streamRef.value;
    if (!el) return;
    if (force || isNearBottom()) {
      el.scrollTop = el.scrollHeight;
    }
  });
}

async function loadInitial() {
  loading.value = true;
  try {
    const res = await videoGenerationApi.list({ limit: PAGE_SIZE });
    const data = res.data;
    items.value = [...(data?.items ?? [])].reverse();
    nextCursor.value = data?.next_cursor ?? null;
    await nextTick();
    scrollToBottom(true);
  } finally {
    loading.value = false;
  }
  syncPolling();
}

async function loadMore() {
  if (loadingMore.value || !hasMore.value || !nextCursor.value) return;
  loadingMore.value = true;
  const cursor = nextCursor.value;
  const container = streamRef.value;
  const prevHeight = container?.scrollHeight ?? 0;
  const prevTop = container?.scrollTop ?? 0;
  try {
    const res = await videoGenerationApi.list({ limit: PAGE_SIZE, cursor });
    const older = [...(res.data?.items ?? [])].reverse();
    if (older.length) {
      items.value = [...older, ...items.value];
    }
    nextCursor.value = res.data?.next_cursor ?? null;
    await nextTick();
    if (container) {
      container.scrollTop = container.scrollHeight - prevHeight + prevTop;
    }
  } catch {
    // 错误拦截器统一提示
  } finally {
    loadingMore.value = false;
  }
}

// —— 轮询：按在途任务 ID 批量刷新状态，暂时性错误退避重试 ——
let pollTimer: ReturnType<typeof setTimeout> | null = null;
let pollDelay = POLL_BASE_MS;
let pollInFlight = false;
let disposed = false;

function stopPolling() {
  if (pollTimer) {
    clearTimeout(pollTimer);
    pollTimer = null;
  }
  pollDelay = POLL_BASE_MS;
}

function scheduleNextPoll() {
  if (disposed || !activeItems.value.length) {
    stopPolling();
    return;
  }
  if (pollTimer || pollInFlight) return;
  pollTimer = setTimeout(async () => {
    pollTimer = null;
    if (disposed || !activeItems.value.length) return;
    pollInFlight = true;
    try {
      await refreshActive();
      pollDelay = POLL_BASE_MS;
    } catch {
      // 网络/服务暂时错误：指数退避重试，不清空在途状态
      pollDelay = Math.min(pollDelay * 2, POLL_MAX_MS);
    } finally {
      pollInFlight = false;
    }
    scheduleNextPoll();
  }, pollDelay);
}

function syncPolling() {
  if (!activeItems.value.length) {
    stopPolling();
    return;
  }
  scheduleNextPoll();
}

async function refreshActive() {
  const active = items.value.filter(isActive);
  if (!active.length) return;
  const previous = new Map(active.map((item) => [item.id, item.status]));
  const res = await videoGenerationApi.statuses(active.map((item) => item.id));
  const latest = res.data ?? [];
  let finishedCount = 0;
  const failures: string[] = [];
  for (const fresh of latest) {
    const index = items.value.findIndex((item) => item.id === fresh.id);
    if (index === -1) continue;
    const before = previous.get(fresh.id);
    items.value[index] = fresh;
    if (before && before !== fresh.status) {
      if (fresh.status === "failed") {
        failures.push(
          fresh.error_message ? `视频生成失败：${fresh.error_message}` : "视频生成失败"
        );
      } else if (fresh.status === "done") {
        finishedCount += 1;
      }
    }
  }
  for (const message of failures) {
    ElMessage.error(message);
  }
  if (finishedCount > 0) {
    ElMessage.success(finishedCount === 1 ? "视频生成完成" : `${finishedCount} 个视频生成完成`);
    scrollToBottom(false);
  }
}

// —— 图片上传（复用通用上传接口，落在当前用户上传目录） ——
interface UploadedImage {
  image_file: string;
  url: string;
}

const prompt = ref("");
const submitting = ref(false);
const firstFrame = ref<UploadedImage | null>(null);
const lastFrame = ref<UploadedImage | null>(null);
const referenceImages = ref<UploadedImage[]>([]);
const uploadingFirst = ref(false);
const uploadingLast = ref(false);
const uploadingRefs = ref(false);

const firstInput = ref<HTMLInputElement | null>(null);
const lastInput = ref<HTMLInputElement | null>(null);
const refInput = ref<HTMLInputElement | null>(null);

const uploadingAny = computed(
  () => uploadingFirst.value || uploadingLast.value || uploadingRefs.value
);

function validateImage(file: File): string | null {
  if (!file.type.startsWith("image/")) {
    return "请上传图片文件（PNG/JPG/WEBP）";
  }
  if (file.size > MAX_IMAGE_MB * 1024 * 1024) {
    return `图片大小不能超过 ${MAX_IMAGE_MB}MB`;
  }
  return null;
}

async function uploadOne(file: File): Promise<UploadedImage | null> {
  const error = validateImage(file);
  if (error) {
    ElMessage.error(error);
    return null;
  }
  try {
    const res = await storyAiApi.uploadImage(file);
    if (!res.data?.image_file) return null;
    return {
      image_file: res.data.image_file,
      url: storyFileUrl(res.data.image_file),
    };
  } catch {
    // 错误拦截器统一提示
    return null;
  }
}

function triggerFirstUpload() {
  if (uploadingFirst.value) return;
  firstInput.value?.click();
}

function triggerLastUpload() {
  if (!supportsLastFrame.value) {
    ElMessage.info("当前视频模型不支持尾帧，仅使用首帧生成");
    return;
  }
  if (uploadingLast.value) return;
  lastInput.value?.click();
}

function triggerRefUpload() {
  if (uploadingRefs.value) return;
  if (referenceImages.value.length >= MAX_REFERENCES) {
    ElMessage.warning(`参考图最多 ${MAX_REFERENCES} 张`);
    return;
  }
  refInput.value?.click();
}

async function onFirstChange(event: Event) {
  const target = event.target as HTMLInputElement;
  const file = target.files?.[0];
  target.value = "";
  if (!file) return;
  uploadingFirst.value = true;
  try {
    const uploaded = await uploadOne(file);
    if (uploaded) firstFrame.value = uploaded;
  } finally {
    uploadingFirst.value = false;
  }
}

async function onLastChange(event: Event) {
  const target = event.target as HTMLInputElement;
  const file = target.files?.[0];
  target.value = "";
  if (!file || !supportsLastFrame.value) return;
  uploadingLast.value = true;
  try {
    const uploaded = await uploadOne(file);
    if (uploaded) lastFrame.value = uploaded;
  } finally {
    uploadingLast.value = false;
  }
}

async function onRefsChange(event: Event) {
  const target = event.target as HTMLInputElement;
  const files = Array.from(target.files ?? []);
  target.value = "";
  if (!files.length) return;
  const remaining = MAX_REFERENCES - referenceImages.value.length;
  if (remaining <= 0) {
    ElMessage.warning(`参考图最多 ${MAX_REFERENCES} 张`);
    return;
  }
  if (files.length > remaining) {
    ElMessage.warning(`参考图最多 ${MAX_REFERENCES} 张，已截取前 ${remaining} 张`);
  }
  uploadingRefs.value = true;
  try {
    for (const file of files.slice(0, remaining)) {
      const uploaded = await uploadOne(file);
      if (uploaded) referenceImages.value.push(uploaded);
    }
  } finally {
    uploadingRefs.value = false;
  }
}

function removeReference(index: number) {
  referenceImages.value.splice(index, 1);
}

const promptPlaceholder = computed(() => {
  if (mode.value === "text") {
    return "描述画面内容与镜头运动，例如：镜头缓缓推进，人物转身望向远方，光线由暖转冷…";
  }
  if (mode.value === "first_last") {
    return "描述画面与镜头运动，例如：从首帧开始，镜头缓缓推进，人物转身望向远方…";
  }
  return "描述视频内容，可用【图1】【图2】按顺序引用参考图，例如：让【图1】的人物走进【图2】的场景…";
});

const modeHint = computed(() => {
  if (mode.value === "text") {
    return "文生视频无需上传图片，直接输入提示词即可生成。";
  }
  if (mode.value === "first_last") {
    return supportsLastFrame.value
      ? "首帧必选、尾帧可选；同时上传首尾帧可让画面从首帧自然过渡到尾帧。"
      : "当前视频模型不支持尾帧，将仅使用首帧生成。";
  }
  return `最多上传 ${MAX_REFERENCES} 张参考图，提示词中可用【图1】【图2】按上传顺序引用。`;
});

// —— 提交生成 ——
async function handleSend() {
  if (submitting.value) return;
  const text = prompt.value.trim();
  if (!text) {
    ElMessage.warning("请输入视频生成提示词");
    return;
  }
  if (uploadingAny.value) {
    ElMessage.warning("图片上传中，请稍候再提交");
    return;
  }
  const payload: StoryVideoGenerationCreatePayload = {
    mode: mode.value,
    prompt: text,
    resolution: resolution.value || undefined,
    ratio: ratio.value || undefined,
    duration: duration.value,
  };
  if (mode.value === "first_last") {
    if (!firstFrame.value) {
      ElMessage.warning("请先上传首帧图片");
      return;
    }
    payload.first_frame_file = firstFrame.value.image_file;
    if (supportsLastFrame.value && lastFrame.value) {
      payload.last_frame_file = lastFrame.value.image_file;
    }
  } else if (mode.value === "reference") {
    if (!referenceImages.value.length) {
      ElMessage.warning("请至少上传一张参考图");
      return;
    }
    payload.reference_files = referenceImages.value.map((item) => item.image_file);
  }

  submitting.value = true;
  try {
    const res = await videoGenerationApi.create(payload);
    if (res.data) {
      items.value.push(res.data);
      prompt.value = "";
      firstFrame.value = null;
      lastFrame.value = null;
      referenceImages.value = [];
      ElMessage.success("已提交视频生成任务");
      await nextTick();
      scrollToBottom(true);
      syncPolling();
    }
  } catch {
    // 错误拦截器统一提示
  } finally {
    submitting.value = false;
  }
}

function onPromptKeydown(event: KeyboardEvent) {
  if (event.isComposing) return;
  if (event.key === "Enter" && !event.shiftKey) {
    event.preventDefault();
    handleSend();
  }
}

// —— 停止 / 删除 / 下载 ——
async function handleStop(item: StoryVideoGenerationVO) {
  try {
    await ElMessageBox.confirm("确定中止这条视频生成任务吗？", "中止生成", {
      confirmButtonText: "确定中止",
      cancelButtonText: "继续生成",
      type: "warning",
    });
  } catch {
    return;
  }
  stoppingIds[item.id] = true;
  try {
    await videoGenerationApi.stop(item.id);
    ElMessage.warning("已中止视频生成任务");
  } catch {
    // 错误拦截器统一提示
  } finally {
    stoppingIds[item.id] = false;
  }
  try {
    await refreshActive();
  } catch {
    // 状态刷新失败交由轮询退避重试
  }
  syncPolling();
}

async function handleDelete(item: StoryVideoGenerationVO) {
  const confirmed = await confirmDanger("确定删除这条视频生成记录吗？已生成的视频文件将一并清理。");
  if (!confirmed) return;
  try {
    await videoGenerationApi.remove(item.id);
    items.value = items.value.filter((entry) => entry.id !== item.id);
    ElMessage.success("生成记录已删除");
    syncPolling();
  } catch {
    // 错误拦截器统一提示
  }
}

function safeFilename(name: string): string {
  return name.replace(/[\\/:*?"<>|]+/g, "_").trim() || "视频生成";
}

async function handleDownload(item: StoryVideoGenerationVO) {
  if (!item.video_file) {
    ElMessage.info("该视频尚未生成完成");
    return;
  }
  if (downloadingIds[item.id]) return;
  const dot = item.video_file.lastIndexOf(".");
  const suffix = dot !== -1 ? item.video_file.slice(dot) : ".mp4";
  const filename = `${safeFilename(item.prompt.slice(0, 20))}${suffix}`;
  downloadingIds[item.id] = true;
  try {
    // 走 Authorization 请求头获取 Blob，避免把 JWT 拼进 URL/访问日志
    const blob = await videoGenerationApi.download(item.id);
    if (await saveBlobFile(blob, filename)) {
      ElMessage.success("视频下载已开始");
    }
  } catch {
    // 错误拦截器统一提示
  } finally {
    downloadingIds[item.id] = false;
  }
}

// —— 展示辅助 ——
function itemAttachments(item: StoryVideoGenerationVO): Array<{ file: string; label: string }> {
  if (item.mode === "text") return [];
  if (item.mode === "first_last") {
    const list: Array<{ file: string; label: string }> = [];
    if (item.first_frame_file) list.push({ file: item.first_frame_file, label: "首帧" });
    if (item.last_frame_file) list.push({ file: item.last_frame_file, label: "尾帧" });
    return list;
  }
  return (item.reference_files ?? [])
    .filter((file) => typeof file === "string" && file)
    .map((file, index) => ({ file, label: `图${index + 1}` }));
}

function formatDuration(ms: number | null): string {
  return ms ? `${(ms / 1000).toFixed(1)}s` : "";
}

function formatSize(bytes: number | null): string {
  if (!bytes) return "";
  if (bytes >= 1024 * 1024) return `${(bytes / 1024 / 1024).toFixed(1)}MB`;
  return `${Math.max(1, Math.round(bytes / 1024))}KB`;
}

function specLabel(item: StoryVideoGenerationVO): string {
  return [item.resolution, item.ratio, item.duration != null ? `${item.duration}s` : ""]
    .filter(Boolean)
    .join(" · ");
}

function doneMeta(item: StoryVideoGenerationVO): string {
  return [
    formatDuration(item.duration_ms),
    item.width && item.height ? `${item.width}×${item.height}` : "",
    formatSize(item.file_size),
    specLabel(item),
  ]
    .filter(Boolean)
    .join(" · ");
}

onMounted(async () => {
  await Promise.all([loadConfig(), loadInitial()]);
});

onUnmounted(() => {
  disposed = true;
  stopPolling();
});
</script>

<template>
  <div class="video-studio-page list-page">
    <div class="studio-head">
      <div>
        <h2 class="studio-title">视频生成</h2>
        <div class="studio-desc">
          支持文生视频，或选择首尾帧/参考图模式，输入描述直接对话式生成视频片段。
        </div>
      </div>
      <div class="studio-head-right">
        <el-tag v-if="modelName" size="small" type="info">{{ modelName }}</el-tag>
      </div>
    </div>

    <div class="studio-panel list-panel">
      <div ref="streamRef" v-loading="loading" class="chat-scroll list-scroll">
        <div v-if="hasMore" class="load-more">
          <el-button text type="primary" :loading="loadingMore" @click="loadMore">
            加载更早记录
          </el-button>
        </div>

        <div v-if="empty" class="empty-wrap">
          <el-empty
            description="还没有生成记录，在下方选择模式并上传图片开始生成"
            :image-size="96"
          />
        </div>

        <div v-for="item in items" :key="item.id" class="chat-item">
          <!-- 用户消息：提示词 + 上传图片 -->
          <div class="msg-row user-row">
            <div class="user-bubble">
              <div class="bubble-text">{{ item.prompt }}</div>
              <div v-if="itemAttachments(item).length" class="bubble-attachments">
                <div
                  v-for="attachment in itemAttachments(item)"
                  :key="attachment.file"
                  class="attach-thumb"
                >
                  <img :src="storyFileUrl(attachment.file)" class="attach-thumb-img" alt="" />
                  <span class="attach-thumb-label">{{ attachment.label }}</span>
                </div>
              </div>
              <div class="bubble-meta">
                {{ MODE_LABEL[item.mode] }} · {{ formatDateTime(item.created_at) }}
              </div>
            </div>
          </div>

          <!-- 助手消息：生成状态与成片 -->
          <div class="msg-row assistant-row">
            <div class="assistant-card">
              <div class="card-head">
                <span class="card-title">视频生成</span>
                <el-tag size="small" :type="STATUS_TAG[item.status] || 'info'">
                  {{ STATUS_LABEL[item.status] || item.status }}
                </el-tag>
                <span v-if="specLabel(item)" class="card-spec">{{ specLabel(item) }}</span>
              </div>

              <div v-if="isActive(item)" class="generating-box">
                <el-icon class="is-loading"><VideoCamera /></el-icon>
                <span>
                  {{ item.status === "queued" ? "排队中，等待生成…" : "视频生成中，请耐心等待…" }}
                </span>
                <el-button
                  size="small"
                  type="danger"
                  plain
                  :loading="stoppingIds[item.id]"
                  @click="handleStop(item)"
                >
                  停止
                </el-button>
              </div>

              <template v-else-if="item.status === 'done' && item.video_file">
                <video
                  :src="storyFileUrl(item.video_file)"
                  :poster="storyFileUrl(item.cover_file) || undefined"
                  controls
                  preload="metadata"
                  class="video-player"
                />
                <div class="card-actions">
                  <span class="video-meta">{{ doneMeta(item) }}</span>
                  <div class="card-action-buttons">
                    <el-button
                      type="primary"
                      size="small"
                      :loading="downloadingIds[item.id]"
                      @click="handleDownload(item)"
                    >
                      下载视频
                    </el-button>
                    <el-button size="small" type="danger" plain @click="handleDelete(item)">
                      删除
                    </el-button>
                  </div>
                </div>
              </template>

              <div v-else class="failed-box">
                <span class="failed-text">
                  {{ STATUS_LABEL[item.status] || item.status
                  }}{{ item.error_message ? `：${item.error_message}` : "" }}
                </span>
                <el-button size="small" type="danger" plain @click="handleDelete(item)">
                  删除
                </el-button>
              </div>
            </div>
          </div>
        </div>
      </div>

      <!-- 底部输入区 -->
      <div class="composer list-footer">
        <div class="composer-top">
          <el-radio-group v-model="mode" size="small">
            <el-radio-button value="text">文生视频</el-radio-button>
            <el-radio-button value="first_last">首尾帧</el-radio-button>
            <el-radio-button value="reference">参考图</el-radio-button>
          </el-radio-group>
          <div class="spec-selects">
            <el-select v-model="resolution" size="small" class="spec-select" placeholder="分辨率">
              <el-option
                v-for="option in resolutionOptions"
                :key="option.value"
                :label="option.label"
                :value="option.value"
              />
              <el-option v-if="!resolutionOptions.length" label="480P" value="480P" />
            </el-select>
            <el-select v-model="ratio" size="small" class="spec-select" placeholder="画幅">
              <el-option
                v-for="option in ratioOptions"
                :key="option.value"
                :label="option.label"
                :value="option.value"
              />
              <el-option v-if="!ratioOptions.length" label="自适应" value="adaptive" />
            </el-select>
          </div>
        </div>

        <div class="duration-row">
          <span class="duration-label">生成时长</span>
          <el-slider
            v-model="duration"
            class="duration-slider"
            :min="DURATION_MIN"
            :max="DURATION_MAX"
            :step="1"
            :marks="DURATION_MARKS"
            :format-tooltip="formatDurationTooltip"
          />
          <span class="duration-value">{{ duration }}s</span>
        </div>

        <!-- 首尾帧模式 -->
        <div v-if="mode === 'first_last'" class="attach-row">
          <div
            class="frame-slot"
            :class="{ filled: !!firstFrame }"
            @click="firstFrame ? undefined : triggerFirstUpload()"
          >
            <template v-if="firstFrame">
              <img :src="firstFrame.url" class="frame-img" alt="首帧" />
              <span class="frame-label">首帧</span>
              <button
                type="button"
                class="thumb-remove"
                title="移除首帧"
                @click.stop="firstFrame = null"
              >
                <el-icon :size="11"><Close /></el-icon>
              </button>
            </template>
            <template v-else>
              <el-icon :size="18"><Plus /></el-icon>
              <span>{{ uploadingFirst ? "上传中…" : "上传首帧" }}</span>
            </template>
          </div>

          <div
            class="frame-slot"
            :class="{ filled: !!lastFrame, disabled: !supportsLastFrame }"
            @click="lastFrame ? undefined : triggerLastUpload()"
          >
            <template v-if="lastFrame">
              <img :src="lastFrame.url" class="frame-img" alt="尾帧" />
              <span class="frame-label">尾帧</span>
              <button
                type="button"
                class="thumb-remove"
                title="移除尾帧"
                @click.stop="lastFrame = null"
              >
                <el-icon :size="11"><Close /></el-icon>
              </button>
            </template>
            <template v-else>
              <el-icon :size="18"><Plus /></el-icon>
              <span>{{ uploadingLast ? "上传中…" : "上传尾帧（可选）" }}</span>
            </template>
          </div>

          <span class="attach-hint">{{ modeHint }}</span>
        </div>

        <!-- 参考图模式 -->
        <div v-else-if="mode === 'reference'" class="attach-row">
          <div class="ref-grid">
            <div
              v-for="(image, index) in referenceImages"
              :key="`${image.image_file}-${index}`"
              class="ref-item"
            >
              <img :src="image.url" class="frame-img" :alt="`参考图${index + 1}`" />
              <span class="frame-label">图{{ index + 1 }}</span>
              <button
                type="button"
                class="thumb-remove"
                title="移除参考图"
                @click="removeReference(index)"
              >
                <el-icon :size="11"><Close /></el-icon>
              </button>
            </div>
            <div
              v-if="referenceImages.length < MAX_REFERENCES"
              class="ref-add"
              @click="triggerRefUpload"
            >
              <el-icon :size="18"><Plus /></el-icon>
              <span>{{ uploadingRefs ? "上传中…" : "添加参考图" }}</span>
            </div>
          </div>
          <span class="attach-hint">{{ modeHint }}</span>
        </div>

        <!-- 文生视频模式提示 -->
        <div v-else class="attach-row">
          <span class="attach-hint">{{ modeHint }}</span>
        </div>

        <div class="input-row">
          <el-input
            v-model="prompt"
            type="textarea"
            :autosize="{ minRows: 2, maxRows: 5 }"
            :placeholder="promptPlaceholder"
            resize="none"
            @keydown="onPromptKeydown"
          />
          <el-button
            type="primary"
            class="send-btn"
            :icon="VideoCamera"
            :loading="submitting"
            :disabled="uploadingAny"
            @click="handleSend"
          >
            生成视频
          </el-button>
        </div>
        <div class="hint-text">Enter 发送，Shift + Enter 换行</div>

        <input
          ref="firstInput"
          type="file"
          :accept="IMAGE_ACCEPT"
          class="hidden-input"
          @change="onFirstChange"
        />
        <input
          ref="lastInput"
          type="file"
          :accept="IMAGE_ACCEPT"
          class="hidden-input"
          @change="onLastChange"
        />
        <input
          ref="refInput"
          type="file"
          :accept="IMAGE_ACCEPT"
          multiple
          class="hidden-input"
          @change="onRefsChange"
        />
      </div>
    </div>
  </div>
</template>

<style scoped>
.video-studio-page {
  padding: 16px 20px;
  gap: 12px;
}
.studio-head {
  flex: 0 0 auto;
  display: flex;
  align-items: flex-start;
  justify-content: space-between;
  gap: 12px;
}
.studio-title {
  margin: 0;
  font-size: 18px;
  color: #1f2d3d;
}
.studio-desc {
  margin-top: 4px;
  font-size: 12px;
  color: #7d879a;
}
.studio-head-right {
  display: flex;
  align-items: center;
  gap: 8px;
}
.studio-panel {
  border: 1px solid #e5e9f2;
  border-radius: 12px;
  background: #f7f9fc;
}
.chat-scroll {
  padding: 16px 18px;
  display: flex;
  flex-direction: column;
  gap: 16px;
}
.load-more {
  text-align: center;
}
.empty-wrap {
  padding: 48px 0;
}
.chat-item {
  display: flex;
  flex-direction: column;
  gap: 10px;
}
.msg-row {
  display: flex;
}
.user-row {
  justify-content: flex-end;
}
.assistant-row {
  justify-content: flex-start;
}
.user-bubble {
  max-width: min(680px, 82%);
  padding: 10px 14px;
  border-radius: 14px 14px 4px 14px;
  background: #526ae2;
  color: #fff;
  box-shadow: 0 4px 12px rgba(82, 106, 226, 0.18);
}
.bubble-text {
  font-size: 13px;
  line-height: 1.6;
  white-space: pre-wrap;
  word-break: break-word;
}
.bubble-attachments {
  display: flex;
  flex-wrap: wrap;
  gap: 8px;
  margin-top: 8px;
}
.attach-thumb {
  position: relative;
  width: 64px;
  height: 64px;
  overflow: hidden;
  border-radius: 8px;
  background: rgba(255, 255, 255, 0.16);
}
.attach-thumb-img {
  width: 100%;
  height: 100%;
  object-fit: cover;
  display: block;
}
.attach-thumb-label {
  position: absolute;
  left: 0;
  right: 0;
  bottom: 0;
  padding: 1px 4px;
  font-size: 10px;
  text-align: center;
  color: #fff;
  background: linear-gradient(transparent, rgba(0, 0, 0, 0.62));
}
.bubble-meta {
  margin-top: 6px;
  font-size: 11px;
  opacity: 0.78;
}
.assistant-card {
  max-width: min(720px, 88%);
  padding: 12px 14px;
  border: 1px solid #e5e9f2;
  border-radius: 14px 14px 14px 4px;
  background: #fff;
  box-shadow: 0 4px 14px rgba(37, 50, 82, 0.05);
}
.card-head {
  display: flex;
  align-items: center;
  gap: 8px;
  flex-wrap: wrap;
}
.card-title {
  font-size: 12px;
  font-weight: 600;
  color: #1f2d3d;
}
.card-spec {
  font-size: 11px;
  color: #9aa4b5;
}
.generating-box {
  margin-top: 10px;
  display: flex;
  align-items: center;
  gap: 8px;
  font-size: 13px;
  color: #526ae2;
}
.video-player {
  display: block;
  width: 100%;
  max-height: 360px;
  margin-top: 10px;
  border-radius: 10px;
  background: #000;
}
.card-actions {
  margin-top: 10px;
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 10px;
  flex-wrap: wrap;
}
.card-action-buttons {
  display: flex;
  align-items: center;
  gap: 8px;
}
.video-meta {
  font-size: 12px;
  color: #7d879a;
}
.failed-box {
  margin-top: 10px;
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 10px;
  font-size: 12px;
  color: #d9534f;
}
.failed-text {
  word-break: break-word;
}
.composer {
  display: flex;
  flex-direction: column;
  gap: 10px;
  padding: 12px 16px 14px;
  border-top: 1px solid #e5e9f2;
  border-radius: 0 0 12px 12px;
  background: #fff;
}
.composer-top {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 10px;
  flex-wrap: wrap;
}
.spec-selects {
  display: flex;
  align-items: center;
  gap: 8px;
  flex-wrap: wrap;
}
.spec-select {
  width: 108px;
}
.duration-row {
  display: flex;
  align-items: center;
  gap: 12px;
  padding: 0 4px;
}
.duration-label {
  flex: 0 0 auto;
  font-size: 12px;
  color: #526ae2;
  font-weight: 500;
}
.duration-slider {
  flex: 1;
  max-width: 320px;
  margin: 0 12px;
  padding-bottom: 14px;
}
.duration-value {
  flex: 0 0 auto;
  min-width: 38px;
  font-size: 12px;
  color: #526ae2;
  font-weight: 600;
}
.attach-row {
  display: flex;
  align-items: flex-start;
  gap: 10px;
  flex-wrap: wrap;
}
.frame-slot {
  position: relative;
  width: 96px;
  height: 96px;
  display: flex;
  flex-direction: column;
  align-items: center;
  justify-content: center;
  gap: 4px;
  overflow: hidden;
  border: 1px dashed #c8d0e0;
  border-radius: 10px;
  background: #fafbfd;
  color: #7d879a;
  font-size: 12px;
  text-align: center;
  cursor: pointer;
  transition:
    border-color 0.2s,
    color 0.2s;
}
.frame-slot:hover {
  border-color: #526ae2;
  color: #526ae2;
}
.frame-slot.filled {
  border-style: solid;
  border-color: #dfe5f0;
  cursor: default;
}
.frame-slot.disabled {
  cursor: not-allowed;
  opacity: 0.55;
}
.frame-img {
  display: block;
  width: 100%;
  height: 100%;
  object-fit: cover;
}
.frame-label {
  position: absolute;
  left: 0;
  right: 0;
  bottom: 0;
  padding: 2px 6px;
  font-size: 11px;
  color: #fff;
  background: linear-gradient(transparent, rgba(0, 0, 0, 0.65));
}
.thumb-remove {
  position: absolute;
  top: 4px;
  right: 4px;
  display: flex;
  align-items: center;
  justify-content: center;
  width: 18px;
  height: 18px;
  padding: 0;
  border: none;
  border-radius: 50%;
  background: rgba(15, 23, 42, 0.65);
  color: #fff;
  cursor: pointer;
}
.thumb-remove:hover {
  background: rgba(15, 23, 42, 0.85);
}
.ref-grid {
  display: flex;
  flex-wrap: wrap;
  gap: 10px;
}
.ref-item {
  position: relative;
  width: 84px;
  height: 84px;
  overflow: hidden;
  border: 1px solid #dfe5f0;
  border-radius: 10px;
  background: #fff;
}
.ref-add {
  width: 84px;
  height: 84px;
  display: flex;
  flex-direction: column;
  align-items: center;
  justify-content: center;
  gap: 4px;
  border: 1px dashed #c8d0e0;
  border-radius: 10px;
  background: #fafbfd;
  color: #7d879a;
  font-size: 12px;
  cursor: pointer;
  transition:
    border-color 0.2s,
    color 0.2s;
}
.ref-add:hover {
  border-color: #526ae2;
  color: #526ae2;
}
.attach-hint {
  flex: 1;
  min-width: 180px;
  align-self: center;
  font-size: 12px;
  line-height: 1.5;
  color: #9aa4b5;
}
.input-row {
  display: flex;
  align-items: flex-end;
  gap: 10px;
}
.input-row :deep(.el-textarea__inner) {
  border-radius: 10px;
  line-height: 1.6;
}
.send-btn {
  flex: 0 0 auto;
  height: 40px;
  padding: 0 20px;
}
.hint-text {
  font-size: 11px;
  color: #9aa4b5;
}
.hidden-input {
  display: none;
}
</style>
