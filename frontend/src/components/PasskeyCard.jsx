import React, { useState } from 'react'
import { useQuery, useQueryClient } from '@tanstack/react-query'
import api from '../api'
import { passkeySupported, registerPasskey } from '../passkeyClient'

/**
 * 패스키(지문·얼굴) 관리 — 2026-12-03, 오너 요청
 *
 * 오너: "2단계 인증 그럼 패스키(지문)로 변경하자"
 *
 * 🟥 화면에서 분명히 해 둘 것 두 가지:
 *   ① 지문은 **기기를 떠나지 않는다.** 서버가 받는 것은 공개키뿐이다.
 *      "내 지문이 서버에 저장되나?"는 누구나 하는 걱정이라 먼저 답한다.
 *   ② 패스키는 **기기마다** 등록한다. 노트북에서 등록해도 휴대폰은 따로다.
 *      이걸 안 적으면 "등록했는데 폰에서 안 되네"가 고장으로 읽힌다.
 */
const passkeyStatus = () => api.get('/auth/passkey/status').then(r => r.data)

export default function PasskeyCard() {
  const qc = useQueryClient()
  const [busy, setBusy] = useState(false)
  const [msg, setMsg] = useState(null)
  const { data, isLoading } = useQuery({
    queryKey: ['passkey-status'], queryFn: passkeyStatus, retry: false,
  })

  const supported = passkeySupported()
  const keys = data?.keys || []

  async function add() {
    setBusy(true); setMsg(null)
    try {
      const label = (navigator.userAgentData?.platform || navigator.platform || '이 기기')
        .toString().slice(0, 30)
      await registerPasskey(label)
      await qc.invalidateQueries({ queryKey: ['passkey-status'] })
      setMsg({ ok: true, text: '등록했습니다. 다음 로그인부터 지문·얼굴만으로 들어올 수 있습니다.' })
    } catch (e) {
      setMsg({
        ok: false,
        text: e?.name === 'NotAllowedError'
          ? '취소했습니다.'
          : (e?.response?.data?.detail || e?.message || '등록에 실패했습니다.'),
      })
    } finally { setBusy(false) }
  }

  async function remove(credId) {
    if (!window.confirm('이 패스키를 지울까요? 그 기기에서는 지문 로그인이 안 됩니다.')) return
    setBusy(true); setMsg(null)
    try {
      await api.delete(`/auth/passkey/${encodeURIComponent(credId)}`)
      await qc.invalidateQueries({ queryKey: ['passkey-status'] })
    } catch (e) {
      setMsg({ ok: false, text: e?.response?.data?.detail || '삭제에 실패했습니다.' })
    } finally { setBusy(false) }
  }

  return (
    <div className="card" style={{ marginBottom: 16 }}>
      <h3 style={{ fontSize: 'var(--fs-subtitle)', fontWeight: 700, margin: '0 0 6px' }}>
        패스키 (지문·얼굴)
      </h3>
      <p className="ko-keep" style={MUTED}>
        비밀번호 대신 기기의 지문·얼굴로 로그인합니다.
        <b> 지문은 기기 밖으로 나가지 않습니다</b> — 서버에는 공개키만 저장됩니다.
        가짜 사이트에서는 아예 동작하지 않아 피싱에 강합니다.
      </p>

      {!supported ? (
        <p style={MUTED}>이 브라우저는 패스키를 지원하지 않습니다.</p>
      ) : data && data.available === false ? (
        <p style={MUTED}>서버에서 패스키 기능이 꺼져 있습니다. ({data.reason})</p>
      ) : (
        <>
          {isLoading ? (
            <p style={MUTED}>불러오는 중…</p>
          ) : keys.length === 0 ? (
            <p style={MUTED}>등록된 기기가 없습니다.</p>
          ) : (
            <div style={{ display: 'grid', gap: 1, background: 'var(--clr-border)',
              margin: '10px 0' }}>
              {keys.map(k => (
                <div key={k.cred_id} style={ROW}>
                  <span style={{ fontSize: 'var(--fs-body-sm)', fontWeight: 600 }}>
                    {k.name || '이름 없음'}
                  </span>
                  <span style={{ fontSize: 'var(--fs-caption)', color: 'var(--clr-text-sub)' }}>
                    {k.last_used_at
                      ? `마지막 사용 ${new Date(k.last_used_at * 1000).toLocaleDateString('ko-KR')}`
                      : '아직 쓰지 않음'}
                  </span>
                  <button onClick={() => remove(k.cred_id)} disabled={busy}
                    style={DEL}>삭제</button>
                </div>
              ))}
            </div>
          )}

          <button className="btn-primary" onClick={add} disabled={busy}
            style={{ padding: '9px 14px' }}>
            {busy ? '…' : '이 기기 등록'}
          </button>
          <p style={MUTED}>
            패스키는 <b>기기마다</b> 등록합니다. 노트북에서 등록해도 휴대폰은 따로 등록해야 합니다.
            비밀번호 로그인은 그대로 남아 있어, 기기를 잃어도 들어올 수 있습니다.
          </p>
        </>
      )}

      {msg && (
        <p className="ko-keep" style={{ ...MUTED, color: msg.ok ? 'var(--clr-pos)' : 'var(--clr-neg)' }}>
          {msg.text}
        </p>
      )}
    </div>
  )
}

/* 가변 길이 라벨 목록은 고정폭 그리드 — 정렬 규약 */
const ROW = {
  display: 'grid',
  gridTemplateColumns: '132px 1fr auto',
  alignItems: 'center',
  gap: 10,
  padding: '9px 2px',
  background: 'var(--clr-surface)',
}
const DEL = {
  background: 'transparent', border: '1px solid var(--clr-border)',
  borderRadius: 2, padding: '4px 9px', cursor: 'pointer',
  fontSize: 'var(--fs-caption)', color: 'var(--clr-text-sub)', fontFamily: 'inherit',
}
const MUTED = {
  fontSize: 'var(--fs-caption)', color: 'var(--clr-text-sub)',
  margin: '8px 0 0', lineHeight: 1.7,
}
