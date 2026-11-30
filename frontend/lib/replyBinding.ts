import type { ChatMessage } from "@/lib/api";
import type { ConversationDetail } from "@/lib/conversations";

/**
 * The saved user message that ends this chat without a full reply: nothing
 * after it, or only a reply cut off by a failure. A reply the user stopped
 * partway counts as finished.
 */
export function unansweredTail(messages: ChatMessage[]): ChatMessage | undefined {
  const last = messages.at(-1);
  if (last?.role === "user") return last.id ? last : undefined;
  const prior = messages.at(-2);
  if (last?.role === "assistant" && last.reply_resumable && prior?.role === "user" && prior.id
    && last.reply_to_message_id === prior.id) return prior;
  return undefined;
}

/** Fail closed until the POST stream identifies its persisted user message. */
export function hasDurableReplyForTurn(
  detail: ConversationDetail,
  turn: { sessionId: string; userMessageId: number | null },
): boolean {
  if (detail.session_id !== turn.sessionId || turn.userMessageId === null) return false;
  if (!detail.messages.some(m => m.role === "user" && m.id === turn.userMessageId)) return false;
  return detail.messages.some(m =>
    m.role === "assistant" && m.reply_to_message_id === turn.userMessageId && Boolean(m.content?.trim()) && !m.reply_status,
  );
}
