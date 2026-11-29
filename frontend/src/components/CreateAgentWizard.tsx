import { useEffect, useMemo, useReducer, useState, type FormEvent } from "react";
import { X } from "lucide-react";
import { useAgentSession } from "../context/AgentSessionContext";
import { useLocale } from "../context/LocaleContext";
import { useToast } from "../context/ToastContext";
import { getAgentNameAvailability, getAgentSetupSchema } from "../lib/api";
import { AGENT_ID_PATTERN, resolveUniqueAgentSlug } from "../lib/agentNaming";
import type { AgentSetupSchema, CreateAgentInput, InitSelectionInput } from "../types";
import { WizardField } from "./WizardField";
import { ConfirmDialog } from "./ConfirmDialog";
import { Button, IconButton } from "./ui";

interface CreateAgentWizardProps {
  open: boolean;
  onClose: () => void;
}

interface WizardState {
  displayTitle: string;
  selection: InitSelectionInput;
}

type WizardAction =
  | { type: "reset"; schema: AgentSetupSchema }
  | { type: "set-title"; displayTitle: string }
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
      displayTitle: "",
      selection: defaultSelection(action.schema),
    };
  }
  if (action.type === "set-title") {
    return { ...state, displayTitle: action.displayTitle };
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
  const [discardConfirmationOpen, setDiscardConfirmationOpen] = useState(false);

  const existingNames = useMemo(() => new Set(agents.map((a) => a.name)), [agents]);

  const [state, dispatch] = useReducer(wizardReducer, {
    displayTitle: "",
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

  const validate = (): string => {
    if (!state.displayTitle.trim()) {
      return t("请给你的智能体起个名字。", "Please give your Agent a name.");
    }
    if (!state.selection.provider) return t("请选择模型服务商。", "Choose a provider.");
    if (!state.selection.model.trim()) return t("请选择模型。", "Choose a model.");
    if (state.selection.provider === "custom" && !state.selection.base_url.trim()) {
      return t("请填写自定义接口地址 (Base URL)。", "Enter a custom provider base URL.");
    }
    return "";
  };

  const submit = async (event?: FormEvent) => {
    event?.preventDefault();
    const message = validate();
    if (message) {
      setError(message);
      return;
    }
    if (!schema) return;

    setSubmitting(true);
    setError("");
    try {
      const display = state.displayTitle.trim();
      const agentId = await resolveUniqueAgentSlug(display, existingNames, async (candidate) => {
        const availability = await getAgentNameAvailability(candidate);
        return !availability.registered && !availability.directory_exists;
      });

      const payload: CreateAgentInput = {
        name: agentId,
        title: display,
        replace_existing: false,
        selection: {
          ...state.selection,
          identity: schema.defaults.identity,
          api_key: state.selection.api_key.trim() || schema.placeholders.api_key,
          supports_vision: false,
          reasoning: null,
        },
      };
      await createAgent(payload);
      toast.success(t(`已创建智能体「${display}」`, `Created agent "${display}"`));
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

  const canSubmit = Boolean(schema) && !loadingSchema && !submitting && !validate();

  if (!open) return null;

  return (
    <div className="modal-overlay" role="presentation" onMouseDown={requestClose}>
      <form
        className="modal-card wizard-modal"
        role="dialog"
        aria-modal="true"
        aria-labelledby="create-agent-title"
        onMouseDown={(event) => event.stopPropagation()}
        onSubmit={(event) => void submit(event)}
      >
        <div className="wizard-header-block">
          <div className="wizard-header-heading">
            <div>
              <h3 id="create-agent-title">{t("新建智能体", "New Agent")}</h3>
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
        </div>

        <div className="modal-body wizard-body">
          {loadingSchema ? <p className="wizard-hint">{t("正在读取配置选项…", "Loading setup options...")}</p> : null}
          {error ? <div className="error-strip">{error}</div> : null}

          {!loadingSchema && schema ? (
            <div className="wizard-grid">
              <WizardField label={t("名字", "Name")}>
                <input
                  autoFocus
                  value={state.displayTitle}
                  placeholder={t("例如：小禾 / Nova", "e.g. Nova")}
                  onChange={(event) =>
                    dispatch({
                      type: "set-title",
                      displayTitle: event.target.value,
                    })
                  }
                />
              </WizardField>

              <div className="wizard-grid-two">
                <WizardField label={t("模型服务商", "Provider")}>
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
                  <WizardField label={t("模型", "Model")}>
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
                hint={t("可留空，稍后在设置中填写。", "Optional — can also be configured later in Settings.")}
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
            </div>
          ) : null}
        </div>

        <div className="modal-footer">
          <Button type="button" variant="ghost" onClick={requestClose} disabled={submitting}>
            {t("取消", "Cancel")}
          </Button>
          <div className="modal-footer-actions">
            <Button type="submit" variant="primary" disabled={!canSubmit}>
              {submitting ? t("创建中…", "Creating...") : t("创建", "Create")}
            </Button>
          </div>
        </div>
      </form>

      <ConfirmDialog
        open={discardConfirmationOpen}
        title={t("放弃未保存的内容？", "Discard changes?")}
        description={t("当前填写的信息尚未保存。", "Your entered information has not been saved.")}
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
