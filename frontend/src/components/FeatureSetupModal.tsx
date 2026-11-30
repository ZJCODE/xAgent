import { useEffect, useMemo, useState } from "react";
import { useLocale } from "../context/LocaleContext";
import { applyAgentEditSetup } from "../lib/api";
import type {
  AgentEditSetupFeatureId,
  AgentEditSetupResponse,
  AgentEditSetupSchema,
  ReasoningCapability,
  ReasoningConfigInput,
  SetupOption,
} from "../types";
import { SetupWizardShell } from "./SetupWizardShell";
import { WizardField } from "./WizardField";

interface FeatureSetupModalProps {
  open: boolean;
  feature: AgentEditSetupFeatureId;
  schema: AgentEditSetupSchema;
  onClose: () => void;
  onSaved: (result: AgentEditSetupResponse) => void;
}

function reasoningCapabilityFor(
  schema: AgentEditSetupSchema,
  provider: string,
  modelApi: string,
  model: string,
): ReasoningCapability | null {
  if (provider === "custom") {
    return schema.model.reasoning.custom_model_apis[modelApi] || null;
  }
  const capability = schema.model.reasoning.providers[provider] || null;
  if (
    capability &&
    provider === "openai" &&
    ["gpt-6-astra", "gpt-6.1-sol", "gpt-6.1-terra", "gpt-6-luna", "gpt-6-sol"].includes(model)
  ) {
    return { ...capability, effort_values: capability.effort_values.filter((effort) => effort !== "minimal") };
  }
  return capability;
}

function buildCustomReasoning(capability: ReasoningCapability): ReasoningConfigInput {
  if (capability.controls.includes("effort")) {
    const effort = capability.effort_values.includes("medium") ? "medium" : capability.effort_values[0];
    return { enabled: true, effort };
  }
  return {
    enabled: true,
    budget_tokens: Math.max(capability.min_budget_tokens || 1, 4096),
  };
}

function needsFeatureKey(modelProvider: string, featureProvider: string) {
  return featureProvider !== "none" && featureProvider !== modelProvider;
}

function isProviderFeature(feature: AgentEditSetupFeatureId): feature is "search" | "image_generation" {
  return feature === "search" || feature === "image_generation";
}

function providerFeatureSchema(schema: AgentEditSetupSchema, feature: "search" | "image_generation") {
  return feature === "search" ? schema.search : schema.image_generation;
}

function ProviderFeatureFields({
  label,
  providers,
  provider,
  hasApiKey,
  showFeatureKey,
  apiKey,
  onProviderChange,
  onApiKeyChange,
}: {
  label: string;
  providers: SetupOption[];
  provider: string;
  hasApiKey: boolean;
  showFeatureKey: boolean;
  apiKey: string;
  onProviderChange: (value: string) => void;
  onApiKeyChange: (value: string) => void;
}) {
  const { t } = useLocale();
  return (
    <div className="wizard-grid">
      <WizardField label={label}>
        <select value={provider} onChange={(event) => onProviderChange(event.target.value)}>
          {providers.map((item) => (
            <option key={item.id} value={item.id}>
              {item.id === "none" ? t("关闭 (none)", "Disabled (none)") : item.label || item.id}
            </option>
          ))}
        </select>
      </WizardField>
      {showFeatureKey ? (
        <WizardField
          label={t("API 密钥", "API key")}
          hint={
            hasApiKey
              ? t("留空则继续使用已保存的密钥。", "Leave blank to keep the current key.")
              : t("该服务与主模型提供商不同，需单独填写密钥。", "Required because this differs from the model provider.")
          }
        >
          <input
            type="password"
            autoComplete="off"
            value={apiKey}
            onChange={(event) => onApiKeyChange(event.target.value)}
          />
        </WizardField>
      ) : provider !== "none" ? (
        <p className="wizard-hint">{t("将自动复用主模型的 API 密钥。", "Uses the main model API key for this provider.")}</p>
      ) : null}
    </div>
  );
}

export function FeatureSetupModal({ open, feature, schema, onClose, onSaved }: FeatureSetupModalProps) {
  const { t } = useLocale();
  const [submitting, setSubmitting] = useState(false);
  const [error, setError] = useState("");
  const [provider, setProvider] = useState("none");
  const [apiKey, setApiKey] = useState("");
  const [modelName, setModelName] = useState("");
  const [baseUrl, setBaseUrl] = useState("");
  const [modelApi, setModelApi] = useState("");
  const [supportsVision, setSupportsVision] = useState(false);
  const [reasoning, setReasoning] = useState<ReasoningConfigInput | null>(null);
  const [observabilityEnabled, setObservabilityEnabled] = useState(false);
  const [publicKey, setPublicKey] = useState("");
  const [secretKey, setSecretKey] = useState("");
  const [langfuseBaseUrl, setLangfuseBaseUrl] = useState("");

  useEffect(() => {
    if (!open) return;
    setError("");
    setSubmitting(false);
    setApiKey("");
    if (isProviderFeature(feature)) {
      setProvider(providerFeatureSchema(schema, feature).current.provider || "none");
    } else if (feature === "observability") {
      setObservabilityEnabled(schema.observability.current.enabled);
      setPublicKey("");
      setSecretKey("");
      setLangfuseBaseUrl(schema.observability.current.base_url || schema.observability.placeholders.base_url);
    } else {
      setProvider(schema.model.current.provider || "openai");
      setModelName(schema.model.current.model || "");
      setBaseUrl(schema.model.current.base_url || "");
      setModelApi(schema.model.current.model_api || schema.model.custom_model_apis[0] || "");
      setSupportsVision(schema.model.current.supports_vision);
      setReasoning(schema.model.current.reasoning || null);
    }
  }, [open, feature, schema]);

  const title =
    feature === "search"
      ? t("设置联网搜索", "Edit Search")
      : feature === "image_generation"
        ? t("设置图像生成", "Edit Image")
        : feature === "observability"
          ? t("设置调用链追踪", "Edit Observability")
          : t("设置大脑模型", "Edit Model");

  const models = schema.model.models[provider] || [];
  const capability = useMemo(
    () => (feature === "model" ? reasoningCapabilityFor(schema, provider, modelApi, modelName) : null),
    [feature, schema, provider, modelApi, modelName],
  );
  const reasoningMode = reasoning?.enabled ? "custom" : "default";
  const reasoningControl = reasoning?.budget_tokens !== undefined ? "budget_tokens" : "effort";
  const showFeatureKey = isProviderFeature(feature) && needsFeatureKey(schema.model_provider, provider);
  const providerFeature = isProviderFeature(feature) ? providerFeatureSchema(schema, feature) : null;

  const isDirty = useMemo(() => {
    if (isProviderFeature(feature)) {
      const current = providerFeatureSchema(schema, feature).current;
      return provider !== current.provider || Boolean(apiKey.trim());
    }
    if (feature === "observability") {
      return (
        observabilityEnabled !== schema.observability.current.enabled ||
        Boolean(publicKey.trim()) ||
        Boolean(secretKey.trim()) ||
        langfuseBaseUrl !== schema.observability.current.base_url
      );
    }
    return (
      provider !== schema.model.current.provider ||
      modelName !== schema.model.current.model ||
      baseUrl !== schema.model.current.base_url ||
      modelApi !== (schema.model.current.model_api || schema.model.custom_model_apis[0] || "") ||
      supportsVision !== schema.model.current.supports_vision ||
      Boolean(apiKey.trim()) ||
      JSON.stringify(reasoning || null) !== JSON.stringify(schema.model.current.reasoning || null)
    );
  }, [
    feature,
    schema,
    provider,
    apiKey,
    observabilityEnabled,
    publicKey,
    secretKey,
    langfuseBaseUrl,
    modelName,
    baseUrl,
    modelApi,
    supportsVision,
    reasoning,
  ]);

  const onProviderChange = (next: string) => {
    setProvider(next);
    if (feature !== "model") return;
    const nextModels = schema.model.models[next] || [];
    setModelName(schema.model.default_models[next] || nextModels[0] || schema.model.placeholders.model || "");
    setBaseUrl(schema.model.provider_base_urls[next] || "");
    setModelApi(next === "custom" ? schema.model.custom_model_apis[0] || "" : "");
    setSupportsVision(false);
    setReasoning(null);
    setApiKey("");
  };

  const submit = async () => {
    setSubmitting(true);
    setError("");
    try {
      let selection: Record<string, unknown> = {};
      if (isProviderFeature(feature)) {
        selection = {
          provider,
          api_key: apiKey.trim() || undefined,
        };
      } else if (feature === "observability") {
        selection = {
          enabled: observabilityEnabled,
          public_key: publicKey.trim() || undefined,
          secret_key: secretKey.trim() || undefined,
          base_url: langfuseBaseUrl.trim() || undefined,
        };
      } else {
        if (!modelName.trim()) {
          setError(t("请选择一个模型。", "Choose a model."));
          setSubmitting(false);
          return;
        }
        if (provider === "custom" && !baseUrl.trim()) {
          setError(t("请填写自定义接口地址 (Base URL)。", "Enter a custom provider base URL."));
          setSubmitting(false);
          return;
        }
        selection = {
          provider,
          model: modelName.trim(),
          api_key: apiKey.trim() || undefined,
          base_url: provider === "custom" ? baseUrl.trim() : undefined,
          model_api: provider === "custom" ? modelApi : undefined,
          supports_vision: provider === "custom" ? supportsVision : undefined,
          reasoning,
        };
      }
      const result = await applyAgentEditSetup(feature, selection);
      onSaved(result);
    } catch (err) {
      setError(err instanceof Error ? err.message : String(err));
      setSubmitting(false);
    }
  };

  return (
    <SetupWizardShell
      open={open}
      title={title}
      subtitle={t("密钥留空则继续保持已保存的配置。", "Leave API keys blank to keep current values.")}
      steps={[{ id: feature, label: title }]}
      stepIndex={0}
      submitting={submitting}
      isDirty={isDirty}
      error={error}
      submitLabel={t("保存", "Save")}
      onClose={onClose}
      onBack={onClose}
      onNext={() => undefined}
      onSubmit={() => void submit()}
    >
      {isProviderFeature(feature) && providerFeature ? (
        <ProviderFeatureFields
          label={feature === "search" ? t("联网搜索服务", "Search provider") : t("图像生成服务", "Image provider")}
          providers={providerFeature.providers}
          provider={provider}
          hasApiKey={providerFeature.current.has_api_key}
          showFeatureKey={showFeatureKey}
          apiKey={apiKey}
          onProviderChange={setProvider}
          onApiKeyChange={setApiKey}
        />
      ) : null}

      {feature === "observability" ? (
        <div className="wizard-grid">
          <label className="wizard-checkbox">
            <input
              type="checkbox"
              checked={observabilityEnabled}
              onChange={(event) => setObservabilityEnabled(event.target.checked)}
            />
            <span>{t("开启 Langfuse 调用追踪", "Enable Langfuse observability")}</span>
          </label>
          {observabilityEnabled ? (
            <>
              <WizardField
                label="Langfuse Public Key"
                hint={schema.observability.current.has_public_key ? t("留空则保留现有公钥。", "Leave blank to keep current.") : undefined}
              >
                <input value={publicKey} onChange={(event) => setPublicKey(event.target.value)} />
              </WizardField>
              <WizardField
                label="Langfuse Secret Key"
                hint={schema.observability.current.has_secret_key ? t("留空则保留现有密钥。", "Leave blank to keep current.") : undefined}
              >
                <input
                  type="password"
                  autoComplete="off"
                  value={secretKey}
                  onChange={(event) => setSecretKey(event.target.value)}
                />
              </WizardField>
              <WizardField label="Langfuse Base URL">
                <input value={langfuseBaseUrl} onChange={(event) => setLangfuseBaseUrl(event.target.value)} />
              </WizardField>
            </>
          ) : (
            <p className="wizard-hint">{t("关闭后仍会保留已保存的密钥，但停止上报追踪。", "Disable keeps saved keys and turns tracing off.")}</p>
          )}
        </div>
      ) : null}

      {feature === "model" ? (
        <div className="wizard-grid">
          <WizardField label={t("服务商", "Provider")}>
            <select value={provider} onChange={(event) => onProviderChange(event.target.value)}>
              {schema.model.providers.map((item) => (
                <option key={item.id} value={item.id}>
                  {item.label || item.id}
                </option>
              ))}
            </select>
          </WizardField>
          {provider !== "custom" ? (
            <WizardField label={t("模型", "Model")}>
              <select
                value={modelName}
                onChange={(event) => {
                  setModelName(event.target.value);
                  setReasoning(null);
                }}
              >
                {models.map((model) => (
                  <option key={model} value={model}>
                    {model}
                  </option>
                ))}
              </select>
            </WizardField>
          ) : (
            <>
              <WizardField label={t("接口协议", "Model API")}>
                <select
                  value={modelApi}
                  onChange={(event) => {
                    setModelApi(event.target.value);
                    setReasoning(null);
                  }}
                >
                  {schema.model.custom_model_apis.map((item) => (
                    <option key={item} value={item}>
                      {item}
                    </option>
                  ))}
                </select>
              </WizardField>
              <WizardField label="Base URL">
                <input value={baseUrl} onChange={(event) => setBaseUrl(event.target.value)} />
              </WizardField>
              <WizardField label={t("模型名称", "Model name")}>
                <input
                  value={modelName}
                  placeholder={schema.model.placeholders.model}
                  onChange={(event) => setModelName(event.target.value)}
                />
              </WizardField>
              <label className="wizard-checkbox">
                <input
                  type="checkbox"
                  checked={supportsVision}
                  onChange={(event) => setSupportsVision(event.target.checked)}
                />
                <span>{t("该模型支持图片视觉理解", "Provider supports image URL input")}</span>
              </label>
            </>
          )}
          <WizardField
            label={t("API 密钥", "API key")}
            hint={
              schema.model.current.has_api_key
                ? t("留空则继续保持已保存的密钥。", "Leave blank to keep the current key.")
                : t("也可留空稍后再填。", "Leave blank to fill in later.")
            }
          >
            <input
              type="password"
              autoComplete="off"
              value={apiKey}
              onChange={(event) => setApiKey(event.target.value)}
            />
          </WizardField>
          {capability?.supported ? (
            <details className="task-advanced-details">
              <summary>{t("高级：思考深度设置 (Reasoning)", "Advanced: Reasoning depth")}</summary>
              <div className="wizard-grid mt-2">
                <WizardField label={t("思考模式", "Reasoning mode")}>
                  <select
                    value={reasoningMode}
                    onChange={(event) => {
                      const mode = event.target.value;
                      if (mode === "default") setReasoning(null);
                      else setReasoning(buildCustomReasoning(capability));
                    }}
                  >
                    <option value="default">{t("默认自动", "Default")}</option>
                    <option value="custom">{t("自定义强度", "Custom")}</option>
                  </select>
                </WizardField>
                {reasoningMode === "custom" && capability.controls.length > 1 ? (
                  <WizardField label={t("控制方式", "Control mode")}>
                    <select
                      value={reasoningControl}
                      onChange={(event) => {
                        if (event.target.value === "budget_tokens") {
                          setReasoning({
                            enabled: true,
                            budget_tokens: Math.max(capability.min_budget_tokens || 1, 4096),
                          });
                        } else {
                          setReasoning(buildCustomReasoning(capability));
                        }
                      }}
                    >
                      {capability.controls.map((control) => (
                        <option key={control} value={control}>
                          {control === "effort" ? t("档位强度", "Adaptive effort") : t("Token 预算", "Token budget")}
                        </option>
                      ))}
                    </select>
                  </WizardField>
                ) : null}
                {reasoningMode === "custom" && reasoningControl === "effort" ? (
                  <WizardField label={t("思考强度", "Reasoning effort")}>
                    <select
                      value={reasoning?.effort || capability.effort_values[0] || ""}
                      onChange={(event) => setReasoning({ enabled: true, effort: event.target.value })}
                    >
                      {capability.effort_values.map((effort) => (
                        <option key={effort} value={effort}>
                          {effort}
                        </option>
                      ))}
                    </select>
                  </WizardField>
                ) : null}
                {reasoningMode === "custom" && reasoningControl === "budget_tokens" ? (
                  <WizardField label={t("思考 Token 预算", "Reasoning token budget")}>
                    <input
                      type="number"
                      min={capability.min_budget_tokens || 1}
                      value={reasoning?.budget_tokens || ""}
                      onChange={(event) =>
                        setReasoning({ enabled: true, budget_tokens: Number(event.target.value) })
                      }
                    />
                  </WizardField>
                ) : null}
              </div>
            </details>
          ) : null}
        </div>
      ) : null}
    </SetupWizardShell>
  );
}
