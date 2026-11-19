import { useIsFetching, useQuery, useQueryClient } from "@tanstack/react-query";
import { api } from "../../api/client";
import type { components } from "../../api/generated";
import { useLocale } from "../../app/locale";
import { RuntimeBackendCatalog } from "./RuntimeBackendCatalog";

type RuntimeStatus = components["schemas"]["AgentRuntimeStatus"];

export function RuntimePanel({ id }: { id: string }) {
  const { t } = useLocale();
  const client = useQueryClient();
  const checkingCatalog = useIsFetching({ queryKey: ["runtime-catalog"] });
  const runtime = useQuery({
    queryKey: ["agent-runtime"],
    queryFn: ({ signal }) =>
      api<RuntimeStatus>("/api/v1/agent/runtime", { signal }),
    staleTime: 30_000,
    retry: false,
  });
  const title = t("Agent 运行时", "Agent runtime");
  const info = runtime.data;
  const states: Record<RuntimeStatus["state"], string> = {
    ready: t("已就绪", "Ready"),
    not_installed: t("未安装", "Not installed"),
    unavailable: t(
      "启动失败，请检查安装版本和运行环境。",
      "Startup failed. Check the installed version and runtime environment.",
    ),
  };
  const status = runtime.isError
    ? t("无法读取运行时状态。", "Could not read the runtime status.")
    : runtime.isFetching || !info
      ? t("正在检查运行时…", "Checking the runtime…")
      : states[info.state];

  return (
    <section className="settings-section" id={id} aria-label={title}>
      <header>
        <div>
          <h3 tabIndex={-1}>{title}</h3>
          <p role="status">
            {info?.backend === "pi"
              ? t("Pi（默认）", "Pi (default)")
              : info?.backend}
            {info ? ` · ${status}` : status}
          </p>
          {info && (
            <p>
              {info.version
                ? t("版本 {0} · 协议 {1}", "Version {0} · Protocol {1}", [
                    info.version,
                    info.protocol,
                  ])
                : t("需要版本 {0}", "Requires version {0}", [
                    info.expected_version,
                  ])}
            </p>
          )}
        </div>
        <button
          type="button"
          className="button button-secondary"
          disabled={runtime.isFetching || checkingCatalog > 0}
          onClick={() => {
            void runtime.refetch();
            void client.invalidateQueries({ queryKey: ["runtime-catalog"] });
          }}
        >
          {t("重新检查", "Check again")}
        </button>
      </header>
      <div className="settings-runtime-catalog">
        <RuntimeBackendCatalog
          backend="codex_app_server"
          name="Codex App Server"
        />
        <RuntimeBackendCatalog backend="claude_code" name="Claude Code" />
        <RuntimeBackendCatalog backend="opencode" name="OpenCode" />
      </div>
    </section>
  );
}
