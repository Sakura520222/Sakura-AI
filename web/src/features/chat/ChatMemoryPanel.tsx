import { useState, type FormEvent } from "react";
import { Link } from "react-router-dom";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { X } from "lucide-react";
import { api, ApiError } from "../../api/client";
import { useLocale } from "../../app/locale";
import { useConfirm } from "../../components/ui/ConfirmProvider";
import {
  ErrorState,
  LoadingState,
  Timestamp,
} from "../../components/workflow/Workflow";
import { ChatMemoryMerge } from "./ChatMemoryMerge";

type Decision = "candidate" | "verified" | "deleted";
export interface Entry {
  id: number;
  version: number;
  status: Decision | "expired";
  evidence: string;
  content: string;
  origin: "manual" | "automatic";
  source_title: string;
  source_conversation_id: string;
  source_turn_id: string;
  expires_at: string | null;
}
interface Revision {
  version: number;
  status: Decision;
  created_at: string;
  replaced?: { id: number; version: number };
}

export function ChatMemoryPanel({
  conversationPath,
  repository,
  suggestionsEnabled,
  source,
  onClose,
  onCaptured,
}: {
  conversationPath: string;
  repository: string | null;
  suggestionsEnabled: boolean;
  source?: { id: string; message: string };
  onClose: () => void;
  onCaptured: () => void;
}) {
  const { t } = useLocale();
  const confirm = useConfirm();
  const client = useQueryClient();
  const path = conversationPath + "/memories";
  const [quote, setQuote] = useState(source?.message.slice(0, 800) ?? "");
  const [query, setQuery] = useState("");
  const [before, setBefore] = useState<number | null>(null);
  const [editing, setEditing] = useState<Entry | null>(null);
  const [merging, setMerging] = useState<Entry | null>(null);
  const [content, setContent] = useState("");
  const [pendingConsent, setPendingConsent] = useState<boolean | null>(null);
  const results = useQuery({
    queryKey: ["chat-memories", path, query, before],
    queryFn: ({ signal }) => {
      if (query.trim()) {
        return api<{ items: Entry[]; next: number | null }>(path + "/search", {
          method: "POST",
          body: JSON.stringify({ q: query.trim(), before }),
          signal,
        });
      }
      const page = before === null ? path : path + "?before=" + before;
      return api<{ items: Entry[]; next: number | null }>(page, { signal });
    },
    enabled: !source,
    gcTime: 0,
  });
  const history = useQuery({
    queryKey: ["chat-memories", path, "history", editing?.id],
    queryFn: ({ signal }) =>
      api<{ history: Revision[] }>(path + "/" + editing?.id, { signal }),
    enabled: editing !== null,
    gcTime: 0,
  });
  const next = results.data?.next;
  const mutation = useMutation({
    mutationFn: ({ entry, status }: { entry?: Entry; status?: Decision }) =>
      entry
        ? api(path + "/" + entry.id, {
            method: "PATCH",
            body: JSON.stringify({
              version: entry.version,
              status,
              content: status === "deleted" ? null : content.trim(),
            }),
          })
        : api(path, {
            method: "POST",
            body: JSON.stringify({ turn_id: source?.id, quote: quote.trim() }),
          }),
    onSuccess: async (_, variables) => {
      await client.invalidateQueries({ queryKey: ["chat-memories"] });
      setEditing(null);
      if (!variables.entry) onCaptured();
    },
  });
  const consent = useMutation({
    mutationFn: (enabled: boolean) =>
      api(path + "/suggestions", {
        method: "PUT",
        body: JSON.stringify({ enabled }),
      }),
    onSuccess: () =>
      client.invalidateQueries({ queryKey: ["chat-conversation"] }),
    onSettled: () => setPendingConsent(null),
  });
  const statusText = (status: Entry["status"]) => {
    switch (status) {
      case "candidate":
        return t("候选", "Candidate");
      case "verified":
        return t("已验证", "Verified");
      case "expired":
        return t("已到期", "Expired");
      case "deleted":
        return t("已删除", "Deleted");
    }
  };
  const error = mutation.error instanceof ApiError ? mutation.error.body : null;
  const code =
    error && typeof error === "object" && "detail" in error
      ? error.detail
      : null;
  const errorText =
    code === "chat_memory_quote_mismatch"
      ? t("摘录必须来自这条消息。", "Copy an exact excerpt from this message.")
      : code === "chat_memory_conflict"
        ? t(
            "记忆已被修改。关闭编辑后重新打开该条记忆。",
            "This memory changed. Close the editor and reopen the record.",
          )
        : code === "chat_memory_removed"
          ? t(
              "这个摘录已有删除记录。",
              "A memory from this excerpt was already deleted.",
            )
          : t(
              "无法保存记忆，请检查内容和仓库权限。",
              "Could not save this memory. Check the content and repository access.",
            );

  function capture(event: FormEvent) {
    event.preventDefault();
    if (quote.trim()) mutation.mutate({});
  }

  return (
    <section className="chat-memory-panel" aria-labelledby="chat-memory-title">
      <header>
        <h3 id="chat-memory-title">
          {source
            ? t("保存记忆候选", "Capture a memory")
            : t("我的记忆", "My memories")}
        </h3>
        <button
          type="button"
          className="icon-button"
          aria-label={t("关闭记忆面板", "Close memories")}
          onClick={onClose}
          disabled={mutation.isPending}
        >
          <X size={16} />
        </button>
      </header>
      <p className="muted">
        {repository
          ? t(
              "已验证的记忆只会用于你在 {0} 中的新对话，直到到期。",
              "Verified memories can be used in your future chats for {0} until they expire.",
              [repository],
            )
          : t(
              "已验证的记忆只会用于你未选择仓库的新对话，直到到期。",
              "Verified memories can be used in your future chats without a repository until they expire.",
            )}
      </p>
      {source ? (
        <form onSubmit={capture}>
          <label>
            {t("消息摘录", "Message excerpt")}
            <textarea
              autoFocus
              rows={3}
              maxLength={800}
              required
              value={quote}
              onChange={(event) => setQuote(event.target.value)}
            />
          </label>
          <button
            className="button primary"
            disabled={mutation.isPending || !quote.trim()}
          >
            {t("保存候选", "Save candidate")}
          </button>
        </form>
      ) : merging ? (
        <ChatMemoryMerge
          path={path}
          retained={merging}
          statusText={statusText}
          onClose={() => setMerging(null)}
          onRefresh={async () =>
            client.invalidateQueries({ queryKey: ["chat-memories", path] })
          }
        />
      ) : (
        <>
          <label className="chat-memory-consent">
            <input
              type="checkbox"
              checked={pendingConsent ?? suggestionsEnabled}
              disabled={pendingConsent !== null}
              onChange={(event) => {
                const enabled = event.target.checked;
                setPendingConsent(enabled);
                consent.mutate(enabled);
              }}
            />
            {t(
              "为这段对话自动建议记忆",
              "Suggest memories automatically for this conversation",
            )}
          </label>
          <p className="muted">
            {t(
              "开启后，系统会在后台用摘要模型审查你自己的新消息。开启计费的实例可能产生 Chat Credits 用量。",
              "When enabled, the summary model reviews your own new messages in the background. This may use Chat Credits when billing is enabled.",
            )}
          </p>
          {consent.isError && (
            <p className="danger-text" role="alert">
              {t(
                "无法更新记忆建议设置。",
                "Could not update memory suggestions.",
              )}
            </p>
          )}
          {suggestionsEnabled && (
            <div className="chat-actions">
              <button
                type="button"
                className="button"
                disabled={results.isFetching}
                onClick={() => void results.refetch()}
              >
                {t("刷新建议", "Refresh suggestions")}
              </button>
            </div>
          )}
          <input
            type="search"
            aria-label={t("搜索记忆", "Search memories")}
            maxLength={200}
            placeholder={t(
              "搜索内容或来源会话",
              "Search content or source conversation",
            )}
            value={query}
            onChange={(event) => {
              setBefore(null);
              setQuery(event.target.value);
            }}
          />
          {results.isPending ? (
            <LoadingState />
          ) : results.isError ? (
            <ErrorState retry={() => void results.refetch()} />
          ) : results.data.items.length === 0 ? (
            <p className="muted">
              {query
                ? t("没有匹配的记忆。", "No matching memories.")
                : t(
                    "从一条已完成的对话消息保存记忆。",
                    "Save a memory from a completed chat message.",
                  )}
            </p>
          ) : (
            <ul className="chat-memory-records">
              {results.data.items.map((entry) => (
                <li key={entry.id}>
                  <div className="chat-memory-meta">
                    <strong>{statusText(entry.status)}</strong>
                    {entry.origin === "automatic" && (
                      <span>{t("自动建议", "Suggested")}</span>
                    )}
                    {entry.expires_at && (
                      <span>
                        {t("到期", "Expires")}{" "}
                        <Timestamp value={entry.expires_at} />
                      </span>
                    )}
                    <Link
                      to={
                        "/chat?" +
                        new URLSearchParams({
                          id: entry.source_conversation_id,
                        }) +
                        "#chat-turn-" +
                        entry.source_turn_id
                      }
                      onClick={onClose}
                    >
                      {entry.source_title}
                    </Link>
                  </div>
                  {editing?.id === entry.id ? (
                    <form
                      onSubmit={(event) => {
                        event.preventDefault();
                        mutation.mutate({ entry: editing, status: "verified" });
                      }}
                    >
                      <blockquote>{editing.evidence}</blockquote>
                      <label>
                        {t("记忆内容", "Memory content")}
                        <textarea
                          autoFocus
                          rows={3}
                          maxLength={2000}
                          required
                          value={content}
                          onChange={(event) => setContent(event.target.value)}
                        />
                      </label>
                      <div className="chat-actions">
                        <button
                          className="button primary"
                          disabled={mutation.isPending || !content.trim()}
                        >
                          {t("验证并使用", "Verify and use")}
                        </button>
                        <button
                          type="button"
                          className="button"
                          disabled={mutation.isPending || !content.trim()}
                          onClick={() =>
                            mutation.mutate({
                              entry: editing,
                              status: "candidate",
                            })
                          }
                        >
                          {t("保留为候选", "Save as candidate")}
                        </button>
                        <button
                          type="button"
                          className="button"
                          disabled={mutation.isPending}
                          onClick={() => setEditing(null)}
                        >
                          {t("取消", "Cancel")}
                        </button>
                      </div>
                      <details>
                        <summary>{t("版本历史", "Revision history")}</summary>
                        {history.isPending ? (
                          <LoadingState />
                        ) : history.isError ? (
                          <ErrorState retry={() => void history.refetch()} />
                        ) : (
                          <ul>
                            {history.data.history.map((item) => (
                              <li key={item.version}>
                                #{item.version} · {statusText(item.status)} ·{" "}
                                <Timestamp value={item.created_at} />
                                {item.replaced && (
                                  <p className="muted">
                                    {t(
                                      "已替代记忆 #{0} 的版本 {1}",
                                      "Replaced memory #{0}, version {1}",
                                      [item.replaced.id, item.replaced.version],
                                    )}
                                  </p>
                                )}
                              </li>
                            ))}
                          </ul>
                        )}
                      </details>
                    </form>
                  ) : (
                    <>
                      <p className="chat-memory-text">{entry.content}</p>
                      <div className="chat-actions">
                        <button
                          type="button"
                          className="button"
                          disabled={mutation.isPending}
                          onClick={() => {
                            mutation.reset();
                            setEditing(entry);
                            setContent(entry.content);
                          }}
                        >
                          {entry.status === "candidate"
                            ? t("审核候选", "Review candidate")
                            : t("编辑记忆", "Edit memory")}
                        </button>
                        {(entry.status === "candidate" ||
                          entry.status === "verified") && (
                          <button
                            type="button"
                            className="button"
                            disabled={mutation.isPending || editing !== null}
                            onClick={() => {
                              mutation.reset();
                              setMerging(entry);
                            }}
                          >
                            {t("合并冲突记忆", "Merge conflicting memories")}
                          </button>
                        )}
                        <button
                          type="button"
                          className="button danger-text"
                          disabled={mutation.isPending}
                          onClick={async () => {
                            if (
                              await confirm({
                                title: t("删除记忆？", "Delete memory?"),
                                description: t(
                                  "删除后，这条记忆将不再用于后续对话。",
                                  "This memory will be removed from future chats.",
                                ),
                                destructive: true,
                              })
                            )
                              mutation.mutate({ entry, status: "deleted" });
                          }}
                        >
                          {t("删除记忆", "Delete memory")}
                        </button>
                      </div>
                    </>
                  )}
                </li>
              ))}
            </ul>
          )}
          {(before !== null || next != null) && (
            <div className="chat-actions">
              {before !== null && (
                <button
                  type="button"
                  className="button"
                  onClick={() => setBefore(null)}
                >
                  {t("最新记忆", "Newest memories")}
                </button>
              )}
              {next != null && (
                <button
                  type="button"
                  className="button"
                  onClick={() => setBefore(next)}
                >
                  {t("更早记忆", "Older memories")}
                </button>
              )}
            </div>
          )}
        </>
      )}
      {mutation.isError && (
        <p className="danger-text" role="alert">
          {errorText}
        </p>
      )}
    </section>
  );
}
