import { ACTIVE_PROVIDERS, MODEL_ID_HINT, isValidModelId, type ModelCatalogEntry, type ModelProvider,
  type ProviderStatusDto, type StageModelSelection } from "./types";

const labels = {
  ready: "已就绪", not_installed: "未安装", auth_required: "需登录", auth_unknown: "登录未知",
  no_models: "暂无模型", probe_failed: "探测失败", error: "扫描出错",
};

export function providerRows(catalog: ModelCatalogEntry[], statuses: ProviderStatusDto[] = []) {
  return ACTIVE_PROVIDERS.map(provider => {
    const status = statuses.find(s => s.provider === provider);
    const models = catalog.filter(m => m.provider === provider && m.available);
    const state = status?.status;
    const authenticated = status?.authenticated ?? (state === "auth_required" ? false : null);
    const label = !state ? (models.length ? "已检测" : "未检测")
      : state === "ready" && !models.length ? "暂无模型" : labels[state];
    const tone = state === "error" || state === "probe_failed" ? "err"
      : state === "auth_required" || state === "auth_unknown" ? "warn"
      : state === "ready" && models.length ? "ok" : "idle";
    return { provider, status, models, authenticated, label, tone };
  });
}

export function filterModels(models: ModelCatalogEntry[], query: string) {
  const words = query.trim().toLowerCase().split(/\s+/);
  return models.filter(model => {
    const text = [model.native_model, model.note, ...model.supported_reasoning_levels].join(" ").toLowerCase();
    return words.every(word => text.includes(word));
  });
}

export function pickModel(entry: ModelCatalogEntry, current?: StageModelSelection): StageModelSelection {
  const levels = entry.supported_reasoning_levels;
  return { provider: entry.provider, native_model: entry.native_model, is_custom: false,
    reasoning_level: current && levels.includes(current.reasoning_level) ? current.reasoning_level : levels[0] ?? "medium" };
}

// The node editor keeps catalog entries visible and starts at the first level.
// The model center keeps the current level and only suggests available models.
export function changeProvider(catalog: ModelCatalogEntry[], provider: ModelProvider, current?: StageModelSelection): StageModelSelection {
  const first = catalog.find(item => item.provider === provider && item.available)
    ?? (!current && catalog.find(item => item.provider === provider));
  return first ? pickModel(first, current) : {
    provider, native_model: "", is_custom: true, reasoning_level: current?.reasoning_level ?? "medium",
  };
}

export function stageIssue(sel: StageModelSelection, catalog: ModelCatalogEntry[]) {
  if (!isValidModelId(sel.native_model)) return MODEL_ID_HINT;
  const model = catalog.find(m => m.provider === sel.provider && m.native_model === sel.native_model && m.available);
  if (!model && !sel.is_custom) return "未检测到此模型，请重新选择或使用自定义 ID";
  if (model?.supported_reasoning_levels.length && !model.supported_reasoning_levels.includes(sel.reasoning_level)) {
    return "请选择此模型支持的推理档位";
  }
  return "";
}
