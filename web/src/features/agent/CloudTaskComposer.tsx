import { useRef, useState, type FormEvent } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { ArrowUpRight } from "lucide-react";
import { Link, useNavigate } from "react-router-dom";
import { ApiError, api } from "../../api/client";
import type { components } from "../../api/generated";
import { useLocale } from "../../app/locale";
import { Section } from "../../components/workflow/Workflow";

type TaskIntent = Omit<components["schemas"]["CreateCloudTask"], "request_id">;
type ApprovalMode = components["schemas"]["CloudPiRequest"]["approval_mode"];

function runtimeSelectionError(error: unknown) {
  if (
    !(error instanceof ApiError) ||
    !error.body ||
    typeof error.body !== "object"
  ) {
    return null;
  }
  const detail = "detail" in error.body && error.body.detail;
  if (detail === "cloud_task_pi_unavailable") return "pi";
  return typeof detail === "string" && detail.startsWith("cloud_task_codex_")
    ? "codex"
    : null;
}

export function CloudTaskComposer() {
  const { t } = useLocale();
  const navigate = useNavigate();
  const client = useQueryClient();
  const [useCodex, setUseCodex] = useState(false);
  const [piApproval, setPiApproval] = useState<ApprovalMode>("auto");
  const [codexApproval, setCodexApproval] = useState<ApprovalMode | "">("");
  const runtimeOptions = useQuery({
    queryKey: ["cloud-task-runtime-options"],
    queryFn: ({ signal }) =>
      api<components["schemas"]["CloudTaskRuntimeOptions"]>(
        "/api/v1/agent/cloud-tasks/runtime-options",
        { signal },
      ),
  });
  const codex = runtimeOptions.isError ? null : runtimeOptions.data?.codex;
  const piModes = runtimeOptions.isError
    ? []
    : (runtimeOptions.data?.pi_approval_modes ?? []);
  const modes = useCodex ? (codex?.approval_modes ?? []) : piModes;
  const selectedApproval = useCodex ? codexApproval : piApproval;
  const validApproval =
    selectedApproval && modes.includes(selectedApproval)
      ? selectedApproval
      : "";
  const request = useRef<{ intent: string; id: string } | null>(null);
  const submission = useMutation({
    mutationFn: (intent: TaskIntent) => {
      const serialized = JSON.stringify(intent);
      if (request.current?.intent !== serialized) {
        request.current = { intent: serialized, id: crypto.randomUUID() };
      }
      return api<{ task_id: number }>("/api/v1/agent/cloud-tasks", {
        method: "POST",
        body: JSON.stringify({ ...intent, request_id: request.current.id }),
      });
    },
    onSuccess: ({ task_id }) => {
      void client.invalidateQueries({ queryKey: ["agent-tasks"] });
      navigate(`/agent/${task_id}`);
    },
    onError: (error) => {
      if (runtimeSelectionError(error)) void runtimeOptions.refetch();
    },
  });

  function submit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (!validApproval) return;
    const form = new FormData(event.currentTarget);
    const issue = String(form.get("issue")).trim();
    submission.mutate({
      repo_full_name: String(form.get("repository")).trim(),
      base_branch: String(form.get("branch")).trim() || null,
      issue_number: issue ? Number(issue) : null,
      goal: String(form.get("goal")).trim(),
      runtime: {
        backend: useCodex ? "codex_app_server" : "pi",
        approval_mode: validApproval,
      },
    });
  }

  const response = submission.error;
  const runtimeError = runtimeSelectionError(response);
  const message =
    runtimeError === "codex"
      ? t(
          "Codex 工作区配置已变化。请重新选择可用的运行时。",
          "The Codex workspace configuration changed. Choose an available runtime.",
        )
      : runtimeError === "pi"
        ? t(
            "Pi 当前不可用，请刷新运行时状态。",
            "Pi is unavailable. Refresh the runtime status.",
          )
        : response instanceof ApiError && response.status === 403
          ? t(
              "请确认 GitHub App 已安装，且你有仓库的写入权限。",
              "Check the GitHub App installation and your repository write access.",
            )
          : response instanceof ApiError && response.status === 429
            ? t(
                "当前账号的 Agent 配额已用完。",
                "Your Agent quota has been used.",
              )
            : response instanceof ApiError &&
                [404, 422].includes(response.status)
              ? t(
                  "请检查仓库、分支和 Issue 是否有效。",
                  "Check the repository, branch, and issue.",
                )
              : t(
                  "任务提交失败。可以使用相同内容重试。",
                  "Submission failed. You can retry with the same details.",
                );
  const approvalLabels = {
    ask: t("请求批准", "Request approval"),
    auto: t("替我批准", "Approve for me"),
    bypass: t("完全访问", "Full access"),
  };
  const piDescriptions = {
    ask: t(
      "Pi 会在执行写入或命令前请求批准。",
      "Pi asks before writing files or running commands.",
    ),
    auto: t(
      "AI 审核每项工作区操作。发现高风险或需要明确授权时才会请你批准。",
      "AI reviews workspace operations and asks you only when it finds high risk or needs explicit authorization.",
    ),
    bypass: t(
      "Pi 直接在任务沙箱内执行，无需批准。",
      "Pi acts directly in the task sandbox without approval.",
    ),
  };

  return (
    <Section
      title={t("新建任务", "New task")}
      aside={<Link to="/github-app">{t("GitHub 授权", "GitHub access")}</Link>}
    >
      <form className="cloud-task-form" onSubmit={submit}>
        <div className="cloud-task-scope">
          <label>
            {t("GitHub 仓库", "GitHub repository")}
            <input
              name="repository"
              autoComplete="off"
              required
              maxLength={201}
              placeholder="owner/repository"
            />
          </label>
          <label>
            {t("基准分支", "Base branch")}
            <input
              name="branch"
              autoComplete="off"
              maxLength={255}
              placeholder={t("默认分支", "Default branch")}
            />
          </label>
          <label>
            {t("关联 Issue（可选）", "Related issue (optional)")}
            <input
              name="issue"
              type="number"
              min="1"
              max="2147483647"
              step="1"
            />
          </label>
        </div>
        <label>
          {t("任务目标", "Task goal")}
          <textarea name="goal" rows={4} required maxLength={12000} />
        </label>
        <div className="cloud-task-runtime">
          <label>
            {t("运行时", "Runtime")}
            <select
              value={useCodex ? "codex_app_server" : "pi"}
              disabled={submission.isPending}
              onChange={(event) => {
                const native = event.currentTarget.value === "codex_app_server";
                setUseCodex(native);
                if (native && !codexApproval) {
                  setCodexApproval(
                    codex?.approval_modes.find((mode) => mode !== "bypass") ??
                      "",
                  );
                }
              }}
            >
              <option value="pi" disabled={piModes.length === 0}>
                Pi
              </option>
              <option value="codex_app_server" disabled={!codex}>
                {codex ? `Codex ${codex.version}` : "Codex"}
              </option>
            </select>
          </label>
          <label>
            {t("审批模式", "Approval mode")}
            <select
              value={validApproval}
              disabled={modes.length === 0 || submission.isPending}
              required
              aria-describedby="cloud-task-approval-help"
              onChange={(event) => {
                const mode = event.currentTarget.value;
                if (mode === "ask" || mode === "auto" || mode === "bypass") {
                  if (useCodex) setCodexApproval(mode);
                  else setPiApproval(mode);
                }
              }}
            >
              <option value="" disabled>
                {t("选择审批模式", "Choose approval mode")}
              </option>
              {modes.map((mode) => (
                <option key={mode} value={mode}>
                  {approvalLabels[mode]}
                </option>
              ))}
            </select>
          </label>
          <p id="cloud-task-approval-help" aria-live="polite">
            {runtimeOptions.isPending
              ? t("正在检查运行时。", "Checking available runtimes.")
              : !useCodex
                ? validApproval
                  ? piDescriptions[validApproval]
                  : t(
                      "Pi 当前不可用，请刷新运行时状态。",
                      "Pi is unavailable. Refresh the runtime status.",
                    )
                : !codex
                  ? t(
                      "当前 Codex 不可用。请选择可用的运行时。",
                      "Codex is unavailable. Choose an available runtime.",
                    )
                  : validApproval === "ask"
                    ? t(
                        "Codex 会在写入文件前请求批准。",
                        "Codex asks for approval before writing files.",
                      )
                    : validApproval === "bypass"
                      ? t(
                          "Codex 直接编辑任务工作区中的文件，跳过人工和自动审批。",
                          "Codex edits files in the task workspace without manual approval or automatic review.",
                        )
                      : t(
                          "Codex 使用原生文件编辑和审批。",
                          "Codex uses native file editing and approvals.",
                        )}
            {useCodex && codex?.commands && (
              <>
                {" "}
                {t(
                  "Codex 也可以在任务沙箱内运行命令。",
                  "Codex can also run commands in the task sandbox.",
                )}
              </>
            )}
          </p>
        </div>
        {response && (
          <p className="agent-error" role="alert">
            {message}
          </p>
        )}
        <div className="cloud-task-submit">
          <p>
            {t(
              "任务在后台运行，完成后会在 GitHub 创建草稿 PR。",
              "The task runs in the background and opens a draft PR on GitHub when complete.",
            )}
          </p>
          <button
            className="button primary"
            disabled={submission.isPending || !validApproval}
          >
            {submission.isPending
              ? t("正在提交", "Submitting")
              : t("启动云端任务", "Start cloud task")}
            <ArrowUpRight size={16} aria-hidden="true" />
          </button>
        </div>
      </form>
    </Section>
  );
}
