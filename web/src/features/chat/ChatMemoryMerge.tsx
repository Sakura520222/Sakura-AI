import { useState } from "react";
import { useInfiniteQuery, useMutation } from "@tanstack/react-query";
import { api, ApiError } from "../../api/client";
import { useLocale } from "../../app/locale";
import { useConfirm } from "../../components/ui/ConfirmProvider";
import { ErrorState, LoadingState } from "../../components/workflow/Workflow";
import type { Entry } from "./ChatMemoryPanel";

function MemoryPreview({
  title,
  entry,
  status,
}: {
  title: string;
  entry: Entry;
  status: string;
}) {
  const { t } = useLocale();
  return (
    <section>
      <h4>{title}</h4>
      <p className="muted">
        {status} · {entry.source_title}
      </p>
      <p className="chat-memory-text">{entry.content}</p>
      <details>
        <summary>{t("来源证据", "Supporting evidence")}</summary>
        <blockquote>{entry.evidence}</blockquote>
      </details>
    </section>
  );
}

export function ChatMemoryMerge({
  path,
  retained,
  statusText,
  onClose,
  onRefresh,
}: {
  path: string;
  retained: Entry;
  statusText: (status: Entry["status"]) => string;
  onClose: () => void;
  onRefresh: () => Promise<void>;
}) {
  const { t } = useLocale();
  const confirm = useConfirm();
  const [query, setQuery] = useState("");
  const [retired, setRetired] = useState<Entry | null>(null);
  const results = useInfiniteQuery({
    queryKey: ["chat-memories", path, "merge", query.trim()],
    queryFn: ({ pageParam, signal }) =>
      api<{ items: Entry[]; next: number | null }>(path + "/search", {
        method: "POST",
        body: JSON.stringify({ q: query.trim(), before: pageParam }),
        signal,
      }),
    initialPageParam: null as number | null,
    getNextPageParam: (page) => page.next ?? undefined,
    enabled: retired === null,
    gcTime: 0,
  });
  const merge = useMutation({
    mutationFn: (removal: Entry) =>
      api(`${path}/${retained.id}/merge`, {
        method: "POST",
        body: JSON.stringify({
          retained_version: retained.version,
          retired_id: removal.id,
          retired_version: removal.version,
          confirmed: true,
        }),
      }),
    onSuccess: async () => {
      await onRefresh();
      onClose();
    },
  });
  const conflict =
    merge.error instanceof ApiError && [404, 409].includes(merge.error.status);
  const items =
    results.data?.pages
      .flatMap((page) => page.items)
      .filter(
        (entry) =>
          entry.id !== retained.id &&
          (entry.status === "candidate" || entry.status === "verified"),
      ) ?? [];
  return (
    <section aria-labelledby="chat-memory-merge-title">
      <h3 id="chat-memory-merge-title">
        {t("合并冲突记忆", "Merge conflicting memories")}
      </h3>
      <p className="muted">
        {t(
          "保留所选条目的原文、核实状态和到期时间。另一条记忆会删除，合并会记录在版本历史中。",
          "Keep this entry's text, verification status and expiry. The other memory will be deleted, and the merge recorded in revision history.",
        )}
      </p>
      <MemoryPreview
        entry={retained}
        status={statusText(retained.status)}
        title={t("保留的记忆", "Memory to keep")}
      />
      {retired ? (
        <>
          <MemoryPreview
            entry={retired}
            status={statusText(retired.status)}
            title={t("将删除的记忆", "Memory to remove")}
          />
          {conflict ? (
            <div role="alert">
              <p>
                {t(
                  "记忆已修改或已不可用。请重新加载并比对。",
                  "A memory changed or became unavailable. Reload and compare again.",
                )}
              </p>
              <button
                type="button"
                className="button"
                onClick={async () => {
                  await onRefresh();
                  onClose();
                }}
              >
                {t("重新加载记忆", "Reload memories")}
              </button>
            </div>
          ) : (
            <div className="chat-actions">
              <button
                type="button"
                className="button primary"
                disabled={merge.isPending}
                onClick={async () => {
                  if (
                    await confirm({
                      title: t(
                        "保留这条记忆并删除另一条？",
                        "Keep this memory and remove the other?",
                      ),
                      description: t(
                        "删除的记忆将停止用于后续对话。",
                        "The removed memory will no longer be used in future chats.",
                      ),
                      destructive: true,
                    })
                  )
                    merge.mutate(retired);
                }}
              >
                {t("确认合并", "Merge memories")}
              </button>
              <button
                type="button"
                className="button"
                disabled={merge.isPending}
                onClick={() => {
                  merge.reset();
                  setRetired(null);
                }}
              >
                {t("选择另一条记忆", "Choose another memory")}
              </button>
            </div>
          )}
          {merge.isError && !conflict && (
            <p className="danger-text" role="alert">
              {t(
                "无法合并记忆，请重试。",
                "Could not merge the memories. Try again.",
              )}
            </p>
          )}
        </>
      ) : (
        <>
          <label>
            {t("查找要替代的记忆", "Find the memory to replace")}
            <input
              type="search"
              maxLength={200}
              value={query}
              onChange={(event) => setQuery(event.target.value)}
            />
          </label>
          {results.isPending ? (
            <LoadingState />
          ) : results.isError ? (
            <ErrorState retry={() => void results.refetch()} />
          ) : (
            <>
              {items.length === 0 && (
                <p className="muted">
                  {t("没有匹配的记忆。", "No matching memories.")}
                </p>
              )}
              <ul className="chat-memory-records">
                {items.map((entry) => (
                  <li key={entry.id}>
                    <p className="chat-memory-text">{entry.content}</p>
                    <p className="muted">
                      {statusText(entry.status)} · {entry.source_title}
                    </p>
                    <button
                      type="button"
                      className="button"
                      onClick={() => setRetired(entry)}
                    >
                      {t("比对这条记忆", "Compare this memory")}
                    </button>
                  </li>
                ))}
              </ul>
              {results.hasNextPage && (
                <button
                  type="button"
                  className="button"
                  disabled={results.isFetchingNextPage}
                  onClick={() => void results.fetchNextPage()}
                >
                  {t("更早记忆", "Older memories")}
                </button>
              )}
            </>
          )}
        </>
      )}
      <div className="chat-actions">
        <button
          type="button"
          className="button"
          disabled={merge.isPending}
          onClick={onClose}
        >
          {t("取消", "Cancel")}
        </button>
      </div>
    </section>
  );
}
