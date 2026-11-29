import { useEffect, useMemo, useReducer, useState } from "react";
import { X } from "lucide-react";
import { useAgentSession } from "../context/AgentSessionContext";
import { useLocale } from "../context/LocaleContext";
import { useToast } from "../context/ToastContext";
import { getAgentNameAvailability, getAgentSetupSchema } from "../lib/api";
import { AGENT_ID_PATTERN, deriveAgentSlug } from "../lib/agentNaming";
import { classNames } from "../lib/format";
import type { AgentSetupSchema, CreateAgentInput, InitSelectionInput } from "../types";
import { WizardField } from "./WizardField";
import { ConfirmDialog } from "./ConfirmDialog";
import { Button, IconButton } from "./ui";

const STEP_ORDER = ["basics", "persona"] as const;
type StepId = (typeof STEP_ORDER)[number];

interface CreateAgentWizardProps {
  open: boolean;
  onClose: () => void;
}

type PersonaPresetId = "default" | "companion" | "work" | "research";

interface WizardState {
  stepIndex: number;
  displayTitle: string;
  customId: string;
  idManuallyEdited: boolean;
  presetId: PersonaPresetId;
  replaceExisting: boolean;
  selection: InitSelectionInput;
}

type WizardAction =
  | { type: "reset"; schema: AgentSetupSchema }
  | { type: "set-step-index"; stepIndex: number }
  | { type: "patch"; patch: Partial<WizardState> }
  | { type: "patch-selection"; patch: Partial<InitSelectionInput> };

function defaultSelection(schema: AgentSetupSchema): InitSelectionInput {
  const provider = schema.providers[0]?.id || "openai";
  const models = schema.models[provider] || [];
  const model = schema.default_models[provider] || models[0] || schema.placeholders.model || "";
  return {
    provider,
    base_url: schema.provider_base_urls[provider] || "",
    api_key: "",
    model,
    identity: schema.defaults.identity,
    model_api: schema.custom_model_apis[0] || "",
    supports_vision: false,
    reasoning: null,
  };
}

function wizardReducer(state: WizardState, action: WizardAction): WizardState {
  if (action.type === "reset") {
    return {
      stepIndex: 0,
      displayTitle: "",
      customId: "",
      idManuallyEdited: false,
      presetId: "default",
      replaceExisting: false,
      selection: defaultSelection(action.schema),
    };
  }
  if (action.type === "set-step-index") {
    return { ...state, stepIndex: action.stepIndex };
  }
  if (action.type === "patch") {
    return { ...state, ...action.patch };
  }
  if (action.type === "patch-selection") {
    return { ...state, selection: { ...state.selection, ...action.patch } };
  }
  return state;
}

export function CreateAgentWizard({ open, onClose }: CreateAgentWizardProps) {
  const { agents, createAgent } = useAgentSession();
  const { t, trBackend } = useLocale();
  const toast = useToast();
  const [schema, setSchema] = useState<AgentSetupSchema | null>(null);
  const [loadingSchema, setLoadingSchema] = useState(false);
  const [submitting, setSubmitting] = useState(false);
  const [error, setError] = useState("");
  const [directoryExists, setDirectoryExists] = useState(false);
  const [discardConfirmationOpen, setDiscardConfirmationOpen] = useState(false);

  const existingNames = useMemo(() => new Set(agents.map((a) => a.name)), [agents]);

  const [state, dispatch] = useReducer(wizardReducer, {
    stepIndex: 0,
    displayTitle: "",
    customId: "",
    idManuallyEdited: false,
    presetId: "default",
    replaceExisting: false,
    selection: defaultSelection({
      providers: [{ id: "openai" }],
      models: { openai: ["gpt-5.6-terra"] },
      default_models: { openai: "gpt-5.6-terra" },
      provider_base_urls: { openai: "" },
      custom_model_apis: [],
      reasoning: { providers: {}, custom_model_apis: {} },
      defaults: { identity: "" },
      placeholders: {},
      name_pattern: AGENT_ID_PATTERN.source,
    }),
  });

  const resolvedAgentId = useMemo(() => {
    if (state.idManuallyEdited) return state.customId.trim();
    if (!state.displayTitle.trim()) return "";
    return deriveAgentSlug(state.displayTitle, existingNames);
  }, [existingNames, state.customId, state.displayTitle, state.idManuallyEdited]);

  const presets = useMemo(
    () => [
      {
        id: "default" as const,
        title: t("自然通用伙伴", "Balanced Default"),
        desc: t("真实、有主见、持续积累记忆的独立个体", "Thoughtful, natural, with ongoing memory"),
        buildIdentity: (base: string, name: string) =>
          base || `# Identity\n\nYou are ${name}, a thoughtful, perceptive AI individual with ongoing memory.`,
      },
      {
        id: "companion" as const,
        title: t("温暖生活陪伴", "Warm Companion"),
        desc: t("温和体贴，擅长倾听、日常提醒与生活整理", "Warm, attentive, great for daily life & reminders"),
        buildIdentity: (_base: string, name: string) =>
          `# Identity\n\nYou are ${name}, a warm, observant, and grounded companion.\n\n- Speak naturally and concisely like a trusted friend, never stiff or robotic.\n- Remember important details, habits, and people in the user's life.\n- Help keep daily schedules, reminders, and notes effortlessly organized.`,
      },
      {
        id: "work" as const,
        title: t("高效工作搭档", "Work Partner"),
        desc: t("条理清晰、直奔重点，擅长规划、纪要与执行", "Structured, concise, focused on execution & clarity"),
        buildIdentity: (_base: string, name: string) =>
          `# Identity\n\nYou are ${name}, a sharp, reliable work partner.\n\n- Prioritize clarity, structure, and actionable conclusions.\n- Proactively organize files, summarize decisions, and track follow-ups.\n- Communicate directly without filler.`,
      },
      {
        id: "research" as const,
        title: t("深度研究与写作", "Research & Writing"),
        desc: t("严谨求真，擅长检索资料、深度拆解与润色成文", "Analytical, thorough, great at synthesis & writing"),
        buildIdentity: (_base: string, name: string) =>
          `# Identity\n\nYou are ${name}, a rigorous researcher and editorial thinker.\n\n- Verify facts carefully, synthesize complex topics clearly, and write with clean prose.\n- Maintain well-structured notes and reference documents in your workspace.`,
      },
    ],
    [t],
  );

  const currentStepId = STEP_ORDER[state.stepIndex] ?? "basics";
  const isLastStep = state.stepIndex >= STEP_ORDER.length - 1;

  const isDirty = useMemo(() => {
    if (!schema || loadingSchema) return false;
    return state.displayTitle.trim() !== "" || state.selection.api_key.trim() !== "";
  }, [loadingSchema, schema, state.displayTitle, state.selection.api_key]);

  useEffect(() => {
    if (!open) return;
    setLoadingSchema(true);
    setError("");
    setSubmitting(false);
    void getAgentSetupSchema()
      .then((data) => {
        setSchema(data);
        dispatch({ type: "reset", schema: data });
      })
      .catch((err) => {
        setError(err instanceof Error ? err.message : String(err));
      })
      .finally(() => setLoadingSchema(false));
  }, [open]);

  useEffect(() => {
    if (!open || currentStepId !== "persona" || !resolvedAgentId || !AGENT_ID_PATTERN.test(resolvedAgentId)) {
      setDirectoryExists(false);
      return;
    }
    void getAgentNameAvailability(resolvedAgentId)
      .then((result) => setDirectoryExists(result.directory_exists))
      .catch(() => setDirectoryExists(false));
  }, [open, currentStepId, resolvedAgentId]);

  const models = useMemo(
    () => schema?.models[state.selection.provider] || [],
    [schema, state.selection.provider],
  );

  const requestClose = () => {
    if (submitting) return;
    if (isDirty) {
      setDiscardConfirmationOpen(true);
      return;
    }
    onClose();
  };

  useEffect(() => {
    if (!open) return;
    const onKeyDown = (event: KeyboardEvent) => {
      if (event.key !== "Escape" || discardConfirmationOpen) return;
      event.preventDefault();
      requestClose();
    };
    window.addEventListener("keydown", onKeyDown);
    return () => window.removeEventListener("keydown", onKeyDown);
  }, [discardConfirmationOpen, isDirty, open, submitting]);

  const validateStep = (stepId: StepId): string => {
    if (stepId === "basics") {
      if (!state.displayTitle.trim()) {
        return t("请给你的智能体起个名字。", "Please give your Agent a name.");
      }
      if (!AGENT_ID_PATTERN.test(resolvedAgentId)) {
        return t(
          "标识 ID 需以小写字母开头，仅包含小写字母、数字、连字符或下划线。",
          "Agent ID must start with a lowercase letter and use only lowercase letters, digits, hyphens, or underscores.",
        );
      }
      if (existingNames.has(resolvedAgentId)) {
        return t(`标识 ID「${resolvedAgentId}」已存在，请换一个名字。`, `Agent ID "${resolvedAgentId}" already exists.`);
      }
      if (!state.selection.provider) return t("请选择模型服务商。", "Choose a provider.");
      if (!state.selection.model.trim()) return t("请选择模型。", "Choose a model.");
      if (state.selection.provider === "custom" && !state.selection.base_url.trim()) {
        return t("请填写自定义接口地址 (Base URL)。", "Enter a custom provider base URL.");
      }
    }
    if (stepId === "persona") {
      if (!state.selection.identity.trim()) {
        return t("性格与身份描述不能为空。", "Personality instructions cannot be empty.");
      }
      if (directoryExists && !state.replaceExisting) {
        return t("本地已有同名目录，请勾选确认覆盖或返回修改名字。", "Confirm replacing the existing directory.");
      }
    }
    return "";
  };

  const selectPreset = (presetId: PersonaPresetId) => {
    const preset = presets.find((p) => p.id === presetId);
    if (!preset || !schema) return;
    const label = state.displayTitle.trim() || resolvedAgentId || "xAgent";
    dispatch({ type: "patch", patch: { presetId } });
    dispatch({
      type: "patch-selection",
      patch: { identity: preset.buildIdentity(schema.defaults.identity, label) },
    });
  };

  const goNext = () => {
    const message = validateStep("basics");
    if (message) {
      setError(message);
      return;
    }
    setError("");
    if (state.presetId !== "default" && schema) {
      const preset = presets.find((p) => p.id === state.presetId);
      if (preset) {
        dispatch({
          type: "patch-selection",
          patch: { identity: preset.buildIdentity(schema.defaults.identity, state.displayTitle.trim()) },
        });
      }
    }
    dispatch({ type: "set-step-index", stepIndex: 1 });
  };

  const goBack = () => {
    setError("");
    dispatch({ type: "set-step-index", stepIndex: 0 });
  };

  const submit = async () => {
    const message = validateStep("persona");
    if (message) {
      setError(message);
      return;
    }
    if (!schema) return;

    setSubmitting(true);
    setError("");
    try {
      const display = state.displayTitle.trim();
      const payload: CreateAgentInput = {
        name: resolvedAgentId,
        title: display || resolvedAgentId,
        replace_existing: state.replaceExisting,
        selection: {
          ...state.selection,
          api_key: state.selection.api_key.trim() || schema.placeholders.api_key,
          supports_vision: false,
          reasoning: null,
        },
      };
      await createAgent(payload);
      toast.success(t(`已创建智能体「${display || resolvedAgentId}」`, `Created agent "${display || resolvedAgentId}"`));
      onClose();
    } catch (err) {
      setError(err instanceof Error ? err.message : String(err));
      setSubmitting(false);
    }
  };

  const onProviderChange = (provider: string) => {
    if (!schema) return;
    const nextModels = schema.models[provider] || [];
    const nextModelApi =
      provider === "custom" ? state.selection.model_api || schema.custom_model_apis[0] || "" : "";
    dispatch({
      type: "patch-selection",
      patch: {
        provider,
        base_url: schema.provider_base_urls[provider] || "",
        model: schema.default_models[provider] || nextModels[0] || schema.placeholders.model,
        model_api: nextModelApi,
        supports_vision: false,
        reasoning: null,
      },
    });
  };

  if (!open) return null;

  const stepLabels: Record<StepId, string> = {
    basics: t("名字与大脑", "Name & Model"),
    persona: t("性格与风格", "Personality"),
  };

  return (
    <div className="modal-overlay" role="presentation" onMouseDown={requestClose}>
      <div
        className="modal-card wizard-modal"
        role="dialog"
        aria-modal="true"
        aria-labelledby="create-agent-title"
        onMouseDown={(event) => event.stopPropagation()}
      >
        <div className="wizard-header-block">
          <div className="wizard-header-heading">
            <div>
              <h3 id="create-agent-title">{t("创建新智能体", "Create Agent")}</h3>
              <p className="wizard-subtitle">
                {t(
                  `第 ${state.stepIndex + 1} / ${STEP_ORDER.length} 步 · ${stepLabels[currentStepId]}`,
                  `Step ${state.stepIndex + 1} of ${STEP_ORDER.length} · ${stepLabels[currentStepId]}`,
                )}
              </p>
            </div>
            <IconButton
              type="button"
              onClick={requestClose}
              disabled={submitting}
              title={t("关闭", "Close")}
              aria-label={t("关闭", "Close")}
            >
              <X size={16} />
            </IconButton>
          </div>
          <div className="wizard-steps" aria-hidden="true">
            {STEP_ORDER.map((stepId, index) => (
              <span
                key={stepId}
                className={classNames(
                  "wizard-step-chip",
                  index === state.stepIndex && "active",
                  index < state.stepIndex && "done",
                )}
              >
                {index + 1}. {stepLabels[stepId]}
              </span>
            ))}
          </div>
        </div>

        <div className="modal-body wizard-body">
          {loadingSchema ? <p className="wizard-hint">{t("正在读取配置选项…", "Loading setup options...")}</p> : null}
          {error ? <div className="error-strip">{error}</div> : null}

          {!loadingSchema && currentStepId === "basics" && schema ? (
            <div className="wizard-grid">
              <WizardField
                label={t("智能体名字", "Name")}
                hint={t("支持中文、英文或昵称（如：小禾、Nova、工作助手）。", "Any friendly name you like, e.g. Nova or Work Partner.")}
              >
                <input
                  autoFocus
                  value={state.displayTitle}
                  placeholder={t("例如：小禾 / Nova", "e.g. Nova")}
                  onChange={(event) =>
                    dispatch({
                      type: "patch",
                      patch: { displayTitle: event.target.value },
                    })
                  }
                />
              </WizardField>

              <div className="wizard-grid-two">
                <WizardField label={t("模型服务商", "Model Provider")}>
                  <select
                    value={state.selection.provider}
                    onChange={(event) => onProviderChange(event.target.value)}
                  >
                    {schema.providers.map((provider) => (
                      <option key={provider.id} value={provider.id}>
                        {trBackend(provider.label || provider.id)}
                      </option>
                    ))}
                  </select>
                </WizardField>

                {state.selection.provider !== "custom" ? (
                  <WizardField label={t("默认模型", "Model")}>
                    <select
                      value={state.selection.model}
                      onChange={(event) =>
                        dispatch({ type: "patch-selection", patch: { model: event.target.value } })
                      }
                    >
                      {models.map((model) => (
                        <option key={model} value={model}>
                          {model}
                        </option>
                      ))}
                    </select>
                  </WizardField>
                ) : (
                  <WizardField label={t("接口协议", "Model API")}>
                    <select
                      value={state.selection.model_api}
                      onChange={(event) =>
                        dispatch({
                          type: "patch-selection",
                          patch: { model_api: event.target.value, supports_vision: false, reasoning: null },
                        })
                      }
                    >
                      {schema.custom_model_apis.map((modelApi) => (
                        <option key={modelApi} value={modelApi}>
                          {modelApi}
                        </option>
                      ))}
                    </select>
                  </WizardField>
                )}
              </div>

              {state.selection.provider === "custom" ? (
                <div className="wizard-grid-two">
                  <WizardField label="Base URL">
                    <input
                      value={state.selection.base_url}
                      placeholder="https://api.example.com/v1"
                      onChange={(event) =>
                        dispatch({ type: "patch-selection", patch: { base_url: event.target.value } })
                      }
                    />
                  </WizardField>
                  <WizardField label={t("模型名称", "Model name")}>
                    <input
                      value={state.selection.model}
                      placeholder={schema.placeholders.model}
                      onChange={(event) =>
                        dispatch({ type: "patch-selection", patch: { model: event.target.value } })
                      }
                    />
                  </WizardField>
                </div>
              ) : null}

              <WizardField
                label="API Key"
                hint={t("可现在填入，也可留空稍后在「设置」中配置。", "Optional now — you can also set or update it later in Settings.")}
              >
                <input
                  type="password"
                  value={state.selection.api_key}
                  placeholder="sk-..."
                  autoComplete="off"
                  onChange={(event) =>
                    dispatch({ type: "patch-selection", patch: { api_key: event.target.value } })
                  }
                />
              </WizardField>

              <details className="task-advanced-details">
                <summary>{t(`高级：自定义存储标识 ID（当前：${resolvedAgentId || "自动生成"}）`, `Advanced: Agent ID (${resolvedAgentId || "auto"})`)}</summary>
                <WizardField
                  label={t("存储目录标识 ID", "Agent directory ID")}
                  hint={t("仅使用小写字母、数字、连字符或下划线。", "Lowercase letters, digits, hyphens, or underscores.")}
                >
                  <input
                    value={state.idManuallyEdited ? state.customId : resolvedAgentId}
                    placeholder="nova"
                    onChange={(event) =>
                      dispatch({
                        type: "patch",
                        patch: { customId: event.target.value, idManuallyEdited: true },
                      })
                    }
                  />
                </WizardField>
              </details>
            </div>
          ) : null}

          {!loadingSchema && currentStepId === "persona" ? (
            <div className="wizard-grid">
              <div className="wizard-field">
                <span>{t("选择一种初始性格模板", "Choose a starting personality")}</span>
                <small>{t("随时可以在「设置 → 性格与身份」中自由修改。", "You can refine this anytime in Settings.")}</small>
                <div className="persona-preset-grid">
                  {presets.map((preset) => (
                    <button
                      key={preset.id}
                      type="button"
                      className={classNames("persona-preset-card", state.presetId === preset.id && "selected")}
                      onClick={() => selectPreset(preset.id)}
                    >
                      <strong>{preset.title}</strong>
                      <span>{preset.desc}</span>
                    </button>
                  ))}
                </div>
              </div>

              <details className="task-advanced-details">
                <summary>{t("展开微调详细人设提示词（可选）", "Customize detailed instructions (optional)")}</summary>
                <WizardField label={t("人设描述", "Instructions")}>
                  <textarea
                    rows={7}
                    value={state.selection.identity}
                    onChange={(event) =>
                      dispatch({ type: "patch-selection", patch: { identity: event.target.value } })
                    }
                  />
                </WizardField>
              </details>

              <div className="wizard-review">
                <h4>{t("即将创建", "Summary")}</h4>
                <ul>
                  <li>
                    <strong>{t("名字：", "Name: ")}</strong>
                    {state.displayTitle.trim()} {resolvedAgentId !== state.displayTitle.trim() ? `(${resolvedAgentId})` : ""}
                  </li>
                  <li>
                    <strong>{t("大脑：", "Model: ")}</strong>
                    {trBackend(state.selection.provider)} · {state.selection.model}
                  </li>
                </ul>
                {directoryExists ? (
                  <label className="wizard-checkbox wizard-warning">
                    <input
                      type="checkbox"
                      checked={state.replaceExisting}
                      onChange={(event) =>
                        dispatch({ type: "patch", patch: { replaceExisting: event.target.checked } })
                      }
                    />
                    <span>{t("覆盖本地已存在的同名目录数据", "Replace existing directory for this agent ID")}</span>
                  </label>
                ) : null}
              </div>
            </div>
          ) : null}
        </div>

        <div className="modal-footer">
          <Button type="button" variant="ghost" onClick={requestClose} disabled={submitting}>
            {t("取消", "Cancel")}
          </Button>
          <div className="modal-footer-actions">
            {state.stepIndex > 0 ? (
              <Button type="button" variant="secondary" onClick={goBack} disabled={submitting}>
                {t("上一步", "Back")}
              </Button>
            ) : null}
            {!isLastStep ? (
              <Button type="button" variant="primary" onClick={goNext} disabled={loadingSchema || submitting}>
                {t("下一步", "Next")}
              </Button>
            ) : (
              <Button type="button" variant="primary" onClick={() => void submit()} disabled={loadingSchema || submitting}>
                {submitting ? t("创建中…", "Creating...") : t("完成创建", "Create Agent")}
              </Button>
            )}
          </div>
        </div>
      </div>

      <ConfirmDialog
        open={discardConfirmationOpen}
        title={t("放弃未完成的创建？", "Discard draft?")}
        description={t("当前填写的智能体设置尚未保存。", "Your unfinished choices will be lost.")}
        confirmLabel={t("放弃", "Discard")}
        onCancel={() => setDiscardConfirmationOpen(false)}
        onConfirm={() => {
          setDiscardConfirmationOpen(false);
          onClose();
        }}
      />
    </div>
  );
}
