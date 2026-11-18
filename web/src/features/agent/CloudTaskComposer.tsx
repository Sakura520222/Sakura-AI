import { useRef, type FormEvent } from "react";
import { useMutation, useQueryClient } from "@tanstack/react-query";
import { ArrowUpRight } from "lucide-react";
import { Link, useNavigate } from "react-router-dom";
import { ApiError, api } from "../../api/client";
import { useLocale } from "../../app/locale";
import { Section } from "../../components/workflow/Workflow";

type TaskIntent = {
  repo_full_name: string;
  base_branch: string | null;
  issue_number: number | null;
  goal: string;
};

export function CloudTaskComposer() {
  const { t } = useLocale();
  const navigate = useNavigate();
  const client = useQueryClient();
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
  });

  function submit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    const form = new FormData(event.currentTarget);
    const issue = String(form.get("issue")).trim();
    submission.mutate({
      repo_full_name: String(form.get("repository")).trim(),
      base_branch: String(form.get("branch")).trim() || null,
      issue_number: issue ? Number(issue) : null,
      goal: String(form.get("goal")).trim(),
    });
  }

  const response = submission.error;
  const message =
    response instanceof ApiError && response.status === 403
      ? t(
          "请确认 GitHub App 已安装，且你有仓库的写入权限。",
          "Check the GitHub App installation and your repository write access.",
        )
      : response instanceof ApiError && response.status === 429
        ? t("当前账号的 Agent 配额已用完。", "Your Agent quota has been used.")
        : response instanceof ApiError && [404, 422].includes(response.status)
          ? t(
              "请检查仓库、分支和 Issue 是否有效。",
              "Check the repository, branch, and issue.",
            )
          : t(
              "任务提交失败。可以使用相同内容重试。",
              "Submission failed. You can retry with the same details.",
            );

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
          <button className="button primary" disabled={submission.isPending}>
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
