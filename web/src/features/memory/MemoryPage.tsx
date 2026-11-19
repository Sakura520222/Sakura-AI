import { useRef, useState } from "react";
import { Link, useSearchParams } from "react-router-dom";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { api, ApiError } from "../../api/client";
import { useLocale } from "../../app/locale";
import { PermissionGuard } from "../../components/common/PermissionGuard";
import { useUnsavedChanges } from "../../components/common/useUnsavedChanges";
import { useConfirm } from "../../components/ui/ConfirmProvider";
import {
  EmptyState,
  ErrorState,
  LoadingState,
  PageHeader,
  Timestamp,
} from "../../components/workflow/Workflow";
import { MutationError } from "../billing/BillingCommon";
import { GlobalExperiencePanel } from "./GlobalExperiencePanel";
import { MemoryMergePanel } from "./MemoryMergePanel";
import "./memory.css";

type Status = "candidate" | "verified" | "expired" | "deleted" | "merged";
type Decision = Exclude<Status, "expired" | "merged">;
export interface Memory {
  id: number;
  repository_id: string;
  repository: string;
  source_kind: "pull_request" | "issue";
  source_number: number;
  source_revision: string | null;
  content: string;
  evidence: string;
  status: Status;
  version: number;
  expires_at: string | null;
}
interface Revision {
  version: number;
  status: Decision | "merged";
  content: string;
  created_at: string;
  actor_user_id: number | null;
  merge: {
    retained: boolean;
    peer_id: number;
    peer_version: number;
    peer_source_kind: Memory["source_kind"];
    peer_source_number: number;
    reason: string;
  } | null;
}
const memoryApiPath = "/api/v1/console/memory";

export default function MemoryPage() {
  const [params] = useSearchParams();
  return (
    <PermissionGuard permission="super_admin">
      {params.get("scope") === "global" ? (
        <GlobalExperiencePanel />
      ) : (
        <MemoryWorkspace />
      )}
    </PermissionGuard>
  );
}

function useStatusLabels() {
  const { t } = useLocale();
  return {
    all: t("全部状态", "All statuses"),
    candidate: t("待核实", "Needs verification"),
    verified: t("已核实", "Verified"),
    expired: t("已过期", "Expired"),
    deleted: t("已删除", "Deleted"),
    merged: t("已合并", "Merged"),
  };
}

function MemoryWorkspace() {
  const { t } = useLocale();
  const labels = useStatusLabels();
  const [params, setParams] = useSearchParams();
  const repo = params.get("repo") ?? "";
  const selected = params.get("entry") ?? "";
  const query = params.get("q") ?? "";
  const status = params.get("status") ?? "all";
  const before = params.get("before") ?? "";
  const repositories = useQuery({
    queryKey: ["memory-repositories"],
    queryFn: ({ signal }) =>
      api<{ items: { id: string; repo: string }[] }>(memoryApiPath, { signal }),
  });
  const repoId = repositories.data?.items.find(
    (item) => item.id === repo || item.repo === repo,
  )?.id;
  const entries = useQuery({
    queryKey: ["memory-entries", repoId, query, status, before],
    queryFn: ({ signal }) => {
      const filters = new URLSearchParams({
        repository_id: repoId ?? "",
        q: query,
        status,
      });
      if (before) filters.set("before", before);
      return api<{ items: Memory[]; next: number | null }>(
        `${memoryApiPath}/entries?${filters}`,
        { signal },
      );
    },
    enabled: !!repoId,
  });
  function change(updates: Record<string, string>, resetPage = false) {
    setParams((current) => {
      const next = new URLSearchParams(current);
      if (resetPage) {
        next.delete("entry");
        next.delete("before");
        next.delete("file");
      }
      for (const [key, value] of Object.entries(updates)) {
        if (value) next.set(key, value);
        else next.delete(key);
      }
      return next;
    });
  }
  return (
    <div>
      <PageHeader
        title={t("仓库记忆", "Repository memory")}
        description={t(
          "核实任务提炼的候选记忆。已核实的条目可用于同一仓库的后续任务。",
          "Verify notes extracted from tasks. Verified entries can inform future tasks in the same repository.",
        )}
        actions={
          <Link className="button" to="?scope=global">
            {t("全局经验", "Global experience")}
          </Link>
        }
      />
      {repositories.isPending ? (
        <LoadingState />
      ) : repositories.isError ? (
        <ErrorState retry={() => void repositories.refetch()} />
      ) : repositories.data.items.length === 0 ? (
        <EmptyState
          title={t("暂时没有仓库记忆", "No repository memories yet")}
          description={t(
            "任务产生有证据的候选记忆后会显示在这里。",
            "Candidates with supporting evidence appear here after a task.",
          )}
        />
      ) : (
        <div className="memory-layout">
          <aside>
            <label>
              {t("仓库", "Repository")}
              <select
                value={repoId ?? ""}
                onChange={(event) => change({ repo: event.target.value }, true)}
              >
                <option value="">{t("选择仓库", "Choose repository")}</option>
                {repositories.data.items.map((item) => (
                  <option key={item.id} value={item.id}>
                    {item.repo}
                  </option>
                ))}
              </select>
            </label>
            {repoId && (
              <>
                <label>
                  {t("搜索内容", "Search contents")}
                  <input
                    type="search"
                    value={query}
                    maxLength={200}
                    onChange={(event) =>
                      change({ q: event.target.value }, true)
                    }
                  />
                </label>
                <label>
                  {t("状态", "Status")}
                  <select
                    value={status}
                    onChange={(event) =>
                      change({ status: event.target.value }, true)
                    }
                  >
                    {Object.entries(labels).map(([key, label]) => (
                      <option key={key} value={key}>
                        {label}
                      </option>
                    ))}
                  </select>
                </label>
                {entries.isPending ? (
                  <LoadingState />
                ) : entries.isError ? (
                  <ErrorState retry={() => void entries.refetch()} />
                ) : (
                  <>
                    {entries.data.items.length === 0 && (
                      <p className="muted">
                        {t("没有匹配的条目。", "No matching entries.")}
                      </p>
                    )}
                    <nav aria-label={t("记忆条目", "Memory entries")}>
                      {entries.data.items.map((entry) => (
                        <button
                          key={entry.id}
                          type="button"
                          aria-current={selected === String(entry.id)}
                          className={
                            selected === String(entry.id) ? "active" : ""
                          }
                          onClick={() => change({ entry: String(entry.id) })}
                        >
                          <span className="memory-item-text">
                            {entry.content ||
                              t("已删除的记忆", "Deleted memory")}
                          </span>
                          <small>{labels[entry.status]}</small>
                        </button>
                      ))}
                    </nav>
                    <div className="memory-actions">
                      {before && (
                        <button
                          className="button"
                          onClick={() => change({}, true)}
                        >
                          {t("最新条目", "Newest entries")}
                        </button>
                      )}
                      {entries.data.next && (
                        <button
                          className="button"
                          onClick={() =>
                            change({
                              before: String(entries.data.next),
                              entry: "",
                            })
                          }
                        >
                          {t("更早条目", "Older entries")}
                        </button>
                      )}
                    </div>
                  </>
                )}
              </>
            )}
          </aside>
          <section>
            {repoId && selected ? (
              <MemoryEditor
                key={`${repoId}:${selected}`}
                id={selected}
                repositoryId={repoId}
              />
            ) : (
              <EmptyState
                title={
                  repoId
                    ? t("选择一个记忆条目", "Select a memory entry")
                    : t("选择仓库", "Choose repository")
                }
              />
            )}
          </section>
        </div>
      )}
    </div>
  );
}

function MemoryEditor({
  id,
  repositoryId,
}: {
  id: string;
  repositoryId: string;
}) {
  const { t } = useLocale();
  const labels = useStatusLabels();
  const client = useQueryClient();
  const confirm = useConfirm();
  const [draft, setDraft] = useState<{
    content: string;
    version: number;
  } | null>(null);
  const [mergeSnapshot, setMergeSnapshot] = useState<Memory | null>(null);
  const bypass = useRef(false);
  useUnsavedChanges(draft !== null || mergeSnapshot !== null, bypass);
  const entryUrl = `${memoryApiPath}/entries/${encodeURIComponent(id)}`;
  const detail = useQuery({
    queryKey: ["memory-entry", id],
    queryFn: ({ signal }) =>
      api<Memory & { history: Revision[] }>(entryUrl, {
        signal,
      }),
  });
  const mutate = useMutation({
    mutationFn: (body: {
      version: number;
      status: Decision;
      content?: string;
    }) =>
      api(entryUrl, {
        method: "PATCH",
        body: JSON.stringify(body),
      }),
    onSuccess: async () => {
      setDraft(null);
      await Promise.all([
        client.invalidateQueries({ queryKey: ["memory-entries"] }),
        client.invalidateQueries({ queryKey: ["memory-entry", id] }),
      ]);
    },
  });
  if (detail.isPending) return <LoadingState />;
  if (detail.isError || detail.data.repository_id !== repositoryId)
    return <ErrorState retry={() => void detail.refetch()} />;
  const entry = detail.data;
  if (mergeSnapshot)
    return (
      <MemoryMergePanel
        entryUrl={entryUrl}
        labels={labels}
        retained={mergeSnapshot}
        stale={mergeSnapshot.version !== entry.version}
        onClose={() => setMergeSnapshot(null)}
        onRefresh={async () => {
          await Promise.all([
            client.invalidateQueries({ queryKey: ["memory-entries"] }),
            client.invalidateQueries({ queryKey: ["memory-entry"] }),
            client.invalidateQueries({ queryKey: ["memory-merge-candidates"] }),
          ]);
        }}
      />
    );
  const content = draft?.content ?? entry.content;
  const sourcePath = entry.source_kind === "pull_request" ? "pull" : "issues";
  const source = `https://github.com/${entry.repository.split("/").map(encodeURIComponent).join("/")}/${sourcePath}/${entry.source_number}`;
  const stale = draft !== null && draft.version !== entry.version;
  const canSave = !mutate.isPending && !stale && content.trim().length > 0;
  const version = draft?.version ?? entry.version;
  return (
    <>
      <h2>{labels[entry.status]}</h2>
      <p className="muted">
        <a href={source} target="_blank" rel="noreferrer">
          {entry.repository} #{entry.source_number}
        </a>
        {entry.source_revision && (
          <>
            {" "}
            · <code>{entry.source_revision.slice(0, 12)}</code>
          </>
        )}
      </p>
      {entry.expires_at && (
        <p className="muted">
          {t("到期时间", "Expires")} <Timestamp value={entry.expires_at} />
        </p>
      )}
      <details open>
        <summary>{t("来源证据", "Supporting evidence")}</summary>
        <blockquote className="memory-evidence">{entry.evidence}</blockquote>
      </details>
      {entry.status !== "deleted" && entry.status !== "merged" && (
        <>
          <label className="memory-field">
            {t("记忆内容", "Memory content")}
            <textarea
              className="memory-editor"
              value={content}
              maxLength={2000}
              disabled={mutate.isPending}
              onChange={(event) =>
                setDraft({ content: event.target.value, version })
              }
            />
          </label>
          <div className="memory-actions">
            {entry.status !== "verified" ? (
              <button
                className="button primary"
                disabled={!canSave}
                onClick={() =>
                  mutate.mutate({ version, status: "verified", content })
                }
              >
                {t("核实并启用", "Verify and use")}
              </button>
            ) : (
              <button
                className="button primary"
                disabled={!canSave || draft === null}
                onClick={() =>
                  mutate.mutate({ version, status: "verified", content })
                }
              >
                {t("保存修订", "Save revision")}
              </button>
            )}
            <button
              className="button"
              disabled={!canSave || (entry.status === "candidate" && !draft)}
              onClick={() =>
                mutate.mutate({ version, status: "candidate", content })
              }
            >
              {t("保留为待核实", "Keep pending verification")}
            </button>
            <button
              className="button danger-text"
              disabled={mutate.isPending || stale}
              onClick={async () => {
                if (
                  await confirm({
                    title: t("删除此条记忆？", "Delete this memory?"),
                    description: t(
                      "后续任务将无法使用此条记忆。修订记录仍可供审计。",
                      "Future tasks will stop using this memory. Revisions remain available for audit.",
                    ),
                    destructive: true,
                  })
                ) {
                  mutate.mutate({ version, status: "deleted" });
                }
              }}
            >
              {t("删除", "Delete")}
            </button>
            {(entry.status === "candidate" || entry.status === "verified") && (
              <button
                className="button"
                disabled={mutate.isPending || draft !== null}
                onClick={() => setMergeSnapshot(entry)}
              >
                {t("合并另一条记忆", "Merge another memory")}
              </button>
            )}
          </div>
        </>
      )}
      {stale ||
      (mutate.error instanceof ApiError && mutate.error.status === 409) ? (
        <div role="alert">
          <p>
            {t(
              "此条记忆已被修改。加载最新版本后可继续编辑。",
              "This memory has changed. Load the latest version to continue editing.",
            )}
          </p>
          <button
            className="button"
            onClick={() => {
              setDraft(null);
              mutate.reset();
              void detail.refetch();
            }}
          >
            {t("加载最新版本", "Load latest version")}
          </button>
        </div>
      ) : (
        <MutationError error={mutate.error} />
      )}
      <details>
        <summary>{t("修订记录", "Revision history")}</summary>
        <ol className="memory-history">
          {entry.history.map((item) => (
            <li key={item.version}>
              <p>
                <strong>{labels[item.status]}</strong> ·{" "}
                {t("版本 {0}", "Version {0}", [item.version])} ·{" "}
                <Timestamp value={item.created_at} />
              </p>
              <p className="muted">
                {item.actor_user_id === null
                  ? t("任务自动提取", "Extracted from task")
                  : t("管理员 #{0}", "Administrator #{0}", [
                      item.actor_user_id,
                    ])}
              </p>
              {item.content && (
                <p className="memory-evidence">{item.content}</p>
              )}
              {item.merge && (
                <>
                  <p>
                    {item.merge.retained
                      ? t("已合并来源", "Merged source")
                      : t("保留条目", "Retained entry")}{" "}
                    ·{" "}
                    <Link
                      to={`?repo=${repositoryId}&entry=${item.merge.peer_id}`}
                    >
                      {item.merge.peer_source_kind === "pull_request"
                        ? "PR"
                        : "Issue"}{" "}
                      #{item.merge.peer_source_number} ·{" "}
                      {t("版本 {0}", "Version {0}", [item.merge.peer_version])}
                    </Link>
                  </p>
                  <p className="memory-evidence">{item.merge.reason}</p>
                </>
              )}
            </li>
          ))}
        </ol>
      </details>
    </>
  );
}
