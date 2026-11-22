import { useLocale } from "../../app/locale";

export function useApprovalReasons(): Record<string, string> {
  const { t } = useLocale();
  return {
    destructive: t(
      "AI 发现此操作可能导致难以恢复的更改。",
      "AI flagged changes that may be difficult to reverse.",
    ),
    sensitive_data: t(
      "AI 发现此操作可能公开敏感信息。",
      "AI flagged possible exposure of sensitive information.",
    ),
    security_boundary: t(
      "AI 发现此操作可能影响权限、安全策略或受保护的工作流。",
      "AI flagged a possible change to permissions, security controls, or protected workflows.",
    ),
    shared_impact: t(
      "AI 发现此操作可能影响其他人或触发有重大影响的自动化。",
      "AI flagged a possible impact on other people or consequential automation.",
    ),
    explicit_authorization: t(
      "AI 判断此次操作需要你明确授权。",
      "AI determined that this action needs your explicit authorization.",
    ),
  };
}
