"use client";

import { useCallback, useEffect, useMemo, useState } from "react";
import AdminChatHistory from "@/components/AdminChatHistory";
import { CalendarMark, ChevronLeftMark, ChevronRightMark, CloseMark } from "@/components/icons";
import {
  fetchConversationOverview,
  type AdminAccountItem,
  type AdminConversationOverviewItem,
} from "@/lib/adminAccounts";

function day(value: string): string {
  return new Date(value).toLocaleDateString("zh-CN", { year: "numeric", month: "2-digit", day: "2-digit" });
}

/** First and last message day of a chat, one date when both fall on the same day. */
function span(item: AdminConversationOverviewItem): string {
  const first = day(item.first_message_at);
  const last = day(item.last_message_at);
  return first === last ? first : `${first} – ${last}`;
}

function nameOf(account: AdminAccountItem): string {
  return account.nickname ?? account.username;
}

/** Start of a local calendar day given as "YYYY-MM-DD"; `after` moves to the next day. */
function startOf(value: string, after = false): Date {
  const date = new Date(`${value}T00:00:00`);
  if (after) date.setDate(date.getDate() + 1);
  return date;
}

const WEEKDAYS = ["一", "二", "三", "四", "五", "六", "日"];

/** Local calendar day as "YYYY-MM-DD". */
function keyOf(date: Date): string {
  const pad = (n: number) => String(n).padStart(2, "0");
  return `${date.getFullYear()}-${pad(date.getMonth() + 1)}-${pad(date.getDate())}`;
}

/** "2026-11-28" as "2026/11/28", the way dates read elsewhere in this window. */
function shownDay(key: string): string {
  return key.replaceAll("-", "/");
}

/**
 * Month grid for a date range: the first click is the start, the second the
 * end (either order). Days after today hold no chats and cannot be picked.
 */
function RangeCalendar({ from, to, onPick, onClose }: {
  from: string;
  to: string;
  onPick: (from: string, to: string) => void;
  onClose: () => void;
}) {
  const today = keyOf(new Date());
  const [month, setMonth] = useState((to || from || today).slice(0, 7));
  const [start, setStart] = useState<string | null>(null);
  const [hover, setHover] = useState<string | null>(null);
  const [year, monthIndex] = month.split("-").map(Number);
  const lead = (new Date(year, monthIndex - 1, 1).getDay() + 6) % 7;
  const length = new Date(year, monthIndex, 0).getDate();
  // While a start is picked, the band follows the pointer; otherwise it shows the applied range.
  const [low, high] = start ? [start, hover ?? start].sort() : [from || to, to || from];

  useEffect(() => {
    // Capture phase: Escape closes only this calendar, not the account manager underneath.
    function onKeyDown(event: KeyboardEvent) {
      if (event.key !== "Escape") return;
      event.stopPropagation();
      onClose();
    }
    document.addEventListener("keydown", onKeyDown, true);
    return () => document.removeEventListener("keydown", onKeyDown, true);
  }, [onClose]);

  function shift(delta: number) {
    setMonth(keyOf(new Date(year, monthIndex - 1 + delta, 1)).slice(0, 7));
  }

  function pick(key: string) {
    if (start === null) {
      setStart(key);
      return;
    }
    const [first, last] = [start, key].sort();
    onPick(first, last);
  }

  function lastDays(count: number) {
    const begin = new Date();
    begin.setDate(begin.getDate() - (count - 1));
    onPick(keyOf(begin), today);
  }

  const preset = "rounded-full border border-line px-2.5 py-1 text-[0.7rem] text-ink-muted transition-colors duration-200 hover:bg-raised hover:text-ink";

  return (
    <div className="w-[19rem] max-w-[calc(100vw-2rem)] rounded-2xl border border-line bg-panel p-4 depth-float">
      <div className="mb-3 flex flex-wrap gap-1.5">
        <button type="button" className={preset} onClick={() => onPick(today, today)}>今天</button>
        <button type="button" className={preset} onClick={() => lastDays(7)}>最近 7 天</button>
        <button type="button" className={preset} onClick={() => lastDays(30)}>最近 30 天</button>
        <button type="button" className={preset} onClick={() => onPick(`${today.slice(0, 7)}-01`, today)}>本月</button>
      </div>
      <div className="mb-2 flex items-center justify-between">
        <button type="button" onClick={() => shift(-1)} aria-label="上个月"
          className="grid h-8 w-8 place-items-center rounded-full text-ink-muted hover:bg-raised">
          <ChevronLeftMark className="h-4 w-4" />
        </button>
        <p className="text-sm font-medium text-ink">{year} 年 {monthIndex} 月</p>
        <button type="button" onClick={() => shift(1)} disabled={month >= today.slice(0, 7)} aria-label="下个月"
          className="grid h-8 w-8 place-items-center rounded-full text-ink-muted hover:bg-raised disabled:opacity-30 disabled:hover:bg-transparent">
          <ChevronRightMark className="h-4 w-4" />
        </button>
      </div>
      <div className="grid grid-cols-7 gap-y-1 text-center" onMouseLeave={() => setHover(null)}>
        {WEEKDAYS.map((label) => <span key={label} className="pb-1 text-[0.66rem] text-ink-faint">{label}</span>)}
        {Array.from({ length: lead }, (_, i) => <span key={`lead-${i}`} />)}
        {Array.from({ length }, (_, i) => {
          const key = `${month}-${String(i + 1).padStart(2, "0")}`;
          const future = key > today;
          const inBand = Boolean(low) && key >= low && key <= high;
          const end = key === low || key === high;
          return (
            // The band is drawn on the cell so a picked range reads as one strip per week.
            <div key={key} className={`${inBand ? "bg-accent-wash" : ""} ${key === low ? "rounded-l-full" : ""} ${key === high ? "rounded-r-full" : ""}`}>
              <button type="button" disabled={future} onClick={() => pick(key)}
                onMouseEnter={() => setHover(key)} aria-label={`${monthIndex} 月 ${i + 1} 日`}
                aria-pressed={inBand}
                className={`mx-auto grid h-8 w-8 place-items-center rounded-full text-[0.8rem] transition-colors duration-200 ${
                  future ? "cursor-default text-ink-faint/50"
                    : end && inBand ? "bg-accent font-medium text-panel"
                    : inBand ? "text-accent-ink hover:bg-panel/60"
                    : `${key === today ? "font-semibold text-accent-ink" : "text-ink"} hover:bg-raised`
                }`}>
                {i + 1}
              </button>
            </div>
          );
        })}
      </div>
      <div className="mt-3 flex items-center justify-between gap-2 text-[0.68rem]">
        <span className="text-ink-faint">
          {start ? `从 ${shownDay(start)} 开始，再点结束日期` : "点两下选开始和结束，同一天点两下只看这一天"}
        </span>
        {(from || to) && (
          <button type="button" onClick={() => onPick("", "")}
            className="shrink-0 rounded-full px-2 py-1 text-ink-muted hover:bg-raised hover:text-ink">
            清除
          </button>
        )}
      </div>
    </div>
  );
}

/**
 * Every account's chats with their dates and message counts, filtered by a
 * date range and by ticked accounts. A row opens that chat read-only, with
 * the usual Markdown export and share link.
 */
export default function AdminConversationOverview() {
  const [from, setFrom] = useState("");
  const [to, setTo] = useState("");
  const [items, setItems] = useState<AdminConversationOverviewItem[] | null>(null);
  const [error, setError] = useState<string | null>(null);
  // Ticked accounts by id; none ticked shows every account.
  const [ticked, setTicked] = useState<Map<number, AdminAccountItem>>(new Map());
  const [opened, setOpened] = useState<AdminConversationOverviewItem | null>(null);
  const [picking, setPicking] = useState(false);
  const closePicker = useCallback(() => setPicking(false), []);
  const windowed = from !== "" || to !== "";

  useEffect(() => {
    const controller = new AbortController();
    setItems(null);
    setError(null);
    fetchConversationOverview({
      since: from ? startOf(from) : undefined,
      until: to ? startOf(to, true) : undefined,
    }, controller.signal)
      .then(setItems)
      .catch((err) => {
        if (!controller.signal.aborted) setError(err instanceof Error ? err.message : String(err));
      });
    return () => controller.abort();
  }, [from, to]);

  // Accounts with a chat in the range, plus any ticked earlier; administrators first.
  const accounts = useMemo(() => {
    const counts = new Map<number, { account: AdminAccountItem; chats: number }>();
    for (const account of ticked.values()) counts.set(account.id, { account, chats: 0 });
    for (const item of items ?? []) {
      const entry = counts.get(item.account.id) ?? { account: item.account, chats: 0 };
      entry.chats += 1;
      counts.set(item.account.id, entry);
    }
    return [...counts.values()].sort((a, b) =>
      Number(b.account.role === "admin") - Number(a.account.role === "admin")
      || nameOf(a.account).localeCompare(nameOf(b.account), "zh-CN"));
  }, [items, ticked]);

  const visible = useMemo(() => (items ?? []).filter((item) => ticked.size === 0 || ticked.has(item.account.id)),
    [items, ticked]);
  const messageTotal = visible.reduce((sum, item) => sum + (windowed ? item.messages_in_range : item.message_count), 0);

  function toggle(account: AdminAccountItem) {
    setTicked((current) => {
      const next = new Map(current);
      if (next.has(account.id)) next.delete(account.id);
      else next.set(account.id, account);
      return next;
    });
  }

  function onlyAdmins() {
    setTicked(new Map(accounts.filter(({ account }) => account.role === "admin")
      .map(({ account }) => [account.id, account])));
  }

  const chip = "rounded-full border px-3 py-1.5 text-xs transition-colors duration-200";

  return (
    <div className="flex min-h-0 flex-1 flex-col">
      <div className="shrink-0 space-y-3 border-b border-line px-4 py-3 sm:px-6">
        <div className="relative flex flex-wrap items-center gap-2 text-xs text-ink-muted">
          <span className="w-10 shrink-0 text-ink-faint">日期</span>
          <span className={`${chip} inline-flex items-center gap-1 p-0 ${
            windowed ? "border-accent-edge bg-accent-wash text-accent-ink" : "border-line text-ink-muted"}`}>
            <button type="button" aria-expanded={picking} onClick={() => setPicking((open) => !open)}
              className={`inline-flex items-center gap-1.5 rounded-full py-1.5 pl-3 ${windowed ? "pr-1" : "pr-3 hover:bg-raised"}`}>
              <CalendarMark className="h-3.5 w-3.5" />
              {windowed ? (from === to ? shownDay(from) : `${shownDay(from)} – ${shownDay(to)}`) : "全部日期"}
            </button>
            {windowed && (
              <button type="button" aria-label="清除日期" onClick={() => { setFrom(""); setTo(""); }}
                className="mr-1 grid h-5 w-5 place-items-center rounded-full hover:bg-panel">
                <CloseMark className="h-3 w-3" />
              </button>
            )}
          </span>
          <span className="basis-full text-[0.68rem] text-ink-faint sm:basis-auto">
            列出这段时间里有消息的对话，两头的日期都包含在内
          </span>
          {picking && (
            <>
              <button type="button" aria-label="关闭日期选择" className="fixed inset-0 z-10 cursor-default" onClick={closePicker} />
              <div className="absolute left-12 top-full z-20 mt-2">
                <RangeCalendar from={from} to={to} onClose={closePicker}
                  onPick={(first, last) => { setFrom(first); setTo(last); setPicking(false); }} />
              </div>
            </>
          )}
        </div>
        <div className="flex items-start gap-2 text-xs">
          <span className="w-10 shrink-0 pt-1.5 text-ink-faint">账号</span>
          <div className="flex min-w-0 flex-1 flex-wrap gap-1.5">
            <button type="button" aria-pressed={ticked.size === 0} onClick={() => setTicked(new Map())}
              className={`${chip} ${ticked.size === 0 ? "border-accent-edge bg-accent-wash text-accent-ink" : "border-line text-ink-muted hover:bg-raised"}`}>
              全部账号
            </button>
            <button type="button" onClick={onlyAdmins}
              disabled={!accounts.some(({ account }) => account.role === "admin")}
              className={`${chip} border-line text-ink-muted hover:bg-raised disabled:opacity-40`}>
              只选管理员
            </button>
            {accounts.map(({ account, chats }) => (
              <label key={account.id}
                className={`${chip} inline-flex cursor-pointer items-center gap-1.5 ${
                  ticked.has(account.id) ? "border-accent-edge bg-accent-wash text-accent-ink" : "border-line text-ink-muted hover:bg-raised"
                }`}>
                <input type="checkbox" checked={ticked.has(account.id)} onChange={() => toggle(account)}
                  className="h-3.5 w-3.5 accent-accent" />
                {nameOf(account)}
                {account.role === "admin" && <span className="text-[0.6rem] tracking-[0.08em]">ADMIN</span>}
                <span className="text-ink-faint">{chats}</span>
              </label>
            ))}
          </div>
        </div>
      </div>

      {error && (
        <p role="alert" className="mx-4 mt-3 shrink-0 rounded-xl border border-alert-edge bg-alert-wash px-3 py-2 text-xs text-alert-ink sm:mx-6">
          {error}
        </p>
      )}

      <div className="zen-scroll min-h-0 flex-1 overflow-y-auto p-4 sm:p-6">
        {items === null ? (
          !error && (
            <div className="grid h-full min-h-32 place-items-center" aria-busy="true">
              <span className="h-7 w-7 animate-spin rounded-full border-2 border-line-strong border-t-accent" />
            </div>
          )
        ) : visible.length === 0 ? (
          <div className="grid h-full min-h-32 place-items-center text-sm text-ink-faint">没有符合条件的对话</div>
        ) : (
          <>
            <p className="pb-3 text-[0.7rem] text-ink-faint">
              共 {visible.length} 段对话 · {windowed ? "范围内 " : ""}{messageTotal} 条消息 · 点击查看，可在里面导出或生成分享链接
            </p>
            <ul className="space-y-2">
              {visible.map((item) => (
                <li key={item.session_id}>
                  <button type="button" onClick={() => setOpened(item)}
                    className="flex w-full flex-col gap-1.5 rounded-2xl border border-line bg-raised px-4 py-3 text-left transition-colors duration-200 hover:border-accent-edge sm:flex-row sm:items-center sm:gap-4">
                    <span className="min-w-0 flex-1">
                      <span className="flex flex-wrap items-center gap-2">
                        <span className="text-sm font-medium text-ink">{nameOf(item.account)}</span>
                        {item.account.role === "admin" && (
                          <span className="rounded-full bg-accent-wash px-2 py-0.5 text-[0.6rem] tracking-[0.08em] text-accent-ink">ADMIN</span>
                        )}
                        <span className="font-mono text-[0.68rem] text-ink-faint">
                          @{item.account.username}{item.account.research_id && ` · ${item.account.research_id}`}
                        </span>
                      </span>
                      <span className="mt-0.5 block truncate text-xs text-ink-muted">{item.title || "未命名对话"}</span>
                    </span>
                    <span className="shrink-0 text-xs text-ink-muted sm:text-right">
                      <span className="block">{span(item)}</span>
                      <span className="block text-[0.68rem] text-ink-faint">
                        {item.message_count} 条消息
                        {windowed && item.messages_in_range !== item.message_count && ` · 范围内 ${item.messages_in_range} 条`}
                      </span>
                    </span>
                  </button>
                </li>
              ))}
            </ul>
          </>
        )}
      </div>

      {opened && (
        <AdminChatHistory account={opened.account} sessionId={opened.session_id} onClose={() => setOpened(null)} />
      )}
    </div>
  );
}
