import {
  useEffect,
  useEffectEvent,
  useRef,
  useState,
  type FormEvent,
  type KeyboardEvent,
} from "react";
import { Link, useLocation, useSearchParams } from "react-router-dom";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import {
  ChevronDown,
  GitBranch,
  History as HistoryIcon,
  ImagePlus,
  Plus,
  Send,
  Square,
} from "lucide-react";
import { api, apiResponse, ApiError } from "../../api/client";
import type { components } from "../../api/generated";
import { useLocale } from "../../app/locale";
import { useConfirm } from "../../components/ui/ConfirmProvider";
import {
  ErrorState,
  LoadingState,
  Markdown,
  PageHeader,
  Timestamp,
  safeExternalUrl,
} from "../../components/workflow/Workflow";
import { useApprovalReasons } from "../../components/workflow/approvalReason";
import { ChatMemoryPanel } from "./ChatMemoryPanel";
import { ChatMcpPanel } from "./ChatMcpPanel";
import {
  ChatFollowups,
  type ChatFollowup,
  type FollowupDelivery,
} from "./ChatFollowups";
import {
  ApprovalControl,
  ApprovalHelp,
  ModelControl,
  ModelControls,
  resolveComposerSelection,
  type ApprovalMode,
  type ChatOptions,
  type ComposerSelection,
} from "./ComposerControls";
import "./chat.css";

const base = "/api/v1/chat";
const pathFor = (id: string) =>
  `${base}/conversations/${encodeURIComponent(id)}`;

type Conversation = Omit<
  components["schemas"]["ChatConversationDetailResponse"],
  | "mcp_reads_granted"
  | "running_runtime"
  | "running_model_option_id"
  | "active_pi_approval"
  | "turns"
  | "actions"
  | "next"
>;
type ActivePiApproval = components["schemas"]["ActivePiApproval"];
type ChatRuntime = NonNullable<
  components["schemas"]["ChatConversationDetailResponse"]["running_runtime"]
>;
type NativeChoice = {
  runtime: Exclude<ChatRuntime, "pi">;
  model?: string;
};
interface ToolEvent {
  name: string;
  status: string;
  action_id?: string;
}
interface Turn {
  id: string;
  message: string;
  answer: string;
  status: string;
  error: string | null;
  has_image: boolean;
  created_at: string;
  tool_events: ToolEvent[];
  guidance?: string[];
  runtime?: ChatRuntime;
  runtime_version?: string;
}
interface Action {
  id: string;
  turn_id: string;
  name: string;
  repository: string;
  arguments: Record<string, unknown>;
  status: string;
  result: {
    url?: string;
    error?: string;
    task_id?: number;
    approval_reason?: string;
  } | null;
}
interface History extends Omit<
  components["schemas"]["ChatConversationDetailResponse"],
  "turns" | "actions"
> {
  turns: Turn[];
  actions: Action[];
}
interface ImageAttachment {
  name: string;
  data: string;
  mimeType: string;
}
interface Draft {
  message: string;
  image?: ImageAttachment;
}
interface LiveTurn {
  conversation: string;
  runtime: ChatRuntime;
  turnId?: string;
  approvalMode?: ApprovalMode;
  modelOptionId?: string;
  message: string;
  answer: string;
  tools: ToolEvent[];
  admitted: boolean;
  guidance: { id: string; message: string }[];
}
type StreamEvent =
  | {
      type: "admitted";
      turn_id: string;
      replayed: boolean;
      approval_mode?: ApprovalMode;
      model_option_id?: string;
    }
  | { type: "text"; text: string; replace?: boolean }
  | ({ type: "tool" } & ToolEvent)
  | { type: "steering"; id: string; message: string }
  | { type: "done"; status: string; error: string | null }
  | { type: "heartbeat" };

function chatErrorCode(reason: unknown) {
  const body = reason instanceof ApiError ? reason.body : null;
  return body && typeof body === "object" && "detail" in body
    ? body.detail
    : reason;
}

function useErrorText() {
  const { t } = useLocale();
  return (reason: unknown) => {
    switch (chatErrorCode(reason)) {
      case "chat_invalid_image":
        return t(
          "请选择有效的 PNG、JPEG 或 WebP 图片（768 KB 以内）。",
          "Choose a valid PNG, JPEG, or WebP image under 768 KB.",
        );
      case "chat_vision_unavailable":
        return t(
          "当前模型链无法处理图片。",
          "The current model route cannot process images.",
        );
      case "chat_turn_in_progress":
        return t(
          "此会话有一条正在生成的回复。",
          "This conversation already has a reply in progress.",
        );
      case "chat_conversation_archived":
        return t(
          "请取消归档后继续对话。",
          "Unarchive this conversation to continue.",
        );
      case "chat_followup_delivered":
        return t(
          "这条消息已经送达。",
          "This message has already been delivered.",
        );
      case "chat_runtime_unavailable":
        return t(
          "对话运行时当前不可用。",
          "The chat runtime is currently unavailable.",
        );
      case "chat_codex_read_only_unavailable":
        return t(
          "此仓库的 Codex 只读查询暂不可用。",
          "Codex read-only is unavailable for this repository.",
        );
      case "chat_opencode_unavailable":
        return t(
          "OpenCode 暂不可用。请检查管理员启用的版本和主模型。",
          "OpenCode is unavailable. Check the version and main model enabled by an administrator.",
        );
      case "chat_opencode_text_required":
        return t(
          "OpenCode 支持发送文本和排队。",
          "OpenCode supports text messages and queued replies.",
        );
      case "chat_opencode_message_too_long":
        return t(
          "这条消息超出 OpenCode 的文本长度限制。请分段发送。",
          "This message exceeds the OpenCode text limit. Send it in smaller parts.",
        );
      case "chat_claude_unavailable":
        return t(
          "Claude Code 暂不可用。请检查管理员启用的版本和主模型。",
          "Claude Code is unavailable. Check the version and main model enabled by an administrator.",
        );
      case "chat_claude_text_required":
        return t(
          "Claude Code 支持发送文本和排队。",
          "Claude Code supports text messages and queued replies.",
        );
      case "chat_claude_message_too_long":
        return t(
          "这条消息超出 Claude Code 的文本长度限制。请分段发送。",
          "This message exceeds the Claude Code text limit. Send it in smaller parts.",
        );
      case "chat_request_conflict":
        return t(
          "本次提交与已登记的请求冲突。请重新编辑消息后发送。",
          "This submission conflicts with an existing request. Edit the message and try again.",
        );
      case "chat_model_unavailable":
        return t(
          "请先在设置中配置可用的主模型。",
          "Configure a usable main model in Settings to start chatting.",
        );
      case "chat_model_option_unavailable":
        return t(
          "所选模型已不可用。请选择其他模型。",
          "The selected model is unavailable. Choose another model.",
        );
      case "chat_reasoning_effort_unavailable":
        return t(
          "请选择此模型支持的推理强度。",
          "Choose a reasoning effort supported by this model.",
        );
      case "chat_approval_mode_unavailable":
        return t(
          "请选择当前运行时支持的审批方式。",
          "Choose an approval mode supported by the current runtime.",
        );
      case "chat_action_review_unavailable":
        return t(
          "AI 审核暂时无法完成。请重新发起操作。",
          "AI review could not be completed. Submit the action again to retry.",
        );
      case "chat_action_review_interrupted":
        return t(
          "审批模式或会话状态已变化。请重新发起操作。",
          "The approval mode or conversation state changed. Submit the action again.",
        );
      case "chat_repository_denied":
        return t(
          "当前 GitHub 账号没有该仓库的权限。",
          "Your GitHub account cannot access this repository.",
        );
      case "chat_github_app_required":
        return t(
          "请先将 GitHub App 安装到此仓库。",
          "Install the GitHub App on this repository first.",
        );
      case "chat_commit_user_access_required":
        return t(
          "请在 GitHub 访问页面重新授权当前账号，然后确认提交。",
          "Authorize your current account on the GitHub access page, then approve the commit.",
        );
      case "chat_commit_default_branch":
        return t("请选择非默认分支。", "Choose a non-default branch.");
      case "chat_head_changed":
        return t(
          "GitHub 分支已变化。请基于最新提交重新生成提案。",
          "The GitHub branch changed. Generate a new proposal from its latest commit.",
        );
      case "chat_commit_rejected":
        return t(
          "GitHub 拒绝提交。请检查分支规则和当前账号的写入权限。",
          "GitHub rejected the commit. Check branch rules and current write access.",
        );
      case "chat_commit_path_type":
      case "chat_commit_path_missing":
      case "chat_commit_tree_unavailable":
        return t(
          "无法在该提交上验证所选文件。请检查分支上的路径。",
          "The proposed files could not be verified at that commit. Check their paths on the branch.",
        );
      case "chat_github_unavailable":
        return t(
          "暂时无法读取 GitHub 仓库，请稍后重试。",
          "GitHub is temporarily unavailable. Try again shortly.",
        );
      case "chat_interrupted":
        return t("回复已中断。", "The reply was interrupted.");
      case "chat_response_idle_timeout":
        return t(
          "模型在空闲超时内未发送响应数据。",
          "The model stopped sending data for longer than the response idle timeout.",
        );
      case "chat_incomplete":
        return t(
          "回复达到本轮运行上限。",
          "The reply reached its execution limit.",
        );
      case "chat_action_outcome_unknown":
        return t(
          "GitHub 返回结果不明。请先核实仓库状态。",
          "GitHub did not confirm the result. Check the repository before trying again.",
        );
      default:
        return t(
          "操作失败，请稍后重试。",
          "The operation failed. Try again shortly.",
        );
    }
  };
}

async function readReply(
  response: Response,
  onEvent: (event: StreamEvent) => void,
) {
  if (!response.body) throw new Error("Missing response stream");
  const reader = response.body.pipeThrough(new TextDecoderStream()).getReader();
  let buffer = "";
  let finished = false;
  try {
    for (;;) {
      const chunk = await reader.read();
      if (chunk.done) break;
      buffer += chunk.value;
      let end = buffer.indexOf("\n\n");
      while (end !== -1) {
        const block = buffer.slice(0, end);
        buffer = buffer.slice(end + 2);
        if (block.startsWith("data: ")) {
          const event = JSON.parse(block.slice(6)) as StreamEvent;
          if (
            event.type === "done" ||
            (event.type === "admitted" && event.replayed)
          )
            finished = true;
          onEvent(event);
        }
        end = buffer.indexOf("\n\n");
      }
    }
    if (!finished) throw new Error("Incomplete response stream");
  } finally {
    await reader.cancel().catch(() => undefined);
    reader.releaseLock();
  }
}

function readAttachment(file: File): Promise<ImageAttachment> {
  if (
    file.size > 768 * 1024 ||
    !["image/png", "image/jpeg", "image/webp"].includes(file.type)
  ) {
    return Promise.reject("chat_invalid_image");
  }
  return new Promise((resolve, reject) => {
    const reader = new FileReader();
    reader.onerror = reject;
    reader.onload = () =>
      resolve({
        name: file.name,
        data: String(reader.result).split(",", 2)[1],
        mimeType: file.type,
      });
    reader.readAsDataURL(file);
  });
}

export default function ChatPage() {
  const { t } = useLocale();
  const errorText = useErrorText();
  const confirm = useConfirm();
  const client = useQueryClient();
  const [params, setParams] = useSearchParams();
  const { hash } = useLocation();
  const selected = params.get("id") || "";
  const [query, setQuery] = useState("");
  const [archived, setArchived] = useState(false);
  const [listOffset, setListOffset] = useState(0);
  const [turnOffset, setTurnOffset] = useState(0);
  const [repository, setRepository] = useState("");
  const [drafts, setDrafts] = useState<Record<string, Draft>>({});
  const [choices, setChoices] = useState<Record<string, ComposerSelection>>({});
  const [nativeChoices, setNativeChoices] = useState<
    Record<string, NativeChoice>
  >({});
  const [historyOpen, setHistoryOpen] = useState(false);
  const [delivery, setDelivery] = useState<FollowupDelivery>("steer");
  const [sendingFollowup, setSendingFollowup] = useState(false);
  const [blockedQueue, setBlockedQueue] = useState<string | null>(null);
  const [editing, setEditing] = useState<string | null>(null);
  const [memoryPanel, setMemoryPanel] = useState<{
    conversation: string;
    source?: Pick<Turn, "id" | "message">;
  } | null>(null);
  const [mcpPanel, setMcpPanel] = useState<string | null>(null);
  const [notice, setNotice] = useState<unknown>(null);
  const [live, setLive] = useState<LiveTurn | null>(null);
  const controller = useRef<AbortController | null>(null);
  const intent = useRef<{ key: string; id: string } | null>(null);
  const followupIntent = useRef<{ key: string; id: string } | null>(null);
  const followupInFlight = useRef(false);
  const queueRetryAfter = useRef(0);
  const composing = useRef(false);
  const transcript = useRef<HTMLDivElement | null>(null);
  const mobileHistoryButton = useRef<HTMLButtonElement | null>(null);
  const follow = useRef(true);
  const draft = drafts[selected] ?? { message: "" };
  const capabilities = useQuery({
    queryKey: ["chat-capabilities"],
    queryFn: ({ signal }) =>
      api<{
        runtime_available: boolean;
        model_available: boolean;
        image_input: boolean;
      }>(`${base}/capabilities`, { signal }),
  });
  const options = useQuery({
    queryKey: ["chat-options"],
    queryFn: ({ signal }) => api<ChatOptions>(`${base}/options`, { signal }),
    retry: false,
  });
  const choice = resolveComposerSelection(
    options.data,
    choices[selected] ?? {},
  );
  const limitedApproval = options.data?.approval_modes.some(
    (mode) => !mode.available && mode.id !== "ask",
  );
  const list = useQuery({
    queryKey: ["chat-list", query, archived, listOffset],
    queryFn: ({ signal }) =>
      api<{ items: Conversation[]; next: number | null }>(
        `${base}/conversations?${new URLSearchParams({ q: query, archived: String(archived), offset: String(listOffset) })}`,
        { signal },
      ),
  });
  const detail = useQuery({
    queryKey: ["chat-conversation", selected, turnOffset, query],
    queryFn: ({ signal }) =>
      api<History>(
        `${pathFor(selected)}?${new URLSearchParams({ offset: String(turnOffset), q: query })}`,
        { signal },
      ),
    enabled: !!selected,
    refetchInterval: (entry) =>
      entry.state.data?.running && !live ? 3000 : false,
  });
  const active = detail.data;
  const running = !!live || !!active?.running;
  const nativeChoice = nativeChoices[selected];
  const runningRuntime = live?.runtime ?? active?.running_runtime;
  const piApproval = live
    ? live.conversation === selected && live.turnId && live.approvalMode
      ? { turn_id: live.turnId, approval_mode: live.approvalMode }
      : undefined
    : active?.active_pi_approval;
  const approvalMode =
    piApproval?.approval_mode ?? choice.overrides.approval_mode;
  const codexRunning = running && runningRuntime === "codex_read_only";
  const runtime = running ? runningRuntime ?? "pi" : nativeChoice?.runtime ?? "pi";
  const codexSelected = runtime === "codex_read_only";
  const opencodeSelected = runtime === "opencode";
  const claudeSelected = runtime === "claude_code";
  const managedTextSelected = opencodeSelected || claudeSelected;
  const managedTextBackend = claudeSelected ? "claude_code" : "opencode";
  const nativeSelected = runtime !== "pi";
  const codexOptions = useQuery({
    queryKey: ["chat-codex-read-only", selected],
    queryFn: ({ signal }) =>
      api<components["schemas"]["CodexReadOnlyOptions"]>(
        `${pathFor(selected)}/codex-read-only`,
        { signal },
      ),
    enabled:
      !!selected &&
      active?.id === selected &&
      !!active.repository &&
      !active.archived_at,
    retry: false,
  });
  const codexAvailable =
    !codexOptions.isError &&
    !!codexOptions.data?.available &&
    codexOptions.data.models.length > 0;
  const opencodeOptions = useQuery({
    queryKey: ["chat-opencode"],
    queryFn: ({ signal }) =>
      api<components["schemas"]["NativeTextChatOptions"]>(
        `${base}/opencode`,
        { signal },
      ),
    retry: false,
  });
  const opencodeAvailable =
    !opencodeOptions.isError &&
    !!opencodeOptions.data?.available &&
    opencodeOptions.data.models.length > 0;
  const claudeOptions = useQuery({
    queryKey: ["chat-claude"],
    queryFn: ({ signal }) =>
      api<components["schemas"]["NativeTextChatOptions"]>(`${base}/claude`, { signal }),
    retry: false,
  });
  const claudeAvailable =
    !claudeOptions.isError &&
    !!claudeOptions.data?.available &&
    claudeOptions.data.models.length > 0;
  const nativeOptions = codexSelected
    ? codexOptions
    : claudeSelected ? claudeOptions : opencodeOptions;
  const nativeAvailable = codexSelected
    ? codexAvailable
    : claudeSelected ? claudeAvailable : opencodeAvailable;
  const admittedNativeModel =
    live?.modelOptionId ?? active?.running_model_option_id ?? undefined;
  const nativeModel =
    (nativeChoice?.runtime === runtime ? nativeChoice.model : undefined) ??
    admittedNativeModel;
  const nativeModelAvailable =
    !nativeModel || nativeOptions.data?.models.some((model) => model.id === nativeModel);
  const canSendNative = nativeAvailable && nativeModelAvailable;
  const acceptsImage =
    !nativeSelected &&
    (choice.effectiveModel?.vision ?? !!capabilities.data?.image_input);
  const incompatibleImage = !!draft.image && !acceptsImage;
  const followups = useQuery({
    queryKey: ["chat-followups", selected],
    queryFn: ({ signal }) =>
      api<{ items: ChatFollowup[] }>(`${pathFor(selected)}/followups`, {
        signal,
      }),
    enabled: !!selected,
    retry: false,
    refetchInterval: (entry) =>
      running || entry.state.data?.items.length ? 3000 : false,
  });
  const pendingFollowups =
    followups.data?.items.filter((item) => item.state === "pending") ?? [];
  const queueHead = pendingFollowups.find((item) => item.delivery === "queue");
  const canFollow =
    !!selected &&
    followups.isSuccess &&
    (runningRuntime === "pi" || runningRuntime === "opencode" || runningRuntime === "claude_code") &&
    (live ? live.admitted : !!active?.running);
  const followupDelivery = managedTextSelected ? "queue" : delivery;
  const refresh = async () => {
    await Promise.all([
      client.invalidateQueries({ queryKey: ["chat-list"] }),
      client.invalidateQueries({ queryKey: ["chat-conversation"] }),
      client.invalidateQueries({ queryKey: ["chat-followups"] }),
    ]);
  };
  const change = useMutation({
    mutationFn: ({
      id,
      patch,
      remove,
    }: {
      id: string;
      patch?: object;
      remove?: boolean;
    }) =>
      api(pathFor(id), {
        method: remove ? "DELETE" : "PATCH",
        ...(patch ? { body: JSON.stringify(patch) } : {}),
      }),
    onSuccess: async (_, { remove }) => {
      setEditing(null);
      if (remove) {
        select("");
        await client.invalidateQueries({ queryKey: ["chat-memories"] });
      }
      await refresh();
    },
  });
  const changeApprovalMode = useMutation({
    mutationFn: ({
      conversation,
      turn_id,
      approval_mode,
    }: ActivePiApproval & {
      conversation: string;
    }) =>
      api<ActivePiApproval>(
        `${pathFor(conversation)}/turns/${encodeURIComponent(turn_id)}/approval`,
        { method: "PATCH", body: JSON.stringify({ approval_mode }) },
      ),
    onSuccess: async (approval, { conversation }) => {
      setLive((previous) =>
        previous?.conversation === conversation &&
        previous.turnId === approval.turn_id
          ? { ...previous, approvalMode: approval.approval_mode }
          : previous,
      );
      setChoices((previous) => ({
        ...previous,
        [conversation]: {
          ...previous[conversation],
          approval_mode: approval.approval_mode,
        },
      }));
      const queryKey = ["chat-conversation", conversation];
      await client.cancelQueries({ queryKey });
      client.setQueriesData<History>({ queryKey }, (previous) =>
        previous?.active_pi_approval?.turn_id === approval.turn_id
          ? { ...previous, active_pi_approval: approval }
          : previous,
      );
      void client.invalidateQueries({ queryKey });
    },
    onError: (error) => setNotice(error),
  });
  const decide = useMutation({
    mutationFn: ({ action, approve }: { action: Action; approve: boolean }) =>
      api(`${pathFor(selected)}/actions/${encodeURIComponent(action.id)}`, {
        method: "POST",
        body: JSON.stringify({ approve }),
      }),
    onSuccess: refresh,
  });
  const cancelFollowup = useMutation({
    mutationFn: ({ conversation, id }: { conversation: string; id: string }) =>
      api(`${pathFor(conversation)}/followups/${encodeURIComponent(id)}`, {
        method: "DELETE",
      }),
    onSettled: () => client.invalidateQueries({ queryKey: ["chat-followups"] }),
  });

  useEffect(() => () => controller.current?.abort(), []);
  useEffect(() => {
    if (follow.current && transcript.current)
      transcript.current.scrollTop = transcript.current.scrollHeight;
  }, [live?.answer, live?.guidance, detail.data?.turns]);
  useEffect(() => {
    if (!hash.startsWith("#chat-turn-") || !detail.data) return;
    const source = document.getElementById(hash.slice(1));
    if (!source) return;
    follow.current = false;
    source.scrollIntoView({ block: "nearest" });
    source.focus({ preventScroll: true });
  }, [hash, detail.data]);

  function select(id: string) {
    if (controller.current || followupInFlight.current) return;
    setTurnOffset(0);
    setNotice(null);
    setEditing(null);
    setMemoryPanel(null);
    setMcpPanel(null);
    setHistoryOpen(false);
    setDelivery("steer");
    composing.current = false;
    if (historyOpen && id) {
      requestAnimationFrame(() => mobileHistoryButton.current?.focus());
    }
    follow.current = true;
    setParams(id ? { id } : {});
  }

  async function showReply(
    response: Response,
    conversation: string,
    onAdmitted: () => void,
  ) {
    await readReply(response, (message) => {
      if (message.type === "admitted") {
        onAdmitted();
        setLive(
          (older) =>
            older && {
              ...older,
              admitted: true,
              turnId: message.turn_id,
              approvalMode: message.approval_mode,
              modelOptionId: message.model_option_id,
            },
        );
      }
      if (message.type === "text")
        setLive(
          (older) =>
            older && {
              ...older,
              answer: message.replace
                ? message.text
                : older.answer + message.text,
            },
        );
      if (message.type === "tool")
        setLive(
          (older) => older && { ...older, tools: [...older.tools, message] },
        );
      if (message.type === "steering") {
        setLive((older) => {
          if (!older || older.guidance.some((item) => item.id === message.id))
            return older;
          return { ...older, guidance: [...older.guidance, message] };
        });
        void client.invalidateQueries({
          queryKey: ["chat-followups", conversation],
        });
      }
      if (message.type === "done" && message.error) setNotice(message.error);
    });
  }

  const startQueued = useEffectEvent(
    async (conversation: string, item: ChatFollowup) => {
      if (controller.current || followupInFlight.current) return;
      const request = new AbortController();
      controller.current = request;
      let accepted = false;
      setNotice(null);
      setDelivery("steer");
      setQuery("");
      setTurnOffset(0);
      follow.current = true;
      setLive({
        conversation,
        runtime: item.runtime_backend,
        message: item.message,
        answer: "",
        tools: [],
        guidance: [],
        admitted: false,
      });
      try {
        const response = await apiResponse(
          `${pathFor(conversation)}/followups/${encodeURIComponent(item.id)}/start`,
          {
            method: "POST",
            headers: { Accept: "text/event-stream" },
            signal: request.signal,
          },
        );
        await showReply(response, conversation, () => {
          accepted = true;
        });
        if (!accepted) {
          setBlockedQueue(item.id);
          setNotice("chat_interrupted");
        }
      } catch (error) {
        const code = chatErrorCode(error);
        if (
          code === "chat_turn_in_progress" ||
          code === "chat_followup_queue_order" ||
          code === "chat_followup_not_found" ||
          code === "chat_followup_cancelled"
        ) {
          queueRetryAfter.current = Date.now() + 3000;
        } else {
          if (!accepted) setBlockedQueue(item.id);
          if (!request.signal.aborted) setNotice(error);
        }
      } finally {
        try {
          await refresh();
        } finally {
          controller.current = null;
          setLive(null);
        }
      }
    },
  );

  useEffect(() => {
    if (
      !selected ||
      !active ||
      active.archived_at ||
      running ||
      sendingFollowup ||
      !queueHead ||
      queueHead.id === blockedQueue ||
      Date.now() < queueRetryAfter.current
    )
      return;
    const timer = window.setTimeout(() => {
      void startQueued(selected, queueHead);
    }, 0);
    return () => window.clearTimeout(timer);
  }, [
    selected,
    active,
    running,
    sendingFollowup,
    queueHead,
    blockedQueue,
    followups.dataUpdatedAt,
  ]);

  async function sendFollowup(mode: FollowupDelivery) {
    const message = draft.message.trim();
    if (
      !canFollow ||
      followupInFlight.current ||
      (mode === "queue" && changeApprovalMode.isPending) ||
      !message ||
      draft.image
    )
      return;
    const { model_option_id, reasoning_effort } = choice.overrides;
    const body = managedTextSelected ? {
      message,
      delivery: "queue",
      runtime_backend: managedTextBackend,
      model_option_id: nativeModel,
    } : {
      message,
      delivery: mode,
      model_option_id,
      reasoning_effort,
      approval_mode: mode === "queue" ? approvalMode : undefined,
    };
    const key = JSON.stringify([selected, body]);
    if (followupIntent.current?.key !== key)
      followupIntent.current = { key, id: crypto.randomUUID() };
    followupInFlight.current = true;
    setSendingFollowup(true);
    setNotice(null);
    try {
      await api<ChatFollowup>(`${pathFor(selected)}/followups`, {
        method: "POST",
        body: JSON.stringify({
          ...body,
          request_id: followupIntent.current.id,
        }),
      });
      followupIntent.current = null;
      setDrafts((older) =>
        older[selected] === draft
          ? { ...older, [selected]: { message: "" } }
          : older,
      );
      setDelivery("steer");
      await client.invalidateQueries({
        queryKey: ["chat-followups", selected],
      });
    } catch (error) {
      setNotice(error);
    } finally {
      followupInFlight.current = false;
      setSendingFollowup(false);
    }
  }

  function onMessageKey(event: KeyboardEvent<HTMLTextAreaElement>) {
    if (
      !canFollow ||
      event.key !== "Enter" ||
      event.shiftKey ||
      event.altKey ||
      composing.current ||
      event.nativeEvent.isComposing ||
      event.keyCode === 229
    )
      return;
    event.preventDefault();
    void sendFollowup(event.ctrlKey || event.metaKey ? "queue" : followupDelivery);
  }

  async function submit(event: FormEvent) {
    event.preventDefault();
    if (canFollow) {
      await sendFollowup(followupDelivery);
      return;
    }
    if (
      controller.current ||
      active?.running ||
      followupInFlight.current ||
      changeApprovalMode.isPending ||
      (codexSelected && !selected) ||
      (nativeSelected && !canSendNative) ||
      incompatibleImage ||
      (!draft.message.trim() && !draft.image)
    )
      return;
    const payload = nativeSelected
      ? {
          message: draft.message,
          model_option_id: nativeModel,
          runtime_backend: managedTextSelected ? managedTextBackend : undefined,
        }
      : {
          message: draft.message,
          image: draft.image?.data,
          image_mime_type: draft.image?.mimeType,
          ...choice.overrides,
        };
    const request = new AbortController();
    controller.current = request;
    setNotice(null);
    setDelivery("steer");
    setQuery("");
    setTurnOffset(0);
    follow.current = true;
    let id = selected;
    setLive({
      conversation: id,
      runtime,
      message: draft.message,
      answer: "",
      tools: [],
      guidance: [],
      admitted: false,
    });
    try {
      if (!id) {
        const title =
          draft.message.trim().split("\n", 1)[0].slice(0, 150) ||
          t("图片对话", "Image conversation");
        const created = await api<Conversation>(`${base}/conversations`, {
          method: "POST",
          signal: request.signal,
          body: JSON.stringify({
            title,
            repository: repository.trim() || null,
          }),
        });
        id = created.id;
        setParams({ id });
        setDrafts((previous) => ({ ...previous, [id]: draft }));
        setChoices((previous) => {
          const next = { ...previous, [id]: previous[selected] ?? {} };
          delete next[selected];
          return next;
        });
        if (nativeChoice) {
          setNativeChoices((previous) => {
            const next = { ...previous, [id]: nativeChoice };
            delete next[selected];
            return next;
          });
        }
        setLive({
          conversation: id,
          runtime,
          message: draft.message,
          answer: "",
          tools: [],
          guidance: [],
          admitted: false,
        });
      }
      const key = JSON.stringify([id, runtime, payload]);
      if (intent.current?.key !== key)
        intent.current = { key, id: crypto.randomUUID() };
      const endpoint = codexSelected ? "/codex-read-only/turns" : "/turns";
      const response = await apiResponse(`${pathFor(id)}${endpoint}`, {
        method: "POST",
        signal: request.signal,
        headers: { Accept: "text/event-stream" },
        body: JSON.stringify({
          request_id: intent.current.id,
          ...payload,
        }),
      });
      await showReply(response, id, () => {
        setDrafts((older) => {
          const next = { ...older };
          for (const key of [selected, id]) {
            if (older[key] === draft) next[key] = { message: "" };
          }
          return next;
        });
      });
      intent.current = null;
    } catch (error) {
      if (!request.signal.aborted) setNotice(error);
      if (
        nativeSelected &&
        [
          "chat_codex_read_only_unavailable",
          "chat_opencode_unavailable",
          "chat_claude_unavailable",
          "chat_model_option_unavailable",
        ].includes(String(chatErrorCode(error)))
      ) {
        void client.invalidateQueries({
          queryKey: codexSelected
            ? ["chat-codex-read-only", selected]
            : [claudeSelected ? "chat-claude" : "chat-opencode"],
        });
      }
    } finally {
      try {
        await refresh();
      } finally {
        controller.current = null;
        setLive(null);
      }
    }
  }

  function changeComposer(changes: ComposerSelection) {
    setChoices((previous) => ({
      ...previous,
      [selected]: { ...previous[selected], ...changes },
    }));
  }

  function changeApproval(approval_mode: ApprovalMode) {
    if (piApproval) {
      changeApprovalMode.mutate({
        conversation: selected,
        turn_id: piApproval.turn_id,
        approval_mode,
      });
    } else if (!running) {
      changeComposer({ approval_mode });
    }
  }

  function changeRuntime(runtime: string) {
    if (running) return;
    setNotice(null);
    setNativeChoices((previous) => {
      if (
        (runtime === "codex_read_only" && codexAvailable) ||
        (runtime === "opencode" && opencodeAvailable) ||
        (runtime === "claude_code" && claudeAvailable)
      ) {
        const selectedChoice = previous[selected];
        return {
          ...previous,
          [selected]: selectedChoice?.runtime === runtime ? selectedChoice : { runtime },
        };
      }
      const next = { ...previous };
      delete next[selected];
      return next;
    });
  }

  const preview = live?.conversation === selected ? live : null;
  const showMcpSettings =
    active?.repository &&
    !active.archived_at &&
    (active.mcp_reads_granted || active.mcp_reads_enabled);
  const unavailable =
    capabilities.data &&
    (!capabilities.data.runtime_available ||
      !capabilities.data.model_available);
  return (
    <div>
      <PageHeader
        title={t("对话", "Chat")}
        actions={
          <button
            className="button"
            disabled={!!live}
            onClick={() => select("")}
          >
            <Plus size={16} />
            {t("新建对话", "New conversation")}
          </button>
        }
      />
      <div className="chat-layout">
        <aside
          className="chat-history"
          aria-label={t("对话历史", "Conversation history")}
        >
          <button
            type="button"
            className="button chat-history-toggle"
            ref={mobileHistoryButton}
            aria-expanded={historyOpen}
            aria-controls="chat-history-body"
            onClick={() => setHistoryOpen(!historyOpen)}
          >
            <HistoryIcon size={16} />
            {t("对话历史", "Conversation history")}
            <ChevronDown
              size={15}
              className="chat-history-chevron"
              aria-hidden="true"
            />
          </button>
          <div
            id="chat-history-body"
            className="chat-history-body"
            data-expanded={historyOpen}
          >
            <input
              type="search"
              aria-label={t(
                "搜索对话、消息和工具调用",
                "Search conversations, messages and tool calls",
              )}
              value={query}
              maxLength={200}
              placeholder={t("搜索历史", "Search history")}
              disabled={!!live}
              onChange={(event) => {
                setListOffset(0);
                setTurnOffset(0);
                setQuery(event.target.value);
              }}
            />
            <label className="chat-archive-toggle">
              <input
                type="checkbox"
                checked={archived}
                disabled={!!live}
                onChange={(event) => {
                  setListOffset(0);
                  setArchived(event.target.checked);
                }}
              />
              {t("已归档", "Archived")}
            </label>
            {list.isPending ? (
              <LoadingState />
            ) : list.isError ? (
              <ErrorState retry={() => void list.refetch()} />
            ) : (
              <>
                <nav aria-label={t("会话列表", "Conversations")}>
                  {list.data.items.map((item) => (
                    <button
                      type="button"
                      key={item.id}
                      aria-current={selected === item.id ? "page" : undefined}
                      disabled={!!live}
                      onClick={() => select(item.id)}
                    >
                      <span>{item.title}</span>
                      {item.repository && <small>{item.repository}</small>}
                    </button>
                  ))}
                </nav>
                {list.data.items.length === 0 && (
                  <p className="muted">
                    {t("暂无匹配的对话。", "No matching conversations.")}
                  </p>
                )}
                <div className="chat-actions">
                  {listOffset > 0 && (
                    <button className="button" onClick={() => setListOffset(0)}>
                      {t("最新", "Newest")}
                    </button>
                  )}
                  {list.data.next !== null && (
                    <button
                      className="button"
                      onClick={() => setListOffset(list.data.next ?? 0)}
                    >
                      {t("更早", "Older")}
                    </button>
                  )}
                </div>
              </>
            )}
          </div>
        </aside>
        <section
          className="chat-session"
          aria-label={t("当前对话", "Active conversation")}
        >
          {selected && detail.isError && !live ? (
            <ErrorState retry={() => void detail.refetch()} />
          ) : selected && detail.isPending && !live ? (
            <LoadingState />
          ) : (
            <>
              {active && (
                <header className="chat-session-header">
                  <div>
                    {editing !== null ? (
                      <form
                        className="chat-actions"
                        onSubmit={(event) => {
                          event.preventDefault();
                          change.mutate({
                            id: selected,
                            patch: { title: editing.trim() },
                          });
                        }}
                      >
                        <input
                          autoFocus
                          aria-label={t("对话标题", "Conversation title")}
                          maxLength={160}
                          value={editing}
                          onChange={(event) => setEditing(event.target.value)}
                        />
                        <button
                          className="button primary"
                          disabled={change.isPending || !editing.trim()}
                        >
                          {t("保存", "Save")}
                        </button>
                        <button
                          type="button"
                          className="button"
                          onClick={() => setEditing(null)}
                        >
                          {t("取消", "Cancel")}
                        </button>
                      </form>
                    ) : (
                      <h2>{active.title}</h2>
                    )}
                    {active.repository && (
                      <p className="muted">{active.repository}</p>
                    )}
                  </div>
                  <div className="chat-actions">
                    <button
                      type="button"
                      className="button"
                      aria-expanded={memoryPanel?.conversation === selected}
                      onClick={() => {
                        setMcpPanel(null);
                        setMemoryPanel(
                          memoryPanel?.conversation === selected
                            ? null
                            : { conversation: selected },
                        );
                      }}
                    >
                      {t("记忆", "Memories")}
                    </button>
                    {showMcpSettings && (
                      <button
                        type="button"
                        className="button"
                        aria-expanded={mcpPanel === selected}
                        onClick={() => {
                          setMemoryPanel(null);
                          setMcpPanel(mcpPanel === selected ? null : selected);
                        }}
                      >
                        {t("MCP 访问", "MCP access")}
                      </button>
                    )}
                    <button
                      className="button"
                      disabled={!!live || active.running}
                      onClick={() => setEditing(active.title)}
                    >
                      {t("重命名", "Rename")}
                    </button>
                    <button
                      className="button"
                      disabled={!!live || active.running || change.isPending}
                      onClick={() =>
                        change.mutate({
                          id: selected,
                          patch: { archived: !active.archived_at },
                        })
                      }
                    >
                      {active.archived_at
                        ? t("取消归档", "Unarchive")
                        : t("归档", "Archive")}
                    </button>
                    <button
                      className="button danger-text"
                      disabled={!!live || active.running || change.isPending}
                      onClick={async () => {
                        if (
                          await confirm({
                            title: t(
                              "删除此对话？",
                              "Delete this conversation?",
                            ),
                            description: t(
                              "将删除会话「{0}」及来自此会话的记忆。",
                              "This will delete the conversation “{0}” and memories sourced from it.",
                              [active.title],
                            ),
                            destructive: true,
                          })
                        )
                          change.mutate({ id: selected, remove: true });
                      }}
                    >
                      {t("删除", "Delete")}
                    </button>
                  </div>
                </header>
              )}
              {active && memoryPanel?.conversation === selected && (
                <ChatMemoryPanel
                  key={selected + (memoryPanel.source?.id ?? "")}
                  conversationPath={pathFor(selected)}
                  repository={active.repository}
                  suggestionsEnabled={active.memory_suggestions_enabled}
                  source={memoryPanel.source}
                  onClose={() => setMemoryPanel(null)}
                  onCaptured={() => setMemoryPanel({ conversation: selected })}
                />
              )}
              {active && showMcpSettings && mcpPanel === selected && (
                <ChatMcpPanel
                  key={selected}
                  conversationId={selected}
                  conversationPath={pathFor(selected)}
                  enabled={active.mcp_reads_enabled}
                  granted={active.mcp_reads_granted}
                  running={!!live || active.running}
                  onClose={() => setMcpPanel(null)}
                />
              )}
              <div
                className="chat-transcript"
                data-empty={!active && !preview ? "true" : undefined}
                ref={transcript}
                onScroll={(event) => {
                  const element = event.currentTarget;
                  follow.current =
                    element.scrollHeight -
                      element.scrollTop -
                      element.clientHeight <
                    64;
                }}
              >
                {!active && !preview && (
                  <div className="chat-invitation">
                    <h2>{t("开始对话", "Start a conversation")}</h2>
                    <p>
                      {t(
                        "可以直接提问，也可以关联 GitHub 仓库来查看 Issue、PR 和检查结果。",
                        "Ask a question or connect a GitHub repository to look up issues, pull requests, and checks.",
                      )}
                    </p>
                  </div>
                )}
                <div className="chat-actions">
                  {turnOffset > 0 && (
                    <button className="button" onClick={() => setTurnOffset(0)}>
                      {t("最新消息", "Newest messages")}
                    </button>
                  )}
                  {active?.next != null && (
                    <button
                      className="button"
                      onClick={() => {
                        follow.current = false;
                        setTurnOffset(active.next ?? 0);
                      }}
                    >
                      {t("更早消息", "Older messages")}
                    </button>
                  )}
                </div>
                {active?.turns
                  .filter(
                    (turn) =>
                      !preview ||
                      (preview.turnId
                        ? turn.id !== preview.turnId
                        : turn.status !== "running"),
                  )
                  .map((turn) => (
                    <TurnView
                      key={turn.id}
                      id={turn.id}
                      message={turn.message}
                      answer={turn.answer}
                      tools={turn.tool_events}
                      guidance={turn.guidance}
                      runtime={turn.runtime}
                      runtimeVersion={turn.runtime_version}
                      date={turn.created_at}
                      error={turn.error}
                      onRemember={
                        turn.status === "completed" && turn.message.trim()
                          ? () => {
                              setMcpPanel(null);
                              setMemoryPanel({
                                conversation: selected,
                                source: turn,
                              });
                              requestAnimationFrame(() =>
                                document
                                  .getElementById("chat-memory-title")
                                  ?.scrollIntoView({ block: "nearest" }),
                              );
                            }
                          : undefined
                      }
                      image={
                        turn.has_image
                          ? `/api/v1/chat/conversations/${encodeURIComponent(selected)}/turns/${encodeURIComponent(turn.id)}/image`
                          : undefined
                      }
                    >
                      {active.actions
                        .filter((action) => action.turn_id === turn.id)
                        .map((action) => (
                          <ActionView
                            key={action.id}
                            action={action}
                            disabled={decide.isPending || !!active.archived_at}
                            decide={(approve) =>
                              decide.mutate({ action, approve })
                            }
                          />
                        ))}
                    </TurnView>
                  ))}
                {preview && (
                  <TurnView
                    message={preview.message}
                    answer={preview.answer}
                    tools={preview.tools}
                    guidance={preview.guidance.map((item) => item.message)}
                    runtime={preview.runtime}
                    loading
                  />
                )}
                {active?.running && !preview && (
                  <p role="status" className="muted">
                    {t("回复仍在生成。", "A reply is still in progress.")}
                  </p>
                )}
              </div>
              {selected && (
                <ChatFollowups
                  items={pendingFollowups}
                  blocked={blockedQueue}
                  editable={!active?.archived_at}
                  cancelling={
                    cancelFollowup.isPending
                      ? cancelFollowup.variables?.id
                      : undefined
                  }
                  onCancel={(id) =>
                    cancelFollowup.mutate({ conversation: selected, id })
                  }
                  onRetry={() => {
                    setBlockedQueue(null);
                    setNotice(null);
                  }}
                />
              )}
              {(notice ??
                change.error ??
                decide.error ??
                cancelFollowup.error) !== null && (
                <p role="alert" className="wf-notice">
                  {errorText(
                    notice ??
                      change.error ??
                      decide.error ??
                      cancelFollowup.error,
                  )}
                </p>
              )}
              {unavailable && !nativeSelected && (
                <p role="status" className="wf-notice">
                  {errorText(
                    !capabilities.data?.runtime_available
                      ? "chat_runtime_unavailable"
                      : "chat_model_unavailable",
                  )}
                </p>
              )}
              {!active?.archived_at && (
                <form className="chat-composer" onSubmit={submit}>
                  {!selected && (
                    <label className="chat-repository">
                      <GitBranch size={16} aria-hidden="true" />
                      <span>
                        {t(
                          "GitHub 仓库（可选）",
                          "GitHub repository (optional)",
                        )}
                      </span>
                      <input
                        value={repository}
                        onChange={(event) => setRepository(event.target.value)}
                        placeholder="owner/repository"
                        maxLength={201}
                        disabled={!!live}
                      />
                    </label>
                  )}
                  {(codexAvailable || opencodeAvailable || claudeAvailable || nativeChoice || nativeSelected) && (
                    <label className="chat-composer-choice chat-runtime-choice">
                      <span>{t("运行时", "Runtime")}</span>
                      <select
                        value={runtime}
                        disabled={running}
                        aria-describedby={
                          nativeSelected ? "chat-native-help" : undefined
                        }
                        onChange={(event) => changeRuntime(event.target.value)}
                      >
                        <option value="pi">Pi</option>
                        {(opencodeAvailable || opencodeSelected) && (
                          <option value="opencode" disabled={!opencodeAvailable}>
                            {t("OpenCode 文本对话", "OpenCode text chat")}
                          </option>
                        )}
                        {(claudeAvailable || claudeSelected) && (
                          <option value="claude_code" disabled={!claudeAvailable}>
                            {t("Claude Code 文本对话", "Claude Code text chat")}
                          </option>
                        )}
                        <option
                          value="codex_read_only"
                          disabled={!codexAvailable}
                        >
                          {t("Codex 只读查询", "Codex read-only")}
                        </option>
                      </select>
                    </label>
                  )}
                  <textarea
                    aria-label={t("消息", "Message")}
                    aria-describedby={
                      canFollow
                        ? "chat-followup-keyboard"
                        : nativeSelected
                          ? "chat-native-help"
                          : undefined
                    }
                    value={draft.message}
                    onChange={(event) =>
                      setDrafts((older) => ({
                        ...older,
                        [selected]: { ...draft, message: event.target.value },
                      }))
                    }
                    onKeyDown={onMessageKey}
                    onCompositionStart={() => {
                      composing.current = true;
                    }}
                    onCompositionEnd={() => {
                      composing.current = false;
                    }}
                    placeholder={
                      codexSelected
                        ? t(
                            "例如：查询云端任务 #42 的提交和 PR",
                            "For example, find the commit and PR for Cloud Task #42",
                          )
                        : t("输入消息", "Write a message")
                    }
                    maxLength={20_000}
                    rows={2}
                    disabled={running && !canFollow}
                  />
                  {draft.image && (
                    <div className="chat-composer-attachment">
                      <button
                        type="button"
                        className="button chat-filename"
                        disabled={!!live}
                        onClick={() =>
                          setDrafts((older) => ({
                            ...older,
                            [selected]: { message: draft.message },
                          }))
                        }
                        title={t("移除图片", "Remove image")}
                      >
                        {draft.image.name} ×
                      </button>
                      {incompatibleImage && (
                        <p className="chat-composer-note" role="status">
                          {nativeSelected
                            ? t(
                                "移除图片后即可发送文本。",
                                "Remove the image to send text.",
                              )
                            : t(
                                "请选择支持图片的模型，或移除图片。",
                                "Choose a model that supports images, or remove the image.",
                              )}
                        </p>
                      )}
                    </div>
                  )}
                  <div
                    className="chat-composer-toolbar"
                    data-followup={canFollow}
                  >
                    {!nativeSelected && (
                      <div className="chat-composer-start">
                        {acceptsImage && !running && (
                          <label
                            className="button chat-attachment"
                            title={t("添加图片", "Attach image")}
                          >
                            <ImagePlus size={17} aria-hidden="true" />
                            <input
                              type="file"
                              accept="image/png,image/jpeg,image/webp"
                              aria-label={t("添加图片", "Attach image")}
                              disabled={!!live}
                              onChange={async (event) => {
                                const file = event.currentTarget.files?.[0];
                                event.currentTarget.value = "";
                                if (!file) return;
                                try {
                                  const image = await readAttachment(file);
                                  setDrafts((older) => ({
                                    ...older,
                                    [selected]: {
                                      ...(older[selected] ?? { message: "" }),
                                      image,
                                    },
                                  }));
                                } catch (error) {
                                  setNotice(error);
                                }
                              }}
                            />
                          </label>
                        )}
                        <ApprovalControl
                          options={options.data}
                          value={approvalMode}
                          disabled={
                            changeApprovalMode.isPending || (running && !piApproval)
                          }
                          descriptionId={
                            approvalMode ? "chat-approval-help" : undefined
                          }
                          onChange={changeApproval}
                        />
                        {canFollow && (
                          <label className="chat-composer-choice">
                            <span>{t("后续消息", "Follow-up delivery")}</span>
                            <select
                              value={delivery}
                              onChange={(event) =>
                                setDelivery(
                                  event.target.value === "queue"
                                    ? "queue"
                                    : "steer",
                                )
                              }
                            >
                              <option value="steer">
                                {t("引导", "Steer")}
                              </option>
                              <option value="queue">
                                {t("排队", "Queue")}
                              </option>
                            </select>
                          </label>
                        )}
                      </div>
                    )}
                    <div
                      className="chat-composer-end"
                      data-read-only={nativeSelected || undefined}
                    >
                      {nativeSelected ? (
                        <ModelControl
                          models={nativeOptions.data?.models}
                          value={nativeModel}
                          disabled={codexRunning || !nativeAvailable}
                          onChange={(model) => {
                            setNativeChoices((previous) => ({
                              ...previous,
                              [selected]: { runtime, model: model || undefined },
                            }));
                          }}
                        />
                      ) : (
                        <ModelControls
                          options={options.data}
                          model={choice.model}
                          effort={choice.overrides.reasoning_effort}
                          onModel={(model_option_id) =>
                            changeComposer({
                              model_option_id,
                              reasoning_effort: undefined,
                            })
                          }
                          onEffort={(reasoning_effort) =>
                            changeComposer({ reasoning_effort })
                          }
                        />
                      )}
                      <div className="chat-submit-actions">
                        {live && (
                          <button
                            type="button"
                            className="button chat-send"
                            onClick={() => controller.current?.abort()}
                          >
                            <Square size={15} />
                            {t("停止", "Stop")}
                          </button>
                        )}
                        {canFollow ? (
                          <button
                            className="button primary chat-send"
                            disabled={
                              sendingFollowup ||
                              (followupDelivery === "queue" &&
                                changeApprovalMode.isPending) ||
                              !draft.message.trim() ||
                              !!draft.image
                            }
                          >
                            <Send size={15} />
                            {followupDelivery === "queue"
                              ? t("排队", "Queue")
                              : t("引导", "Steer")}
                          </button>
                        ) : (
                          !live && (
                            <button
                              className="button primary chat-send"
                              disabled={
                                (nativeSelected
                                  ? !canSendNative
                                  : !!unavailable ||
                                    capabilities.isPending ||
                                    capabilities.isError) ||
                                incompatibleImage ||
                                changeApprovalMode.isPending ||
                                !!active?.running ||
                                (!draft.message.trim() && !draft.image)
                              }
                            >
                              <Send size={15} />
                              {t("发送", "Send")}
                            </button>
                          )
                        )}
                      </div>
                    </div>
                  </div>
                  {nativeSelected ? (
                    <div id="chat-native-help" className="chat-composer-note">
                      {claudeSelected
                        ? t(
                            "Claude Code 用于文本对话。图片、仓库工具和审批可在 Pi 中使用。",
                            "Claude Code handles text chat. For images, repository tools, and approvals, use Pi.",
                          )
                        : opencodeSelected
                        ? t(
                            "OpenCode 用于文本对话。图片、仓库工具和审批可在 Pi 中使用。",
                            "OpenCode handles text chat. For images, repository tools, and approvals, use Pi.",
                          )
                        : codexRunning
                        ? t(
                            "查询完成后可发送下一条消息。",
                            "Send the next message when this query finishes.",
                          )
                        : t(
                            "读取你在当前仓库中的云端任务证据。",
                            "Read evidence from one of your Cloud Tasks in this repository.",
                          )}
                      {!running && !canSendNative && (
                          <span role="status">
                            {errorText(
                              nativeAvailable
                                ? "chat_model_option_unavailable"
                                : claudeSelected
                                  ? "chat_claude_unavailable"
                                  : opencodeSelected
                                  ? "chat_opencode_unavailable"
                                  : "chat_codex_read_only_unavailable",
                            )}
                          </span>
                        )}
                      {!running && nativeOptions.isError && (
                        <button
                          type="button"
                          className="button"
                          onClick={() => void nativeOptions.refetch()}
                        >
                          {t("重试", "Retry")}
                        </button>
                      )}
                    </div>
                  ) : options.isError ? (
                    <div className="chat-composer-note" role="status">
                      {t("无法读取对话选项。", "Could not load chat options.")}
                      <button
                        type="button"
                        className="button"
                        onClick={() => void options.refetch()}
                      >
                        {t("重试", "Retry")}
                      </button>
                    </div>
                  ) : (
                    approvalMode && (
                      <ApprovalHelp
                        mode={approvalMode}
                        limited={!!limitedApproval}
                        running={running}
                      />
                    )
                  )}
                  {canFollow && (
                    <p
                      id="chat-followup-keyboard"
                      className="chat-composer-note"
                    >
                      {managedTextSelected
                        ? t("按 Enter 将消息排队。", "Press Enter to queue the message.")
                        : t(
                            "Enter 提交 · Ctrl+Enter 排队",
                            "Enter to submit · Ctrl+Enter to queue",
                          )}
                    </p>
                  )}
                </form>
              )}
            </>
          )}
        </section>
      </div>
    </div>
  );
}

function useActionStatusText() {
  const { t } = useLocale();
  const pending = t("待确认", "Awaiting approval");
  const labels: Record<string, string> = {
    pending,
    approval_required: pending,
    reviewing: t("AI 正在审核", "AI review in progress"),
    completed: t("已完成", "Completed"),
    rejected: t("已拒绝", "Declined"),
    executing: t("已提交，等待结果", "Submitted, awaiting result"),
    failed: t("失败", "Failed"),
    unknown: t("结果待核对", "Outcome requires verification"),
  };
  return (status: string) =>
    Object.hasOwn(labels, status) ? labels[status] : undefined;
}

function TurnView({
  id,
  message,
  answer,
  tools,
  guidance,
  runtime,
  runtimeVersion,
  date,
  image,
  error,
  loading,
  onRemember,
  children,
}: {
  id?: string;
  message: string;
  answer: string;
  tools: ToolEvent[];
  guidance?: string[];
  runtime?: ChatRuntime;
  runtimeVersion?: string;
  date?: string;
  image?: string;
  error?: string | null;
  loading?: boolean;
  onRemember?: () => void;
  children?: React.ReactNode;
}) {
  const { t } = useLocale();
  const errorText = useErrorText();
  const statusText = useActionStatusText();
  return (
    <article
      className="chat-turn"
      id={id ? "chat-turn-" + id : undefined}
      tabIndex={id ? -1 : undefined}
    >
      <div className="chat-prompt">
        {message && <p>{message}</p>}
        {image && (
          <img
            src={image}
            alt={t("消息图片", "Message attachment")}
            loading="lazy"
          />
        )}
        {(date || onRemember) && (
          <div className="chat-prompt-meta">
            {date && (
              <small>
                <Timestamp value={date} />
              </small>
            )}
            {onRemember && (
              <button type="button" className="button" onClick={onRemember}>
                {t("记住这条消息", "Remember message")}
              </button>
            )}
          </div>
        )}
      </div>
      <div className="chat-answer">
        {runtime === "codex_read_only" && (
          <p className="chat-composer-note">
            {t("Codex 只读查询", "Codex read-only")}
          </p>
        )}
        {runtime === "opencode" && (
          <p className="chat-composer-note">
            {runtimeVersion ? `OpenCode ${runtimeVersion}` : "OpenCode"}
          </p>
        )}
        {runtime === "claude_code" && (
          <p className="chat-composer-note">
            {runtimeVersion ? `Claude Agent SDK ${runtimeVersion}` : "Claude Code"}
          </p>
        )}
        {!!guidance?.length && (
          <div className="chat-guidance">
            <span>{t("中途引导", "Steering messages")}</span>
            <ul aria-label={t("中途引导", "Steering messages")}>
              {guidance.map((message, index) => (
                <li key={index}>{message}</li>
              ))}
            </ul>
          </div>
        )}
        {tools.length > 0 && (
          <ul className="chat-tools" aria-label={t("工具调用", "Tool calls")}>
            {tools.map((tool, index) => (
              <li key={`${tool.name}:${index}`}>
                <code>{tool.name}</code>
                <span>{statusText(tool.status) ?? t("失败", "Failed")}</span>
              </li>
            ))}
          </ul>
        )}
        {answer ? (
          <Markdown>{answer}</Markdown>
        ) : loading ? (
          <p role="status" className="muted">
            {t("正在生成回复…", "Generating a reply…")}
          </p>
        ) : null}
        {error && <p className="muted">{errorText(error)}</p>}
        {children}
      </div>
    </article>
  );
}

function ActionView({
  action,
  disabled,
  decide,
}: {
  action: Action;
  disabled: boolean;
  decide: (approve: boolean) => void;
}) {
  const { t } = useLocale();
  const confirm = useConfirm();
  const errorText = useErrorText();
  const statusText = useActionStatusText();
  const labels: Record<string, string> = {
    propose_create_issue: t("创建 Issue", "Create issue"),
    propose_update_issue: t("更新 Issue", "Update issue"),
    propose_create_branch: t("创建分支", "Create branch"),
    propose_create_pull_request: t("创建 Pull Request", "Create pull request"),
    propose_commit: t("提交文件更改", "Commit file changes"),
    propose_cloud_task: t("提交云端任务", "Submit cloud task"),
  };
  const link = action.result?.url && safeExternalUrl(action.result.url);
  const commit = action.name === "propose_commit";
  const pending = action.status === "pending";
  const reasons = useApprovalReasons();
  const reason = action.result?.approval_reason;
  return (
    <section className="chat-approval">
      <h3>{labels[action.name] ?? action.name}</h3>
      <p className="muted">
        {action.repository} · {statusText(action.status) ?? action.status}
      </p>
      {pending && reason && Object.hasOwn(reasons, reason) && (
        <p>{reasons[reason]}</p>
      )}
      {commit ? (
        <CommitPreview args={action.arguments} />
      ) : (
        <details open={pending}>
          <summary>
            {pending
              ? t("查看操作内容", "View proposed changes")
              : t("查看执行详情", "View action details")}
          </summary>
          <pre>{JSON.stringify(action.arguments, null, 2)}</pre>
        </details>
      )}
      {pending && (
        <div className="chat-actions">
          <button
            className="button primary"
            disabled={disabled}
            onClick={async () => {
              if (
                await confirm({
                  title: labels[action.name] ?? action.name,
                  description: commit
                    ? t(
                        "将所列文件更改提交到 {0} 的 {1} 分支。",
                        "Commit the listed changes to {1} in {0}.",
                        [action.repository, String(action.arguments.branch)],
                      )
                    : action.repository,
                })
              )
                decide(true);
            }}
          >
            {t("确认执行", "Approve action")}
          </button>
          <button
            className="button"
            disabled={disabled}
            onClick={() => decide(false)}
          >
            {t("拒绝", "Decline")}
          </button>
        </div>
      )}
      {link && (
        <a href={link} target="_blank" rel="noreferrer">
          {t("在 GitHub 查看结果", "View result on GitHub")}
        </a>
      )}
      {typeof action.result?.task_id === "number" && (
        <Link to={`/agent/${action.result.task_id}`}>
          {t("查看云端任务", "View cloud task")}
        </Link>
      )}
      {action.result?.error && <p>{errorText(action.result.error)}</p>}
    </section>
  );
}

function CommitPreview({ args }: { args: Record<string, unknown> }) {
  const { t } = useLocale();
  const files = Array.isArray(args.files)
    ? args.files.filter(
        (file): file is { path: string; content: string | null } =>
          !!file &&
          typeof file.path === "string" &&
          (file.content === null || typeof file.content === "string"),
      )
    : [];
  return (
    <div>
      <p>{String(args.message ?? "")}</p>
      <p className="muted">
        {t("目标分支", "Target branch")}{" "}
        <code>{String(args.branch ?? "")}</code>
        {" · "}
        {t("预期分支提交", "Expected branch commit")}{" "}
        <code>{String(args.head_sha ?? "")}</code>
      </p>
      <ul className="chat-commit-files">
        {files.map(({ path, content }) => (
          <li key={path}>
            {content === null ? (
              <>
                {t("删除文件", "Delete file")} <code>{path}</code>
              </>
            ) : (
              <details>
                <summary>
                  {t("写入文件", "Write file")} <code>{path}</code>
                </summary>
                {content ? (
                  <pre>{content}</pre>
                ) : (
                  <p className="muted">{t("空文件", "Empty file")}</p>
                )}
              </details>
            )}
          </li>
        ))}
      </ul>
    </div>
  );
}
