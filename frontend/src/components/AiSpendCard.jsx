import React, { useState } from 'react'
import { useQuery, useQueryClient } from '@tanstack/react-query'
import { adminAiSpend, adminSetAiCronMode } from '../api'

/**
 * 이번 달 API 지출 — 작업별 (관리자 전용, 2026-11-29)
 *
 * 왜 만들었나:
 * 카드에 $16.50 이 세 번 찍히는 동안 "어느 기능이 쓴 돈인지" 다온 어디에도
 * 없었다. 콘솔 사용량 화면은 **모델별**로만 갈라 준다 — 종목 분석과 시황
 * 브리핑은 둘 다 Sonnet 이라 구별이 안 된다. 결국 청구서 발행 **간격**을
 * 역산해서 범인(매일 도는 Opus 전략 리포트)을 찾았다. 그건 추리지 측정이 아니다.
 *
 * 이 카드가 답하는 질문은 하나다: **지금 돈을 쓰는 건 무엇인가.**
 * 그래서 금액이 가장 큰 글자고, 작업 이름이 그 옆이고, 토큰 수는 보조다.
 *
 * 🟥 여기 뜨는 숫자에 개인 정보는 없다 — 서버 원장이 작업 이름과 토큰 수만 적는다.
 *    그래서 가림(privacy) 모드를 통과시키지 않는다. 내 자산이 아니라 운영비다.
 */

const USD = (v) => '$' + (v >= 10 ? v.toFixed(2) : v.toFixed(3))
const KRW_RATE = 1340      // 어림 환산용. 정확한 청구는 카드사 환율을 따른다.

export default function AiSpendCard() {
  const qc = useQueryClient()
  const [busy, setBusy] = useState(false)
  const { data, isLoading, error } = useQuery({
    queryKey: ['ai-spend'],
    queryFn: () => adminAiSpend(30),
    staleTime: 60_000,
  })

  async function setMode(mode) {
    setBusy(true)
    try {
      await adminSetAiCronMode(mode)
      await qc.invalidateQueries({ queryKey: ['ai-spend'] })
    } catch (e) {
      alert(e?.response?.data?.detail || '전환에 실패했습니다.')
    } finally { setBusy(false) }
  }

  if (isLoading) {
    return <div className="card" style={{ marginBottom: 16 }}>
      <h3 style={H3}>API 지출</h3>
      <p style={MUTED}>불러오는 중…</p>
    </div>
  }
  if (error) {
    return <div className="card" style={{ marginBottom: 16 }}>
      <h3 style={H3}>API 지출</h3>
      <p style={MUTED}>원장을 읽지 못했습니다. 서버가 최신 버전인지 확인하세요.</p>
    </div>
  }

  const jobs = data?.jobs || []
  const manual = data?.mode !== 'auto'
  const monthUsd = data?.month_usd || 0
  const top = jobs[0]

  // 원장 시작 시각 — 이게 없으면 "이번 달 $0.4" 가 청구서와 어긋나 보인다.
  const from = data?.ledger_from
  const fromTxt = from
    ? new Date(from * 1000).toLocaleDateString('ko-KR', { month: 'long', day: 'numeric' })
    : null

  return (
    <div className="card" style={{ marginBottom: 16 }}>
      <h3 style={H3}>API 지출 — 작업별</h3>

      {/* ── 이번 달 합계 ─────────────────────────────── */}
      <div style={{ display: 'flex', alignItems: 'baseline', gap: 10, marginBottom: 4 }}>
        <strong style={{ fontSize: 'var(--fs-display)', fontWeight: 700, letterSpacing: '-0.02em' }}>
          {USD(monthUsd)}
        </strong>
        <span style={{ fontSize: 'var(--fs-body)', color: 'var(--clr-text-sub)' }}>
          약 {Math.round(monthUsd * KRW_RATE).toLocaleString()}원
        </span>
        <span style={{ fontSize: 'var(--fs-body-sm)', color: 'var(--clr-text-sub)', marginLeft: 'auto' }}>
          {data?.month_label} · 호출 {data?.month_calls || 0}회
        </span>
      </div>
      {fromTxt ? (
        <p style={{ ...MUTED, marginTop: 0 }}>
          원장은 {fromTxt}부터 쌓입니다. 그 전 지출은 콘솔에만 있습니다.
        </p>
      ) : (
        <p style={{ ...MUTED, marginTop: 0 }}>
          아직 기록된 호출이 없습니다 — 수기 모드라면 정상입니다.
        </p>
      )}

      {/* ── 자동 / 수기 ──────────────────────────────── */}
      <div style={{
        border: '1px solid var(--clr-border)', borderRadius: 6,
        padding: '10px 12px', margin: '14px 0',
      }}>
        <div style={{ display: 'flex', alignItems: 'center', gap: 10 }}>
          <strong style={{ fontSize: 'var(--fs-body)' }}>
            예약 실행 — {manual ? '수기' : '자동'}
          </strong>
          <button
            className="btn-primary"
            disabled={busy}
            onClick={() => setMode(manual ? 'auto' : 'manual')}
            style={{ marginLeft: 'auto', padding: '5px 12px', fontSize: 'var(--fs-body-sm)' }}
          >
            {busy ? '…' : manual ? '자동으로' : '수기로'}
          </button>
        </div>
        <p style={{ ...MUTED, marginBottom: 0 }}>
          {manual
            ? 'AI 예약 작업이 돈을 쓰지 않습니다. 필요할 때 화면에서 직접 만드세요. 알림·시세·발굴 스캔은 그대로 돕니다(무료).'
            : '전략 리포트·시황 브리핑·주간 리밸런싱·보유종목 분석이 매일 자동으로 돕니다. 비용이 발생합니다.'}
        </p>
      </div>

      {/* ── 작업별 ───────────────────────────────────── */}
      {jobs.length === 0 ? (
        <p style={MUTED}>최근 {data?.since_days}일간 기록된 호출이 없습니다.</p>
      ) : (
        <>
          {top && (
            <p style={{ fontSize: 'var(--fs-body-sm)', margin: '0 0 10px', lineHeight: 1.6 }}>
              가장 많이 쓴 곳은 <strong>{top.label}</strong>
              {top.pct >= 50 && <> — 전체의 <strong>{top.pct}%</strong></>}입니다.
            </p>
          )}
          <div style={{ display: 'grid', gap: 1, background: 'var(--clr-border)' }}>
            {jobs.map(j => (
              <JobRow key={j.job + j.model} j={j} />
            ))}
          </div>
          <p style={{ ...MUTED, marginBottom: 0 }}>
            최근 {data?.since_days}일 합계 {USD(data?.window_usd || 0)} · 웹 검색은 1회 $0.01로 따로 셉니다.
          </p>
        </>
      )}
    </div>
  )
}

/* 🟥 정렬 규약: 가변 길이 라벨 목록은 고정폭 그리드로 고정한다.
   '전략 리포트'와 '시황 — 내 종목 한 줄' 이 섞이면 ::before·flex 로는
   시작 x 가 어긋난다. 오너가 검토할 일이 아니다(2026-09-10 지시). */
const ROW = {
  display: 'grid',
  gridTemplateColumns: '132px 1fr 76px',
  alignItems: 'baseline',
  gap: 10,
  padding: '9px 2px',
  background: 'var(--clr-surface)',
}

function JobRow({ j }) {
  const tokens = (j.input + j.output).toLocaleString()
  return (
    <div style={ROW}>
      <span style={{ fontSize: 'var(--fs-body)', fontWeight: 600 }}>{j.label}</span>
      <span style={{ fontSize: 'var(--fs-caption)', color: 'var(--clr-text-sub)' }}>
        {j.calls}회 · {tokens} 토큰
        {j.searches > 0 && <> · 검색 {j.searches}회</>}
        <br />
        {j.model.replace('claude-', '')}
        {j.last_h != null && <> · {fmtAgo(j.last_h)}</>}
      </span>
      <span style={{ fontSize: 'var(--fs-body)', fontWeight: 700, textAlign: 'right', fontVariantNumeric: 'tabular-nums' }}>
        {USD(j.usd)}
        <br />
        <span style={{ fontSize: 'var(--fs-micro)', fontWeight: 400, color: 'var(--clr-text-sub)' }}>
          {j.pct}%
        </span>
      </span>
    </div>
  )
}

function fmtAgo(h) {
  if (h < 1) return '방금'
  if (h < 24) return `${Math.round(h)}시간 전`
  return `${Math.round(h / 24)}일 전`
}

const H3 = { fontSize: 'var(--fs-subtitle)', fontWeight: 700, margin: '0 0 10px' }
const MUTED = { fontSize: 'var(--fs-caption)', color: 'var(--clr-text-sub)', margin: '6px 0 0', lineHeight: 1.6 }
