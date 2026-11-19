import { useRef, useState, type FormEvent, type ReactNode } from "react";
import { useMutation, useQuery } from "@tanstack/react-query";
import { ArrowUpRight } from "lucide-react";
import { api, ApiError } from "../../api/client";
import { LocaleProvider, useLocale } from "../../app/locale";
import { ThemeProvider } from "../../app/theme";
import { BrandMark } from "../../components/common/BrandMark";
import {
  ConfirmProvider,
  useConfirm,
} from "../../components/ui/ConfirmProvider";
import { LoginFooter } from "../auth/AuthPages";
import {
  Disclosure,
  ErrorState,
  LoadingState,
} from "../../components/workflow/Workflow";
import "./setup.css";

type Meta = {
  state: string;
  configured?: Record<string, boolean>;
  missing_fields?: unknown;
  ai_providers?: Provider[];
};
type Result = {
  success: boolean;
  message?: string;
  setup_values?: Record<string, string>;
  total_count?: number;
  has_ai_configuration?: boolean;
};
type Provider = {
  id: string;
  label: string;
  family: string;
  base_url: string;
  endpoints: Record<string, string>;
  default_models: string[];
  supported_families: string[];
};
const initialAccount = {
  provider_id: "custom",
  protocol: "openai-compatible",
  api_base: "",
  api_key: "",
  model: "",
};
const modelErrorCodes = new Set([
  "missing_api_key",
  "missing_model",
  "unsupported_protocol",
  "invalid_base_url",
  "invalid_ai_account",
  "empty_response",
  "network",
  "probe_failed",
  "unknown",
  "bad_request",
  "model_not_found",
  "rate_limited",
  "quota_exceeded",
  "server_error",
]);
type Field = [
  string,
  string,
  string,
  ("secret" | "text" | "multiline" | "secret-multiline")?,
];
const groups: { id: string; label: [string, string]; fields: Field[] }[] = [
  {
    id: "database",
    label: ["连接", "Connections"],
    fields: [
      ["DATABASE_URL", "数据库连接地址", "Database URL", "secret"],
      ["REDIS_URL", "Redis 连接地址", "Redis URL", "secret"],
    ],
  },
  {
    id: "github",
    label: ["GitHub", "GitHub"],
    fields: [
      ["GITHUB_APP_ID", "GitHub App ID", "GitHub App ID"],
      [
        "GITHUB_PRIVATE_KEY",
        "GitHub App 私钥",
        "GitHub App private key",
        "secret-multiline",
      ],
      ["GITHUB_WEBHOOK_SECRET", "Webhook 密钥", "Webhook secret", "secret"],
      [
        "GITHUB_OAUTH_CLIENT_ID",
        "登录 OAuth Client ID",
        "Sign-in OAuth Client ID",
      ],
      [
        "GITHUB_OAUTH_CLIENT_SECRET",
        "登录 OAuth Client Secret",
        "Sign-in OAuth Client Secret",
        "secret",
      ],
      ["GITHUB_OAUTH_REDIRECT_URI", "OAuth 回调地址", "OAuth callback URL"],
    ],
  },
  {
    id: "admin",
    label: ["管理员", "Administrator"],
    fields: [
      [
        "ADMIN_GITHUB_USERNAME",
        "管理员 GitHub 用户名",
        "Administrator GitHub username",
      ],
      [
        "ADMIN_TELEGRAM_ID",
        "管理员 Telegram ID（可选）",
        "Administrator Telegram ID (optional)",
      ],
      ["APP_DOMAIN", "应用域名", "Application domain"],
      [
        "APP_HOST",
        "监听地址（默认 127.0.0.1，仅本机访问）",
        "Bind address (defaults to 127.0.0.1, loopback only)",
      ],
      ["APP_PORT", "应用端口", "Application port"],
      [
        "APP_TIMEZONE",
        "应用时区（留空跟随系统）",
        "Application timezone (blank uses system)",
      ],
    ],
  },
  {
    id: "notifications",
    label: ["通知（可选）", "Notifications (optional)"],
    fields: [
      [
        "TELEGRAM_ENABLED",
        "启用 Telegram（true / false）",
        "Enable Telegram (true / false)",
      ],
      [
        "TELEGRAM_BOT_TOKEN",
        "Telegram Bot Token",
        "Telegram Bot Token",
        "secret",
      ],
      [
        "EMAIL_ENABLED",
        "启用邮件（true / false）",
        "Enable email (true / false)",
      ],
      ["SMTP_HOST", "SMTP 主机", "SMTP host"],
      ["SMTP_PORT", "SMTP 端口", "SMTP port"],
      ["SMTP_USERNAME", "SMTP 用户名", "SMTP username"],
      ["SMTP_PASSWORD", "SMTP 密码", "SMTP password", "secret"],
      ["SMTP_FROM", "发件地址", "Sender address"],
      ["SMTP_FROM_NAME", "发件人名称", "Sender name"],
      ["SMTP_SECURITY", "SMTP 安全方式", "SMTP security mode"],
    ],
  },
  {
    id: "models",
    label: ["AI 模型", "AI model"],
    fields: [],
  },
];

export default function SetupPage() {
  return (
    <LocaleProvider initial="zh-CN">
      <ThemeProvider>
        <ConfirmProvider>
          <SetupWizard />
        </ConfirmProvider>
      </ThemeProvider>
    </LocaleProvider>
  );
}

// Setup 入口与登录页共用 login-page 设计系统，保持同一观感。
function GateFrame({
  intro,
  children,
}: {
  intro: ReactNode;
  children: ReactNode;
}) {
  return (
    <div className="login-page">
      <div className="login-frame">
        <main className="login-panel">
          <section className="login-intro">{intro}</section>
          <section className="login-options">{children}</section>
        </main>
        <LoginFooter />
      </div>
    </div>
  );
}

function GateIntro({
  title,
  children,
}: {
  title: string;
  children: ReactNode;
}) {
  return (
    <>
      <a className="login-brand" href="/app/setup">
        <BrandMark size={28} />
        <span>Sakura AI</span>
      </a>
      <h1>{title}</h1>
      <p className="login-description">{children}</p>
    </>
  );
}

function SecretMultilineField({
  value,
  revealed,
  placeholder,
  onValue,
  onToggle,
}: {
  value: string;
  revealed: boolean;
  placeholder: string;
  onValue: (next: string) => void;
  onToggle: () => void;
}) {
  const { t } = useLocale();
  return (
    <div className="setup-secret-multiline">
      <textarea
        rows={7}
        readOnly={!revealed}
        value={revealed ? value : value.replace(/[^\n]/g, "•")}
        placeholder={placeholder}
        onPaste={
          revealed
            ? undefined
            : (event) => {
                // 掩码态保留粘贴路径：PEM 依赖换行，不能改用单行 password 输入。
                event.preventDefault();
                onValue(event.clipboardData.getData("text"));
              }
        }
        onChange={(event) => onValue(event.target.value)}
      />
      <button type="button" className="setup-secret-toggle" onClick={onToggle}>
        {revealed ? t("隐藏", "Hide") : t("显示明文", "Reveal")}
      </button>
    </div>
  );
}

function SetupWizard() {
  const { t } = useLocale();
  const confirm = useConfirm();
  const credential = useRef("");
  const [token, setToken] = useState("");
  const [authorized, setAuthorized] = useState(false);
  const [values, setValues] = useState<Record<string, string>>({});
  const [revealedSecrets, setRevealedSecrets] = useState<
    Record<string, boolean>
  >({});
  const [group, setGroup] = useState(0);
  const [backup, setBackup] = useState<string | null>(null);
  const [backupHasAI, setBackupHasAI] = useState(false);
  const [account, setAccount] = useState(initialAccount);
  const [changeAccount, setChangeAccount] = useState(false);
  const [modelVerified, setModelVerified] = useState(false);
  const [models, setModels] = useState<string[]>([]);
  const [importCount, setImportCount] = useState(0);
  const [complete, setComplete] = useState(false);
  const [message, setMessage] = useState("");
  const [databaseReport, setDatabaseReport] = useState<Record<
    string,
    unknown
  > | null>(null);
  const [finishing, setFinishing] = useState(false);
  const headers = () => ({ "X-Setup-Token": credential.current });
  const state = useQuery({
    queryKey: ["setup-browser-state", authorized],
    queryFn: ({ signal }) =>
      api<Meta>("/api/v1/setup/browser", { headers: headers(), signal }),
    retry: false,
    gcTime: 0,
  });
  const mutation = useMutation({
    mutationFn: (operation: () => Promise<void>) => operation(),
    gcTime: 0,
  });
  const hasSavedAccount = backupHasAI || !!state.data?.configured?.AI_ACCOUNT;
  const useSavedAccount = hasSavedAccount && !changeAccount;
  const providers = state.data?.ai_providers ?? [];
  const provider = providers.find((item) => item.id === account.provider_id);
  const emptyDatabaseMessage = t(
    "此数据库包含其他架构的数据，请使用空数据库完成初始化。",
    "This database contains data from another architecture. Use an empty database to complete setup.",
  );
  function updateAccount(values: Partial<typeof account>) {
    setModelVerified(false);
    if (Object.keys(values).some((key) => key !== "model")) setModels([]);
    setAccount((previous) => ({ ...previous, ...values }));
  }
  async function run(operation: () => Promise<void>, isModelProbe = false) {
    setMessage("");
    try {
      await mutation.mutateAsync(operation);
    } catch (error) {
      const body =
        error instanceof ApiError &&
        error.body &&
        typeof error.body === "object"
          ? (error.body as Record<string, unknown>)
          : {};
      const details =
        body.data && typeof body.data === "object"
          ? (body.data as Record<string, unknown>)
          : {};
      const code = details.code ?? body.code;
      if (code === "saved_model_unavailable") {
        setMessage(
          t(
            "无法读取已保存的 AI 账号。请检查凭据后重试。",
            "The saved AI account could not be read. Check the credentials and try again.",
          ),
        );
        return;
      }
      setMessage(
        code === "database_requires_empty_schema"
          ? emptyDatabaseMessage
          : code === "missing_ai_account"
          ? t(
              "请先配置并验证 AI 模型。",
              "Configure and verify an AI model first.",
            )
          : code === "model_tool_unsupported"
            ? t(
                "模型未返回工具调用，请选择支持工具调用的模型。",
                "The model returned no tool call. Choose a model that supports tool calling.",
              )
            : code === "auth_invalid"
              ? t(
                  "厂商拒绝了该凭据。请检查 API Key 和模型权限。",
                  "The provider rejected the credentials. Check the API key and model access.",
                )
              : isModelProbe ||
                  (typeof code === "string" && modelErrorCodes.has(code))
                ? t(
                    "无法连接或验证模型。请检查协议、接口地址和模型 ID。",
                    "The model could not be verified. Check the protocol, endpoint, and model ID.",
                  )
                : typeof body.message === "string"
                  ? body.message
                  : typeof body.error === "string"
                    ? body.error
                    : t(
                        "操作未完成，请检查输入后重试。",
                        "The action did not complete. Check the values and try again.",
                      ),
      );
    } finally {
      mutation.reset();
    }
  }
  function verify(event: FormEvent) {
    event.preventDefault();
    credential.current = token.trim();
    void run(async () => {
      await api("/api/v1/setup/browser/verify", {
        method: "POST",
        headers: headers(),
      });
      setToken("");
      setAuthorized(true);
    });
  }
  async function databaseAction() {
    await run(async () => {
      try {
        const result = await api<{ data?: Record<string, unknown> }>(
          "/api/v1/setup/database-preflight",
          {
            method: "POST",
            headers: headers(),
            body: JSON.stringify({ database_url: values.DATABASE_URL || "" }),
          },
        );
        setDatabaseReport(result.data ?? {});
      } catch (error) {
        if (
          error instanceof ApiError &&
          error.body &&
          typeof error.body === "object" &&
          "data" in error.body
        )
          setDatabaseReport(error.body.data as Record<string, unknown>);
        throw error;
      }
    });
  }
  async function importBackup(file?: File) {
    if (!file) return;
    await run(async () => {
      const content = await file.text();
      const result = await api<Result>("/api/v1/setup/browser/backup", {
        method: "POST",
        headers: headers(),
        body: JSON.stringify({ content }),
      });
      if (!result.success) throw new Error("invalid_backup");
      setBackup(content);
      setBackupHasAI(Boolean(result.has_ai_configuration));
      setImportCount(result.total_count ?? 0);
      setValues((current) => {
        const next = { ...current };
        for (const [key, value] of Object.entries(result.setup_values ?? {})) {
          const name = key.toUpperCase();
          if (!next[name] && !state.data?.configured?.[name])
            next[name] = value;
        }
        return next;
      });
    });
  }
  async function probeModel(operation: "discover" | "verify") {
    setModelVerified(false);
    await run(async () => {
      const result = await api<{ models?: string[] }>(
        `/api/v1/setup/browser/ai-model/${operation}`,
        { method: "POST", headers: headers(), body: JSON.stringify(account) },
      );
      if (operation === "verify") {
        setModelVerified(true);
      } else {
        const available = result.models ?? [];
        setModels(available);
        if (!account.model && available.length === 1) {
          setAccount((previous) => ({ ...previous, model: available[0] }));
        }
      }
    }, true);
  }
  async function finish() {
    if (
      !(await confirm({
        title: t(
          "保存配置并启动 Sakura AI？",
          "Save configuration and start Sakura AI?",
        ),
        description: t(
          "系统将保存配置、创建管理员并重启应用。",
          "The system will save configuration, create the administrator and restart the application.",
        ),
      }))
    )
      return;
    setFinishing(true);
    try {
      await run(async () => {
        const result = await api<Result>("/api/v1/setup/browser/complete", {
          method: "POST",
          headers: headers(),
          body: JSON.stringify({
            ...values,
            ...(backup ? { CONFIG_BACKUP: backup } : {}),
            ...(!useSavedAccount ? { AI_ACCOUNT: account } : {}),
          }),
        });
        if (!result.success) {
          setMessage(
            result.message || t("配置未完成", "Setup did not complete"),
          );
          return;
        }
        credential.current = "";
        setValues({});
        setAccount(initialAccount);
        setBackup(null);
        setComplete(true);
      });
    } finally {
      setFinishing(false);
    }
  }
  if (complete || state.data?.state === "completed")
    return (
      <GateFrame
        intro={
          <GateIntro title={t("配置已完成", "Setup complete")}>
            {t(
              "应用正在准备登录入口。",
              "The application is preparing the sign-in page.",
            )}
          </GateIntro>
        }
      >
        <div className="login-options-heading">
          <h2>{t("一切就绪", "You're all set")}</h2>
          <p>
            {t(
              "工作空间已初始化，前往登录即可开始使用。",
              "Your workspace is ready. Sign in to get started.",
            )}
          </p>
        </div>
        <a className="login-button login-button-main" href="/app/login">
          <span>{t("前往登录", "Continue to sign in")}</span>
          <ArrowUpRight size={17} className="login-action-arrow" />
        </a>
      </GateFrame>
    );
  if (!authorized)
    return (
      <GateFrame
        intro={
          <GateIntro title={t("初始化 Sakura AI", "Set up Sakura AI")}>
            {t(
              "凭据存放在配置目录的 .setup-token 文件中。",
              "Find the credential in the .setup-token file inside the configuration directory.",
            )}
          </GateIntro>
        }
      >
        <div className="login-options-heading">
          <h2>{t("首次部署", "First deployment")}</h2>
          <p>
            {t(
              "输入初始化凭据以继续。",
              "Enter your setup credential to continue.",
            )}
          </p>
        </div>
        {message && (
          <p className="public-auth-error" role="alert">
            {message}
          </p>
        )}
        <form className="login-code-form" onSubmit={verify}>
          <label htmlFor="setup-credential">
            {t("初始化凭据", "Setup credential")}
          </label>
          <input
            id="setup-credential"
            type="password"
            autoFocus
            autoComplete="off"
            required
            value={token}
            onChange={(event) => setToken(event.target.value)}
          />
          <button
            className="login-button login-button-main"
            disabled={mutation.isPending}
          >
            {mutation.isPending
              ? t("正在验证…", "Verifying…")
              : t("继续", "Continue")}
          </button>
        </form>
        <p className="login-passkey-note">
          {t(
            "凭据在应用每次重启后更换，请以最新的 .setup-token 文件为准。",
            "The credential rotates on every restart. Use the latest .setup-token file.",
          )}
        </p>
      </GateFrame>
    );
  if (state.isPending)
    return (
      <div className="login-page">
        <div className="login-frame">
          <main className="login-panel login-state">
            <BrandMark size={32} />
            <LoadingState />
          </main>
        </div>
        <LoginFooter />
      </div>
    );
  if (state.isError)
    return (
      <GateFrame
        intro={
          <GateIntro title={t("初始化无法继续", "Setup cannot continue")}>
            {t(
              "读取初始化状态失败，请重试。",
              "Reading the setup state failed. Try again.",
            )}
          </GateIntro>
        }
      >
        <ErrorState retry={() => void state.refetch()} />
      </GateFrame>
    );
  const selected = groups[group];
  return (
    <div className="login-page">
      <div className="login-frame setup-frame">
        <main className="setup-panel">
          <header className="setup-head">
            <a className="login-brand" href="/app/setup">
              <BrandMark size={28} />
              <span>Sakura AI</span>
            </a>
            <h1>{t("配置工作空间", "Configure your workspace")}</h1>
            <p className="login-description">
              {t(
                "连接 GitHub，设置管理员，并验证用于审查和分析的 AI 模型。",
                "Connect GitHub, set up your administrator, and verify the AI model for reviews and analysis.",
              )}
            </p>
          </header>
          <nav
            className="setup-steps"
            aria-label={t("配置步骤", "Setup steps")}
          >
            {groups.map((item, index) => (
              <button
                key={item.id}
                className={group === index ? "active" : ""}
                onClick={() => setGroup(index)}
              >
                <span>{index + 1}</span>
                {t(...item.label)}
              </button>
            ))}
          </nav>
          <h2>{t(...selected.label)}</h2>
          {selected.fields.length > 0 && (
            <div className="setup-fields">
              {selected.fields.map(([key, zh, en, kind]) => (
                <label
                  key={key}
                  className={
                    kind === "multiline" ? "setup-field-full" : undefined
                  }
                >
                  {t(zh, en)}
                  {kind === "secret-multiline" ? (
                    <SecretMultilineField
                      value={values[key] || ""}
                      revealed={!!revealedSecrets[key]}
                      placeholder={
                        state.data?.configured?.[key]
                          ? t(
                              "已配置，留空沿用",
                              "Configured; leave blank to keep",
                            )
                          : ""
                      }
                      onValue={(next) => setValues({ ...values, [key]: next })}
                      onToggle={() =>
                        setRevealedSecrets({
                          ...revealedSecrets,
                          [key]: !revealedSecrets[key],
                        })
                      }
                    />
                  ) : kind === "multiline" ? (
                    <textarea
                      rows={7}
                      value={values[key] || ""}
                      onChange={(event) =>
                        setValues({ ...values, [key]: event.target.value })
                      }
                    />
                  ) : (
                    <input
                      type={kind === "secret" ? "password" : "text"}
                      autoComplete="off"
                      value={values[key] || ""}
                      placeholder={
                        state.data?.configured?.[key]
                          ? t(
                              "已配置，留空沿用",
                              "Configured; leave blank to keep",
                            )
                          : ""
                      }
                      onChange={(event) =>
                        setValues({ ...values, [key]: event.target.value })
                      }
                    />
                  )}
                </label>
              ))}
            </div>
          )}
          {selected.id === "models" &&
            (useSavedAccount ? (
              <div className="setup-diagnostics">
                <p>
                  {t(
                    "完成配置时将验证已有的主模型。",
                    "Setup will verify your existing primary model before finishing.",
                  )}
                </p>
                <button
                  type="button"
                  className="login-button login-button-secondary"
                  onClick={() => setChangeAccount(true)}
                >
                  {t("使用新模型", "Use a new model")}
                </button>
              </div>
            ) : (
              <>
                <p className="login-description">
                  {t(
                    "选择厂商和协议，可发现模型或手动输入模型 ID。",
                    "Choose a provider and protocol. Discover models or enter a model ID manually.",
                  )}
                </p>
                <fieldset
                  className="setup-fields setup-ai-fields"
                  disabled={mutation.isPending}
                >
                  <label>
                    {t("AI 厂商", "AI provider")}
                    <select
                      value={account.provider_id}
                      onChange={(event) => {
                        const selected = providers.find(
                          (item) => item.id === event.target.value,
                        );
                        if (!selected) return;
                        updateAccount({
                          provider_id: selected.id,
                          protocol: selected.family,
                          api_base: "",
                          api_key: "",
                          model: selected.default_models[0] ?? "",
                        });
                      }}
                    >
                      {providers.length === 0 && (
                        <option value="custom">{t("自定义", "Custom")}</option>
                      )}
                      {providers.map((item) => (
                        <option key={item.id} value={item.id}>
                          {item.label}
                        </option>
                      ))}
                    </select>
                  </label>
                  <label>
                    {t("AI 协议", "AI protocol")}
                    <select
                      value={account.protocol}
                      onChange={(event) =>
                        updateAccount({
                          protocol: event.target.value,
                          api_base: "",
                          api_key: "",
                        })
                      }
                    >
                      {(
                        provider?.supported_families ?? [
                          initialAccount.protocol,
                        ]
                      ).map((protocol) => (
                        <option key={protocol}>{protocol}</option>
                      ))}
                    </select>
                  </label>
                  <label>
                    {t("API 接口地址", "API Base URL")}
                    <input
                      type="url"
                      autoComplete="off"
                      placeholder={
                        provider?.endpoints[account.protocol] ||
                        provider?.base_url ||
                        "https://api.example.com/v1"
                      }
                      value={account.api_base}
                      onChange={(event) =>
                        updateAccount({ api_base: event.target.value })
                      }
                    />
                  </label>
                  <label>
                    {t("API 密钥", "API key")}
                    <input
                      type="password"
                      autoComplete="off"
                      value={account.api_key}
                      onChange={(event) =>
                        updateAccount({ api_key: event.target.value })
                      }
                    />
                  </label>
                  <label className="setup-field-full">
                    {t("模型 ID", "Model ID")}
                    <input
                      list="setup-model-list"
                      autoComplete="off"
                      value={account.model}
                      onChange={(event) =>
                        updateAccount({ model: event.target.value })
                      }
                    />
                    <datalist id="setup-model-list">
                      {(models.length
                        ? models
                        : (provider?.default_models ?? [])
                      ).map((model) => (
                        <option key={model} value={model} />
                      ))}
                    </datalist>
                  </label>
                </fieldset>
                <div className="setup-diagnostics">
                  <button
                    type="button"
                    className="login-button login-button-secondary"
                    disabled={mutation.isPending}
                    onClick={() => void probeModel("discover")}
                  >
                    {t("发现模型", "Discover models")}
                  </button>
                  <button
                    type="button"
                    className="login-button login-button-secondary"
                    disabled={mutation.isPending || !account.model.trim()}
                    onClick={() => void probeModel("verify")}
                  >
                    {t("验证模型", "Verify model")}
                  </button>
                  {modelVerified ? (
                    <p role="status">
                      {t("模型验证通过。", "Model verified.")}
                    </p>
                  ) : (
                    models.length > 0 && (
                      <p role="status">
                        {t("发现 {0} 个模型。", "Discovered {0} models.", [
                          models.length,
                        ])}
                      </p>
                    )
                  )}
                  {hasSavedAccount && (
                    <button
                      type="button"
                      className="login-button login-button-secondary"
                      onClick={() => setChangeAccount(false)}
                    >
                      {t("使用已有模型", "Use existing model")}
                    </button>
                  )}
                </div>
              </>
            ))}
          {selected.id === "database" && (
            <div className="setup-diagnostics">
              <button
                className="login-button login-button-secondary"
                disabled={mutation.isPending || !values.DATABASE_URL}
                onClick={() => void databaseAction()}
              >
                {t("检查数据库连接", "Check database connection")}
              </button>
              {databaseReport && (
                <p role="status">
                  {databaseReport.code === "database_requires_empty_schema"
                    ? emptyDatabaseMessage
                    : String(databaseReport.message || databaseReport.code || "")}
                </p>
              )}
            </div>
          )}
          {message && (
            <p className="public-auth-error" role="alert">
              {message}
            </p>
          )}
          <div className="setup-actions">
            {group > 0 && (
              <button
                className="login-button login-button-secondary"
                onClick={() => setGroup(group - 1)}
              >
                {t("上一步", "Back")}
              </button>
            )}
            {group < groups.length - 1 && (
              <button
                className="login-button login-button-secondary"
                onClick={() => setGroup(group + 1)}
              >
                {t("下一步", "Next")}
              </button>
            )}
            {group === groups.length - 1 && (
              <button
                className="login-button login-button-main"
                disabled={
                  mutation.isPending || (!useSavedAccount && !modelVerified)
                }
                onClick={() => void finish()}
              >
                {finishing
                  ? t("正在保存配置…", "Saving configuration…")
                  : t("完成配置", "Finish setup")}
              </button>
            )}
          </div>
          {finishing && (
            <p className="setup-pending" role="status">
              {t(
                "正在保存配置并初始化数据，完成后应用会自动重启，请勿关闭页面…",
                "Saving configuration and initializing data. The application will restart automatically — please keep this page open…",
              )}
            </p>
          )}
          <div className="setup-backup">
            <Disclosure title={t("从备份恢复", "Restore from backup")}>
              <p>
                {t(
                  "选择配置备份。当前部署的连接设置会保留。",
                  "Choose a configuration backup. Existing deployment connection settings are preserved.",
                )}
              </p>
              <input
                type="file"
                accept=".json"
                onChange={(event) => void importBackup(event.target.files?.[0])}
              />
              {backup && (
                <p>
                  {t(
                    "已载入 {0} 项配置。",
                    "Loaded {0} configuration entries.",
                    [importCount],
                  )}
                </p>
              )}
            </Disclosure>
          </div>
        </main>
        <LoginFooter />
      </div>
    </div>
  );
}
