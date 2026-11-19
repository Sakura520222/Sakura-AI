import { useRef, useState } from "react";
import {
  useInfiniteQuery,
  useMutation,
  useQueryClient,
} from "@tanstack/react-query";
import { api, ApiError } from "../../api/client";
import { useLocale } from "../../app/locale";
import { useUnsavedChanges } from "../../components/common/useUnsavedChanges";
import { useConfirm } from "../../components/ui/ConfirmProvider";
import {
  ErrorState,
  LoadingState,
  Timestamp,
} from "../../components/workflow/Workflow";
import type { Experience } from "./GlobalExperiencePanel";

type Labels = Record<Experience["status"], string>;

function Preview({
  title,
  entry,
  labels,
}: {
  title: string;
  entry: Experience;
  labels: Labels;
}) {
  const { t } = useLocale();
  return (
    <section className="memory-merge-preview">
      <h3>{title}</h3>
      <p className="muted">
        {labels[entry.status]} · {t("版本 {0}", "Version {0}", [entry.version])}
        {entry.expires_at && (
          <>
            {" "}
            · {t("到期", "Expires")} <Timestamp value={entry.expires_at} />
          </>
        )}
      </p>
      <p className="memory-evidence">{entry.content}</p>
      <p className="muted">{entry.keywords.join(", ")}</p>
      <details>
        <summary>{t("授权来源", "Attested source")}</summary>
        <blockquote className="memory-evidence">{entry.evidence}</blockquote>
      </details>
    </section>
  );
}

export function GlobalExperienceMerge({
  base,
  experience,
  labels,
  onClose,
}: {
  base: string;
  experience: Experience;
  labels: Labels;
  onClose: () => void;
}) {
  const { t } = useLocale();
  const confirm = useConfirm();
  const client = useQueryClient();
  const [retained] = useState(experience);
  const [retired, selectRetired] = useState<Experience | null>(null);
  const [query, setQuery] = useState("");
  const [reason, setReason] = useState("");
  const bypass = useRef(false);
  useUnsavedChanges(!!retired || !!reason.trim(), bypass);
  const stale = retained.version !== experience.version;
  const candidates = useInfiniteQuery({
    queryKey: ["global-experience", "merge-choices", query],
    queryFn: ({ pageParam, signal }) =>
      api<{ items: Experience[]; next: number | null }>(base + "/search", {
        method: "POST",
        signal,
        body: JSON.stringify({ q: query.trim(), before: pageParam }),
      }),
    initialPageParam: null as number | null,
    getNextPageParam: (page) => page.next ?? undefined,
    enabled: !stale && !retired,
    gcTime: 0,
  });
  const refresh = () =>
    client.invalidateQueries({ queryKey: ["global-experience"] });
  const merge = useMutation({
    mutationFn: (entry: Experience) =>
      api(`${base}/entries/${retained.id}/merge`, {
        method: "POST",
        body: JSON.stringify({
          retained_version: retained.version,
          retired_id: entry.id,
          retired_version: entry.version,
          reason: reason.trim(),
          confirmed: true,
        }),
      }),
    onSuccess: async () => {
      bypass.current = true;
      await refresh();
      onClose();
    },
  });
  const conflict =
    stale ||
    (merge.error instanceof ApiError &&
      [404, 409].includes(merge.error.status));
  const choices =
    candidates.data?.pages
      .flatMap((page) => page.items)
      .filter((item) => item.id !== retained.id && item.status !== "revoked") ??
    [];
  return (
    <section aria-labelledby="global-experience-merge-title">
      <h2 id="global-experience-merge-title">
        {t("合并冲突经验", "Merge conflicting experience")}
      </h2>
      <p className="muted">
        {t(
          "保留所选经验的正文、发布状态与到期时间。撤销另一条经验，并在双方版本历史中记录本次决定。",
          "Keep this entry's text, publication status and expiry. Revoke the other entry and record the decision in both histories.",
        )}
      </p>
      <div className="memory-merge-previews">
        <Preview
          entry={retained}
          labels={labels}
          title={t("保留条目", "Retained entry")}
        />
        {retired && (
          <Preview
            entry={retired}
            labels={labels}
            title={t("将撤销的经验", "Experience to revoke")}
          />
        )}
      </div>
      {conflict ? (
        <div role="alert">
          <p>
            {t(
              "经验已变更或不再符合合并条件。请刷新后重新比对。",
              "An experience changed or cannot be merged. Reload and compare again.",
            )}
          </p>
          <button
            type="button"
            className="button"
            onClick={async () => {
              await refresh();
              onClose();
            }}
          >
            {t("加载最新版本", "Load latest version")}
          </button>
        </div>
      ) : retired ? (
        <form
          onSubmit={async (event) => {
            event.preventDefault();
            if (
              await confirm({
                title: t(
                  "保留此经验并撤销另一条？",
                  "Keep this experience and revoke the other?",
                ),
                description: t(
                  "后续任务将停止检索被撤销的条目。",
                  "Future tasks will stop retrieving the revoked entry.",
                ),
                destructive: true,
              })
            )
              merge.mutate(retired);
          }}
        >
          <label className="memory-field">
            {t("合并理由", "Merge reason")}
            <textarea
              required
              rows={3}
              maxLength={400}
              value={reason}
              disabled={merge.isPending}
              onChange={(event) => setReason(event.target.value)}
            />
          </label>
          {merge.isError && (
            <p role="alert" className="danger-text">
              {t(
                "无法合并经验。请检查理由是否只包含可共享信息。",
                "Could not merge experience. Check that the reason contains only shareable information.",
              )}
            </p>
          )}
          <div className="memory-actions">
            <button
              type="submit"
              className="button primary"
              disabled={merge.isPending || !reason.trim()}
            >
              {t("确认合并", "Merge entries")}
            </button>
            <button
              type="button"
              className="button"
              disabled={merge.isPending}
              onClick={() => {
                merge.reset();
                selectRetired(null);
              }}
            >
              {t("选择其他条目", "Choose another entry")}
            </button>
          </div>
        </form>
      ) : (
        <>
          <label className="memory-field">
            {t("查找要撤销的经验", "Find the experience to revoke")}
            <input
              type="search"
              value={query}
              maxLength={200}
              onChange={(event) => setQuery(event.target.value)}
            />
          </label>
          {candidates.isPending ? (
            <LoadingState />
          ) : candidates.isError ? (
            <ErrorState retry={() => void candidates.refetch()} />
          ) : (
            <>
              {!choices.length && (
                <p className="muted">
                  {t("没有匹配的经验。", "No matching experience.")}
                </p>
              )}
              <nav
                className="memory-merge-choices"
                aria-label={t("可合并条目", "Merge candidates")}
              >
                {choices.map((item) => (
                  <button
                    type="button"
                    key={item.id}
                    onClick={() => selectRetired(item)}
                  >
                    <span className="memory-item-text">{item.content}</span>
                    <small>
                      {labels[item.status]} · {item.keywords.join(", ")}
                    </small>
                  </button>
                ))}
              </nav>
              {candidates.hasNextPage && (
                <button
                  type="button"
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
