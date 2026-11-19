import { useState } from "react";
import { useInfiniteQuery, useMutation } from "@tanstack/react-query";
import { api, ApiError } from "../../api/client";
import { useLocale } from "../../app/locale";
import { ErrorState, LoadingState } from "../../components/workflow/Workflow";
import { MutationError } from "../billing/BillingCommon";
import type { Memory } from "./MemoryPage";

type Labels = Record<Memory["status"], string>;

function MemorySource({ entry }: { entry: Memory }) {
  return (
    <>
      {entry.source_kind === "pull_request" ? "PR" : "Issue"} #
      {entry.source_number}
    </>
  );
}

function MergePreview({
  entry,
  labels,
  title,
}: {
  entry: Memory;
  labels: Labels;
  title: string;
}) {
  const { t } = useLocale();
  return (
    <section className="memory-merge-preview">
      <h3>{title}</h3>
      <p className="muted">
        <MemorySource entry={entry} /> · {labels[entry.status]} ·{" "}
        {t("版本 {0}", "Version {0}", [entry.version])}
        {entry.source_revision && (
          <>
            {" "}
            · <code>{entry.source_revision.slice(0, 12)}</code>
          </>
        )}
      </p>
      <p className="memory-evidence">{entry.content}</p>
      <details>
        <summary>{t("来源证据", "Supporting evidence")}</summary>
        <blockquote className="memory-evidence">{entry.evidence}</blockquote>
      </details>
    </section>
  );
}

export function MemoryMergePanel({
  entryUrl,
  labels,
  retained,
  stale,
  onClose,
  onRefresh,
}: {
  entryUrl: string;
  labels: Labels;
  retained: Memory;
  stale: boolean;
  onClose: () => void;
  onRefresh: () => Promise<void>;
}) {
  const { t } = useLocale();
  const [search, setSearch] = useState("");
  const [selected, setSelected] = useState<Memory | null>(null);
  const [reason, setReason] = useState("");
  const candidates = useInfiniteQuery({
    queryKey: [
      "memory-merge-candidates",
      retained.repository_id,
      retained.id,
      search,
    ],
    queryFn: ({ pageParam, signal }) =>
      api<{ items: Memory[]; next: number | null }>(
        `${entryUrl}/merge-candidates`,
        {
          method: "POST",
          signal,
          body: JSON.stringify({
            repository_id: retained.repository_id,
            q: search,
            before: pageParam,
          }),
        },
      ),
    initialPageParam: null as number | null,
    getNextPageParam: (page) => page.next ?? undefined,
    enabled: !selected && !stale,
  });
  const mutation = useMutation({
    mutationFn: (retired: Memory) =>
      api(`${entryUrl}/merge`, {
        method: "POST",
        body: JSON.stringify({
          repository_id: retained.repository_id,
          retained_version: retained.version,
          retired_id: retired.id,
          retired_version: retired.version,
          reason,
        }),
      }),
    onSuccess: async () => {
      await onRefresh();
      onClose();
    },
  });
  const conflict =
    stale ||
    (mutation.error instanceof ApiError &&
      [404, 409].includes(mutation.error.status));
  const items = candidates.data?.pages.flatMap((page) => page.items) ?? [];
  return (
    <>
      <h2>{t("合并项目记忆", "Merge project memories")}</h2>
      <p className="muted">
        {t(
          "保留选定的权威内容及其核实状态。另一条记忆将从检索下架，双方证据和版本仍可查看。",
          "Keep the authoritative content and its verification status. Retire the other entry from retrieval and keep both sources and version histories.",
        )}
      </p>
      <div className="memory-merge-previews">
        <MergePreview
          entry={retained}
          labels={labels}
          title={t("保留条目", "Retained entry")}
        />
        {selected && (
          <MergePreview
            entry={selected}
            labels={labels}
            title={t("下架条目", "Retired entry")}
          />
        )}
      </div>
      {conflict ? (
        <div role="alert">
          <p>
            {t(
              "条目已更新或无法合并。请加载最新版本后重新比对。",
              "An entry has changed or is unavailable. Load the latest versions and compare again.",
            )}
          </p>
          <button
            className="button"
            onClick={async () => {
              await onRefresh();
              onClose();
            }}
          >
            {t("加载最新版本", "Load latest version")}
          </button>
        </div>
      ) : selected ? (
        <form
          onSubmit={(event) => {
            event.preventDefault();
            mutation.mutate(selected);
          }}
        >
          <label className="memory-field">
            {t("合并理由", "Merge reason")}
            <textarea
              value={reason}
              maxLength={400}
              rows={3}
              required
              disabled={mutation.isPending}
              onChange={(event) => setReason(event.target.value)}
            />
          </label>
          <MutationError error={mutation.error} />
          <div className="memory-actions">
            <button
              className="button primary"
              type="submit"
              disabled={mutation.isPending || !reason.trim()}
            >
              {t("确认合并", "Merge entries")}
            </button>
            <button
              className="button"
              type="button"
              disabled={mutation.isPending}
              onClick={() => {
                mutation.reset();
                setSelected(null);
              }}
            >
              {t("选择其他条目", "Choose another entry")}
            </button>
          </div>
        </form>
      ) : (
        <>
          <label className="memory-field">
            {t("查找同仓库记忆", "Find memories in this repository")}
            <input
              type="search"
              value={search}
              maxLength={200}
              onChange={(event) => setSearch(event.target.value)}
            />
          </label>
          {candidates.isPending ? (
            <LoadingState />
          ) : candidates.isError ? (
            <ErrorState retry={() => void candidates.refetch()} />
          ) : (
            <>
              {!items.length && (
                <p className="muted">
                  {t("没有匹配的条目。", "No matching entries.")}
                </p>
              )}
              <nav
                className="memory-merge-choices"
                aria-label={t("可合并条目", "Merge candidates")}
              >
                {items.map((item) => (
                  <button
                    type="button"
                    key={item.id}
                    onClick={() => setSelected(item)}
                  >
                    <span className="memory-item-text">{item.content}</span>
                    <small>
                      <MemorySource entry={item} /> · {labels[item.status]}
                      {item.source_kind === retained.source_kind &&
                        item.source_number === retained.source_number && (
                          <> · {t("相同来源", "Same source")}</>
                        )}
                    </small>
                  </button>
                ))}
              </nav>
              {candidates.hasNextPage && (
                <button
                  className="button"
                  disabled={candidates.isFetchingNextPage}
                  onClick={() => void candidates.fetchNextPage()}
                >
                  {t("更早条目", "Older entries")}
                </button>
              )}
            </>
          )}
        </>
      )}
      <div className="memory-actions">
        <button
          className="button"
          disabled={mutation.isPending}
          onClick={onClose}
        >
          {t("取消", "Cancel")}
        </button>
      </div>
    </>
  );
}
