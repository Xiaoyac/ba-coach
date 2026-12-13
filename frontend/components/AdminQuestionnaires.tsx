"use client";

import { useEffect, useRef, useState } from 'react';
import { NotebookMark } from './icons';
import {
  fetchAdminQuestionnaire, fetchAdminQuestionnaires,
  type AdminQuestionnaire, type AdminQuestionnaireDetail, type AdminQuestionnairePage, type QuestionnaireAnswer,
} from '@/lib/adminAssessments';

const inputStyle = 'min-h-11 min-w-0 w-full rounded-xl border border-line-strong bg-raised/60 px-3 text-sm text-ink outline-none focus:border-accent-edge focus:depth-focus';
const buttonStyle = 'min-h-11 rounded-xl border border-line-strong px-4 text-sm text-ink-muted transition hover:bg-raised disabled:cursor-not-allowed disabled:opacity-40';
function errorMessage(error: unknown) { return error instanceof Error ? error.message : String(error); }
function scrollToPanel(panel: HTMLElement | null) {
  if (window.innerWidth < 1024) panel?.scrollIntoView({ block: 'start', behavior: 'instant' });
  panel?.focus({ preventScroll: true });
}
const beijingTime = (iso: string) => new Date(iso).toLocaleString('zh-CN', { timeZone: 'Asia/Shanghai', hour12: false });
function accountName(item: AdminQuestionnaire) {
  const account = item.account;
  if (!account) return '暂无账号';
  return account.nickname && account.username ? `${account.nickname}（${account.username}）` : account.nickname || account.username || account.subject_id;
}
const shown = (answer: QuestionnaireAnswer) => answer.label ?? (answer.code === null ? '未作答' : String(answer.code));

/** 前测问卷 tab of 每日记录数据: imported questionnaires by 研究编号, and every answer. */
export default function AdminQuestionnaires({ refresh, onRefresh }: { refresh: number; onRefresh: () => void }) {
  const list = useRef<HTMLElement>(null), detail = useRef<HTMLElement>(null);
  const [draftQuery, setDraftQuery] = useState(''), [query, setQuery] = useState('');
  const [data, setData] = useState<AdminQuestionnairePage | null>(null);
  const [selected, setSelected] = useState<AdminQuestionnaire | null>(null);
  const [loading, setLoading] = useState(true), [error, setError] = useState('');

  useEffect(() => {
    const control = new AbortController();
    setLoading(true); setError('');
    void fetchAdminQuestionnaires(query, control.signal)
      .then(result => {
        if (control.signal.aborted) return;
        setData(result);
        setSelected(current => current ? result.items.find(item => item.id === current.id) ?? current : null);
      })
      .catch(err => { if (!control.signal.aborted) setError(errorMessage(err)); })
      .finally(() => { if (!control.signal.aborted) setLoading(false); });
    return () => control.abort();
  }, [query, refresh]);

  function clear() { setDraftQuery(''); setQuery(''); setData(null); setSelected(null); }

  return <>
    <div className="flex flex-wrap items-end justify-between gap-3 rounded-2xl bg-raised/60 p-4">
      <form onSubmit={event => { event.preventDefault(); setQuery(draftQuery.trim()); setData(null); setSelected(null); }} className="flex w-full flex-wrap items-end gap-2 sm:w-auto sm:flex-1">
        <label className="min-w-0 flex-1 sm:max-w-md"><span className="mb-1.5 block text-xs text-ink-muted">查找被试</span><input aria-label="查找前测问卷" placeholder="被试编号、账号或昵称" maxLength={64} value={draftQuery} onChange={event => setDraftQuery(event.target.value)} className={inputStyle} /></label>
        <button type="submit" className="min-h-11 rounded-xl bg-accent px-4 text-sm font-medium text-on-accent">查找</button>
        {query && <button type="button" className={buttonStyle} onClick={clear}>清除</button>}
      </form>
      <button aria-label="刷新前测问卷" className={buttonStyle} disabled={loading} onClick={onRefresh}>{loading && data ? '正在刷新…' : '刷新'}</button>
    </div>
    <div className="flex flex-wrap items-center justify-between gap-2 py-4 text-xs text-ink-muted">
      <p role="status">{data ? <>共 <strong className="text-base font-semibold tabular-nums text-ink">{data.total}</strong> 份{query ? '符合条件的' : ''}问卷，已对应账号 {data.linked} 份</> : loading ? '正在读取问卷…' : '问卷暂未载入'}</p>
      <p>按被试编号对应账号；账号填上同一编号后自动对应。</p>
    </div>
    {error && <p role="alert" className="mb-4 rounded-xl bg-alert-wash p-3 text-sm text-alert-ink">{error}<button className="ml-2 min-h-11 underline" onClick={onRefresh}>重试读取</button></p>}
    <div className="grid min-w-0 items-start gap-5 lg:grid-cols-[minmax(250px,0.8fr)_minmax(0,2fr)]">
      <section ref={list} tabIndex={-1} aria-label="前测问卷列表" className="min-w-0 outline-none">
        <div className="overflow-hidden rounded-2xl border border-line">
          <h3 className="border-b border-line bg-raised/60 px-4 py-3 text-sm font-medium">被试与对应账号</h3>
          <ul className="zen-scroll max-h-80 divide-y divide-line overflow-y-auto lg:max-h-[calc(100dvh-370px)] lg:min-h-48">
            {data?.items.map(item => <li key={item.id}>
              <button aria-label={`查看被试 ${item.research_id} 的前测问卷`} aria-pressed={selected?.id === item.id} onClick={() => { setSelected(item); requestAnimationFrame(() => scrollToPanel(detail.current)); }} className={`min-h-16 w-full px-4 py-3 text-left transition focus-visible:outline-2 focus-visible:-outline-offset-2 focus-visible:outline-accent ${selected?.id === item.id ? 'bg-accent-wash' : 'hover:bg-raised/60'}`}>
                <span className="flex flex-wrap items-baseline gap-x-2 gap-y-1">
                  <span className="text-sm font-medium tabular-nums">{item.research_id}</span>
                  <span className={`min-w-0 break-words text-xs ${item.account ? 'text-ink-muted' : 'text-alert-ink'}`}>{accountName(item)}</span>
                </span>
                <span className="mt-1.5 block text-xs leading-5 text-ink-muted">{item.instrument}{item.submitted_at && <> · {beijingTime(item.submitted_at)}</>}</span>
              </button>
            </li>)}
          </ul>
          {loading && !data && <p className="p-8 text-center text-sm text-ink-muted">正在加载…</p>}
          {!loading && data?.items.length === 0 && <p className="p-8 text-center text-sm leading-6 text-ink-muted">{query ? '没有找到符合条件的问卷。' : '还没有导入问卷。'}</p>}
        </div>
      </section>
      <section ref={detail} tabIndex={-1} aria-label="前测问卷详情" className="min-w-0 outline-none">
        {selected ? <QuestionnaireDetail key={selected.id} item={selected} refresh={refresh} onBack={() => scrollToPanel(list.current)} /> : <div className="flex min-h-72 flex-col items-center justify-center rounded-2xl border border-dashed border-line px-6 text-center"><NotebookMark className="mb-3 h-7 w-7 text-accent-ink" /><h3 className="font-medium">先选择一位被试</h3><p className="mt-2 max-w-xs text-sm leading-6 text-ink-muted">查看这位被试的量表合计和每一题的回答。</p></div>}
      </section>
    </div>
  </>;
}

function QuestionnaireDetail({ item, refresh, onBack }: { item: AdminQuestionnaire; refresh: number; onBack: () => void }) {
  const [data, setData] = useState<AdminQuestionnaireDetail | null>(null);
  const [loading, setLoading] = useState(true), [error, setError] = useState(''), [retry, setRetry] = useState(0);
  useEffect(() => {
    const control = new AbortController(); setLoading(true); setError('');
    void fetchAdminQuestionnaire(item.id, control.signal)
      .then(result => { if (!control.signal.aborted) setData(result); })
      .catch(err => { if (!control.signal.aborted) setError(errorMessage(err)); })
      .finally(() => { if (!control.signal.aborted) setLoading(false); });
    return () => control.abort();
  }, [item.id, refresh, retry]);
  const failed = data?.attention_checks.filter(check => !check.passed) ?? [];
  return <>
    <button className="mb-2 min-h-11 rounded-xl px-3 text-sm text-accent-ink hover:bg-raised lg:hidden" onClick={onBack}>返回问卷列表</button>
    <div className="mb-4">
      <h3 className="break-words text-base font-semibold">被试 {item.research_id} · {item.instrument}</h3>
      <p className="mt-1 break-all text-xs leading-5 text-ink-muted">对应账号：{accountName(item)}{item.submitted_at && <> · 提交于 {beijingTime(item.submitted_at)}（北京时间）</>}</p>
    </div>
    {error && <p role="alert" className="rounded-xl bg-alert-wash p-4 text-sm text-alert-ink">{error}<button className="mt-1 block min-h-11 underline" onClick={() => setRetry(value => value + 1)}>重试读取</button></p>}
    {loading && !data && <p className="p-6 text-sm text-ink-muted">正在读取…</p>}
    {data && <div className="space-y-4">
      <dl className="grid gap-2 sm:grid-cols-2">
        {data.score_items.map(score => <div key={score.key} className="rounded-2xl bg-raised/60 px-4 py-3">
          <dt className="text-xs text-ink-muted">{score.label}</dt>
          <dd className="mt-1"><span className="text-lg font-semibold tabular-nums">{score.value ?? '—'}</span><span className="ml-2 text-xs text-ink-muted">{score.range}</span></dd>
        </div>)}
      </dl>
      <p className={`text-xs ${failed.length ? 'text-alert-ink' : 'text-ink-muted'}`}>{failed.length ? `注意力检查题有 ${failed.length} 题没有答对，答案可信度较低。` : '注意力检查题全部答对。'}</p>
      {data.sections.map(section => <section key={section.key} className="overflow-hidden rounded-2xl border border-line">
        <h4 className="border-b border-line bg-raised/60 px-4 py-3 text-sm font-medium">{section.title}</h4>
        <ul className="divide-y divide-line">
          {section.items.map((answer, index) => <li key={index} className="flex flex-wrap items-baseline justify-between gap-x-4 gap-y-1 px-4 py-2.5 text-sm">
            <span className="min-w-0 flex-1 leading-6">{answer.item}</span>
            <span className="shrink-0 text-ink-muted">{shown(answer)}</span>
          </li>)}
        </ul>
      </section>)}
    </div>}
  </>;
}
