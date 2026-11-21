import { useMutation, useQuery } from "@tanstack/react-query";
import { ApiError, api } from "../../api/client";
import type { components } from "../../api/generated";
import { useLocale } from "../../app/locale";
import { Section } from "../../components/workflow/Workflow";

type Decision = components["schemas"]["CodexApprovalInput"]["decision"];

export function CodexApprovalPanel({ taskId }: { taskId: string }) {
  const { t } = useLocale();
  const path = `/api/v1/agent/tasks/${taskId}/codex-approval`;
  const query = useQuery({
    queryKey: ["codex-task-approval", taskId],
    queryFn: ({ signal }) =>
      api<components["schemas"]["CodexApprovalStatus"]>(path, { signal }),
    refetchInterval: 2000,
  });
  const response = useMutation({
    mutationFn: ({ id, decision }: { id: number; decision: Decision }) =>
      api<null>(`${path}/${id}`, {
        method: "POST",
        body: JSON.stringify({ decision }),
      }),
    onSettled: () => void query.refetch(),
  });
  const approval = query.data?.pending;
  if (!approval && !response.isError) return null;
  const choices: Record<Decision, string> = {
    accept: t("批准一次", "Approve once"),
    decline: t("拒绝", "Decline"),
    cancel: t("取消本轮", "Cancel turn"),
  };
  const kinds = {
    add: t("新增", "Add"),
    update: t("修改", "Update"),
    delete: t("删除", "Delete"),
  };
  return (
    <Section title={t("Codex 请求批准", "Codex requests approval")}>
      <div className="agent-codex-approval">
        {approval?.files.map((file, index) => (
          <div key={`${file.path}-${index}`}>
            <div className="agent-codex-file">
              <code>{file.move_path ? `${file.path} → ${file.move_path}` : file.path}</code>
              <span>{kinds[file.kind]}</span>
            </div>
            {file.diff && <pre className="agent-pre">{file.diff}</pre>}
          </div>
        ))}
        {approval?.limited_preview && (
          <p>{t("变更预览有截断或隐去的内容。", "The change preview omits some content.")}</p>
        )}
        {response.isError && (
          <p role="alert" className="agent-error">
            {response.error instanceof ApiError && response.error.status === 409
              ? t("此审批已失效。", "This approval is no longer active.")
              : t("决定未提交成功，请重试。", "The decision could not be submitted. Try again.")}
          </p>
        )}
        {approval && (
          <div className="agent-actions agent-codex-decisions">
            {approval.decisions.map((choice) => (
              <button
                key={choice}
                type="button"
                className={choice === "accept" ? "button primary" : "button"}
                disabled={response.isPending}
                onClick={() => response.mutate({ id: approval.id, decision: choice })}
              >
                {choices[choice]}
              </button>
            ))}
          </div>
        )}
      </div>
    </Section>
  );
}
