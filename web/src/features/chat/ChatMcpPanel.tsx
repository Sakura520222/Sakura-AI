import { useMutation, useQueryClient } from "@tanstack/react-query";
import { X } from "lucide-react";
import { api } from "../../api/client";
import { useLocale } from "../../app/locale";

export function ChatMcpPanel({
  conversationId,
  conversationPath,
  enabled,
  granted,
  running,
  onClose,
}: {
  conversationId: string;
  conversationPath: string;
  enabled: boolean;
  granted: boolean;
  running: boolean;
  onClose: () => void;
}) {
  const { t } = useLocale();
  const client = useQueryClient();
  const mutation = useMutation({
    mutationFn: (next: boolean) =>
      api(conversationPath, {
        method: "PATCH",
        body: JSON.stringify({ mcp_reads_enabled: next }),
      }),
    onSuccess: async (_, next) => {
      const scope = { queryKey: ["chat-conversation", conversationId] };
      await client.cancelQueries(scope);
      client.setQueriesData<{ mcp_reads_enabled?: boolean }>(scope, (current) =>
        current && { ...current, mcp_reads_enabled: next },
      );
      void client.invalidateQueries(scope);
    },
  });

  return (
    <section className="chat-memory-panel" aria-labelledby="chat-mcp-title">
      <header>
        <h3 id="chat-mcp-title">{t("MCP 访问", "MCP access")}</h3>
        <button
          type="button"
          className="icon-button"
          aria-label={t("关闭 MCP 设置", "Close MCP settings")}
          onClick={onClose}
        >
          <X size={16} />
        </button>
      </header>
      <label className="chat-memory-consent">
        <input
          type="checkbox"
          aria-describedby="chat-mcp-help"
          checked={enabled}
          disabled={mutation.isPending || (!enabled && (running || !granted))}
          onChange={(event) => mutation.mutate(event.currentTarget.checked)}
        />
        {t("允许使用只读 MCP 工具", "Allow read-only MCP tools")}
      </label>
      <p id="chat-mcp-help" className="muted">
        {granted
          ? t(
              "开启后，此对话可以使用管理员为你和此仓库授权的只读 MCP 工具。生成回复时也可以撤销访问。",
              "This conversation can use the read-only MCP tools your administrator granted you for this repository. You can revoke access while a reply is running.",
            )
          : t(
              "当前没有可用的仓库 MCP 授权，你仍可以关闭此对话的访问设置。",
              "No repository MCP grant is currently available. You can still turn off access for this conversation.",
            )}
      </p>
      {mutation.isPending && (
        <p className="muted" role="status">
          {t("正在保存", "Saving")}
        </p>
      )}
      {mutation.isError && (
        <p className="danger-text" role="alert">
          {t("无法更新只读 MCP 访问，请重试。", "Could not update read-only MCP access. Try again.")}
        </p>
      )}
    </section>
  );
}
