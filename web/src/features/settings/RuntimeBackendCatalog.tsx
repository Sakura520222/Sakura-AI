import {
  useInfiniteQuery,
  useMutation,
  useQueryClient,
} from "@tanstack/react-query";
import { api, ApiError } from "../../api/client";
import type { components } from "../../api/generated";
import { useLocale } from "../../app/locale";
import { useConfirm } from "../../components/ui/ConfirmProvider";

type Schemas = components["schemas"];
type Catalog = Schemas["CatalogView"];
type Artifact = Schemas["ArtifactView"];
type Candidate = Schemas["RegistrationCandidate"];
type Installed = Schemas["InstalledRuntimeArtifact"];
type Command =
  | Schemas["RegisterArtifact"]
  | Schemas["ActivateArtifact"]
  | Schemas["DisableArtifact"]
  | Schemas["RollbackSelection"];
const catalogPath = "/api/v1/agent/runtime/catalog";

export function RuntimeBackendCatalog({
  backend,
  name,
}: {
  backend: Catalog["backend"];
  name: string;
}) {
  const { t } = useLocale();
  const client = useQueryClient();
  const confirm = useConfirm();
  const queryKey = ["runtime-catalog", backend] as const;
  const query = useInfiniteQuery({
    queryKey,
    queryFn: ({ pageParam, signal }) =>
      api<Catalog>(
        `${catalogPath}/${backend}${pageParam === null ? "" : `?before=${pageParam}`}`,
        { signal },
      ),
    initialPageParam: null as number | null,
    getNextPageParam: (page) => page.next_before ?? undefined,
    staleTime: 30_000,
    retry: false,
  });
  const page = query.data?.pages[0];
  const versions = new Map(
    query.data?.pages.flatMap((entry) =>
      entry.items.map((item) => [item.id, item] as const),
    ),
  );
  if (page?.active && !versions.has(page.active.id))
    versions.set(page.active.id, page.active);
  const refresh = () => client.invalidateQueries({ queryKey });
  const mutation = useMutation({
    mutationFn: (body: Command) =>
      api<Schemas["CatalogChange"]>(
        "identity" in body
          ? `${catalogPath}/artifacts`
          : `${catalogPath}/${backend}/selection`,
        { method: "POST", body: JSON.stringify(body) },
      ),
    onSuccess: refresh,
    onError: refresh,
  });
  const probe = useMutation({
    mutationFn: (item: Installed) =>
      api<Installed>(`${catalogPath}/${backend}/probe`, {
        method: "POST",
        body: JSON.stringify({ local_config_digest: item.local_config_digest }),
      }),
  });
  const busy = mutation.isPending || query.isFetching;
  const actionsDisabled = busy || query.isError;
  const catalogConflict =
    mutation.error instanceof ApiError && mutation.error.status === 409;
  let status = t(
    "此部署未提供可用的运行时制品。",
    "This deployment has no available runtime artifacts.",
  );
  if (page?.active) {
    status = page.active.selectable
      ? t("已选版本 {0}", "Selected version {0}", [page.active.version])
      : t("所选版本 {0} 当前无法启动。", "Selected version {0} cannot start.", [
          page.active.version,
        ]);
  } else if (
    page &&
    (page.registration_candidates.length ||
      [...versions.values()].some((item) => item.selectable))
  ) {
    status = t("有可启动的已验证版本。", "Verified versions are available.");
  } else if (page?.host_inventory_available) {
    status = t("没有可启动的已验证版本。", "No verified version can start.");
  }

  function register(candidate: Candidate, revision: number) {
    const { backend, version, protocol, digest } = candidate;
    mutation.mutate({
      identity: { backend, version, protocol, digest },
      expected_revision: revision,
      require_routable: true,
    });
  }

  async function disable(artifact: Artifact, revision: number) {
    const confirmed = await confirm({
      title: t("停用版本 {0}？", "Disable version {0}?", [artifact.version]),
      description: t(
        "停用后，此版本将从新任务中移除。",
        "Disabling removes this version from new tasks.",
      ),
      confirmLabel: t("停用", "Disable"),
    });
    if (confirmed)
      mutation.mutate({
        action: "disable",
        artifact_id: artifact.id,
        expected_revision: revision,
      });
  }

  return (
    <section
      className="settings-runtime-backend"
      aria-labelledby={`runtime-${backend}`}
    >
      <h4 id={`runtime-${backend}`}>{name}</h4>
      {query.isError && !page && (
        <div className="settings-runtime-line">
          <p role="alert">
            {t("无法读取版本目录。", "Could not load the version catalog.")}
          </p>
          <button
            type="button"
            className="button button-secondary"
            disabled={busy}
            onClick={() => void query.refetch()}
          >
            {t("重试", "Retry")}
          </button>
        </div>
      )}
      {query.isPending && (
        <p role="status">
          {t("正在检查可用版本…", "Checking available versions…")}
        </p>
      )}
      {page && (
        <>
          <div className="settings-runtime-line">
            <p>{status}</p>
            {page.previous?.selectable && (
              <button
                type="button"
                className="button button-secondary"
                disabled={actionsDisabled}
                onClick={() =>
                  mutation.mutate({
                    action: "rollback",
                    expected_revision: page.revision,
                  })
                }
              >
                {t("回滚到 {0}", "Roll back to {0}", [page.previous.version])}
              </button>
            )}
          </div>
          {backend === "opencode" && page.active?.selectable && (
            <p>
              {t("可用于 OpenCode 文本对话。", "Available for OpenCode text chat.")}
            </p>
          )}
          {query.isError && (
            <div className="settings-runtime-line">
              <p role="alert">
                {t(
                  "无法更新版本目录。",
                  "Could not refresh the version catalog.",
                )}
              </p>
              <button
                type="button"
                className="button button-secondary"
                disabled={busy}
                onClick={() => void query.refetch()}
              >
                {t("重试", "Retry")}
              </button>
            </div>
          )}
          {mutation.isError && (
            <p role="alert">
              {catalogConflict
                ? t(
                    "版本状态已变化，请核对当前目录后重试。",
                    "The version state changed. Review the current catalog and try again.",
                  )
                : t(
                    "版本变更未保存，请检查当前目录后重试。",
                    "The version change could not be saved. Check the catalog and try again.",
                  )}
            </p>
          )}
          {mutation.isSuccess && (
            <p role="status">
              {t("版本变更已保存。", "Version change saved.")}
            </p>
          )}
          {page.installed_artifacts.length > 0 && (
            <ul
              className="settings-runtime-versions"
              aria-label={t("宿主机已验证镜像", "Host-verified images")}
            >
              {page.installed_artifacts.map((item) => (
                <li
                  className="settings-runtime-identity"
                  key={item.local_config_digest}
                >
                  <p>
                    <strong>{item.version}</strong> · {item.protocol} ·{" "}
                    {t("已验证镜像", "Image verified")}
                  </p>
                  <p
                    role={
                      probe.data?.local_config_digest ===
                      item.local_config_digest
                        ? "status"
                        : undefined
                    }
                  >
                    {item.protocol_verified ||
                    (probe.data?.protocol_verified &&
                      probe.data.local_config_digest ===
                        item.local_config_digest &&
                      probe.data.manifest_digest === item.manifest_digest &&
                      probe.submittedAt >= query.dataUpdatedAt)
                      ? t("协议握手通过", "Protocol handshake passed")
                      : t("等待验证协议握手", "Protocol handshake pending")}
                  </p>
                  {item.can_probe && (
                    <button
                      type="button"
                      className="button button-secondary"
                      disabled={actionsDisabled || probe.isPending}
                      onClick={() => probe.mutate(item)}
                    >
                      {probe.isPending
                        ? t("正在验证协议…", "Checking protocol…")
                        : t("验证协议握手", "Check protocol handshake")}
                    </button>
                  )}
                  {probe.isError &&
                    probe.variables?.local_config_digest ===
                      item.local_config_digest && (
                      <p role="alert">
                        {t(
                          "协议握手验证失败，请检查当前版本和部署。",
                          "The handshake check failed. Check the installed version and deployment.",
                        )}
                      </p>
                    )}
                  <details>
                    <summary>{t("镜像身份", "Image identity")}</summary>
                    {item.manifest_digest && (
                      <p>
                        {t("清单摘要", "Manifest digest")}{" "}
                        <code>{item.manifest_digest}</code>
                      </p>
                    )}
                    <p>
                      {t("本机镜像 ID", "Local image ID")}{" "}
                      <code>{item.local_config_digest}</code>
                    </p>
                  </details>
                </li>
              ))}
            </ul>
          )}
          {page.registration_candidates.length > 0 && (
            <ul
              className="settings-runtime-versions"
              aria-label={t("可登记版本", "Versions available to register")}
            >
              {page.registration_candidates.map((item) => (
                <li
                  className="settings-runtime-line"
                  key={`${item.version}/${item.digest}`}
                >
                  <ReleaseIdentity
                    item={item}
                    state={t("已验证", "Verified")}
                  />
                  <button
                    type="button"
                    className="button button-secondary"
                    disabled={actionsDisabled}
                    onClick={() => register(item, page.revision)}
                  >
                    {t("登记 {0}", "Register {0}", [item.version])}
                  </button>
                </li>
              ))}
            </ul>
          )}
          {versions.size > 0 && (
            <ul
              className="settings-runtime-versions"
              aria-label={t("已登记版本", "Registered versions")}
            >
              {[...versions.values()].map((item) => {
                const active = item.id === page.active_id;
                return (
                  <li key={item.id} className="settings-runtime-line">
                    <ReleaseIdentity
                      item={item}
                      state={
                        item.state === "disabled"
                          ? t("已停用", "Disabled")
                          : !item.selectable
                            ? t("当前无法启动", "Cannot start")
                            : active
                              ? t("已选中", "Selected")
                              : t("可启动", "Ready to start")
                      }
                    />
                    {(item.selectable || item.can_activate) && (
                      <div className="settings-runtime-actions">
                        {!active && (
                          <button
                            type="button"
                            className="button button-secondary"
                            disabled={actionsDisabled}
                            onClick={() =>
                              mutation.mutate({
                                action: "activate",
                                artifact_id: item.id,
                                expected_revision: page.revision,
                              })
                            }
                          >
                            {item.state === "disabled"
                              ? t("启用 {0}", "Enable {0}", [item.version])
                              : t("激活 {0}", "Activate {0}", [item.version])}
                          </button>
                        )}
                        {item.selectable && (
                          <button
                            type="button"
                            className="button button-secondary"
                            disabled={actionsDisabled}
                            onClick={() => void disable(item, page.revision)}
                          >
                            {t("停用 {0}", "Disable {0}", [item.version])}
                          </button>
                        )}
                      </div>
                    )}
                  </li>
                );
              })}
            </ul>
          )}
          {query.hasNextPage && (
            <button
              type="button"
              className="button button-secondary"
              disabled={busy}
              onClick={() => void query.fetchNextPage()}
            >
              {t("加载较早版本", "Load older versions")}
            </button>
          )}
        </>
      )}
    </section>
  );
}

function ReleaseIdentity({
  item,
  state,
}: {
  item: Pick<Candidate, "version" | "protocol" | "digest" | "source">;
  state: string;
}) {
  const { t } = useLocale();
  return (
    <div className="settings-runtime-identity">
      <p>
        <strong>{item.version}</strong> · {item.protocol} · {state}
      </p>
      <details>
        <summary>{t("制品详情", "Artifact details")}</summary>
        <p>
          {item.source === "sandboxd"
            ? "sandboxd"
            : t("受信任的制品仓库", "Trusted registry")}
        </p>
        <code>{item.digest}</code>
      </details>
    </div>
  );
}
