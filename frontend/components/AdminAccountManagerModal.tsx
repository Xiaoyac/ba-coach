"use client";

import { useEffect, useId, useState } from "react";
import {
  fetchAdminAccounts,
  grantAdminRole,
  deleteAdminAccount,
  setResearchId,
  type AdminAccountItem,
} from "@/lib/adminAccounts";
import { ChatDotsMark, CloseMark, UsersMark } from "@/components/icons";
import AdminChatHistory from "@/components/AdminChatHistory";
import AdminConversationOverview from "@/components/AdminConversationOverview";
import InvitationManager from "@/components/InvitationManager";
import ConfirmDialog from "@/components/ConfirmDialog";

function formatDate(value: string | null | undefined): string {
  if (!value) return "暂无记录";
  return new Date(value).toLocaleString("zh-CN", {
    year: "numeric",
    month: "2-digit",
    day: "2-digit",
    hour: "2-digit",
    minute: "2-digit",
  });
}

export default function AdminAccountManagerModal({
  currentUsername,
  onClose,
}: {
  currentUsername: string;
  onClose: () => void;
}) {
  const [tab, setTab] = useState<"accounts" | "conversations" | "invitations">("accounts");
  const [accounts, setAccounts] = useState<AdminAccountItem[]>([]);
  const [query, setQuery] = useState("");
  const [loading, setLoading] = useState(true);
  const [grantingId, setGrantingId] = useState<number | null>(null);
  const [deletingId, setDeletingId] = useState<number | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [grantTarget, setGrantTarget] = useState<AdminAccountItem | null>(null);
  const [deleteTarget, setDeleteTarget] = useState<AdminAccountItem | null>(null);
  const [historyTarget, setHistoryTarget] = useState<AdminAccountItem | null>(null);
  const [deletePassword, setDeletePassword] = useState("");
  const [deleteError, setDeleteError] = useState<string | null>(null);

  async function load(search = query, signal?: AbortSignal) {
    setLoading(true);
    setError(null);
    try {
      setAccounts(await fetchAdminAccounts(search, signal));
    } catch (err) {
      if ((err as { name?: string })?.name !== "AbortError") {
        setError(err instanceof Error ? err.message : String(err));
      }
    } finally {
      if (!signal?.aborted) setLoading(false);
    }
  }

  useEffect(() => {
    const controller = new AbortController();
    void load("", controller.signal);
    return () => controller.abort();
    // Initial directory load only. Search is explicit to avoid issuing a
    // request for every IME keystroke while a Chinese name is being composed.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, []);

  useEffect(() => {
    function onKeyDown(event: KeyboardEvent) {
      if (event.key === "Escape" && !grantTarget && !deleteTarget && !historyTarget) onClose();
    }
    document.addEventListener("keydown", onKeyDown);
    return () => document.removeEventListener("keydown", onKeyDown);
  }, [deleteTarget, grantTarget, historyTarget, onClose]);

  async function handleGrant(account: AdminAccountItem) {
    setGrantTarget(account);
  }

  async function performGrant(account: AdminAccountItem) {
    setGrantTarget(null);
    setGrantingId(account.id);
    setError(null);
    try {
      const updated = await grantAdminRole(account.id);
      setAccounts((prev) =>
        prev.map((item) => (item.id === updated.id ? updated : item)),
      );
    } catch (err) {
      setError(err instanceof Error ? err.message : String(err));
    } finally {
      setGrantingId(null);
    }
  }

  function openDelete(account: AdminAccountItem | null) {
    setDeleteTarget(account);
    setDeletePassword("");
    setDeleteError(null);
  }

  async function performDelete(account: AdminAccountItem) {
    if (!deletePassword) return;
    setDeletingId(account.id);
    setDeleteError(null);
    try {
      await deleteAdminAccount(account.id, deletePassword);
      setAccounts((prev) => prev.filter((item) => item.id !== account.id));
      openDelete(null);
    } catch (err) {
      // Keep the dialog open so a mistyped password can be corrected.
      setDeleteError(err instanceof Error ? err.message : String(err));
    } finally {
      setDeletingId(null);
    }
  }

  return (
    <div className="zen-overlay-enter fixed inset-0 z-50 flex items-center justify-center p-3 sm:p-5">
      <button
        type="button"
        aria-label="关闭账号管理"
        onClick={onClose}
        className="default-style:absolute default-style:inset-0 default-style:bg-canvas/75 default-style:backdrop-blur-md simple:absolute simple:inset-0 simple:bg-canvas/75 simple:backdrop-blur-sm"
      />

      <section
        role="dialog"
        aria-modal="true"
        aria-labelledby="account-manager-title"
        className="default-style:relative default-style:flex default-style:h-[min(780px,calc(100dvh-1.5rem))] default-style:min-h-0 default-style:w-full default-style:max-w-4xl default-style:flex-col default-style:overflow-hidden default-style:rounded-[28px] default-style:border default-style:border-line default-style:bg-panel default-style:depth-panel default-style:backdrop-blur-2xl default-style:sm:h-[min(780px,calc(100dvh-2.5rem))] simple:relative simple:flex simple:h-[min(780px,calc(100dvh-1.5rem))] simple:min-h-0 simple:w-full simple:max-w-4xl simple:flex-col simple:overflow-hidden simple:rounded-2xl simple:border simple:border-line simple:bg-panel simple:depth-panel simple:sm:h-[min(780px,calc(100dvh-2.5rem))]"
      >
        <header className="flex shrink-0 items-start gap-3 border-b border-line px-5 py-4 sm:px-6">
          <span className="mt-0.5 grid h-9 w-9 shrink-0 place-items-center rounded-xl border border-accent-edge bg-accent-wash text-accent-ink">
            <UsersMark className="h-4.5 w-4.5" />
          </span>
          <div className="min-w-0">
            <div className="flex items-center gap-2">
              <h2 id="account-manager-title" className="text-base font-medium text-ink">
                账号与权限管理
              </h2>
              <span className="rounded-full bg-accent-wash px-2 py-0.5 text-[0.62rem] tracking-[0.12em] text-accent-ink">
                ADMIN
              </span>
            </div>
            <p className="mt-1 text-xs leading-relaxed text-ink-faint">
              管理账号权限，并生成一次性注册邀请码。已有账号的登录方式保持不变。
            </p>
          </div>
          <button
            type="button"
            onClick={onClose}
            aria-label="关闭"
            className="ml-auto grid h-9 w-9 shrink-0 place-items-center rounded-full text-ink-muted transition-colors duration-300 hover:bg-raised hover:text-ink"
          >
            <CloseMark className="h-4 w-4" />
          </button>
        </header>

        <div className="flex shrink-0 gap-2 border-b border-line px-5 py-3" aria-label="管理分类">
          {(["accounts", "conversations", "invitations"] as const).map((value) => <button key={value} type="button" aria-pressed={tab === value}
            onClick={() => setTab(value)} className={`min-h-11 rounded-xl px-4 py-2 text-sm ${tab === value ? "bg-accent-wash text-accent-ink" : "text-ink-muted hover:bg-raised"}`}>
            {{ accounts: "账号管理", conversations: "对话记录", invitations: "注册邀请码" }[value]}
          </button>)}
        </div>
        {tab === "conversations" ? <AdminConversationOverview /> : tab === "invitations" ? <div className="zen-scroll min-h-0 flex-1 overflow-y-auto p-4 sm:p-6"><InvitationManager /></div> : <>
        <form
          className="flex shrink-0 gap-2 border-b border-line px-4 py-3 sm:px-6"
          onSubmit={(event) => {
            event.preventDefault();
            void load();
          }}
        >
          <input
            value={query}
            onChange={(event) => setQuery(event.target.value)}
            placeholder="搜索登录账号或昵称"
            aria-label="搜索账号"
            className="min-w-0 flex-1 rounded-2xl border border-line bg-canvas/45 px-4 py-2.5 text-sm text-ink outline-none transition-colors duration-300 placeholder:text-ink-faint focus:border-accent-edge focus:bg-canvas/65"
          />
          <button
            type="submit"
            disabled={loading}
            className="shrink-0 rounded-2xl border border-accent-edge bg-accent-wash px-4 py-2.5 text-sm text-accent-ink transition-colors duration-300 hover:bg-raised disabled:cursor-wait disabled:opacity-60"
          >
            搜索
          </button>
        </form>

        {error && (
          <p className="mx-4 mt-3 shrink-0 rounded-xl border border-alert-edge bg-alert-wash px-3 py-2 text-xs text-alert-ink sm:mx-6">
            {error}
          </p>
        )}

        <div className="zen-scroll min-h-0 flex-1 overflow-y-auto p-4 sm:p-6">
          {loading ? (
            <div className="grid h-full min-h-32 place-items-center" aria-busy="true">
              <span className="h-7 w-7 animate-spin rounded-full border-2 border-line-strong border-t-accent" />
            </div>
          ) : accounts.length === 0 ? (
            <div className="grid h-full min-h-32 place-items-center text-sm text-ink-faint">
              没有找到符合条件的账号
            </div>
          ) : (
            <div className="space-y-3">
              {accounts.map((account) => {
                const isCurrent = account.username === currentUsername;
                return (
                  <article
                    key={account.id}
                    className="flex flex-col gap-3 rounded-2xl border border-line bg-raised p-4 sm:flex-row sm:items-center"
                  >
                    <span className="grid h-10 w-10 shrink-0 place-items-center rounded-full border border-line bg-panel text-ink-muted">
                      <UsersMark className="h-4.5 w-4.5" />
                    </span>
                    <div className="min-w-0 flex-1">
                      <div className="flex flex-wrap items-center gap-2">
                        <h3 className="break-all text-sm font-medium text-ink">
                          {account.nickname ?? "未设置公开昵称"}
                        </h3>
                        <span
                          className={`rounded-full px-2 py-0.5 text-[0.62rem] tracking-[0.08em] ${
                            account.role === "admin"
                              ? "bg-accent-wash text-accent-ink"
                              : "bg-panel text-ink-faint"
                          }`}
                        >
                          {account.role === "admin" ? "ADMIN" : "USER"}
                        </span>
                        {isCurrent && (
                          <span className="text-[0.68rem] text-ink-faint">当前账号</span>
                        )}
                      </div>
                      <p className="mt-1 font-mono text-xs text-ink-muted">
                        登录账号：{account.username}
                      </p>
                      <p className="mt-1 font-mono text-xs text-ink-muted">
                        手机号：{account.phone ?? "未填写"}
                      </p>
                      <p className="mt-1 text-[0.68rem] text-ink-faint">
                        注册：{formatDate(account.created_at)} · 最近活动：{formatDate(account.last_active_at)}
                      </p>
                      <ResearchIdField account={account} onSaved={(updated) => setAccounts((prev) => prev.map((item) => (item.id === updated.id ? updated : item)))} />
                    </div>
                    <div className="flex shrink-0 flex-wrap items-center gap-2">
                      <button
                        type="button"
                        onClick={() => setHistoryTarget(account)}
                        aria-label={`查看 ${account.nickname ?? account.username} 的聊天记录`}
                        title="聊天记录"
                        className="grid h-[2.125rem] w-10 place-items-center rounded-xl border border-line bg-panel text-ink-muted transition-all duration-300 hover:border-accent-edge hover:bg-accent-wash hover:text-accent-ink"
                      >
                        <ChatDotsMark className="h-5 w-5" />
                      </button>
                    {!isCurrent && (<>
                        {account.role === "user" && (
                          <button
                            type="button"
                            disabled={grantingId !== null || deletingId !== null}
                            onClick={() => void handleGrant(account)}
                            className="rounded-xl border border-accent-edge bg-accent-wash px-3.5 py-2 text-xs text-accent-ink transition-all duration-300 hover:bg-panel disabled:cursor-wait disabled:opacity-50"
                          >
                            {grantingId === account.id ? "正在授予…" : "授予管理员"}
                          </button>
                        )}
                        <button
                          type="button"
                          disabled={grantingId !== null || deletingId !== null}
                          onClick={() => openDelete(account)}
                          className="rounded-xl border border-alert-edge bg-alert-wash px-3.5 py-2 text-xs text-alert-ink transition-all duration-300 hover:bg-panel disabled:cursor-wait disabled:opacity-50"
                        >
                          {deletingId === account.id ? "正在删除…" : "删除账号"}
                        </button>
                    </>)}
                    </div>
                  </article>
                );
              })}
            </div>
          )}
        </div>

        <footer className="shrink-0 border-t border-line px-5 py-3 text-[0.68rem] leading-relaxed text-ink-faint sm:px-6">
          授予管理员会立即生效。删除会永久移除账号及其对话、目标和记录；当前登录账号不能删除。
        </footer>
        </>}
      </section>

      {historyTarget && <AdminChatHistory account={historyTarget} onClose={() => setHistoryTarget(null)} />}
      <ConfirmDialog
        open={grantTarget !== null}
        title="授予管理员权限？"
        description={`${grantTarget?.username ?? "该账号"} 将可以管理所有账号与全局共享提示词。权限授予后会立即生效。`}
        confirmLabel="授予管理员权限"
        cancelLabel="暂不授予"
        busy={grantingId !== null}
        onCancel={() => setGrantTarget(null)}
        onConfirm={() => {
          if (grantTarget) void performGrant(grantTarget);
        }}
      />
      <ConfirmDialog
        open={deleteTarget !== null}
        title="永久删除账号？"
        description={`${deleteTarget?.username ?? "该账号"} 及其对话、目标和记录将被永久删除，无法恢复。`}
        confirmLabel="永久删除"
        cancelLabel="取消"
        busy={deletingId !== null}
        confirmDisabled={!deletePassword}
        onCancel={() => openDelete(null)}
        onConfirm={() => {
          if (deleteTarget) void performDelete(deleteTarget);
        }}
      >
        <form
          className="mt-4"
          onSubmit={(event) => {
            event.preventDefault();
            if (deleteTarget) void performDelete(deleteTarget);
          }}
        >
          <label htmlFor="delete-account-password" className="text-[0.72rem] text-ink-muted">
            输入你的登录密码或删除钥匙以确认
          </label>
          <input
            id="delete-account-password"
            type="password"
            autoFocus
            autoComplete="current-password"
            value={deletePassword}
            disabled={deletingId !== null}
            onChange={(event) => { setDeletePassword(event.target.value); setDeleteError(null); }}
            className="mt-1.5 w-full rounded-xl border border-line bg-raised px-3 py-2 text-sm text-ink placeholder:text-ink-faint focus:outline-none disabled:opacity-60"
          />
          {deleteError && <p role="alert" className="mt-2 text-[0.72rem] text-alert-ink">{deleteError}</p>}
        </form>
      </ConfirmDialog>
    </div>
  );
}

/** Study identifier exported as research_id; kept apart from the login name. */
function ResearchIdField({ account, onSaved }: { account: AdminAccountItem; onSaved: (account: AdminAccountItem) => void }) {
  const id = useId();
  const saved = account.research_id ?? "";
  const [value, setValue] = useState(saved);
  const [busy, setBusy] = useState(false);
  const [message, setMessage] = useState<{ error: boolean; text: string } | null>(null);
  useEffect(() => setValue(saved), [saved]);
  const trimmed = value.trim();
  const invalid = trimmed !== "" && !/^[A-Za-z0-9_-]{1,32}$/.test(trimmed);

  async function save() {
    if (busy || invalid || trimmed === saved) return;
    setBusy(true);
    setMessage(null);
    try {
      onSaved(await setResearchId(account.id, trimmed || null));
      setMessage({ error: false, text: trimmed ? "已保存" : "已清除" });
    } catch (err) {
      setMessage({ error: true, text: err instanceof Error ? err.message : String(err) });
    } finally {
      setBusy(false);
    }
  }

  return (
    <form className="mt-2 flex flex-wrap items-center gap-2" onSubmit={(event) => { event.preventDefault(); void save(); }}>
      <label htmlFor={id} className="text-xs text-ink-muted">研究编号</label>
      <input id={id} value={value} maxLength={32} autoComplete="off" spellCheck={false} placeholder="未设置"
        aria-invalid={invalid} aria-describedby={`${id}-status`}
        onChange={(event) => { setValue(event.target.value); setMessage(null); }}
        className={`min-h-9 w-36 rounded-lg border bg-canvas/45 px-2.5 font-mono text-xs text-ink outline-none placeholder:text-ink-faint focus:border-accent-edge ${invalid ? "border-alert-edge" : "border-line"}`} />
      <button type="submit" disabled={busy || invalid || trimmed === saved}
        className="min-h-9 rounded-lg border border-line px-3 text-xs text-ink-muted transition-colors hover:border-accent-edge hover:text-accent-ink disabled:opacity-40">
        {busy ? "保存中…" : "保存"}
      </button>
      <span id={`${id}-status`} role="status" className={`text-[0.68rem] ${invalid || message?.error ? "text-alert-ink" : "text-ink-faint"}`}>
        {invalid ? "只能使用字母、数字、- 和 _" : message?.text ?? ""}
      </span>
    </form>
  );
}
