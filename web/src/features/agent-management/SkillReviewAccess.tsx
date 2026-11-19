import { useId, useRef, useState, type FormEvent } from "react";
import { useMutation, useQuery } from "@tanstack/react-query";
import { api, ApiError } from "../../api/client";
import type { components } from "../../api/generated";
import { useLocale } from "../../app/locale";
import { ErrorState, LoadingState } from "../../components/workflow/Workflow";

type Access = components["schemas"]["ReviewSkillAccessView"];
type Grant = components["schemas"]["ReviewSkillGrant"];
type Workflow = Grant["workflow"];
type Notice = { message: string; error: boolean };

export function SkillReviewAccess({
  id,
  enabled,
}: {
  id: number;
  enabled: boolean;
}) {
  const { t } = useLocale();
  const [repositoryId, setRepositoryId] = useState("");
  const [workflows, setWorkflows] = useState<Workflow[]>([]);
  const [notice, setNotice] = useState<Notice>();
  const panelRef = useRef<HTMLDivElement>(null);
  const inputId = useId();
  const endpoint = `/api/v1/agent/skills/${id}/review-access`;
  const query = useQuery({
    queryKey: ["agent-skill-review-access", id],
    queryFn: ({ signal }) => api<Access>(endpoint, { signal }),
  });
  const mutation = useMutation({
    mutationFn: ({
      access,
      grants,
    }: {
      access: Access;
      grants: Grant[];
      added?: boolean;
    }) => {
      const body: components["schemas"]["ReviewSkillAccessUpdate"] = {
        content_hash: access.content_hash,
        expected_revision: access.revision,
        grants,
      };
      return api(endpoint, { method: "PUT", body: JSON.stringify(body) });
    },
    onSuccess: async (_result, { added }) => {
      if (added) {
        setRepositoryId("");
        setWorkflows([]);
      }
      await query.refetch();
      if (!added) panelRef.current?.focus({ preventScroll: true });
      setNotice({
        message: added
          ? t("授权已添加。", "Access granted.")
          : t("授权已撤销。", "Access revoked."),
        error: false,
      });
    },
    onError: async (error) => {
      if (error instanceof ApiError && [409, 422].includes(error.status)) {
        await query.refetch();
        setNotice({
          message: t(
            "技能或授权有变更。请核对当前授权后重试。",
            "The skill or its access changed. Check the current grants and try again.",
          ),
          error: true,
        });
        return;
      }
      setNotice({
        message: t(
          "未能更新授权，请重试。",
          "Could not update review access. Try again.",
        ),
        error: true,
      });
    },
  });

  if (query.isPending) return <LoadingState />;
  if (query.isError) return <ErrorState retry={() => void query.refetch()} />;

  const access = query.data;
  const safeIds = access.grants.every(({ repository_id }) =>
    Number.isSafeInteger(repository_id),
  );
  const workflowLabels: Record<Workflow, string> = {
    pr_review: t("PR 审查", "PR review"),
    issue_analysis: t("Issue 分析", "Issue analysis"),
  };

  function add(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    const value = repositoryId.trim();
    const id = Number(value);
    if (!/^[1-9]\d*$/.test(value) || !Number.isSafeInteger(id)) {
      setNotice({
        message: t(
          "请输入有效的数字仓库 ID。",
          "Enter a valid numeric repository ID.",
        ),
        error: true,
      });
      return;
    }
    if (!workflows.length) {
      setNotice({
        message: t("请选择至少一个工作流。", "Select at least one workflow."),
        error: true,
      });
      return;
    }
    const newGrants = workflows
      .filter(
        (workflow) =>
          !access.grants.some(
            (grant) =>
              grant.repository_id === id && grant.workflow === workflow,
          ),
      )
      .map((workflow) => ({ repository_id: id, workflow }));
    if (!newGrants.length) {
      setNotice({
        message: t(
          "此仓库已有所选授权。",
          "This repository already has the selected access.",
        ),
        error: false,
      });
      return;
    }
    if (access.grants.length + newGrants.length > 100) {
      setNotice({
        message: t(
          "此技能的审查授权最多 100 条。",
          "A skill can have up to 100 review grants.",
        ),
        error: true,
      });
      return;
    }
    setNotice(undefined);
    mutation.mutate({
      access,
      grants: [...access.grants, ...newGrants],
      added: true,
    });
  }

  function revoke(revoked: Grant) {
    setNotice(undefined);
    mutation.mutate({
      access,
      grants: access.grants.filter((grant) => grant !== revoked),
    });
  }

  return (
    <div
      className="management-review-access"
      aria-busy={mutation.isPending}
      tabIndex={-1}
      ref={panelRef}
    >
      <p className="management-path">
        {access.eligible
          ? t(
              "为指定的 GitHub 仓库选择可以参考此技能的工作流。",
              "Choose which workflows can use this skill in each GitHub repository.",
            )
          : t(
              "只有已安装的单文件只读技能可以获得审查授权。",
              "Review access is available for installed, single-file, read-only skills.",
            )}
      </p>
      {!enabled && access.eligible && (
        <p className="management-path">
          {t(
            "技能启用后，授权才会生效。",
            "Grants take effect when the skill is enabled.",
          )}
        </p>
      )}
      {!safeIds ? (
        <p className="danger-text" role="alert">
          {t(
            "此列表包含浏览器无法精确处理的仓库 ID，请使用 API 管理授权。",
            "This list contains a repository ID the browser cannot represent exactly. Manage these grants through the API.",
          )}
        </p>
      ) : access.grants.length ? (
        <ul
          className="management-review-grants"
          aria-label={t("已保存的审查授权", "Saved review grants")}
        >
          {access.grants.map((grant) => (
            <li key={`${grant.repository_id}:${grant.workflow}`}>
              <span>
                {t("仓库 {0}", "Repository {0}", [grant.repository_id])} ·{" "}
                {workflowLabels[grant.workflow]}
              </span>
              <button
                type="button"
                className="button"
                aria-label={t(
                  "撤销仓库 {0} 的 {1} 授权",
                  "Revoke {1} access for repository {0}",
                  [grant.repository_id, workflowLabels[grant.workflow]],
                )}
                disabled={mutation.isPending}
                onClick={() => revoke(grant)}
              >
                {t("撤销授权", "Revoke access")}
              </button>
            </li>
          ))}
        </ul>
      ) : (
        access.eligible && (
          <p className="management-path">
            {t("还没有审查授权。", "No review access granted yet.")}
          </p>
        )
      )}
      {access.eligible && safeIds && (
        <form className="management-review-form" onSubmit={add}>
          <label htmlFor={inputId}>
            {t("GitHub 仓库 ID", "GitHub repository ID")}
            <input
              id={inputId}
              type="text"
              inputMode="numeric"
              value={repositoryId}
              onChange={(event) => setRepositoryId(event.target.value)}
              maxLength={16}
              required
              disabled={mutation.isPending}
            />
          </label>
          <fieldset disabled={mutation.isPending}>
            <legend>{t("工作流", "Workflows")}</legend>
            {(["pr_review", "issue_analysis"] as const).map((workflow) => (
              <label key={workflow}>
                <input
                  type="checkbox"
                  checked={workflows.includes(workflow)}
                  onChange={(event) =>
                    setWorkflows((selected) =>
                      event.target.checked
                        ? [...selected, workflow]
                        : selected.filter((value) => value !== workflow),
                    )
                  }
                />
                {workflowLabels[workflow]}
              </label>
            ))}
          </fieldset>
          <button
            type="submit"
            className="button primary"
            disabled={mutation.isPending}
          >
            {t("添加授权", "Grant access")}
          </button>
        </form>
      )}
      {notice && (
        <p
          className={notice.error ? "danger-text" : "management-path"}
          role={notice.error ? "alert" : "status"}
        >
          {notice.message}
        </p>
      )}
    </div>
  );
}
