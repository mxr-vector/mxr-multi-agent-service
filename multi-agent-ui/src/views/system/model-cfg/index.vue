<script setup lang="ts">
import { computed, onMounted, reactive, ref } from "vue";
import { ElMessage, type FormInstance, type FormRules } from "element-plus";
import { modelConfigApi, type ModelConfig, type ConnectionTestResult } from "@/api/system/modelConfig";
import { useDictStore } from "@/stores/dictStore";
import FormDialog from "@/components/ui/FormDialog.vue";
import ModelCard from "./ModelCard.vue";
import ScalarParams from "./ScalarParams.vue";

const dictStore = useDictStore();
dictStore.ensureLoaded();
// 上下文窗口预设档位（字典 context_window，值为 token 数字符串）
const contextWindowOptions = computed(() => dictStore.getOptions("context_window"));
// 最大输出 token 档位（字典 model_max_output，chat/rewrite 落 extra.max_output）
const modelMaxOutputOptions = computed(() => dictStore.getOptions("model_max_output"));
// 嵌入模型协议档位（字典 embedding_provider，重排序模型 provider 复用该协议集）
const providerOptions = computed(() => dictStore.getOptions("embedding_provider"));
// 图像模型生图规格档位（字典 image_size / image_quality，值即 sys_model_config.extra 的
// 存储值，上游换供应商时增删字典项即可）；输出格式后端写死 webp，不做配置项
const imageSizeOptions = computed(() => dictStore.getOptions("image_size"));
const imageQualityOptions = computed(() => dictStore.getOptions("image_quality"));
// 视频模型合成规格档位（字典 video_resolution / video_ratio，值即 extra 的存储值）
const videoResolutionOptions = computed(() => dictStore.getOptions("video_resolution"));
const videoRatioOptions = computed(() => dictStore.getOptions("video_ratio"));
// 视频接口协议（落 extra.video_protocol）：auto 跟随接口地址判定，其余强制指定
const videoProtocolOptions = [
  { value: "auto", label: "自动（按接口地址）" },
  { value: "dashscope", label: "DashScope 原生" },
  { value: "openai", label: "OpenAI 兼容网关" },
];
// 单次生成时长档位（字典 video_model_duration，值为秒）
const videoDurationOptions = computed(() =>
  dictStore
    .getOptions("video_model_duration")
    .map((item) => ({ value: Number(item.value), label: item.label }))
    .filter((item) => Number.isInteger(item.value) && item.value >= 30)
);

const loading = ref(false);
const list = ref<ModelConfig[]>([]);

async function loadConfigs() {
  loading.value = true;
  try {
    const res = await modelConfigApi.list();
    list.value = res.data ?? [];
  } finally {
    loading.value = false;
  }
}

// 编辑弹窗（无新建/删除入口：角色集合由后端固定，内置行禁删）
const dialogVisible = ref(false);
const submitting = ref(false);
const editing = ref<ModelConfig | null>(null);
const formRef = ref<FormInstance>();
const form = reactive({
  name: "",
  model_name: "",
  api_url: "",
  api_key: "",
  provider: "",
  timeout: null as number | null,
  max_retries: null as number | null,
  // 字典下拉存储值为字符串（token 数），提交前转数字
  context_window: "" as string,
  // chat/rewrite 能力键（落 extra）：视觉开关 + 最大输出档位（字典字符串）
  vision: false,
  max_output: "" as string,
  // 图像角色可调生图规格（落 extra）：字典下拉存储值为字符串
  image_size: "",
  image_quality: "",
  // 视频角色可调合成规格（落 extra）：分辨率/画幅为字典字符串，时长为数字
  video_protocol: "auto" as string,
  video_resolution: "",
  video_ratio: "",
  video_duration: null as number | null,
  remark: "",
});

// 可选模型列表（拉取自 v1/models）与拉取状态
const availableModels = ref<string[]>([]);
const fetchingModels = ref(false);

// 弹窗内连通测试状态
const dialogTesting = ref(false);
const dialogTestResult = ref<ConnectionTestResult | null>(null);

function handleModelSelectBlur(e: FocusEvent) {
  const target = e.target as HTMLInputElement;
  if (target && target.value && target.value.trim()) {
    const val = target.value.trim();
    form.model_name = val;
    if (!availableModels.value.includes(val)) {
      availableModels.value.push(val);
    }
  }
}

async function fetchAvailableModels() {
  if (!form.api_url?.trim()) {
    ElMessage.warning("请先填写接口地址");
    return;
  }
  fetchingModels.value = true;
  try {
    const res = await modelConfigApi.fetchModels({
      config_id: editing.value?.id,
      api_url: form.api_url.trim(),
      api_key: form.api_key.trim() || undefined,
    });
    const models = res.data?.models ?? [];
    if (form.model_name && !models.includes(form.model_name)) {
      availableModels.value = [form.model_name, ...models];
    } else {
      availableModels.value = models;
    }
    const ms = res.data?.latency_ms ? ` (${res.data.latency_ms}ms)` : "";
    ElMessage.success(`成功拉取 ${models.length} 个可用模型${ms}`);
  } catch {
    // 错误由 request 统一提示
  } finally {
    fetchingModels.value = false;
  }
}

async function testDialogConnection() {
  if (!form.api_url?.trim()) {
    ElMessage.warning("请先填写接口地址");
    return;
  }
  dialogTesting.value = true;
  try {
    const res = await modelConfigApi.testConnection({
      config_id: editing.value?.id,
      api_url: form.api_url.trim(),
      api_key: form.api_key.trim() || undefined,
    });
    dialogTestResult.value = res.data;
    if (res.data?.connected) {
      ElMessage.success(`接口连通正常，耗时 ${res.data.latency_ms}ms`);
    } else {
      ElMessage.warning(res.data?.msg || "连通测试未通过");
    }
  } catch (error: any) {
    dialogTestResult.value = {
      connected: false,
      latency_ms: null,
      msg: error?.message || "连通测试失败",
    };
  } finally {
    dialogTesting.value = false;
  }
}

const rules: FormRules = {
  name: [{ required: true, message: "请输入卡片名称", trigger: "blur" }],
  model_name: [{ required: true, message: "请输入模型名", trigger: "blur" }],
  api_url: [{ required: true, message: "请输入接口地址", trigger: "blur" }],
};

// chat/image/video 显示超时；chat/image 显示重试（视频为异步任务，重试由轮询逻辑处理）；
// 仅 rerank 显示 provider；仅 chat 显示上下文窗口；
// chat/rewrite 显示能力键（视觉开关 + 最大输出，落 extra）；
// 仅 image 显示可调生图规格（size/quality，落 extra；输出侧后端写死，不入配置）；
// 仅 video 显示可调合成规格（resolution/ratio/duration，落 extra）
const showTimeout = computed(() =>
  ["chat", "image", "video"].includes(editing.value?.role ?? "")
);
const showMaxRetries = computed(() =>
  ["chat", "image"].includes(editing.value?.role ?? "")
);
const showProvider = computed(() => editing.value?.role === "rerank");
const showContextWindow = computed(() => editing.value?.role === "chat");
const showModelCapability = computed(() =>
  ["chat", "rewrite"].includes(editing.value?.role ?? "")
);
const showImageSpec = computed(() => editing.value?.role === "image");
const showVideoSpec = computed(() => editing.value?.role === "video");

/** 取 extra 中的字符串/数字型规格值（其它类型或缺失视为未配置，下拉回落占位） */
function extraText(extra: Record<string, unknown>, key: string): string {
  const raw = extra[key];
  return typeof raw === "string" ? raw : typeof raw === "number" ? String(raw) : "";
}

/** 取 extra 中的数字型规格值（兼容手工写入的数字字符串），非法返回 null */
function extraNumber(extra: Record<string, unknown>, key: string): number | null {
  const raw = extra[key];
  const value = typeof raw === "number" ? raw : typeof raw === "string" ? Number(raw) : NaN;
  return Number.isFinite(value) && value > 0 ? value : null;
}

/**
 * 图像角色：把生图规格表单打包为 extra。
 *
 * 以原有 extra 为基底浅合并，保留本次表单未覆盖的未知键（extra 为角色特有参数
 * 兜底位，整字段覆盖会连带丢掉其他键）；空值视为“未配置”直接删键，让后端回落
 * 代码缺省而不是把空值写进配置。
 */
function buildImageExtra(): Record<string, unknown> {
  const extra: Record<string, unknown> = { ...(editing.value?.extra ?? {}) };
  const put = (key: string, value: string) => {
    if (value) extra[key] = value;
    else delete extra[key];
  };
  put("size", form.image_size);
  put("quality", form.image_quality);
  // 输出侧已改为后端写死（webp + 压缩率 80）：顺手清掉历史配置里可能残留的这两个键
  delete extra["output_format"];
  delete extra["output_compression"];
  return extra;
}

/** 视频角色：把合成规格打包为 extra（浅合并保留未知键，空值删键回落工厂缺省） */
function buildVideoExtra(): Record<string, unknown> {
  const extra: Record<string, unknown> = { ...(editing.value?.extra ?? {}) };
  const put = (key: string, value: string | number | null | undefined) => {
    if (value === "" || value === null || value === undefined) delete extra[key];
    else extra[key] = value;
  };
  put("resolution", form.video_resolution);
  put("ratio", form.video_ratio);
  put("duration", form.video_duration);
  // auto 视为“未配置”删键，让后端按接口地址主机名自动判定
  if (form.video_protocol === "dashscope" || form.video_protocol === "openai") {
    extra.video_protocol = form.video_protocol;
  } else {
    delete extra["video_protocol"];
  }
  return extra;
}

/**
 * chat/rewrite 角色：把视觉开关与最大输出打包为 extra。
 *
 * 与 image/video 规格同理浅合并保留未知键；最大输出空值视为“未配置”直接删键，
 * 让后端回落缺省档位。vision 显式写布尔，便于卡片展示开关状态。
 */
function buildModelCapabilityExtra(): Record<string, unknown> {
  const extra: Record<string, unknown> = { ...(editing.value?.extra ?? {}) };
  extra.vision = form.vision;
  if (form.max_output) extra.max_output = form.max_output;
  else delete extra["max_output"];
  return extra;
}

function openEdit(config: ModelConfig) {
  editing.value = config;
  dialogTestResult.value = null;
  availableModels.value = config.model_name ? [config.model_name] : [];
  const extra = (config.extra ?? {}) as Record<string, unknown>;
  Object.assign(form, {
    name: config.name,
    model_name: config.model_name,
    api_url: config.api_url,
    // 密钥默认留空，留空则不修改（避免把掩码值写回覆盖真实密钥）
    api_key: "",
    provider: config.provider ?? "",
    timeout: config.timeout,
    max_retries: config.max_retries,
    context_window: config.context_window != null ? String(config.context_window) : "",
    // 能力键兼容手工写入的字符串布尔；最大输出未配置时默认选中字典第一项
    vision: extra.vision === true || extra.vision === "true",
    max_output:
      extraText(extra, "max_output") || modelMaxOutputOptions.value[0]?.value || "",
    image_size: extraText(extra, "size"),
    image_quality: extraText(extra, "quality"),
    video_resolution: extraText(extra, "resolution"),
    video_ratio: extraText(extra, "ratio"),
    video_protocol: (() => {
      const value = extraText(extra, "video_protocol").toLowerCase();
      return value === "dashscope" || value === "openai" ? value : "auto";
    })(),
    // 站点只支持 30s 及以上；历史低于下限的配置在表单中清空
    video_duration: (() => {
      const value = extraNumber(extra, "duration");
      return value != null && value >= 30 ? value : null;
    })(),
    remark: config.remark ?? "",
  });
  dialogVisible.value = true;
  formRef.value?.clearValidate();
}


async function submit() {
  if (!editing.value) return;
  const valid = await formRef.value?.validate().catch(() => false);
  if (!valid) return;
  submitting.value = true;
  try {
    const res = await modelConfigApi.update(editing.value.id, {
      name: form.name,
      model_name: form.model_name,
      api_url: form.api_url,
      // 仅在填写了新密钥时提交；留空则后端保持原值
      api_key: form.api_key.trim() || undefined,
      provider: showProvider.value ? form.provider || null : undefined,
      timeout: showTimeout.value ? form.timeout : undefined,
      max_retries: showMaxRetries.value ? form.max_retries : undefined,
      // 上下文窗口字典存字符串，提交转数字；非 chat 角色不提交
      context_window: showContextWindow.value
        ? form.context_window
          ? Number(form.context_window)
          : null
        : undefined,
      // 角色规格仅 image / video / chat / rewrite 提交（合并进 extra，保留未知键）；其余角色不触碰 extra
      extra: showImageSpec.value
        ? buildImageExtra()
        : showVideoSpec.value
          ? buildVideoExtra()
          : showModelCapability.value
            ? buildModelCapabilityExtra()
            : undefined,
      remark: form.remark || null,
    });
    // 后端在保存成功后触发配置快照刷新，refreshed 透出是否热更新生效
    if (res.data?.refreshed === false) {
      ElMessage.warning("已保存，但配置热更新校验未通过，仍沿用旧配置");
    } else {
      ElMessage.success("已保存，配置已热更新");
    }
    dialogVisible.value = false;
    await loadConfigs();
  } finally {
    submitting.value = false;
  }
}

onMounted(loadConfigs);
</script>

<template>
  <section class="model-cfg-page" v-loading="loading">
    <header class="model-cfg-page__head">
      <h2 class="model-cfg-page__title">模型配置</h2>
      <p class="model-cfg-page__subtitle">
        对话 / 改写 / 重排序 / 图像 / 视频模型的运行参数，保存后免重启、自下一请求生效。
      </p>
    </header>

    <div class="model-cfg-page__grid">
      <ModelCard v-for="config in list" :key="config.id" :config="config" @edit="openEdit" />
    </div>

    <!-- RAG / AI 问答运行参数区域（白名单标量参数，同样支持免重启热更新） -->
    <ScalarParams />

    <!-- 编辑弹窗 -->
    <FormDialog
      v-model="dialogVisible"
      :title="`编辑 · ${editing?.name ?? ''}`"
      :submitting="submitting"
      @submit="submit"
    >
      <el-form ref="formRef" :model="form" :rules="rules" label-width="96px">
        <el-form-item label="卡片名称" prop="name">
          <el-input v-model="form.name" maxlength="100" />
        </el-form-item>
        <el-form-item label="模型名" prop="model_name">
          <div class="field-with-btn">
            <el-select
              v-model="form.model_name"
              filterable
              allow-create
              default-first-option
              clearable
              placeholder="请选择或直接输入模型名"
              :loading="fetchingModels"
              class="model-select"
              @blur="handleModelSelectBlur"
            >
              <el-option
                v-for="item in availableModels"
                :key="item"
                :label="item"
                :value="item"
              />
            </el-select>
            <el-button
              :loading="fetchingModels"
              :disabled="!form.api_url"
              @click="fetchAvailableModels"
              title="访问远程 v1/models 获取可用模型列表"
            >
              获取模型
            </el-button>
          </div>
        </el-form-item>
        <el-form-item label="接口地址" prop="api_url">
          <div class="field-with-btn">
            <el-input v-model="form.api_url" placeholder="OpenAI 兼容 base_url" />
            <el-button
              :loading="dialogTesting"
              :disabled="!form.api_url"
              @click="testDialogConnection"
            >
              连通测试
            </el-button>
          </div>
          <div
            v-if="dialogTestResult"
            class="field-status-tip"
            :class="{ 'is-success': dialogTestResult.connected, 'is-error': !dialogTestResult.connected }"
          >
            <el-tag
              :type="dialogTestResult.connected ? 'success' : 'danger'"
              size="small"
              effect="plain"
              class="status-tag"
            >
              {{ dialogTestResult.connected ? `${dialogTestResult.latency_ms}ms` : '失败' }}
            </el-tag>
            <span class="status-msg">{{ dialogTestResult.msg }}</span>
          </div>
        </el-form-item>
        <el-form-item label="API 密钥">
          <el-input
            v-model="form.api_key"
            type="password"
            show-password
            placeholder="留空则不修改"
          />
        </el-form-item>
        <el-form-item v-if="showProvider" label="Provider">
          <el-select v-model="form.provider" placeholder="选择 Provider" clearable>
            <el-option
              v-for="item in providerOptions"
              :key="item.value"
              :label="item.label"
              :value="item.value"
            />
          </el-select>
        </el-form-item>
        <el-form-item v-if="showTimeout" label="超时(秒)">
          <el-input-number v-model="form.timeout" :min="1" :max="600" controls-position="right" />
        </el-form-item>
        <el-form-item v-if="showMaxRetries" label="重试次数">
          <el-input-number
            v-model="form.max_retries"
            :min="0"
            :max="10"
            controls-position="right"
          />
        </el-form-item>
        <el-form-item v-if="showContextWindow" label="上下文窗口">
          <el-select v-model="form.context_window" placeholder="选择上下文窗口" clearable>
            <el-option
              v-for="item in contextWindowOptions"
              :key="item.value"
              :label="item.label"
              :value="item.value"
            />
          </el-select>
        </el-form-item>
        <!-- chat/rewrite 能力键：视觉开关 + 最大输出（落 extra，后端决定多模态与输出上限） -->
        <el-form-item v-if="showModelCapability" label="视觉">
          <div class="field-inline">
            <el-switch v-model="form.vision" />
            <span class="field-hint">开启后允许向该模型发送图片（剧本 / 绘图多模态输入）</span>
          </div>
        </el-form-item>
        <el-form-item v-if="showModelCapability" label="最大输出">
          <el-select v-model="form.max_output" placeholder="选择最大输出 token" clearable>
            <el-option
              v-for="item in modelMaxOutputOptions"
              :key="item.value"
              :label="item.label"
              :value="item.value"
            />
          </el-select>
        </el-form-item>
        <!-- 图像模型可调生图规格：落 extra，后端归一为 images/generations 入参 -->
        <template v-if="showImageSpec">
          <el-form-item label="生图尺寸">
            <el-select v-model="form.image_size" placeholder="选择生图尺寸" clearable>
              <el-option
                v-for="item in imageSizeOptions"
                :key="item.value"
                :label="item.label"
                :value="item.value"
              />
            </el-select>
          </el-form-item>
          <el-form-item label="图像质量">
            <el-select v-model="form.image_quality" placeholder="选择图像质量" clearable>
              <el-option
                v-for="item in imageQualityOptions"
                :key="item.value"
                :label="item.label"
                :value="item.value"
              />
            </el-select>
          </el-form-item>
        </template>
        <!-- 视频模型可调合成规格：落 extra，后端拼入 video-synthesis 的 parameters -->
        <template v-if="showVideoSpec">
          <el-form-item label="接口协议">
            <el-select v-model="form.video_protocol" placeholder="选择接口协议">
              <el-option
                v-for="item in videoProtocolOptions"
                :key="item.value"
                :label="item.label"
                :value="item.value"
              />
            </el-select>
            <div class="field-hint">
              自动：*.maas.aliyuncs.com / dashscope.aliyuncs.com 走 DashScope 原生异步接口，其余走
              OpenAI 兼容网关（POST /videos/generations）；阿里云百炼 / Token Plan 视频生成请选
              DashScope 原生
            </div>
          </el-form-item>
          <el-form-item label="分辨率">
            <el-select v-model="form.video_resolution" placeholder="选择分辨率" clearable>
              <el-option
                v-for="item in videoResolutionOptions"
                :key="item.value"
                :label="item.label"
                :value="item.value"
              />
            </el-select>
          </el-form-item>
          <el-form-item label="画幅比例">
            <el-select v-model="form.video_ratio" placeholder="选择画幅比例" clearable>
              <el-option
                v-for="item in videoRatioOptions"
                :key="item.value"
                :label="item.label"
                :value="item.value"
              />
            </el-select>
          </el-form-item>
          <el-form-item label="时长(秒)">
            <el-select v-model="form.video_duration" placeholder="选择时长" clearable>
              <el-option
                v-for="item in videoDurationOptions"
                :key="item.value"
                :label="item.label"
                :value="item.value"
              />
            </el-select>
          </el-form-item>
        </template>
        <el-form-item label="备注">
          <el-input v-model="form.remark" type="textarea" :rows="2" placeholder="选填" />
        </el-form-item>
      </el-form>
    </FormDialog>
  </section>
</template>

<style scoped>
.model-cfg-page {
  padding: 4px;
  color: #273249;
}

.model-cfg-page__head {
  margin-bottom: 16px;
}

.model-cfg-page__title {
  margin: 0 0 4px;
  font-size: 18px;
  font-weight: 600;
}

.model-cfg-page__subtitle {
  margin: 0;
  font-size: 13px;
  color: #8a94a6;
}

.model-cfg-page__grid {
  display: grid;
  grid-template-columns: repeat(auto-fill, minmax(320px, 1fr));
  gap: 16px;
}

.field-with-btn {
  display: flex;
  width: 100%;
  gap: 8px;
  align-items: center;
}

.model-select {
  flex: 1;
}

.field-inline {
  display: flex;
  align-items: center;
  gap: 10px;
}

.field-hint {
  font-size: 12px;
  color: #8a94a6;
  line-height: 1.4;
}

.field-status-tip {
  display: flex;
  align-items: center;
  gap: 8px;
  margin-top: 6px;
  font-size: 12px;
  line-height: 1.4;
}

.field-status-tip.is-success .status-msg {
  color: #67c23a;
}

.field-status-tip.is-error .status-msg {
  color: #f56c6c;
}
</style>
