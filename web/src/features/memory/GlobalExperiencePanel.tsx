import { useRef, useState } from "react";
import { Link, useSearchParams } from "react-router-dom";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { api, ApiError } from "../../api/client";
import { useLocale } from "../../app/locale";
import { useUnsavedChanges } from "../../components/common/useUnsavedChanges";
import {
  EmptyState,
  ErrorState,
  LoadingState,
  PageHeader,
  Timestamp,
} from "../../components/workflow/Workflow";
import { GlobalExperienceMerge } from "./GlobalExperienceMerge";

type Status = "candidate" | "verified" | "expired" | "revoked";
type Mode = "create" | "edit" | "publish" | "revoke";
export interface Experience {
  id: number;
  version: number;
  content: string;
  keywords: string[];
  origin: "manual" | "assisted";
  evidence: string;
  attested_by: number;
  attested_at: string;
  status: Status;
  confidence: "moderate" | "high" | null;
  expires_at: string | null;
}
interface Revision {
  version: number;
  status: Status;
  actor_user_id: number;
  confidence: Experience["confidence"];
  content: string;
  reason: string | null;
  created_at: string;
  merge?: { retained: boolean; other_id: number; other_version: number };
}
type Detail = Experience & { history: Revision[] };
const base = "/api/v1/console/memory/global";

function useLabels() {
  const { t } = useLocale();
  return {
    candidate: t("待核实", "Needs verification"),
    verified: t("已发布", "Published"),
    expired: t("已过期", "Expired"),
    revoked: t("已撤销", "Revoked"),
    moderate: t("有依据", "Supported"),
    high: t("依据充分", "Well supported"),
  };
}

export function GlobalExperiencePanel() {
  const { t } = useLocale();
  const labels = useLabels();
  const [params, setParams] = useSearchParams();
  const selection = params.get("entry");
  const [query, setQuery] = useState("");
  const [status, setStatus] = useState("all");
  const [before, setBefore] = useState<number | null>(null);
  const adding = params.get("action") === "new";
  const entries = useQuery({
    queryKey: ["global-experience", query, status, before],
    queryFn: ({ signal }) =>
      api<{ items: Experience[]; next: number | null }>(base + "/search", {
        method: "POST",
        body: JSON.stringify({ q: query, status, before }),
        signal,
      }),
  });
  const next = entries.data?.next;
  const select = (id: number) => {
    setParams({ scope: "global", entry: String(id) });
  };
  return (
    <div>
      <PageHeader
        title={t("全局经验", "Global experience")}
        description={t(
          "发布可跨项目复用的通用做法。相关经验会在 PR 审查、Issue 分析、对话、Agent 任务和仓库扫描时用作参考。",
          "Publish general engineering practices for relevant pull request reviews, issue analysis, chats, Agent tasks and repository scans.",
        )}
        actions={
          <div className="memory-actions">
            <Link className="button" to="/memory">
              {t("仓库记忆", "Repository memory")}
            </Link>
            <button
              type="button"
              className="button primary"
              disabled={adding}
              onClick={() => setParams({ scope: "global", action: "new" })}
            >
              {t("录入经验", "Add experience")}
            </button>
          </div>
        }
      />
      <div className="memory-layout">
        <aside>
          <label>
            {t("搜索全局经验", "Search global experience")}
            <input
              type="search"
              maxLength={200}
              value={query}
              onChange={(event) => {
                setBefore(null);
                setQuery(event.target.value);
              }}
            />
          </label>
          <label>
            {t("状态", "Status")}
            <select
              value={status}
              onChange={(event) => {
                setBefore(null);
                setStatus(event.target.value);
              }}
            >
              <option value="all">{t("全部状态", "All statuses")}</option>
              {(["candidate", "verified", "expired", "revoked"] as const).map(
                (value) => (
                  <option key={value} value={value}>
                    {labels[value]}
                  </option>
                ),
              )}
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
                  {t("没有匹配的经验。", "No matching experience.")}
                </p>
              )}
              <nav aria-label={t("全局经验条目", "Global experience entries")}>
                {entries.data.items.map((entry) => (
                  <button
                    key={entry.id}
                    type="button"
                    aria-current={selection === String(entry.id)}
                    className={selection === String(entry.id) ? "active" : ""}
                    onClick={() => select(entry.id)}
                  >
                    <span className="memory-item-text">{entry.content}</span>
                    <small>{labels[entry.status]}</small>
                  </button>
                ))}
              </nav>
              {(before !== null || next != null) && (
                <div className="memory-actions">
                  {before !== null && (
                    <button
                      type="button"
                      className="button"
                      onClick={() => setBefore(null)}
                    >
                      {t("最新条目", "Newest entries")}
                    </button>
                  )}
                  {next != null && (
                    <button
                      type="button"
                      className="button"
                      onClick={() => setBefore(next)}
                    >
                      {t("更早条目", "Older entries")}
                    </button>
                  )}
                </div>
              )}
            </>
          )}
        </aside>
        <section>
          {adding ? (
            <ExperienceForm
              mode="create"
              onCancel={() => setParams({ scope: "global" })}
              onSaved={select}
            />
          ) : selection ? (
            <ExperienceDetail key={selection} id={selection} />
          ) : (
            <EmptyState
              title={t("选择经验条目", "Select an experience entry")}
            />
          )}
        </section>
      </div>
    </div>
  );
}

function ExperienceDetail({ id }: { id: string }) {
  const query = useQuery({
    queryKey: ["global-experience", "detail", id],
    queryFn: ({ signal }) =>
      api<Detail>(base + "/entries/" + encodeURIComponent(id), { signal }),
  });
  if (query.isPending) return <LoadingState />;
  if (query.isError) return <ErrorState retry={() => void query.refetch()} />;
  return <ExperienceReview experience={query.data} />;
}

function ExperienceReview({ experience }: { experience: Detail }) {
  const { t } = useLocale();
  const labels = useLabels();
  const [mode, setMode] = useState<Mode | "merge" | null>(null);
  if (mode === "merge") {
    return (
      <GlobalExperienceMerge
        base={base}
        experience={experience}
        labels={labels}
        onClose={() => setMode(null)}
      />
    );
  }
  return (
    <div className="memory-editor">
      <p>
        <strong>{labels[experience.status]}</strong>
        {" · "}
        {experience.keywords.join(", ")}
      </p>
      <p className="memory-evidence">{experience.content}</p>
      <div>
        <h3>{t("授权来源", "Attested source")}</h3>
        <blockquote className="memory-evidence">
          {experience.evidence}
        </blockquote>
        <p className="muted">
          {experience.origin === "assisted"
            ? t("模型辅助草案", "Model-assisted draft")
            : t("管理员录入", "Administrator note")}
          {" · "}
          {t("用户 {0}", "User {0}", [experience.attested_by])}
          {" · "}
          <Timestamp value={experience.attested_at} />
        </p>
      </div>
      {experience.confidence && (
        <p>
          {t("依据", "Confidence")}: {labels[experience.confidence]}
          {experience.expires_at && (
            <>
              {" · "}
              {t("到期", "Expires")} <Timestamp value={experience.expires_at} />
            </>
          )}
        </p>
      )}
      {mode ? (
        <ExperienceForm
          mode={mode}
          experience={experience}
          onCancel={() => setMode(null)}
          onSaved={() => setMode(null)}
        />
      ) : (
        <div className="memory-actions">
          <button
            type="button"
            className="button"
            onClick={() => setMode("edit")}
          >
            {t("修改草案", "Edit note")}
          </button>
          <button
            type="button"
            className="button primary"
            onClick={() => setMode("publish")}
          >
            {t("核实并发布", "Verify and publish")}
          </button>
          {experience.status !== "revoked" && (
            <>
              <button
                type="button"
                className="button"
                onClick={() => setMode("merge")}
              >
                {t("合并冲突经验", "Merge conflicting experience")}
              </button>
              <button
                type="button"
                className="button danger-text"
                onClick={() => setMode("revoke")}
              >
                {t("撤销经验", "Revoke experience")}
              </button>
            </>
          )}
        </div>
      )}
      <details className="memory-history">
        <summary>{t("版本历史", "Revision history")}</summary>
        <ol>
          {experience.history.map((revision) => (
            <li key={revision.version}>
              <strong>
                #{revision.version} · {labels[revision.status]}
              </strong>
              {" · "}
              {t("用户 {0}", "User {0}", [revision.actor_user_id])}
              {" · "}
              <Timestamp value={revision.created_at} />
              {revision.confidence && (
                <>
                  {" · "}
                  {labels[revision.confidence]}
                </>
              )}
              <p>{revision.content}</p>
              {revision.reason && <p className="muted">{revision.reason}</p>}
              {revision.merge && (
                <p>
                  {revision.merge.retained
                    ? t("已撤销的冲突条目", "Revoked conflicting entry")
                    : t("保留条目", "Retained entry")}{" "}
                  ·{" "}
                  <Link to={`?scope=global&entry=${revision.merge.other_id}`}>
                    {t("经验 #{0}，版本 {1}", "Experience #{0}, version {1}", [
                      revision.merge.other_id,
                      revision.merge.other_version,
                    ])}
                  </Link>
                </p>
              )}
            </li>
          ))}
        </ol>
      </details>
    </div>
  );
}

function ExperienceForm({
  mode,
  experience,
  onCancel,
  onSaved,
}: {
  mode: Mode;
  experience?: Experience;
  onCancel: () => void;
  onSaved: (id: number) => void;
}) {
  const { t } = useLocale();
  const labels = useLabels();
  const client = useQueryClient();
  const [snapshot] = useState(experience);
  const initialContent = snapshot?.content ?? "";
  const initialKeywords = snapshot?.keywords.join(", ") ?? "";
  const [content, setContent] = useState(initialContent);
  const [keywords, setKeywords] = useState(initialKeywords);
  const [attested, setAttested] = useState(false);
  const [assisted, setAssisted] = useState(false);
  const [confidence, setConfidence] = useState("");
  const [reason, setReason] = useState("");
  const [days, setDays] = useState("180");
  const bypass = useRef(false);
  useUnsavedChanges(
    content !== initialContent ||
      keywords !== initialKeywords ||
      !!reason ||
      attested ||
      assisted ||
      !!confidence ||
      days !== "180",
    bypass,
  );
  const words = keywords
    .split(/[,，]/)
    .map((item) => item.trim())
    .filter(Boolean);
  const mutation = useMutation({
    mutationFn: () =>
      mode === "create"
        ? api<{ id: number }>(base + "/entries", {
            method: "POST",
            body: JSON.stringify({
              source: content.trim(),
              keywords: words,
              assisted,
              attested,
            }),
          })
        : api<{ id: number }>(base + "/entries/" + snapshot?.id, {
            method: "PATCH",
            body: JSON.stringify({
              version: snapshot?.version,
              decision: mode,
              ...(mode === "edit"
                ? { content: content.trim(), keywords: words }
                : { reason: reason.trim() }),
              ...(mode === "publish"
                ? { confirmed: attested, confidence, days: Number(days) }
                : {}),
            }),
          }),
    onSuccess: async ({ id }) => {
      bypass.current = true;
      await client.invalidateQueries({ queryKey: ["global-experience"] });
      onSaved(id);
    },
  });
  const error = mutation.error instanceof ApiError ? mutation.error.body : null;
  const code =
    error && typeof error === "object" && "detail" in error
      ? error.detail
      : null;
  const editingText = mode === "create" || mode === "edit";
  const allowed = editingText
    ? !!content.trim() &&
      words.length > 0 &&
      words.length <= 8 &&
      (mode !== "create" || attested)
    : !!reason.trim() &&
      (mode !== "publish" ||
        (attested && confidence && Number(days) >= 1 && Number(days) <= 365));
  const title = {
    create: t("录入通用经验", "Add general experience"),
    edit: t("修改草案", "Edit note"),
    publish: t("核实并发布", "Verify and publish"),
    revoke: t("撤销经验", "Revoke experience"),
  }[mode];
  return (
    <form
      className="memory-editor"
      onSubmit={(event) => {
        event.preventDefault();
        if (allowed) mutation.mutate();
      }}
    >
      <h3>{title}</h3>
      {editingText ? (
        <>
          {mode === "edit" && (
            <p className="muted">
              {t(
                "修改后的条目会回到待核实状态。",
                "Edited entries return to verification before publication.",
              )}
            </p>
          )}
          <label className="memory-field">
            {t("通用经验文本", "General experience text")}
            <textarea
              rows={5}
              value={content}
              maxLength={2000}
              required
              onChange={(event) => setContent(event.target.value)}
            />
          </label>
          <label className="memory-field">
            {t(
              "检索关键词（以逗号分隔）",
              "Retrieval keywords (comma separated)",
            )}
            <input
              value={keywords}
              maxLength={328}
              required
              onChange={(event) => setKeywords(event.target.value)}
            />
          </label>
          {mode === "create" && (
            <>
              <label>
                <input
                  type="checkbox"
                  checked={attested}
                  onChange={(event) => setAttested(event.target.checked)}
                />{" "}
                {t(
                  "我确认原文为可跨项目分享的通用文本。",
                  "I confirm this source is general text authorized for sharing across projects.",
                )}
              </label>
              <label>
                <input
                  type="checkbox"
                  checked={assisted}
                  onChange={(event) => setAssisted(event.target.checked)}
                />{" "}
                {t(
                  "使用摘要模型起草候选",
                  "Draft a candidate with the summary model",
                )}
              </label>
            </>
          )}
        </>
      ) : (
        <>
          <label className="memory-field">
            {t("审计理由", "Audit reason")}
            <textarea
              required
              rows={3}
              value={reason}
              maxLength={400}
              onChange={(event) => setReason(event.target.value)}
            />
          </label>
          {mode === "publish" && (
            <>
              <label className="memory-field">
                {t("证据置信度", "Evidence confidence")}
                <select
                  required
                  value={confidence}
                  onChange={(event) => setConfidence(event.target.value)}
                >
                  <option value="">
                    {t("选择置信度", "Choose confidence")}
                  </option>
                  <option value="moderate">{labels.moderate}</option>
                  <option value="high">{labels.high}</option>
                </select>
              </label>
              <label className="memory-field">
                {t("发布有效天数", "Publication days")}
                <input
                  type="number"
                  required
                  min={1}
                  max={365}
                  value={days}
                  onChange={(event) => setDays(event.target.value)}
                />
              </label>
              <label>
                <input
                  type="checkbox"
                  checked={attested}
                  onChange={(event) => setAttested(event.target.checked)}
                />{" "}
                {t(
                  "我已核对证据，并确认当前版本可跨项目发布。",
                  "I reviewed the evidence and confirm that this version can be shared across projects.",
                )}
              </label>
            </>
          )}
        </>
      )}
      {mutation.isError && (
        <p className="danger-text" role="alert">
          {code === "global_memory_private_source"
            ? t(
                "请使用通用描述，去掉凭据、仓库标识、链接或日志。",
                "Use general prose and remove credentials, repository identifiers, links, or logs.",
              )
            : code === "global_memory_conflict"
              ? t(
                  "条目已变化。退出编辑并重新打开。",
                  "This entry changed. Close the editor and reopen it.",
                )
              : code === "global_memory_duplicate"
                ? t("相同内容已存在。", "This content already exists.")
                : code === "global_memory_invalid_keywords"
                  ? t(
                      "请选择 1 至 8 个简短关键词。",
                      "Choose one to eight short keywords.",
                    )
                  : t(
                      "未能保存经验。请检查输入并重试。",
                      "The experience could not be saved. Check the input and try again.",
                    )}
        </p>
      )}
      <div className="memory-actions">
        <button
          className="button primary"
          disabled={!allowed || mutation.isPending}
        >
          {mode === "create" || mode === "edit"
            ? t("保存候选", "Save candidate")
            : title}
        </button>
        <button
          type="button"
          className="button"
          disabled={mutation.isPending}
          onClick={onCancel}
        >
          {t("取消", "Cancel")}
        </button>
      </div>
    </form>
  );
}
