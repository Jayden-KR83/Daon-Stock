import React, { useEffect, useState } from 'react'
import { createPortal } from 'react-dom'
import { useQuery, useQueryClient } from '@tanstack/react-query'
import { AnimatePresence, motion } from 'motion/react'
import {
  listNotifications, markNotificationRead, markAllNotificationsRead,
  listAlerts, deleteAlert, getMovePrefs, saveMovePrefs,
  getIndexPrefs, saveIndexPrefs,
} from '../api'
import {
  pushSupported, getPushState, enablePush, disablePush, syncAppBadge,
} from '../pushClient'
import { sendTestPush } from '../api'
import { useStore } from '../store'
import ToggleSwitch from './ToggleSwitch'
import { isKrTicker } from '../utils/displayName'

/* 시트 / 오버레이를 body 직속으로 portal — 부모 transform/overflow/z-index에 영향받지 않음 */
function BodyPortal({ children }) {
  if (typeof document === 'undefined') return null
  return createPortal(children, document.body)
}

/**
 * 상단바에 표시되는 알림 벨 + 클릭 시 시트.
 * 미확인 카운트 뱃지, 알림 목록, 알림 설정 관리 통합.
 */
export default function NotificationsBell() {
  const [open, setOpen] = useState(false)
  const [tab, setTab] = useState('notif')  // 'notif' | 'rules'
  const [push, setPush] = useState('off')  // 'unsupported'|'denied'|'on'|'off'
  const [pushBusy, setPushBusy] = useState(false)
  const [pushHelp, setPushHelp] = useState(false)   // 권한 푸는 법 펼침
  const qc = useQueryClient()
  const setChartTicker = useStore(s => s.setChartTicker)

  const { data: notif } = useQuery({
    queryKey: ['notifications'],
    queryFn: () => listNotifications(false, 50),
    staleTime: 30_000,
    refetchInterval: 60_000,
  })
  const { data: alerts } = useQuery({
    queryKey: ['alerts'],
    queryFn: listAlerts,
    staleTime: 60_000,
    enabled: open,
  })

  const unread = notif?.unread_count || 0

  // 미확인 수 → 홈 화면 앱 아이콘 뱃지 (60초 폴링마다 자동 동기화)
  useEffect(() => {
    if (notif?.unread_count == null) return
    syncAppBadge(notif.unread_count)
  }, [notif?.unread_count])

  // ESC 키로 시트 닫기
  useEffect(() => {
    if (!open) return
    const onKey = (e) => { if (e.key === 'Escape') setOpen(false) }
    window.addEventListener('keydown', onKey)
    return () => window.removeEventListener('keydown', onKey)
  }, [open])

  /* 시트가 열릴 때 + 창이 다시 활성화될 때 푸시 상태를 다시 읽는다.
     🟥 2026-12-03 오너: "토글키를 그 즉시 켜고 끌 수 있게 해"
     권한이 **차단(denied)** 이면 웹앱은 다시 물어볼 수 없다 — 브라우저가
     `requestPermission()` 을 프롬프트 없이 즉시 denied 로 돌려준다.
     그래서 '즉시 켜기'는 브라우저 설정에서 풀어야만 가능하다.
     대신 **풀고 돌아온 순간**은 즉시 반영되게 한다 — 예전에는 새로고침해야
     토글이 살아나서, 권한을 풀고 와도 여전히 죽어 있는 것처럼 보였다. */
  useEffect(() => {
    if (!open) return
    let alive = true
    const read = () => getPushState().then(s => { if (alive) setPush(s) })
    read()
    window.addEventListener('focus', read)
    document.addEventListener('visibilitychange', read)
    return () => {
      alive = false
      window.removeEventListener('focus', read)
      document.removeEventListener('visibilitychange', read)
    }
  }, [open])

  async function onTogglePush() {
    if (pushBusy) return
    // 차단 상태에서는 누르면 **푸는 방법**을 연다. 죽은 컨트롤로 두지 않는다 —
    // 눌리지 않는 토글은 "고장났나"로 읽힌다(2026-11-05 와 같은 지적).
    if (push === 'denied') { setPushHelp(v => !v); return }
    if (push === 'unsupported') { setPushHelp(v => !v); return }
    setPushBusy(true)
    // 낙관적 반영 — 손가락을 뗀 즉시 토글이 움직인다. 실패하면 되돌린다.
    const prev = push
    setPush(prev === 'on' ? 'off' : 'on')
    try {
      setPush(prev === 'on' ? await disablePush() : await enablePush())
    } catch (e) {
      const next = e?.message === 'denied' ? 'denied' : await getPushState()
      setPush(next)
      if (next === 'denied') setPushHelp(true)
    } finally {
      setPushBusy(false)
    }
  }

  async function onTestPush() {
    if (pushBusy) return
    setPushBusy(true)
    try { await sendTestPush() } catch {}
    finally { setPushBusy(false) }
  }

  async function onItemClick(n) {
    if (!n.read_at) {
      try { await markNotificationRead(n.id) } catch {}
      qc.invalidateQueries({ queryKey: ['notifications'] })
    }
    if (n.ticker) {
      setChartTicker(n.ticker)
      setOpen(false)
    }
  }
  async function onReadAll() {
    try { await markAllNotificationsRead() } catch {}
    syncAppBadge(0)          // 재조회를 기다리지 않고 즉시 뱃지 제거
    qc.invalidateQueries({ queryKey: ['notifications'] })
  }
  async function onDeleteAlert(id) {
    try { await deleteAlert(id) } catch {}
    qc.invalidateQueries({ queryKey: ['alerts'] })
  }

  return (
    <>
      <button
        onClick={() => setOpen(true)}
        title={`알림 ${unread > 0 ? `(미확인 ${unread})` : ''}`}
        aria-label="알림"
        /* 32x32 는 그대로 두고 히트 영역만 44 로 넓힌다 (App.css '터치 타깃') */
        className="tap-target"
        style={{
          position: 'relative',
          display: 'inline-flex', alignItems: 'center', justifyContent: 'center',
          width: 32, height: 32,
          background: 'transparent', border: '1px solid var(--m-outline-variant)',
          borderRadius: 2, color: 'var(--m-text-secondary)',
          cursor: 'pointer', fontFamily: 'inherit',
        }}>
        <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2"
          strokeLinecap="round" strokeLinejoin="round" width="15" height="15">
          <path d="M18 8A6 6 0 0 0 6 8c0 7-3 9-3 9h18s-3-2-3-9"/>
          <path d="M13.73 21a2 2 0 0 1-3.46 0"/>
        </svg>
        {unread > 0 && (
          <span style={{
            position: 'absolute', top: -4, right: -4,
            background: 'var(--m-negative)', color: '#fff',
            fontSize: 9, fontWeight: 900, minWidth: 14, height: 14,
            padding: '0 3px', borderRadius: 7,
            display: 'inline-flex', alignItems: 'center', justifyContent: 'center',
            fontVariantNumeric: 'tabular-nums',
          }}>{unread > 99 ? '99+' : unread}</span>
        )}
      </button>

      <AnimatePresence>
        {open && (
          <BodyPortal>
            <motion.div
              initial={{ opacity: 0 }} animate={{ opacity: 1 }} exit={{ opacity: 0 }}
              onClick={() => setOpen(false)}
              style={{
                position: 'fixed', inset: 0, background: 'rgba(15,23,42,.5)',
                zIndex: 2147483646,
              }} />
            <motion.div
              initial={{ opacity: 0, x: 24 }}
              animate={{ opacity: 1, x: 0 }}
              exit={{ opacity: 0, x: 24 }}
              transition={{ duration: 0.18, ease: [0.22,0.61,0.36,1] }}
              onClick={e => e.stopPropagation()}
              style={{
                position: 'fixed', top: 0, right: 0, bottom: 0,
                width: 'min(380px, 100vw)',
                background: 'var(--m-surface)',
                zIndex: 2147483647,
                borderLeft: '1px solid var(--m-outline)',
                boxShadow: '-8px 0 24px rgba(15,23,42,.18)',
                display: 'flex', flexDirection: 'column',
                color: 'var(--m-text)',
              }}>
              {/* Header */}
              <div style={{
                display: 'flex', alignItems: 'center', justifyContent: 'space-between',
                padding: '14px 16px',
                borderBottom: '1px solid var(--m-outline-variant)',
              }}>
                <div style={{ fontSize: 14, fontWeight: 800, color: 'var(--m-text)' }}>
                  알림 {unread > 0 && (
                    <span style={{ marginLeft: 6, fontSize: 11,
                      color: 'var(--m-negative)', fontWeight: 800 }}>
                      · 미확인 {unread}
                    </span>
                  )}
                </div>
                <button onClick={() => setOpen(false)} style={{
                  background: 'transparent', border: '1px solid var(--m-outline-variant)',
                  borderRadius: 2, padding: '4px 10px', cursor: 'pointer',
                  fontFamily: 'inherit', fontSize: 11, fontWeight: 700,
                  color: 'var(--m-text-secondary)',
                }}>닫기</button>
              </div>

              {/* Web Push 토글 */}
              <div style={{ display: 'flex', alignItems: 'center', gap: 10,
                padding: '10px 16px',
                borderBottom: '1px solid var(--m-outline-variant)' }}>
                <div style={{ flex: 1, minWidth: 0 }}>
                  <div style={{ fontSize: 12, fontWeight: 700, color: 'var(--m-text)' }}>
                    푸시 알림
                  </div>
                  <div className="ko-keep" style={{ fontSize: 10, marginTop: 2,
                    color: 'var(--m-text-tertiary)', lineHeight: 1.5 }}>
                    {push === 'unsupported'
                      ? '이 브라우저는 미지원 · iOS는 홈 화면에 추가 후 사용 가능'
                      : push === 'denied'
                      ? '브라우저가 이 사이트의 알림을 막아 둔 상태 — 눌러서 푸는 법 보기'
                      : push === 'on'
                      ? '앱을 닫아도 급등락·목표가·손절가 알림이 도착합니다'
                      : '켜면 앱을 닫아도 알림을 받습니다'}
                  </div>
                </div>
                {push === 'on' && (
                  <button onClick={onTestPush} disabled={pushBusy} style={{
                    flexShrink: 0, padding: '5px 10px', borderRadius: 2,
                    background: 'transparent', border: '1px solid var(--m-outline-variant)',
                    color: 'var(--m-text-secondary)', fontSize: 11, fontWeight: 700,
                    cursor: pushBusy ? 'default' : 'pointer',
                    opacity: pushBusy ? 0.5 : 1, fontFamily: 'inherit',
                  }}>테스트</button>
                )}
                {/* 2026-10-27: '켜기' 버튼이 상태인지 동작인지 구분되지 않았다(오너 지적).
                    검은 강조 바탕이라 오히려 "켜져 있음"으로 읽혔다.

                    2026-11-05 오너: "알림 꺼짐/켜짐을 고정으로 보이게 해 ... 왜 안보여?"
                    권한이 차단(denied)·미지원(unsupported)이면 토글을 **통째로 없앴다.**
                    그래서 같은 줄이 어떤 날은 토글이 있고 어떤 날은 설명문만 남았다.
                    사라지는 컨트롤은 "고장났나"로 읽힌다 — 자리를 지키고,
                    누를 수 없는 이유를 옆에 적는 편이 낫다. */}
                {/* 2026-12-03: disabled 를 뗐다. 차단 상태에서도 **눌린다** —
                    누르면 푸는 법이 펼쳐진다. 브라우저가 막은 것을 앱이 풀 수는
                    없지만, 막혔다는 사실과 푸는 길은 손가락 아래 있어야 한다. */}
                <ToggleSwitch checked={push === 'on'} busy={pushBusy}
                  label="푸시 알림" onChange={() => onTogglePush()} />
              </div>

              {pushHelp && (push === 'denied' || push === 'unsupported') && (
                <div className="ko-keep" style={{
                  padding: '10px 12px', fontSize: 11, lineHeight: 1.75,
                  color: 'var(--m-text-secondary)',
                  borderBottom: '1px solid var(--m-outline-variant)',
                }}>
                  {push === 'denied' ? (
                    <>
                      <b>브라우저에서 푸는 법</b><br />
                      1. 주소창 왼쪽 <b>자물쇠</b>(또는 ⓘ) 누르기<br />
                      2. <b>알림</b> → <b>허용</b>으로 바꾸기<br />
                      3. 이 창으로 돌아오면 <b>토글이 바로 살아납니다</b>
                    </>
                  ) : (
                    <>
                      <b>이 브라우저는 웹 푸시를 지원하지 않습니다.</b><br />
                      iPhone·iPad는 Safari에서 <b>공유 → 홈 화면에 추가</b> 후
                      홈 화면 아이콘으로 열면 사용할 수 있습니다.
                    </>
                  )}
                </div>
              )}

              {/* Tabs */}
              <div style={{ display: 'flex', padding: '8px 12px', gap: 6,
                borderBottom: '1px solid var(--m-outline-variant)' }}>
                {[
                  ['notif', `알림 (${notif?.notifications?.length || 0})`],
                  ['rules', `설정 (${alerts?.alerts?.length || 0})`],
                ].map(([v, label]) => (
                  <button key={v} onClick={() => setTab(v)} style={{
                    padding: '4px 12px', borderRadius: 2,
                    background: tab === v ? 'var(--m-text)' : 'transparent',
                    border: `1px solid ${tab === v ? 'var(--m-text)' : 'var(--m-outline-variant)'}`,
                    color: tab === v ? 'var(--m-surface)' : 'var(--m-text-secondary)',
                    fontSize: 11, fontWeight: 800, cursor: 'pointer', fontFamily: 'inherit',
                  }}>{label}</button>
                ))}
                {tab === 'notif' && unread > 0 && (
                  <button onClick={onReadAll} style={{
                    marginLeft: 'auto', padding: '4px 10px', borderRadius: 2,
                    background: 'transparent',
                    border: '1px solid var(--m-outline-variant)',
                    color: 'var(--m-text-secondary)',
                    fontSize: 10.5, fontWeight: 700, cursor: 'pointer', fontFamily: 'inherit',
                  }}>모두 읽음</button>
                )}
              </div>

              {/* Body */}
              <div style={{ flex: 1, overflowY: 'auto', padding: '8px 16px 24px',
                background: 'var(--m-surface)', minHeight: 0 }}>
                {tab === 'notif' && (
                  (notif?.notifications?.length || 0) === 0 ? (
                    <EmptyState title="알림 없음"
                      desc={'보유·관심 종목이 하루 ±5% 넘게 움직이면 자동으로 알립니다.\n종목별 목표가·손절가는 설정 탭에서 등록하세요.'} />
                  ) : (
                    notif.notifications.map(n => (
                      <NotifRow key={n.id} n={n} onClick={() => onItemClick(n)} />
                    ))
                  )
                )}

                {tab === 'rules' && <MoveAlertSettings open={open} />}
                {tab === 'rules' && <IndexAlertSettings open={open} />}

                {tab === 'rules' && (
                  (alerts?.alerts?.length || 0) === 0 ? (
                    <EmptyState title="등록된 종목별 알림 없음"
                      desc="종목 상세(차트 탭)에서 목표가/손절가를 등록할 수 있습니다." />
                  ) : (
                    alerts.alerts.map(a => (
                      <div key={a.id} style={{
                        padding: '10px 12px', margin: '6px 0', borderRadius: 2,
                        border: '1px solid var(--m-outline-variant)',
                        display: 'flex', alignItems: 'baseline', gap: 10,
                      }}>
                        <div onClick={() => { setChartTicker(a.ticker); setOpen(false) }}
                          style={{ flex: 1, minWidth: 0, cursor: 'pointer' }}>
                          <div style={{ fontSize: 12.5, fontWeight: 800,
                            color: 'var(--m-text)' }}>
                            {a.name || a.ticker}
                            <span style={{ fontSize: 10, fontWeight: 600,
                              color: 'var(--m-text-tertiary)', marginLeft: 6 }}>{a.ticker}</span>
                          </div>
                          <div style={{ fontSize: 10.5, marginTop: 3,
                            color: 'var(--m-text-secondary)',
                            fontVariantNumeric: 'tabular-nums' }}>
                            {a.target_high != null && (
                              <span style={{ marginRight: 12 }}>
                                ▲ <strong className="num-pos">{a.target_high}</strong>
                              </span>
                            )}
                            {a.target_low != null && (
                              <span>▼ <strong className="num-neg">{a.target_low}</strong></span>
                            )}
                            {!a.enabled && (
                              <span className="mono-pill" style={{ marginLeft: 8 }}>OFF</span>
                            )}
                          </div>
                        </div>
                        <button onClick={() => onDeleteAlert(a.id)}
                          title="삭제"
                          style={{
                            background: 'transparent',
                            border: '1px solid var(--m-outline-variant)',
                            color: 'var(--m-text-tertiary)',
                            borderRadius: 2, padding: '4px 8px',
                            fontSize: 10, fontWeight: 700, cursor: 'pointer',
                            fontFamily: 'inherit', flexShrink: 0,
                          }}>삭제</button>
                      </div>
                    ))
                  )
                )}
              </div>
            </motion.div>
          </BodyPortal>
        )}
      </AnimatePresence>
    </>
  )
}

/** 알림 종류별 라벨·의미색 — surge/plunge는 급등락 스캔(cron)이 만든다. */
/* 알림 한 줄 — 2026-11-05 재설계.
 *
 * 오너: "알림 BOX 테두리, 내용을 뜻하는 글자 색 등 모든게 너무 칙칙해."
 * 칙칙했던 이유는 색이 모자라서가 아니라 **위계가 없어서**다. 실측하면:
 *   · 4면 테두리가 전부 같은 회색 → 줄 20개가 회색 격자 하나로 뭉친다
 *   · 종류 라벨이 `text-transform: uppercase; letter-spacing: .08em`
 *     — 한글에는 대문자가 없고, 자간만 벌어져 글자가 흐려진다
 *   · 같은 정보가 **두 번** 찍힌다: 라벨 '급락' + 본문 '… -5.2% 급락 · 현재 ₩4,185'
 *     본문 문자열은 서버가 미리 조립한 것인데, 행에는 kind·change_pct·
 *     current_price 가 **필드로 이미 와 있다.**
 *
 * 그래서 색을 더 칠하는 대신:
 *   1) 4면 테두리 → **왼쪽 신호 바 3px**. 종류를 색으로 말하고 격자를 없앤다.
 *   2) 숫자를 가장 크게. 알림을 여는 이유는 "얼마나 움직였나"다.
 *   3) 서버 문장을 다시 쓰지 않고 **필드로 조립**해 중복을 없앤다.
 *      (필드가 없는 산문형 알림 — 분석·중기 — 은 문장을 그대로 쓴다)
 *   4) 라벨의 uppercase·letter-spacing 제거.
 *
 * 색은 **등락 2색 + 중립**만 쓴다. 새 색을 들이지 않는다 — 등락색이 이미
 * 이 앱에서 가장 강한 신호다.
 */
function NotifRow({ n, onClick }) {
  const meta = KIND_META[n.kind] || { label: '안내', tone: 'neutral' }
  const tone = meta.tone || 'neutral'
  const bar = tone === 'neg' ? 'var(--m-negative)'
            : tone === 'pos' ? 'var(--m-positive)'
            : 'var(--m-outline)'
  const unread = !n.read_at
  // 서버 문장 앞머리의 [보유]/[지수]/[관심] — 필드가 아니라 문장에만 있다.
  const scope = (String(n.message || '').match(/^\[([^\]]{1,4})\]/) || [])[1] || null
  // 수치형 알림인가(급등락·목표가) vs 산문형인가(분석·중기·실적)
  const numeric = n.change_pct != null || n.current_price != null
  const title = n.name || n.ticker || ''
  const price = n.current_price != null
    ? (isKrTicker(n.ticker) ? '₩' + Math.round(n.current_price).toLocaleString()
                            : '$' + Number(n.current_price).toFixed(2))
    : null

  return (
    <div onClick={onClick} style={{
      display: 'grid', gridTemplateColumns: '3px minmax(0,1fr)',
      gap: 10, margin: '1px 0', padding: '9px 10px 9px 0',
      borderBottom: '1px solid var(--m-outline-variant)',
      background: unread ? 'var(--m-surface-variant)' : 'transparent',
      cursor: 'pointer',
    }}>
      {/* 신호 바 — 읽은 것은 흐려진다. 읽음/안읽음을 테두리가 아니라 여기서 말한다. */}
      <span style={{ background: bar, opacity: unread ? 1 : 0.28, borderRadius: 1 }} />
      <div style={{ minWidth: 0 }}>
        <div style={{ display: 'flex', alignItems: 'baseline', gap: 6 }}>
          <span style={{ fontSize: 'var(--fs-micro)', fontWeight: 800,
            color: bar, flexShrink: 0 }}>{meta.label}</span>
          {scope && (
            <span style={{ fontSize: 'var(--fs-micro)', fontWeight: 700,
              color: 'var(--m-text-tertiary)', flexShrink: 0 }}>{scope}</span>
          )}
          <span className="ko-keep" style={{ fontSize: 'var(--fs-body-sm)', fontWeight: 800,
            color: 'var(--m-text)', overflow: 'hidden', textOverflow: 'ellipsis',
            whiteSpace: 'nowrap', flex: 1, minWidth: 0 }}>
            {numeric && title
              ? title
              : String(n.message || '').replace(/^\[[^\]]{1,4}\]\s*/, '')}
          </span>
          {n.change_pct != null && (
            <b className={n.change_pct >= 0 ? 'num-pos' : 'num-neg'}
              style={{ fontSize: 'var(--fs-body)', fontWeight: 800, flexShrink: 0,
                fontVariantNumeric: 'tabular-nums' }}>
              {n.change_pct >= 0 ? '+' : ''}{n.change_pct.toFixed(1)}%
            </b>
          )}
        </div>
        <div style={{ display: 'flex', alignItems: 'baseline', gap: 8, marginTop: 3,
          fontSize: 'var(--fs-micro)', color: 'var(--m-text-tertiary)',
          fontVariantNumeric: 'tabular-nums' }}>
          {numeric && price && <span>현재 {price}</span>}
          {n.target_price != null && <span>목표 {n.target_price}</span>}
          <span style={{ marginLeft: 'auto', flexShrink: 0 }}>{fmtRelTime(n.created_at)}</span>
        </div>
      </div>
    </div>
  )
}

/* tone 은 **방향**이다(올랐나/내렸나), 심각도가 아니다.
   예전 cls 는 급등을 'is-critical'(빨강), 급락을 'is-high'(주황)으로 줬다 —
   오른 것이 빨강, 내린 것이 주황이라 **등락색과 반대로** 읽혔다. */
const KIND_META = {
  high:   { label: '목표가', tone: 'pos' },      // 목표가 도달 = 위로
  low:    { label: '손절가', tone: 'neg' },
  surge:  { label: '급등',   tone: 'pos' },
  plunge: { label: '급락',   tone: 'neg' },
  info:     { label: '안내', tone: 'neutral' },
  earnings: { label: '실적', tone: 'neutral' },   // 실적발표 전날 cron
  strategy: { label: '분석', tone: 'neutral' },   // AI 전략 리포트 완료·실패
  midterm:  { label: '중기', tone: 'neutral' },   // 중기 국면이 바뀐 날만
}

// R6: 다문장 안내 — 문장마다 줄바꿈(pre-line 으로 렌더)
const INDEX_ALERT_HELP = [
  '보유 종목이 조용한 날에도 시장이 움직였으면 알립니다.',
  '임계는 지수마다 다릅니다 — VIX 는 ±5% 가 평범한 날이고 USD/KRW 는 ±1% 면 큰 날입니다.',
].join('\n')

const SCOPE_LABELS = [
  ['both', '보유+관심'], ['holdings', '보유만'], ['watchlist', '관심만'],
]

/**
 * 급등락 알림 설정 — 종목별 등록 없이 보유·관심 전체에 적용되는 단일 규칙.
 * 서버 기본값은 켜짐·±5%·보유+관심이라, 아무것도 안 해도 동작한다.
 */
function MoveAlertSettings({ open }) {
  const qc = useQueryClient()
  const { data } = useQuery({
    queryKey: ['move-prefs'],
    queryFn: getMovePrefs,
    staleTime: 60_000,
    enabled: open,
  })
  const [draft, setDraft] = useState(null)
  const [busy, setBusy]   = useState(false)
  const [err, setErr]     = useState('')

  useEffect(() => { if (data?.prefs) setDraft(data.prefs) }, [data])

  if (!draft) return null

  const saved = data?.prefs || {}
  const dirty = ['enabled', 'threshold_pct', 'scope']
    .some(k => String(draft[k]) !== String(saved[k]))

  async function commit(next) {
    setErr(''); setBusy(true)
    try {
      await saveMovePrefs({
        enabled: next.enabled,
        threshold_pct: Number(next.threshold_pct),
        scope: next.scope,
      })
      qc.invalidateQueries({ queryKey: ['move-prefs'] })
    } catch (e) {
      setErr(e.response?.data?.detail || '저장 실패')
    } finally { setBusy(false) }
  }

  const thrOk = Number(draft.threshold_pct) >= 1 && Number(draft.threshold_pct) <= 50

  return (
    <div style={{
      padding: '12px 12px 10px', margin: '6px 0 14px', borderRadius: 4,
      border: '1px solid var(--m-outline-variant)',
      background: 'var(--m-surface-variant)',
    }}>
      <div style={{ display: 'flex', alignItems: 'center', gap: 10, marginBottom: 6 }}>
        <div style={{ flex: 1, minWidth: 0 }}>
          <div style={{ fontSize: 12.5, fontWeight: 800, color: 'var(--m-text)' }}>
            급등락 알림
          </div>
          <div className="ko-keep" style={{ fontSize: 10, marginTop: 2,
            color: 'var(--m-text-tertiary)', lineHeight: 1.55,
            whiteSpace: 'pre-line' }}>
            {'보유·관심 종목 전체에 자동 적용 — 종목별 등록이 필요 없습니다.\n하루 변동률이 임계를 넘으면 알립니다.'}
          </div>
        </div>
        <button
          onClick={() => { const n = { ...draft, enabled: !draft.enabled }
            setDraft(n); commit(n) }}
          disabled={busy}
          style={{
            flexShrink: 0, padding: '5px 12px', borderRadius: 2,
            background: draft.enabled ? 'transparent' : 'var(--m-text)',
            border: `1px solid ${draft.enabled ? 'var(--m-outline-variant)' : 'var(--m-text)'}`,
            color: draft.enabled ? 'var(--m-text-secondary)' : 'var(--m-surface)',
            fontSize: 11, fontWeight: 800, fontFamily: 'inherit',
            cursor: busy ? 'default' : 'pointer', opacity: busy ? 0.5 : 1,
          }}>{busy ? '...' : draft.enabled ? '끄기' : '켜기'}</button>
      </div>

      {draft.enabled && (
        <>
          {/* 임계 — 프리셋 + 직접 입력 */}
          <div style={{ display: 'flex', alignItems: 'center', gap: 6,
            marginTop: 10, flexWrap: 'wrap' }}>
            <span style={{ fontSize: 10.5, fontWeight: 800, letterSpacing: '.05em',
              color: 'var(--m-text-tertiary)', textTransform: 'uppercase',
              marginRight: 2 }}>임계 ±</span>
            {[3, 5, 7, 10].map(v => (
              <button key={v} title={`하루 ±${v}% 이상 움직이면 알림`}
                onClick={() => setDraft({ ...draft, threshold_pct: v })}
                style={{
                  padding: '3px 9px', borderRadius: 2,
                  background: Number(draft.threshold_pct) === v ? 'var(--m-text)' : 'transparent',
                  border: `1px solid ${Number(draft.threshold_pct) === v ? 'var(--m-text)' : 'var(--m-outline-variant)'}`,
                  color: Number(draft.threshold_pct) === v ? 'var(--m-surface)' : 'var(--m-text-secondary)',
                  fontSize: 11, fontWeight: 800, cursor: 'pointer',
                  fontFamily: 'inherit', fontVariantNumeric: 'tabular-nums',
                }}>{v}%</button>
            ))}
            <input type="number" min="1" max="50" step="0.5"
              value={draft.threshold_pct}
              onChange={e => setDraft({ ...draft, threshold_pct: e.target.value })}
              aria-label="임계 변동률(%)"
              className="input"
              style={{ width: 62, padding: '3px 6px', borderRadius: 2,
                fontFamily: 'inherit', fontSize: 11, fontWeight: 700,
                fontVariantNumeric: 'tabular-nums' }} />
          </div>

          {/* 대상 범위 */}
          <div style={{ display: 'flex', alignItems: 'center', gap: 6, marginTop: 8 }}>
            <span style={{ fontSize: 10.5, fontWeight: 800, letterSpacing: '.05em',
              color: 'var(--m-text-tertiary)', textTransform: 'uppercase',
              marginRight: 2 }}>대상</span>
            {SCOPE_LABELS.map(([v, label]) => (
              <button key={v} onClick={() => setDraft({ ...draft, scope: v })}
                style={{
                  padding: '3px 9px', borderRadius: 2,
                  background: draft.scope === v ? 'var(--m-text)' : 'transparent',
                  border: `1px solid ${draft.scope === v ? 'var(--m-text)' : 'var(--m-outline-variant)'}`,
                  color: draft.scope === v ? 'var(--m-surface)' : 'var(--m-text-secondary)',
                  fontSize: 11, fontWeight: 800, cursor: 'pointer', fontFamily: 'inherit',
                }}>{label}</button>
            ))}
          </div>

          {err && (
            <div style={{ marginTop: 8, padding: 6, fontSize: 10.5, borderRadius: 2,
              border: '1px solid var(--m-negative)', color: 'var(--m-negative)' }}>
              {err}
            </div>
          )}

          <div style={{ display: 'flex', alignItems: 'center', gap: 8, marginTop: 10 }}>
            {/* R4: 주 액션은 .btn-primary 단일 위계 — 색은 클래스에서, 크기만 패널에 맞춘다 */}
            <button className="btn-primary"
              onClick={() => commit(draft)} disabled={busy || !dirty || !thrOk}
              style={{ width: 'auto', padding: '5px 14px', borderRadius: 2,
                fontSize: 11 }}>{busy ? '저장 중…' : dirty ? '저장' : '저장됨'}</button>
            <span className="ko-keep" style={{ fontSize: 9.5,
              color: 'var(--m-text-tertiary)', lineHeight: 1.5 }}>
              약 15분 간격 스캔 · 되돌아왔다 다시 넘으면 재알림
            </span>
          </div>
        </>
      )}
    </div>
  )
}

/**
 * 지수 알림 설정 — 상단 마켓바의 지수에 임계치 알림.
 *
 * 임계가 지수별인 이유: 종목과 같은 ±5% 를 쓰면 VIX 는 거의 매일 울리고
 * USD/KRW 는 영원히 조용하다. 기본값·허용 범위·스캔 주기는 **서버가 준 값만**
 * 쓴다 (화면에 손으로 적으면 어긋나고, 어긋나도 아무도 모른다).
 */
function IndexAlertSettings({ open }) {
  const qc = useQueryClient()
  const { data } = useQuery({
    queryKey: ['index-prefs'],
    queryFn: getIndexPrefs,
    staleTime: 60_000,
    enabled: open,
  })
  const [draft, setDraft] = useState({})     // ticker -> 임계 입력값(문자열 허용)
  const [busy, setBusy]   = useState(false)
  const [err, setErr]     = useState('')

  useEffect(() => {
    if (!data?.items) return
    setDraft(Object.fromEntries(data.items.map(i => [i.ticker, i.threshold_pct])))
  }, [data])

  if (!data?.items) return null

  const master = data.enabled
  const [thrMin, thrMax] = data.threshold_range || [0.2, 50]
  const scanMin = Math.round((data.scan_interval_sec || 900) / 60)

  const dirty = data.items.filter(
    i => Number(draft[i.ticker]) !== Number(i.threshold_pct))
  const allOk = dirty.every(i => {
    const v = Number(draft[i.ticker])
    return Number.isFinite(v) && v >= thrMin && v <= thrMax
  })
  const onCount = data.items.filter(i => i.enabled).length

  async function commit(body) {
    setErr(''); setBusy(true)
    try {
      await saveIndexPrefs(body)
      qc.invalidateQueries({ queryKey: ['index-prefs'] })
    } catch (e) {
      setErr(e.response?.data?.detail || '저장 실패')
    } finally { setBusy(false) }
  }

  return (
    <div style={{
      padding: '12px 12px 10px', margin: '6px 0 14px', borderRadius: 4,
      border: '1px solid var(--m-outline-variant)',
      background: 'var(--m-surface-variant)',
    }}>
      <div style={{ display: 'flex', alignItems: 'center', gap: 10, marginBottom: 6 }}>
        <div style={{ flex: 1, minWidth: 0 }}>
          <div style={{ fontSize: 12.5, fontWeight: 800, color: 'var(--m-text)' }}>
            지수 알림{' '}
            <span style={{ fontWeight: 700, fontSize: 10.5,
              color: 'var(--m-text-tertiary)' }}>({onCount}개 감시 중)</span>
          </div>
          {/* R6: 다문장 안내는 문장마다 줄바꿈 */}
          <div className="ko-keep" style={{ fontSize: 10, marginTop: 2,
            color: 'var(--m-text-tertiary)', lineHeight: 1.55,
            whiteSpace: 'pre-line' }}>
            {INDEX_ALERT_HELP}
          </div>
        </div>
        <button
          onClick={() => commit({ enabled: !master })}
          disabled={busy}
          style={{
            flexShrink: 0, padding: '5px 12px', borderRadius: 2,
            background: master ? 'transparent' : 'var(--m-text)',
            border: '1px solid ' + (master ? 'var(--m-outline-variant)' : 'var(--m-text)'),
            color: master ? 'var(--m-text-secondary)' : 'var(--m-surface)',
            fontSize: 11, fontWeight: 800, fontFamily: 'inherit',
            cursor: busy ? 'default' : 'pointer', opacity: busy ? 0.5 : 1,
          }}>{busy ? '...' : master ? '끄기' : '켜기'}</button>
      </div>

      {master && (
        <>
          {/* 지수 목록 — 라벨 폭을 고정해 입력칸 시작 x 를 맞춘다 */}
          <div style={{ marginTop: 10, display: 'grid', rowGap: 4 }}>
            {data.items.map(it => {
              const v = draft[it.ticker]
              const n = Number(v)
              const bad = !Number.isFinite(n) || n < thrMin || n > thrMax
              return (
                <div key={it.ticker} style={{
                  display: 'grid', gridTemplateColumns: '68px 1fr auto',
                  alignItems: 'center', columnGap: 8,
                }}>
                  <span title={it.ticker} style={{ fontSize: 11, fontWeight: 800,
                    color: it.enabled ? 'var(--m-text)' : 'var(--m-text-tertiary)',
                    overflow: 'hidden', textOverflow: 'ellipsis',
                    whiteSpace: 'nowrap' }}>{it.name}</span>

                  <span style={{ display: 'flex', alignItems: 'center', gap: 5 }}>
                    <span style={{ fontSize: 10.5, fontWeight: 700,
                      color: 'var(--m-text-tertiary)' }}>±</span>
                    <input type="number" min={thrMin} max={thrMax} step="0.1"
                      value={v ?? ''}
                      disabled={!it.enabled}
                      onChange={e => setDraft({ ...draft, [it.ticker]: e.target.value })}
                      aria-label={it.name + ' 임계 변동률(%)'}
                      data-index-ticker={it.ticker}
                      className="input"
                      style={{ width: 58, padding: '2px 6px', borderRadius: 2,
                        fontFamily: 'inherit', fontSize: 11, fontWeight: 700,
                        fontVariantNumeric: 'tabular-nums',
                        opacity: it.enabled ? 1 : 0.45,
                        borderColor: bad ? 'var(--m-negative)' : undefined }} />
                    <span style={{ fontSize: 10,
                      color: 'var(--m-text-tertiary)' }}>%</span>
                    {it.customized && (
                      <span title={'기본값 ±' + it.default_threshold_pct + '%'}
                        style={{ fontSize: 9, fontWeight: 800, padding: '1px 4px',
                          borderRadius: 2,
                          border: '1px solid var(--m-outline-variant)',
                          color: 'var(--m-text-tertiary)' }}>변경</span>
                    )}
                  </span>

                  <button
                    onClick={() => commit({ items: [{
                      ticker: it.ticker, enabled: !it.enabled,
                      threshold_pct: Number(draft[it.ticker] ?? it.threshold_pct),
                    }] })}
                    disabled={busy}
                    title={it.enabled ? '이 지수 알림 끄기' : '이 지수 알림 켜기'}
                    style={{
                      padding: '2px 9px', borderRadius: 2,
                      background: it.enabled ? 'var(--m-text)' : 'transparent',
                      border: '1px solid ' + (it.enabled ? 'var(--m-text)' : 'var(--m-outline-variant)'),
                      color: it.enabled ? 'var(--m-surface)' : 'var(--m-text-tertiary)',
                      fontSize: 10, fontWeight: 800, fontFamily: 'inherit',
                      cursor: busy ? 'default' : 'pointer',
                    }}>{it.enabled ? '켜짐' : '꺼짐'}</button>
                </div>
              )
            })}
          </div>

          {err && (
            <div style={{ marginTop: 8, padding: 6, fontSize: 10.5, borderRadius: 2,
              border: '1px solid var(--m-negative)', color: 'var(--m-negative)' }}>
              {err}
            </div>
          )}

          <div style={{ display: 'flex', alignItems: 'center', gap: 8, marginTop: 10,
            flexWrap: 'wrap' }}>
            {/* R4: 주 액션은 .btn-primary 단일 위계 */}
            <button className="btn-primary"
              onClick={() => commit({ items: dirty.map(i => ({
                ticker: i.ticker, enabled: i.enabled,
                threshold_pct: Number(draft[i.ticker]),
              })) })}
              disabled={busy || dirty.length === 0 || !allOk}
              style={{ width: 'auto', padding: '5px 14px', borderRadius: 2,
                fontSize: 11 }}>
              {busy ? '저장 중…' : dirty.length ? '저장 (' + dirty.length + ')' : '저장됨'}
            </button>
            <button className="btn-secondary"
              onClick={() => commit({ reset: true })} disabled={busy}
              title="모든 지수를 내장 기본 임계로 되돌립니다"
              style={{ padding: '5px 10px', borderRadius: 2, fontSize: 10.5 }}>
              기본값으로</button>
            <span className="ko-keep" style={{ fontSize: 9.5,
              color: 'var(--m-text-tertiary)', lineHeight: 1.5 }}>
              약 {scanMin}분 간격 스캔 · 되돌아왔다 다시 넘으면 재알림
            </span>
          </div>
        </>
      )}
    </div>
  )
}

function EmptyState({ title, desc }) {
  return (
    <div className="ko-keep" style={{ padding: '40px 16px', textAlign: 'center',
      color: 'var(--m-text-tertiary)' }}>
      <div style={{ fontSize: 13, fontWeight: 800,
        color: 'var(--m-text-secondary)', marginBottom: 6 }}>{title}</div>
      {/* R6: 다문장 안내는 문장마다 줄바꿈 */}
      <div style={{ fontSize: 11, lineHeight: 1.7, whiteSpace: 'pre-line' }}>{desc}</div>
    </div>
  )
}

function fmtRelTime(epochSec) {
  if (!epochSec) return ''
  const diff = Date.now() / 1000 - epochSec
  if (diff < 60)        return '방금 전'
  if (diff < 3600)      return `${Math.floor(diff / 60)}분 전`
  if (diff < 86400)     return `${Math.floor(diff / 3600)}시간 전`
  if (diff < 86400 * 7) return `${Math.floor(diff / 86400)}일 전`
  const d = new Date(epochSec * 1000)
  return `${d.getMonth() + 1}/${d.getDate()}`
}
