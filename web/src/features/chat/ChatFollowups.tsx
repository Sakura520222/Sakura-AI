import { useLocale } from "../../app/locale";

export type FollowupDelivery = "steer" | "queue";

export interface ChatFollowup {
  id: string;
  message: string;
  delivery: FollowupDelivery;
  state: "pending" | "delivered" | "cancelled";
}

export function ChatFollowups({
  items,
  blocked,
  editable,
  cancelling,
  onCancel,
  onRetry,
}: {
  items: ChatFollowup[];
  blocked: string | null;
  editable: boolean;
  cancelling: string | undefined;
  onCancel: (id: string) => void;
  onRetry: () => void;
}) {
  const { t } = useLocale();
  if (!items.length) return null;
  return (
    <ul
      className="chat-followups"
      aria-label={t("待处理的后续消息", "Pending follow-ups")}
    >
      {items.map((item) => (
        <li key={item.id}>
          <div>
            <span className="chat-followup-status">
              {item.delivery === "queue"
                ? t("已排队", "Queued")
                : t("等待引导", "Steering pending")}
            </span>
            <p>{item.message}</p>
          </div>
          {editable && (
            <div className="chat-actions">
              {blocked === item.id && (
                <button type="button" className="button" onClick={onRetry}>
                  {t("重试此消息", "Retry message")}
                </button>
              )}
              <button
                type="button"
                className="button"
                disabled={cancelling === item.id}
                onClick={() => onCancel(item.id)}
              >
                {t("移除", "Remove")}
              </button>
            </div>
          )}
        </li>
      ))}
    </ul>
  );
}
