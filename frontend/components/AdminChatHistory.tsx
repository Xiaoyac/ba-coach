"use client";

import { Fragment, useEffect, useLayoutEffect, useMemo, useRef, useState, type ReactNode } from "react";
import ConversationShareModal from "@/components/ConversationShareModal";
import MessageRow from "@/components/MessageRow";
import {
  ArrowLeftMark,
  CalendarMark,
  ChatBubbleMark,
  ChevronLeftMark,
  ChevronRightMark,
  CloseMark,
  DownloadMark,
  SearchMark,
} from "@/components/icons";
import type { KnowledgeReferenceSource } from "@/components/KnowledgeReferenceDetails";
import { createAccountShare, fetchAccountConversations, fetchAccountMessageDebug, type AdminAccountItem } from "@/lib/adminAccounts";
import type { ChatMessage } from "@/lib/api";
import type { ConversationDetail } from "@/lib/conversations";

const WEEKDAYS = ["一", "二", "三", "四", "五", "六", "日"];

/** Local calendar day as "YYYY-MM-DD"; also used in element ids. */
function dayKey(value: string | Date): string {
  const date = new Date(value);
  const pad = (n: number) => String(n).padStart(2, "0");
  return `${date.getFullYear()}-${pad(date.getMonth() + 1)}-${pad(date.getDate())}`;
}

function dayLabel(value: string): string {
  const date = new Date(value);
  return date.toLocaleDateString("zh-CN", {
    year: date.getFullYear() === new Date().getFullYear() ? undefined : "numeric",
    month: "long", day: "numeric", weekday: "long",
  });
}

function stamp(value: string): string {
  return new Date(value).toLocaleString("zh-CN", {
    month: "numeric", day: "numeric", hour: "2-digit", minute: "2-digit",
  });
}

type Entry = { key: string; chat: ConversationDetail; message: ChatMessage; day: string | null };

function fullTime(value: string | Date): string {
  return new Date(value).toLocaleString("zh-CN", {
    year: "numeric", month: "2-digit", day: "2-digit", hour: "2-digit", minute: "2-digit",
  });
}

function clock(value: string): string {
  return new Date(value).toLocaleTimeString("zh-CN", { hour: "2-digit", minute: "2-digit" });
}

/** One line of a message, for the export bar. */
function gist(entry: Entry): string {
  const flat = entry.message.content.replace(/\*\*|`|^#+\s|\|/gm, " ").replace(/\s+/g, " ").trim();
  return flat.length > 14 ? `${flat.slice(0, 14)}…` : flat || "（空消息）";
}

/** The picked messages as a Markdown transcript, with day and conversation headings. */
function toMarkdown(account: AdminAccountItem, name: string, picked: Entry[], several: boolean): string {
  const first = picked[0].message.created_at;
  const last = picked[picked.length - 1].message.created_at;
  const lines = [`# ${name} 的聊天记录`, "", `- 登录账号：${account.username}`];
  if (account.research_id) lines.push(`- 被试编号：${account.research_id}`);
  lines.push(
    `- 范围：${first ? fullTime(first) : "未知"} 至 ${last ? fullTime(last) : "未知"}，共 ${picked.length} 条消息`,
    `- 导出时间：${fullTime(new Date())}`,
    "",
  );
  let chat: string | null = null;
  let day: string | null = null;
  for (const entry of picked) {
    if (several && entry.chat.session_id !== chat) {
      chat = entry.chat.session_id;
      lines.push(`## 对话：${entry.chat.title || "未命名对话"}`, "");
    }
    if (entry.day && entry.day !== day) {
      day = entry.day;
      lines.push(`### ${new Date(entry.message.created_at!).toLocaleDateString("zh-CN", {
        year: "numeric", month: "long", day: "numeric", weekday: "long",
      })}`, "");
    }
    const speaker = entry.message.role === "user" ? name : entry.message.role === "assistant" ? "教练" : entry.message.role;
    lines.push(`**${speaker}**${entry.message.created_at ? ` · ${clock(entry.message.created_at)}` : ""}`, "",
      entry.message.content.trim(), "");
  }
  return lines.join("\n");
}

function download(filename: string, text: string) {
  const url = URL.createObjectURL(new Blob([text], { type: "text/markdown;charset=utf-8" }));
  const link = document.createElement("a");
  link.href = url;
  link.download = filename;
  link.click();
  URL.revokeObjectURL(url);
}

/** A short excerpt around the first hit, with every hit marked. */
function excerpt(text: string, needle: string): ReactNode {
  // Drop markdown markers so an excerpt reads as the bubble does.
  const flat = text.replace(/\*\*|`|^#+\s|\|/gm, " ").replace(/^\s*-{3,}\s*$/gm, "").replace(/\s+/g, " ").trim();
  const at = flat.toLowerCase().indexOf(needle);
  const start = Math.max(0, at - 18);
  const slice = (start > 0 ? "…" : "") + flat.slice(start, start + 80) + (start + 80 < flat.length ? "…" : "");
  const parts = slice.split(new RegExp(`(${needle.replace(/[.*+?^${}()|[\]\\]/g, "\\$&")})`, "ig"));
  return parts.map((part, i) => part.toLowerCase() === needle
    ? <mark key={i} className="rounded bg-accent-wash px-0.5 text-accent-ink">{part}</mark>
    : <Fragment key={i}>{part}</Fragment>);
}

/** Month grid in the WeChat manner: only days that have messages can be picked. */
function DatePicker({ days, initial, onPick }: { days: Set<string>; initial: string; onPick: (day: string) => void }) {
  const sorted = useMemo(() => [...days].sort(), [days]);
  const [month, setMonth] = useState(() => initial.slice(0, 7));
  const [year, monthIndex] = month.split("-").map(Number);
  const lead = (new Date(year, monthIndex - 1, 1).getDay() + 6) % 7;
  const length = new Date(year, monthIndex, 0).getDate();
  const first = sorted[0]?.slice(0, 7) ?? month;
  const last = sorted[sorted.length - 1]?.slice(0, 7) ?? month;
  function shift(delta: number) {
    const date = new Date(year, monthIndex - 1 + delta, 1);
    setMonth(dayKey(date).slice(0, 7));
  }
  return (
    <div className="w-[17.5rem] max-w-[calc(100vw-2rem)] rounded-2xl border border-line bg-panel p-4 depth-float">
      <div className="mb-3 flex items-center justify-between">
        <button type="button" onClick={() => shift(-1)} disabled={month <= first} aria-label="上个月"
          className="grid h-8 w-8 place-items-center rounded-full text-ink-muted hover:bg-raised disabled:opacity-30 disabled:hover:bg-transparent">
          <ChevronLeftMark className="h-4 w-4" />
        </button>
        <p className="text-sm font-medium text-ink">{year} 年 {monthIndex} 月</p>
        <button type="button" onClick={() => shift(1)} disabled={month >= last} aria-label="下个月"
          className="grid h-8 w-8 place-items-center rounded-full text-ink-muted hover:bg-raised disabled:opacity-30 disabled:hover:bg-transparent">
          <ChevronRightMark className="h-4 w-4" />
        </button>
      </div>
      <div className="grid grid-cols-7 gap-y-1 text-center">
        {WEEKDAYS.map((label) => <span key={label} className="pb-1 text-[0.66rem] text-ink-faint">{label}</span>)}
        {Array.from({ length: lead }, (_, i) => <span key={`lead-${i}`} />)}
        {Array.from({ length }, (_, i) => {
          const key = `${month}-${String(i + 1).padStart(2, "0")}`;
          const active = days.has(key);
          return (
            <button key={key} type="button" disabled={!active} onClick={() => onPick(key)}
              aria-label={active ? `跳到 ${monthIndex} 月 ${i + 1} 日` : undefined}
              className={`mx-auto grid h-8 w-8 place-items-center rounded-full text-[0.8rem] transition-colors duration-200 ${
                active ? "font-medium text-ink hover:bg-accent-wash hover:text-accent-ink" : "cursor-default text-ink-faint/50"
              } ${key === initial ? "bg-accent-wash text-accent-ink" : ""}`}>
              {i + 1}
            </button>
          );
        })}
      </div>
      <p className="mt-3 text-center text-[0.66rem] text-ink-faint">有聊天的日期可以点击</p>
    </div>
  );
}

/**
 * Read-only view of one account's whole chat history as a single timeline,
 * with WeChat-style keyword search and jump-to-date.
 */
export default function AdminChatHistory({
  account: initialAccount,
  sessionId,
  onClose,
}: {
  account: AdminAccountItem;
  /** Show only this chat of the account; export and share links work as usual. */
  sessionId?: string;
  onClose: () => void;
}) {
  const [account, setAccount] = useState(initialAccount);
  // 调试详情 under each reply: chunks, mediator advice and requests load when a panel is opened.
  const accountId = account.id;
  const debugSource = useMemo<KnowledgeReferenceSource>(() => ({
    kind: "remote",
    load: (messageId, signal) => fetchAccountMessageDebug(accountId, messageId, signal),
  }), [accountId]);
  const [chats, setChats] = useState<ConversationDetail[] | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [query, setQuery] = useState("");
  const [pickingDate, setPickingDate] = useState(false);
  const [flash, setFlash] = useState<string | null>(null);
  // Export mode: click one message as the start and another as the end.
  const [exporting, setExporting] = useState(false);
  const [rangeStart, setRangeStart] = useState<string | null>(null);
  const [rangeEnd, setRangeEnd] = useState<string | null>(null);
  // The picked range can also go out as a share link, in a dialog on top of this one.
  const [sharing, setSharing] = useState(false);
  const shareLayer = useRef<HTMLDivElement>(null);
  const scroller = useRef<HTMLDivElement>(null);

  useEffect(() => {
    const controller = new AbortController();
    fetchAccountConversations(initialAccount.id, controller.signal)
      .then((result) => {
        setAccount(result.account);
        setChats(sessionId ? result.conversations.filter((chat) => chat.session_id === sessionId) : result.conversations);
      })
      .catch((err) => {
        if (!controller.signal.aborted) setError(err instanceof Error ? err.message : String(err));
      });
    return () => controller.abort();
  }, [initialAccount.id, sessionId]);

  // Open at the newest message, the way the chat itself does.
  useLayoutEffect(() => {
    if (chats && scroller.current) scroller.current.scrollTop = scroller.current.scrollHeight;
  }, [chats]);

  const entries = useMemo<Entry[]>(() => (chats ?? []).flatMap((chat) =>
    chat.messages.map((message, index) => ({
      key: `${chat.session_id}-${message.id ?? index}`,
      chat,
      message,
      day: message.created_at ? dayKey(message.created_at) : null,
    }))), [chats]);
  const days = useMemo(() => new Set(entries.flatMap((entry) => entry.day ? [entry.day] : [])), [entries]);
  const needle = query.trim().toLowerCase();
  const hits = useMemo(() => needle
    ? entries.filter((entry) => entry.message.content.toLowerCase().includes(needle)).reverse()
    : [], [entries, needle]);
  const searching = needle.length > 0;

  const position = useMemo(() => new Map(entries.map((entry, index) => [entry.key, index])), [entries]);
  const ends = [rangeStart, rangeEnd ?? rangeStart].map((key) => (key === null ? -1 : position.get(key) ?? -1));
  const low = Math.min(...ends);
  const high = Math.max(...ends);
  const picked = low >= 0 ? entries.slice(low, high + 1) : [];
  const inRange = (key: string) => {
    const at = position.get(key);
    return at !== undefined && low >= 0 && at >= low && at <= high;
  };
  // A share link holds messages of one conversation only; Markdown has no such limit.
  const crossing = picked.some((entry) => entry.chat.session_id !== picked[0].chat.session_id);
  const firstId = picked[0]?.message.id;
  const lastId = picked[picked.length - 1]?.message.id;
  const shareRange = picked.length > 0 && !crossing && typeof firstId === "number" && typeof lastId === "number"
    ? { sessionId: picked[0].chat.session_id, firstMessageId: firstId, lastMessageId: lastId }
    : null;

  function closeExport() {
    setExporting(false);
    setRangeStart(null);
    setRangeEnd(null);
  }

  /** First click sets the start, second the end; a third starts over. */
  function pick(key: string) {
    if (rangeStart === null || rangeEnd !== null) {
      setRangeStart(key);
      setRangeEnd(null);
    } else {
      setRangeEnd(key);
    }
  }

  function exportPicked() {
    if (!picked.length) return;
    const span = [picked[0], picked[picked.length - 1]]
      .map((entry) => entry.day?.replaceAll("-", "") ?? "").filter(Boolean);
    const range = span.length ? `_${[...new Set(span)].join("-")}` : "";
    download(`${account.research_id || account.username}_聊天记录${range}.md`,
      toMarkdown(account, account.nickname ?? account.username, picked, (chats?.length ?? 0) > 1));
  }

  useEffect(() => {
    function onKeyDown(event: KeyboardEvent) {
      if (event.key !== "Escape") return;
      if (sharing) {
        // The share dialog on top closes itself. When focus has drifted off it (its button
        // is disabled while a link is being made), hand the key to it all the same.
        if (!shareLayer.current?.contains(event.target as Node)) {
          event.stopPropagation();
          shareLayer.current?.querySelector('[role="dialog"]')
            ?.dispatchEvent(new KeyboardEvent("keydown", { key: "Escape", bubbles: true, cancelable: true }));
        }
        return;
      }
      // Capture phase: the account manager underneath must not close as well.
      event.stopPropagation();
      if (pickingDate) setPickingDate(false);
      else if (searching) setQuery("");
      else if (exporting) {
        setExporting(false);
        setRangeStart(null);
        setRangeEnd(null);
      }
      else onClose();
    }
    document.addEventListener("keydown", onKeyDown, true);
    return () => document.removeEventListener("keydown", onKeyDown, true);
  }, [exporting, onClose, pickingDate, searching, sharing]);

  useEffect(() => {
    const layer = shareLayer.current;
    if (!sharing || !layer) return;
    // Once the share dialog has handled Escape, nothing underneath should hear it.
    const stop = (event: KeyboardEvent) => { if (event.key === "Escape") event.stopPropagation(); };
    layer.addEventListener("keydown", stop);
    return () => layer.removeEventListener("keydown", stop);
  }, [sharing]);

  /** Scroll only the transcript; scrollIntoView would also move the sheet and hide its header. */
  function reveal(elementId: string, highlight?: string) {
    const box = scroller.current;
    const target = document.getElementById(elementId);
    if (!box || !target) return;
    const rect = target.getBoundingClientRect();
    // A day starts at the top; a search hit sits in the middle with its context around it.
    const inset = highlight ? Math.max(16, (box.clientHeight - rect.height) / 2) : 16;
    const top = rect.top - box.getBoundingClientRect().top + box.scrollTop - inset;
    box.scrollTo({ top, behavior: "smooth" });
    if (highlight) {
      setFlash(highlight);
      window.setTimeout(() => setFlash((current) => (current === highlight ? null : current)), 500);
    }
  }

  const name = account.nickname ?? account.username;
  const several = (chats?.length ?? 0) > 1;
  const newestDay = entries.length ? entries[entries.length - 1].day ?? dayKey(new Date()) : dayKey(new Date());
  let previousDay: string | null = null;

  return (
    <div className="zen-overlay-enter fixed inset-0 z-[60] flex items-center justify-center p-0 sm:p-4">
      <button
        type="button"
        aria-label="关闭聊天记录"
        onClick={onClose}
        className="absolute inset-0 bg-canvas/80 backdrop-blur-md"
      />
      <section
        role="dialog"
        aria-modal="true"
        aria-labelledby="chat-history-title"
        className="relative flex h-dvh w-full max-w-5xl flex-col overflow-hidden bg-panel depth-panel sm:h-[min(880px,calc(100dvh-2rem))] sm:rounded-[28px] sm:border sm:border-line"
      >
        <header className="shrink-0 border-b border-line px-4 pb-3 pt-3.5 sm:px-6">
          <div className="flex items-center gap-3">
            <button
              type="button"
              onClick={onClose}
              className="grid h-9 w-9 shrink-0 place-items-center rounded-full text-ink-muted transition-colors duration-300 hover:bg-raised hover:text-ink"
              aria-label="返回账号管理"
            >
              <ArrowLeftMark className="h-4 w-4" />
            </button>
            <span
              aria-hidden="true"
              className="grid h-10 w-10 shrink-0 place-items-center rounded-full bg-accent-wash text-sm font-medium text-accent-ink"
            >
              {Array.from(name)[0]?.toUpperCase()}
            </span>
            <div className="min-w-0 flex-1">
              <h2 id="chat-history-title" className="truncate text-[0.95rem] font-medium text-ink">
                {name} 的聊天记录
              </h2>
              <p className="mt-0.5 truncate text-[0.7rem] text-ink-faint">
                <span className="font-mono">@{account.username}</span>
                {account.research_id && <> · 被试编号 <span className="font-mono">{account.research_id}</span></>}
                {chats && <> · {entries.length} 条消息{several && <> · {chats.length} 段对话</>}</>}
                {sessionId && chats?.[0] && <> · {chats[0].title || "未命名对话"}</>}
              </p>
            </div>
            <span className="hidden shrink-0 rounded-full bg-raised px-2.5 py-1 text-[0.62rem] tracking-[0.12em] text-ink-muted sm:inline">
              只读
            </span>
            <button
              type="button"
              onClick={onClose}
              aria-label="关闭"
              className="grid h-9 w-9 shrink-0 place-items-center rounded-full text-ink-muted transition-colors duration-300 hover:bg-raised hover:text-ink"
            >
              <CloseMark className="h-4 w-4" />
            </button>
          </div>

          <div className="relative mt-3 flex items-center gap-2">
            <label className="flex min-w-0 flex-1 items-center gap-2 rounded-full border border-line bg-canvas/50 px-3.5 py-2 text-ink-faint">
              <SearchMark className="h-4 w-4 shrink-0" />
              <input
                value={query}
                onChange={(event) => { setQuery(event.target.value); setPickingDate(false); }}
                placeholder="搜索聊天内容"
                aria-label="搜索聊天内容"
                disabled={!entries.length}
                className="min-w-0 flex-1 bg-transparent text-sm text-ink placeholder:text-ink-faint focus:outline-none"
              />
              {query && (
                <button type="button" onClick={() => setQuery("")} aria-label="清除搜索"
                  className="grid h-5 w-5 place-items-center rounded-full text-ink-muted hover:bg-raised">
                  <CloseMark className="h-3 w-3" />
                </button>
              )}
            </label>
            <button
              type="button"
              aria-expanded={pickingDate}
              disabled={!entries.length}
              onClick={() => setPickingDate((open) => !open)}
              className={`inline-flex shrink-0 items-center gap-1.5 rounded-full border px-3.5 py-2 text-sm transition-colors duration-200 disabled:opacity-40 ${
                pickingDate ? "border-accent-edge bg-accent-wash text-accent-ink" : "border-line text-ink-muted hover:bg-raised hover:text-ink"
              }`}
            >
              <CalendarMark className="h-4 w-4" />
              日期
            </button>
            <button
              type="button"
              aria-pressed={exporting}
              disabled={!entries.length}
              onClick={() => (exporting ? closeExport() : setExporting(true))}
              className={`inline-flex shrink-0 items-center gap-1.5 rounded-full border px-3.5 py-2 text-sm transition-colors duration-200 disabled:opacity-40 ${
                exporting ? "border-accent-edge bg-accent-wash text-accent-ink" : "border-line text-ink-muted hover:bg-raised hover:text-ink"
              }`}
            >
              <DownloadMark className="h-4 w-4" />
              导出
            </button>
            {pickingDate && (
              <>
                <button type="button" aria-label="关闭日期选择" className="fixed inset-0 z-10 cursor-default" onClick={() => setPickingDate(false)} />
                <div className="absolute right-0 top-full z-20 mt-2">
                  <DatePicker
                    days={days}
                    initial={newestDay}
                    onPick={(day) => { setPickingDate(false); reveal(`admin-day-${day}`); }}
                  />
                </div>
              </>
            )}
          </div>

          {exporting && (
            <div className="mt-3 flex flex-wrap items-center gap-x-2 gap-y-2 rounded-2xl border border-line bg-canvas/50 px-3.5 py-2.5 text-xs">
              <span className="text-ink-faint">导出范围</span>
              {[{ label: "开始", key: rangeStart, index: low }, { label: "结束", key: rangeEnd, index: high }].map((end, i) => (
                <Fragment key={end.label}>
                  {i === 1 && <span className="text-ink-faint">→</span>}
                  <span className={`inline-flex min-w-0 max-w-[16rem] items-center gap-1.5 rounded-full px-2.5 py-1 ${
                    end.key ? "bg-panel text-ink" : "text-ink-faint"
                  }`}>
                    <span className="shrink-0 text-ink-muted">{end.label}</span>
                    {end.key && end.index >= 0 ? (
                      <span className="truncate">
                        {entries[end.index].message.created_at && `${stamp(entries[end.index].message.created_at!)} · `}
                        {gist(entries[end.index])}
                      </span>
                    ) : (
                      <span className="truncate">{i === 0 || rangeStart ? "点一条消息" : "先选开始"}</span>
                    )}
                  </span>
                </Fragment>
              ))}
              <span className="ml-auto flex items-center gap-2">
                {picked.length > 0 && <span className="text-ink-faint">共 {picked.length} 条</span>}
                {rangeStart && (
                  <button type="button" onClick={() => { setRangeStart(null); setRangeEnd(null); }}
                    className="rounded-full px-2.5 py-1 text-ink-muted hover:bg-raised hover:text-ink">
                    清除
                  </button>
                )}
                <button type="button" disabled={!picked.length} onClick={exportPicked}
                  className="rounded-full border border-accent-edge bg-accent-wash px-3.5 py-1.5 font-medium text-accent-ink transition-colors duration-200 hover:bg-raised disabled:cursor-not-allowed disabled:opacity-40">
                  导出 Markdown
                </button>
                <button type="button" disabled={!shareRange} onClick={() => setSharing(true)}
                  className="rounded-full border border-accent-edge bg-accent-wash px-3.5 py-1.5 font-medium text-accent-ink transition-colors duration-200 hover:bg-raised disabled:cursor-not-allowed disabled:opacity-40">
                  分享链接
                </button>
              </span>
              {crossing && (
                <p className="basis-full text-ink-faint">
                  所选范围跨了两段对话。分享链接一次只能包含同一段对话里的消息，导出 Markdown 不受影响。
                </p>
              )}
            </div>
          )}
        </header>

        <div className="relative min-h-0 flex-1">
          <div ref={scroller} className="zen-scroll h-full overflow-y-auto px-3 py-6 sm:px-8">
            {error ? (
              <p role="alert" className="py-10 text-center text-sm text-alert-ink">{error}</p>
            ) : chats === null ? (
              <div className="mx-auto max-w-3xl space-y-5 py-2" aria-busy="true">
                {[0.55, 0.8, 0.4, 0.7].map((width, i) => (
                  <div key={i} className={`flex ${i % 2 === 0 ? "justify-end" : ""}`}>
                    <div className="h-12 animate-pulse rounded-2xl bg-raised/70" style={{ width: `${width * 100}%` }} />
                  </div>
                ))}
              </div>
            ) : entries.length === 0 ? (
              <div className="grid h-full place-items-center text-center text-ink-faint">
                <div>
                  <ChatBubbleMark className="mx-auto h-7 w-7 opacity-60" />
                  <p className="mt-3 text-xs">这个账号还没有聊过天</p>
                </div>
              </div>
            ) : (
              <div className="space-y-5 sm:space-y-6">
                <p className="pb-2 text-center text-[0.68rem] text-ink-faint">— 聊天记录从这里开始 —</p>
                {chats.map((chat) => (
                  <section key={chat.session_id} aria-label={chat.title || "未命名对话"}>
                    {several && chat.messages.length > 0 && (
                      <div className="mx-auto max-w-3xl pb-2.5 pt-4 text-center sm:pb-3">
                        <span className="inline-block max-w-full truncate rounded-full bg-raised px-3.5 py-1.5 text-[0.7rem] text-ink-muted">
                          新对话 · {chat.title || "未命名对话"}
                        </span>
                      </div>
                    )}
                    {chat.messages.map((message, index) => {
                      const key = `${chat.session_id}-${message.id ?? index}`;
                      const day = message.created_at ? dayKey(message.created_at) : null;
                      const newDay = day !== null && day !== previousDay;
                      if (day !== null) previousDay = day;
                      return (
                        <Fragment key={key}>
                          {newDay && (
                            <div id={`admin-day-${day}`} role="separator"
                              className="mx-auto flex max-w-3xl items-center gap-3 pb-2.5 pt-5 text-[0.68rem] text-ink-faint sm:pb-3 sm:pt-6">
                              <span className="h-px flex-1 bg-line" />
                              {dayLabel(message.created_at!)}
                              <span className="h-px flex-1 bg-line" />
                            </div>
                          )}
                          <div id={`admin-msg-${key}`}
                            onClick={exporting ? (event) => {
                              // The copy button inside a row still copies instead of picking.
                              // Neither does anything inside an opened 调试详情 panel.
                              if (!(event.target as HTMLElement).closest('button, a, summary, [role="region"]')) pick(key);
                            } : undefined}
                            // Spacing is padding, not margin, so a picked range tints as one block.
                            className={`-mx-3 px-3 py-2.5 transition-colors duration-200 sm:-mx-8 sm:px-8 sm:py-3 ${
                              flash === key || (exporting && inRange(key))
                                ? "bg-[color-mix(in_srgb,var(--tint)_4%,transparent)]"
                                : exporting ? "cursor-pointer hover:bg-[color-mix(in_srgb,var(--tint)_3%,transparent)]" : "bg-transparent"
                            }`}>
                            {exporting && (key === entries[low]?.key || key === entries[high]?.key) && (
                              <p className="mx-auto max-w-5xl pb-1 text-[0.66rem] font-medium text-accent-ink">
                                {low === high ? "导出开始 · 结束" : key === entries[low].key ? "导出开始" : "导出结束"}
                              </p>
                            )}
                            <MessageRow
                              message={message}
                              pending={false}
                              routingPending={false}
                              animate={false}
                              showDiagnostics
                              knowledgeSource={debugSource}
                            />
                          </div>
                        </Fragment>
                      );
                    })}
                  </section>
                ))}
                <p className="pt-6 text-center text-[0.68rem] text-ink-faint">
                  — 以上是{sessionId ? "这段对话的" : ""}全部记录 · 只读查看，不会通知用户，也不会改动对话 —
                </p>
              </div>
            )}
          </div>

          {searching && (
            <div className="zen-scroll absolute inset-0 overflow-y-auto bg-panel px-3 py-4 sm:px-8" aria-label="搜索结果">
              <p className="mx-auto max-w-3xl px-2 pb-3 text-[0.7rem] text-ink-faint">
                {hits.length ? `找到 ${hits.length} 条相关消息，点击跳到原文` : "没有找到相关消息"}
              </p>
              <ul className="mx-auto max-w-3xl space-y-1">
                {hits.map((hit) => (
                  <li key={hit.key}>
                    <button
                      type="button"
                      onClick={() => { setQuery(""); requestAnimationFrame(() => reveal(`admin-msg-${hit.key}`, hit.key)); }}
                      className="flex w-full items-start gap-3 rounded-2xl px-3 py-3 text-left transition-colors duration-200 hover:bg-raised"
                    >
                      <span className={`mt-0.5 shrink-0 rounded-full px-2 py-0.5 text-[0.62rem] ${
                        hit.message.role === "user" ? "bg-accent-wash text-accent-ink" : "bg-raised text-ink-muted"
                      }`}>
                        {hit.message.role === "user" ? name : "教练"}
                      </span>
                      <span className="min-w-0 flex-1 text-[0.84rem] leading-6 text-ink">{excerpt(hit.message.content, needle)}</span>
                      {hit.message.created_at && (
                        <span className="shrink-0 pt-0.5 text-[0.66rem] text-ink-faint">{stamp(hit.message.created_at)}</span>
                      )}
                    </button>
                  </li>
                ))}
              </ul>
            </div>
          )}
        </div>
      </section>
      {sharing && shareRange && (
        <div ref={shareLayer}>
          <ConversationShareModal
            sessionId={shareRange.sessionId}
            title={`${picked[0].chat.title || "未命名对话"} · 共 ${picked.length} 条消息`}
            generationPending={false}
            isAdmin
            onClose={() => setSharing(false)}
            custom={{
              create: () => createAccountShare(account.id, shareRange),
              heading: "分享这段聊天记录",
              intro: `持有链接的人无需登录，即可查看选中的 ${picked.length} 条消息和消息时间，以及这些消息已保存的全部调试详情，包括回复与路由深度思考、模型与耗时、对话参考的知识片段、中介节点建议和模型请求记录。链接固定保存创建时的内容，后续消息不会自动加入。`,
              caution: `${account.research_id ? `页面标题会带上被试编号 ${account.research_id}，` : "页面"}不显示登录账号、昵称和手机号。消息正文和调试详情里仍可能出现个人信息，调试详情还可能引用所选范围之前的对话，发出去之前请先确认。`,
              action: "创建分享链接",
            }}
          />
        </div>
      )}
    </div>
  );
}
