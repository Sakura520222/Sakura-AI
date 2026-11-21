import { useLocale } from "../../app/locale";

export type ApprovalMode = "ask" | "auto" | "bypass";

interface ModelIdentity {
  id: string;
  label: string;
  provider: string;
}

interface ModelOption extends ModelIdentity {
  vision: boolean;
  efforts: string[];
}

export interface ChatOptions {
  models: ModelOption[];
  approval_modes: { id: ApprovalMode; available: boolean }[];
  default_approval_mode: ApprovalMode;
}

export interface ComposerSelection {
  model_option_id?: string;
  reasoning_effort?: string;
  approval_mode?: ApprovalMode;
}

export function resolveComposerSelection(
  options: ChatOptions | undefined,
  selected: ComposerSelection,
) {
  const model = options?.models.find(
    (item) => item.id === selected.model_option_id,
  );
  const effortModel = model ?? options?.models[0];
  const effort = effortModel?.efforts.find(
    (item) => item === selected.reasoning_effort,
  );
  const available =
    options?.approval_modes.filter((mode) => mode.available) ?? [];
  const approval =
    available.find((mode) => mode.id === selected.approval_mode) ??
    available.find(
      (mode) =>
        mode.id === options?.default_approval_mode && mode.id !== "bypass",
    ) ??
    available.find((mode) => mode.id === "ask");
  return {
    model,
    effectiveModel: effort ? effortModel : model,
    overrides: {
      model_option_id: model?.id,
      reasoning_effort: effort,
      approval_mode: approval?.id,
    } satisfies ComposerSelection,
  };
}

export function ApprovalControl({
  options,
  value,
  disabled,
  descriptionId,
  onChange,
}: {
  options: ChatOptions | undefined;
  value: ApprovalMode | undefined;
  disabled: boolean;
  descriptionId?: string;
  onChange: (value: ApprovalMode) => void;
}) {
  const { t } = useLocale();
  const labels = {
    ask: t("请求批准", "Ask for approval"),
    auto: t("替我批准", "Approve for me"),
    bypass: t("完全访问", "Full access"),
  };
  return (
    <label className="chat-composer-choice">
      <span>{t("审批", "Approval")}</span>
      <select
        value={value ?? ""}
        disabled={disabled || !value}
        aria-describedby={descriptionId}
        onChange={(event) => {
          const chosen = options?.approval_modes.find(
            (mode) => mode.available && mode.id === event.target.value,
          );
          if (chosen) onChange(chosen.id);
        }}
      >
        {!value && <option value="">{labels.ask}</option>}
        {options?.approval_modes.map((mode) => (
          <option key={mode.id} value={mode.id} disabled={!mode.available}>
            {labels[mode.id]}
          </option>
        ))}
      </select>
    </label>
  );
}

export function ApprovalHelp({
  mode,
  limited,
  running,
}: {
  mode: ApprovalMode;
  limited: boolean;
  running: boolean;
}) {
  const { t } = useLocale();
  const descriptions = {
    ask: t(
      "GitHub 写操作和启动云端任务需要你批准。",
      "You approve GitHub changes and Cloud Task launches.",
    ),
    auto: t(
      "AI 会审核写入操作，仅在发现高风险或需要明确授权时请你批准。",
      "AI reviews write actions and asks for your approval only when it detects high risk or needs explicit authorization.",
    ),
    bypass: t(
      "直接执行权限范围内的 GitHub 操作并启动云端任务，跳过人工和自动审批。",
      "Runs permitted GitHub actions and launches Cloud Tasks without manual approval or automatic review.",
    ),
  };
  return (
    <p id="chat-approval-help" className="chat-composer-note">
      <span>{descriptions[mode]}</span>
      {running && (
        <span>
          {t(
            "从本轮下一次工具调用生效。已发起的审批仍需处理。",
            "Takes effect on the next tool call. Existing requests still need a decision.",
          )}
        </span>
      )}
      {limited && (
        <span>
          {t(
            "部分审批方式需要运行时支持。",
            "Some approval modes require runtime support.",
          )}
        </span>
      )}
    </p>
  );
}

export function ModelControl({
  models,
  value,
  disabled,
  onChange,
}: {
  models?: ModelIdentity[];
  value?: string;
  disabled?: boolean;
  onChange: (id: string) => void;
}) {
  const { t } = useLocale();
  return (
    <label className="chat-composer-choice chat-composer-model">
      <span>{t("模型", "Model")}</span>
      <select
        value={value ?? ""}
        disabled={disabled || !models?.length}
        onChange={(event) => onChange(event.target.value)}
      >
        <option value="">{t("默认模型", "Default model")}</option>
        {!!value && !models?.some((item) => item.id === value) && (
          <option value={value} disabled>
            {t("所选模型已不可用", "Selected model unavailable")}
          </option>
        )}
        {models?.map((item) => (
          <option key={item.id} value={item.id}>
            {item.label} · {item.provider}
          </option>
        ))}
      </select>
    </label>
  );
}

export function ModelControls({
  options,
  model,
  effort,
  onModel,
  onEffort,
}: {
  options: ChatOptions | undefined;
  model: ModelOption | undefined;
  effort: string | undefined;
  onModel: (id: string) => void;
  onEffort: (effort: string) => void;
}) {
  const { t } = useLocale();
  const efforts = (model ?? options?.models[0])?.efforts ?? [];
  const effortLabels: Record<string, string> = {
    low: t("低", "Low"),
    medium: t("中", "Medium"),
    high: t("高", "High"),
  };
  return (
    <>
      <ModelControl
        models={options?.models}
        value={model?.id}
        onChange={onModel}
      />
      <label className="chat-composer-choice">
        <span>{t("推理强度", "Reasoning effort")}</span>
        <select
          value={effort ?? ""}
          disabled={efforts.length === 0}
          onChange={(event) => onEffort(event.target.value)}
        >
          <option value="">{t("默认", "Default")}</option>
          {efforts.map((value) => (
            <option key={value} value={value}>
              {effortLabels[value] ?? value}
            </option>
          ))}
        </select>
      </label>
    </>
  );
}
