import { apiHeaders, checkAuthentication } from "@/lib/http";
import { chatRequestError, safeGenerationError } from "@/lib/chatRecovery";
import { leadRequestFlag } from "@/lib/leadPacing";
import type { GoalCardConfirmationResult } from "@/lib/goal-card";

/**
 * Where the backend lives, from the browser's point of view.
 *
 * `next.config.mjs` proxies `/api/*` through the Next.js server to
 * `BACKEND_ORIGIN` (default `http://127.0.0.1:8000`), so a same-origin
 * relative path is *always* correct: locally, over the LAN, or through a
 * single ngrok tunnel on the frontend — the browser never talks to the
 * backend directly, so it never has an origin to get wrong. See "Exposing
 * via ngrok" in the README.
 *
 * `NEXT_PUBLIC_API_BASE_URL` remains as an escape hatch for topologies where
 * that proxy isn't wanted — frontend and backend deployed to genuinely
 * separate hosts in production, for instance. Like all `NEXT_PUBLIC_*`
 * values it is inlined into the client bundle when the server starts (or at
 * `next build`), so changing it needs a restart, never just a reload.
 */
export const API_BASE = process.env.NEXT_PUBLIC_API_BASE_URL ?? "";

export type Role = "user" | "assistant";

export interface ModelRequestInfo {
  stage: string;
  model: string | null;
  request_id: string | null;
  provider?: string | null;
  // Older snapshots kept only IDs and model names; absent details stay unknown.
  recorded_at?: string | null;
  duration_ms?: number | null;
  error_code?: string | null;
  router_calls?: { request: { model: string; messages: { role: string; content: string }[]; max_tokens?: number; reasoning_effort?: string; thinking?: { type?: string }; temperature?: number }; response?: { model?: string; content?: string; reasoning_content?: string; finish_reason?: string; error_code?: string }; request_id?: string; http_status?: number; duration_ms?: number }[];
}

export interface MessageRequests {
  user_sent_at: string | null;
  assistant_created_at: string | null;
  requests: ModelRequestInfo[];
}

export interface ChatMessage {
  request_records?: MessageRequests | null;
  id?: number | null;
  reply_to_message_id?: number | null;
  role: Role;
  created_at?: string | null;
  content: string;
  /** Transient SSE presentation state; never sent back as conversation history. */
  stream_phase?: "lead" | "body";
  stream_lead_length?: number;
  reply_status?: "interrupted" | "incomplete" | null;
  /** Cut off by a failure rather than stopped by the user; rewritten on reopen. */
  reply_resumable?: boolean;
  /** Held because it claimed a save the database did not show. */
  reply_save_unverified?: boolean;
  /** Provider-supplied thinking, disclosed separately from the final answer. */
  reasoning_content?: string | null;
  model_name?: string | null;
  routing_reasoning_content?: string | null;
  router_model_name?: string | null;
  timing?: {
    reply_thinking_ms: number | null;
    reply_generation_ms: number | null;
    router_processing_ms: number | null;
  } | null;
}

export interface ChatRequest {
  message: string;
  generation_id?: string;
  retry_of_message_id?: number;
  /** Answer this saved, still unanswered user message without saving it again. */
  resume_of_message_id?: number;
  session_id?: string | null;
  provider?: "claude" | "deepseek" | "doubao";
  /** Pin a module and skip the router, e.g. "module_3". */
  module?: string;
  metadata?: Record<string, string>;
  /** An admin's own choice for the fast opening; the server ignores it for members. */
  reply_lead?: boolean;
}

export interface ChatResponse {
  session_id: string;
  reply: string;
  reasoning_content: string;
  routing_reasoning_content: string;
  router_model_name: string;
  provider: string;
  model: string;
  reply_module: string;
  next_module: string | null;
  routing_pending: boolean;
  routed_by: string;
  usage: Record<string, number>;
}

/** Module names the backend accepts for `ChatRequest.module`. */
export async function listModules(): Promise<string[]> {
  const res = await fetch(`${API_BASE}/api/modules`, { headers: apiHeaders() });
  if (!res.ok) throw new Error(`Could not load modules (${res.status})`);
  return (await res.json()).modules;
}

/** Non-streaming call — one request, one full reply. */
export async function sendChat(body: ChatRequest): Promise<ChatResponse> {
  const res = await fetch(`${API_BASE}/api/chat`, {
    method: "POST",
    headers: apiHeaders({ json: true }),
    body: JSON.stringify(body),
  });
  if (!res.ok) {
    throw new Error(chatRequestError(res.status));
  }
  return res.json();
}

export interface RoutingMeta {
  goal_card_confirmation?: GoalCardConfirmationResult;
  session_id: string;
  user_message_id: number;
  user_created_at?: string;
  assistant_created_at?: string;
  provider: string;
  model: string;
  /** Module that generated the latest visible assistant reply. */
  reply_module: string;
  /** Durable module pointer for the next user turn. */
  next_module: string | null;
  routing_pending: boolean;
  routed_by: string;
}

export interface StreamHandlers {
  /** Pause between the visible opening and its continuation in one reply. */
  onRetry?: (value: { retrying: boolean; attempt: number; max_retries: number; generation_id: string }) => void;
  onReplyWait?: (value: { waiting: boolean; generation_id: string }) => void;
  onCancelled?: () => void;
  /**
   * Fired one or more times before the deltas start. The stream emits meta in
   * two parts: the route sends `session_id`/`provider` immediately, then the
   * graph's analyze_intent node sends `reply_module`/`routed_by` once it has
   * decided. The eventual `next_module` arrives through conversation sync
   * after the background Router Agent completes.
   * Merge them rather than expecting a single complete object.
   */
  onMeta?: (meta: Partial<RoutingMeta>) => void;
  onReasoningDelta?: (text: string) => void;
  onRoutingReasoning?: (text: string, model: string) => void;
  onDelta?: (text: string, phase?: "lead" | "body") => void;
  onDone?: () => void;
  onPersisted?: (saved: boolean) => void;
  onError?: (message: string) => void;
}

/**
 * Streaming call. EventSource can't issue a POST, so this reads the SSE body
 * off `fetch` directly and parses `event:` / `data:` frames by hand.
 */
export async function streamChat(
  body: ChatRequest,
  handlers: StreamHandlers,
  signal?: AbortSignal,
): Promise<void> {
  const res = await fetch(`${API_BASE}/api/chat/stream`, {
    method: "POST",
    headers: apiHeaders({ json: true }),
    body: JSON.stringify({ ...body, reply_lead: body.reply_lead ?? leadRequestFlag() }),
    signal,
  });
  checkAuthentication(res);

  if (!res.ok || !res.body) {
    // Another tab already answered it (or the user wrote again): nothing to do.
    if (body.resume_of_message_id && res.status === 409) {
      handlers.onPersisted?.(false);
      return;
    }
    let message = chatRequestError(res.status);
    if (body.retry_of_message_id && res.status === 409) {
      const result = await res.json().catch(() => null);
      if (typeof result?.detail === "string") message = result.detail;
    }
    if (body.metadata?.goal_card_action === "confirm") {
      if (res.status === 409) {
        const result = await res.json().catch(() => null);
        if (typeof result?.detail === "string") message = result.detail;
      }
      handlers.onMeta?.({goal_card_confirmation: {
        card_id: body.metadata.goal_card_id, revision: Number(body.metadata.goal_card_revision),
        user_message_id: null, request_id: body.generation_id, saved: false, message,
      }});
    }
    handlers.onError?.(message);
    return;
  }

  const reader = res.body.getReader();
  const decoder = new TextDecoder();
  let buffer = "";
  let replyReceived = false;
  let generationError: string | null = null;

  try { while (true) {
    const { done, value } = await reader.read();
    if (done) throw new Error(generationError ?? "连接已中断，原文已保留。请检查记录后重新尝试。");
    buffer += decoder.decode(value, { stream: true });
    buffer = buffer.replace(/\r\n/g, "\n");

    // SSE frames are separated by a blank line.
    const frames = buffer.split("\n\n");
    buffer = frames.pop() ?? "";

    for (const frame of frames) {
      let event = "message";
      const dataLines: string[] = [];
      for (const line of frame.split("\n")) {
        if (line.startsWith("event:")) event = line.slice(6).trim();
        else if (line.startsWith("data:")) dataLines.push(line.slice(5).trim());
      }
      if (dataLines.length === 0) continue;

      const payload = JSON.parse(dataLines.join("\n"));
      switch (event) {
        case "retry":
          if (typeof payload.retrying === "boolean" && typeof payload.generation_id === "string"
            && Number.isInteger(payload.attempt) && payload.attempt >= 1 && payload.attempt <= 5
            && payload.max_retries === 5) handlers.onRetry?.(payload);
          break;
        case "reply_wait":
          if (typeof payload.waiting === "boolean" && typeof payload.generation_id === "string") {
            handlers.onReplyWait?.(payload);
          }
          break;
        case "done":
          handlers.onMeta?.(payload as Partial<RoutingMeta>);
          handlers.onDone?.();
          break;
        case "meta":
          handlers.onMeta?.(payload as Partial<RoutingMeta>);
          break;
        case "delta":
          if (typeof payload.text === "string" && payload.text.trim()) replyReceived = true;
          handlers.onDelta?.(payload.text, payload.phase === "lead" ? "lead" : "body");
          break;
        case "reasoning_delta":
          handlers.onReasoningDelta?.(payload.text);
          break;
        case "routing_reasoning":
          handlers.onRoutingReasoning?.(payload.text, payload.model ?? "");
          break;
        case "error":
          generationError = safeGenerationError(payload.detail, payload.code);
          handlers.onError?.(generationError);
          break;
        case "persisted":
          handlers.onDone?.();
          handlers.onPersisted?.(payload.saved === true);
          if (payload.saved === false) {
            if (replyReceived) {
              const saveError = "回复已生成，但保存失败，请先复制回复后再刷新。";
              handlers.onError?.(generationError ? `${generationError}\n${saveError}` : saveError);
            } else if (!generationError) {
              handlers.onError?.("模型未返回回复正文，请稍后重试或切换模型。");
            }
          }
          return;
        case "cancelled":
          handlers.onCancelled?.();
          handlers.onDone?.();
          return;
      }
    }
  } } catch (error) {
    // A later EOF/network error must not hide the upstream failure already shown.
    if (generationError && !signal?.aborted) throw new Error(generationError);
    throw error;
  } finally { await reader.cancel().catch(() => {}); reader.releaseLock(); }
}

export async function cancelGeneration(generationId: string): Promise<{ status: "cancelled" | "stopping" | "finalizing" | "finished" }> {
  const res = await fetch(`${API_BASE}/api/chat/cancel`, {
    method: "POST", headers: apiHeaders({ json: true }),
    body: JSON.stringify({ generation_id: generationId }), signal: AbortSignal.timeout(12000),
  });
  checkAuthentication(res);
  if (!res.ok) throw new Error("停止请求未确认，请重试。当前回复可能仍在生成。");
  return res.json();
}

/** Timing/status can arrive after identical streamed text; keep that enrichment. */
export function sameMessageTiming(a: ChatMessage, b: ChatMessage): boolean {
  return (a.id ?? null) === (b.id ?? null)
    && (a.reply_status ?? null) === (b.reply_status ?? null)
    && (a.timing?.reply_thinking_ms ?? null) === (b.timing?.reply_thinking_ms ?? null)
    && (a.timing?.reply_generation_ms ?? null) === (b.timing?.reply_generation_ms ?? null)
    && (a.timing?.router_processing_ms ?? null) === (b.timing?.router_processing_ms ?? null);
}
