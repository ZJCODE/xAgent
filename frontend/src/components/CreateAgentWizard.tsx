import { useEffect, useMemo, useState } from "react";
import { useAgentSession } from "../context/AgentSessionContext";
import { useLocale } from "../context/LocaleContext";
import { useToast } from "../context/ToastContext";
import { getAgentNameAvailability, getAgentSetupSchema } from "../lib/api";
import { resolveUniqueAgentSlug } from "../lib/agentNaming";
import type { AgentSetupSchema, CreateAgentInput, InitSelectionInput } from "../types";
import { WizardField } from "./WizardField";
import { SetupDialog } from "./SetupDialog";

interface CreateAgentWizardProps {
  open: boolean;
  onClose: () => void;
}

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

export function CreateAgentWizard({ open, onClose }: CreateAgentWizardProps) {
  const { agents, createAgent } = useAgentSession();
  const { t, trBackend } = useLocale();
  const toast = useToast();
  const [schema, setSchema] = useState<AgentSetupSchema | null>(null);
  const [loadingSchema, setLoadingSchema] = useState(false);
  const [submitting, setSubmitting] = useState(false);
  const [error, setError] = useState("");
  const [displayTitle, setDisplayTitle] = useState("");
  const [selection, setSelection] = useState<InitSelectionInput | null>(null);

  const existingNames = useMemo(() => new Set(agents.map((a) => a.name)), [agents]);

  const isDirty = Boolean(schema && selection && !loadingSchema && (displayTitle.trim() || selection.api_key.trim()));
  function patchSelection(patch: Partial<InitSelectionInput>) {
    setSelection(previous => previous && { ...previous, ...patch });
  }

  useEffect(() => {
    if (!open) return;
    let active = true;
    setLoadingSchema(true);
    setError("");
    setSubmitting(false);
    void getAgentSetupSchema()
      .then((data) => {
        if (!active) return;
        setSchema(data);
        setDisplayTitle("");
        setSelection(defaultSelection(data));
      })
      .catch((err) => {
        if (active) setError(err instanceof Error ? err.message : String(err));
      })
      .finally(() => { if (active) setLoadingSchema(false); });
    return () => { active = false; };
  }, [open]);

  const models = selection ? schema?.models[selection.provider] || [] : [];

  const validate = (): string => {
    if (!displayTitle.trim()) {
      return t("请给你的智能体起个名字。", "Please give your Agent a name.");
    }
    if (!selection?.provider) return t("请选择模型服务商。", "Choose a provider.");
    if (!selection.model.trim()) return t("请选择模型。", "Choose a model.");
    if (selection.provider === "custom" && !selection.base_url.trim()) {
      return t("请填写自定义接口地址 (Base URL)。", "Enter a custom provider base URL.");
    }
    return "";
  };

  const submit = async () => {
    const message = validate();
    if (message) {
      setError(message);
      return;
    }
    if (!schema || !selection) return;

    setSubmitting(true);
    setError("");
    try {
      const display = displayTitle.trim();
      const agentId = await resolveUniqueAgentSlug(display, existingNames, async (candidate) => {
        const availability = await getAgentNameAvailability(candidate);
        return !availability.registered && !availability.directory_exists;
      });

      const payload: CreateAgentInput = {
        name: agentId,
        title: display,
        replace_existing: false,
        selection: {
          ...selection,
          identity: schema.defaults.identity,
          api_key: selection.api_key.trim() || schema.placeholders.api_key,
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
    if (!schema || !selection) return;
    const nextModels = schema.models[provider] || [];
    const nextModelApi =
      provider === "custom" ? selection.model_api || schema.custom_model_apis[0] || "" : "";
    patchSelection({
      provider,
      base_url: schema.provider_base_urls[provider] || "",
      model: schema.default_models[provider] || nextModels[0] || schema.placeholders.model,
      model_api: nextModelApi,
      supports_vision: false,
      reasoning: null,
    });
  };

  const canSubmit = Boolean(schema) && !loadingSchema && !submitting && !validate();

  return (
    <SetupDialog
      open={open} creating title={t("新建智能体", "New Agent")}
      error={error} loading={loadingSchema} submitting={submitting} isDirty={isDirty}
      submitDisabled={!canSubmit} onSubmit={submit} onClose={onClose}
    >
      {schema && selection ? (
        <div className="wizard-grid">
          <WizardField label={t("名字", "Name")}>
            <input
              autoFocus
              value={displayTitle}
              placeholder={t("例如：小禾 / Nova", "e.g. Nova")}
              onChange={(event) =>
                setDisplayTitle(event.target.value)
              }
            />
          </WizardField>

          <div className="wizard-grid-two">
            <WizardField label={t("模型服务商", "Provider")}>
              <select
                value={selection.provider}
                onChange={(event) => onProviderChange(event.target.value)}
              >
                {schema.providers.map((provider) => (
                  <option key={provider.id} value={provider.id}>
                    {trBackend(provider.label || provider.id)}
                  </option>
                ))}
              </select>
            </WizardField>

            {selection.provider !== "custom" ? (
              <WizardField label={t("模型", "Model")}>
                <select
                  value={selection.model}
                  onChange={(event) =>
                    patchSelection({ model: event.target.value })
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
                  value={selection.model_api}
                  onChange={(event) =>
                    patchSelection({ model_api: event.target.value, supports_vision: false, reasoning: null })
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

          {selection.provider === "custom" ? (
            <div className="wizard-grid-two">
              <WizardField label="Base URL">
                <input
                  value={selection.base_url}
                  placeholder="https://api.example.com/v1"
                  onChange={(event) =>
                    patchSelection({ base_url: event.target.value })
                  }
                />
              </WizardField>
              <WizardField label={t("模型名称", "Model name")}>
                <input
                  value={selection.model}
                  placeholder={schema.placeholders.model}
                  onChange={(event) =>
                    patchSelection({ model: event.target.value })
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
              value={selection.api_key}
              placeholder="sk-..."
              autoComplete="off"
              onChange={(event) =>
                patchSelection({ api_key: event.target.value })
              }
            />
          </WizardField>
        </div>
      ) : null}
    </SetupDialog>
  );
}
