import React, { useState, useEffect } from 'react'
import { displayNameOf } from '../utils/userName'
import { useQuery, useQueryClient } from '@tanstack/react-query'
import { motion, AnimatePresence } from 'motion/react'
import { useStore } from '../store'
import AnalysisAdminCard from '../components/AnalysisAdminCard'
import AdminApiKeyCard from '../components/AdminApiKeyCard'
import AiSpendCard from '../components/AiSpendCard'
import TabUsagePanel from '../components/TabUsagePanel'
import {
  listUsers, adminApproveUser, adminRejectUser, adminSuspendUser, adminReinstateUser,
  adminToggleAi, adminPromoteUser, adminDeleteUser, adminGetStats, adminGetAuditLog,
  adminUnlock, adminSetPassword, getInviteCode, setInviteCode,
} from '../api'

/**
 * 관리자 탭 — 앱 사용자 종합 관리 + 사용 현황 모니터링.
 * - 가입 승인 대기 사용자 (Pending) 승인/거부
 * - 전체 사용자: AI 권한 / 정지 / 관리자 승격 / 삭제
 * - 사용 현황: 총 사용자 / 활동 사용자 / 가입 추이 / AI 호출 추이
 * - 활동 로그: 최근 50개
 */
export default function AdminTab() {
  const qc = useQueryClient()
  const currentUser = useStore(s => s.currentUser)
  const adminStatus = useStore(s => s.adminStatus)

  // is_admin 체크 — 일반 사용자는 접근 불가 메시지
  if (!currentUser?.is_admin) {
    return (
      <div style={{ padding: 40, textAlign: 'center' }}>
        <div className="emoji-mute" style={{ fontSize: 48, marginBottom: 10 }}>🔒</div>
        <div style={{ fontSize: 16, fontWeight: 700, color: 'var(--clr-text-strong)', marginBottom: 6 }}>
          관리자 권한이 필요합니다
        </div>
        <div className="ko-keep" style={{ fontSize: 12, color: 'var(--clr-text-muted)' }}>
          이 탭은 앱 사용자 및 사용 현황 관리 전용입니다.
        </div>
      </div>
    )
  }

  // 관리자 모드 잠금 해제 (별도 화면)
  if (!adminStatus.unlocked) {
    return <AdminUnlockPanel />
  }

  return <AdminDashboard />
}

/* ── 관리자 잠금 해제 패널 ── */
function AdminUnlockPanel() {
  const qc = useQueryClient()
  const adminStatus = useStore(s => s.adminStatus)
  const setAdminStatus = useStore(s => s.setAdminStatus)
  const [password, setPassword] = useState('')
  const [newPw, setNewPw] = useState('')
  const [confirmPw, setConfirmPw] = useState('')
  const [err, setErr] = useState('')
  const [busy, setBusy] = useState(false)

  async function handleUnlock(e) {
    e.preventDefault()
    setErr(''); setBusy(true)
    try {
      await adminUnlock(password)
      qc.invalidateQueries({ queryKey: ['admin-status'] })
      setAdminStatus({ ...adminStatus, unlocked: true })
    } catch (e) {
      setErr(e.response?.data?.detail || '암호가 일치하지 않습니다')
    } finally {
      setBusy(false)
    }
  }
  async function handleSetPw(e) {
    e.preventDefault()
    setErr(''); setBusy(true)
    if (newPw.length < 6) { setErr('6자 이상 입력하세요'); setBusy(false); return }
    if (newPw !== confirmPw) { setErr('확인 비밀번호가 일치하지 않습니다'); setBusy(false); return }
    try {
      await adminSetPassword('', newPw)
      qc.invalidateQueries({ queryKey: ['admin-status'] })
      setAdminStatus({ ...adminStatus, password_set: true, unlocked: true })
    } catch (e) {
      setErr(e.response?.data?.detail || '설정 실패')
    } finally {
      setBusy(false)
    }
  }

  return (
    <div style={{ padding: '24px 16px', maxWidth: 420, margin: '0 auto' }}>
      <div className="emoji-mute" style={{ fontSize: 36, textAlign: 'center', marginBottom: 8 }}>🛡</div>
      <div style={{ fontSize: 18, fontWeight: 800, textAlign: 'center',
        color: 'var(--clr-text-strong)', marginBottom: 6, letterSpacing: '-.02em' }}>
        관리자 모드
      </div>
      <div className="ko-keep" style={{ fontSize: 12, color: 'var(--clr-text-muted)',
        textAlign: 'center', marginBottom: 20, lineHeight: 1.6 }}>
        사용자 승인 · AI 권한 부여 등 민감한 작업을 수행합니다. <br/>
        세션은 1시간 동안 유지됩니다.
      </div>

      {adminStatus.password_set ? (
        <form onSubmit={handleUnlock}>
          <label style={lblStyle}>관리자 암호</label>
          <input className="input" type="password" value={password}
            onChange={e => setPassword(e.target.value)}
            placeholder="••••••••" required autoFocus />
          {err && <div style={errStyle}>{err}</div>}
          <button type="submit" disabled={busy} style={btnStyle}>
            {busy ? '확인 중...' : '잠금 해제'}
          </button>
        </form>
      ) : (
        <form onSubmit={handleSetPw}>
          <div style={{ padding: '10px 12px', background: 'var(--clr-warn-bg)',
            border: '1px solid var(--clr-warn-border, #FED7AA)', borderRadius: 8,
            fontSize: 11, color: 'var(--clr-warn-dark, #9A3412)', lineHeight: 1.6, marginBottom: 14 }}>
            <strong>최초 설정</strong> — 관리자 암호를 설정해주세요. 이 암호는 사용자 관리 기능 접근 시마다 필요합니다.
          </div>
          <label style={lblStyle}>새 관리자 암호 (6자 이상)</label>
          <input className="input" type="password" value={newPw}
            onChange={e => setNewPw(e.target.value)} placeholder="••••••••" required />
          <label style={{ ...lblStyle, marginTop: 10 }}>암호 확인</label>
          <input className="input" type="password" value={confirmPw}
            onChange={e => setConfirmPw(e.target.value)} placeholder="••••••••" required />
          {err && <div style={errStyle}>{err}</div>}
          <button type="submit" disabled={busy} style={btnStyle}>
            {busy ? '설정 중...' : '관리자 암호 설정'}
          </button>
        </form>
      )}
    </div>
  )
}

/* ── 관리자 대시보드 (잠금 해제 후) ── */
/* ── 가입 초대 코드 카드 (공통 코드 게이트) ── */
function InviteCodeCard() {
  const [code, setCode] = useState('')
  const [enabled, setEnabled] = useState(false)
  const [busy, setBusy] = useState(false)
  const [msg, setMsg] = useState('')

  useEffect(() => {
    let alive = true
    getInviteCode()
      .then(r => { if (alive) { setCode(r.code || ''); setEnabled(!!r.enabled) } })
      .catch(() => {})
    return () => { alive = false }
  }, [])

  async function save() {
    if (busy) return
    setBusy(true); setMsg('')
    try {
      const r = await setInviteCode(code.trim())
      setEnabled(!!r.enabled)
      setMsg(r.enabled ? '저장됨 — 이 코드를 친구에게 공유하세요.'
                       : '코드를 비웠습니다 — 게이트 해제(누구나 가입 신청 가능).')
    } catch (e) {
      setMsg(e.response?.data?.detail || '저장 실패')
    } finally { setBusy(false) }
  }
  function gen() { setCode(`DAON-${Math.floor(1000 + Math.random() * 9000)}`) }

  const inputStyle = {
    flex: 1, minWidth: 150, boxSizing: 'border-box', padding: '7px 10px',
    borderRadius: 2, border: '1px solid var(--m-outline-variant)',
    background: 'var(--m-surface)', color: 'var(--m-text)', fontSize: 13,
    fontWeight: 700, fontFamily: 'inherit', letterSpacing: '.02em',
  }
  return (
    <div className="mono-card" style={{ marginBottom: 12 }}>
      <div className="mono-section-title is-accent" style={{ marginBottom: 4 }}>가입 초대 코드</div>
      <div className="mono-section-sub ko-keep" style={{ marginBottom: 10 }}>
        코드를 설정하면 <strong>이 코드를 입력한 사람만</strong> 가입 신청할 수 있습니다 (봇·낯선 가입 차단).
        비워두면 게이트가 해제됩니다. 가입 후엔 기존처럼 관리자 승인이 필요합니다.
      </div>
      <div style={{ display: 'flex', gap: 6, flexWrap: 'wrap', alignItems: 'center' }}>
        <input value={code} onChange={e => setCode(e.target.value)}
          placeholder="예: DAON-1234" autoComplete="off" style={inputStyle} />
        <button onClick={gen} disabled={busy} style={{
          flexShrink: 0, padding: '7px 12px', borderRadius: 2, background: 'transparent',
          border: '1px solid var(--m-outline-variant)', color: 'var(--m-text-secondary)',
          fontSize: 12, fontWeight: 700, cursor: 'pointer', fontFamily: 'inherit' }}>생성</button>
        <button onClick={save} disabled={busy} style={{
          flexShrink: 0, padding: '7px 14px', borderRadius: 2,
          background: 'var(--m-text)', border: '1px solid var(--m-text)',
          color: 'var(--m-surface)', fontSize: 12, fontWeight: 800,
          cursor: busy ? 'default' : 'pointer', opacity: busy ? 0.5 : 1, fontFamily: 'inherit' }}>
          {busy ? '저장 중…' : '저장'}</button>
      </div>
      <div style={{ marginTop: 8, fontSize: 11, fontWeight: 700,
        color: enabled ? 'var(--m-positive)' : 'var(--m-text-tertiary)' }}>
        {enabled ? '● 게이트 ON — 코드 입력자만 가입' : '○ 게이트 OFF — 누구나 가입 신청 가능'}
      </div>
      {msg && (
        <div className="ko-keep" style={{ marginTop: 4, fontSize: 11,
          color: 'var(--m-text-secondary)' }}>{msg}</div>
      )}
    </div>
  )
}

function AdminDashboard() {
  const qc = useQueryClient()
  const adminStatus = useStore(s => s.adminStatus)
  const setAdminStatus = useStore(s => s.setAdminStatus)
  const [section, setSection] = useState('users') // 'users' | 'stats' | 'audit'
  const [filter,  setFilter]  = useState('all')   // 'all' | 'pending' | 'approved' | 'suspended'

  const { data: usersData, isError, error } = useQuery({
    queryKey: ['admin-users'],
    queryFn: listUsers,
    refetchInterval: 30_000,
    retry: false,
  })
  // 서버 재시작·세션 만료(1h)로 관리자 잠금이 풀리면 /admin/users 가 401 → 목록이 빈 채로 보임.
  // 이때 조용히 비우지 말고 잠금 화면으로 자동 복귀시켜 재인증을 유도 (승인 기능 '사라짐' 오인 방지).
  useEffect(() => {
    if (isError && error?.response?.status === 401) {
      setAdminStatus({ ...adminStatus, unlocked: false })
    }
  }, [isError, error])

  const users = usersData?.users || []
  const pendingCount = users.filter(u => u.status === 'pending').length

  const filteredUsers = filter === 'all' ? users : users.filter(u => u.status === filter)

  return (
    <div style={{ paddingTop: 8 }}>
      {/* 헤더 + 섹션 토글 */}
      <div style={{ display: 'flex', alignItems: 'center', justifyContent: 'space-between',
        marginBottom: 12, flexWrap: 'wrap', gap: 6 }}>
        <div>
          <div style={{ fontSize: 16, fontWeight: 900, color: 'var(--clr-text-strong)',
            letterSpacing: '-.03em' }}>다온 관리자</div>
          <div className="ko-keep" style={{ fontSize: 11, color: 'var(--clr-text-muted)' }}>
            사용자 · AI 권한 · 사용 현황을 관리합니다
          </div>
        </div>
        <div className="seg-ctrl" style={{ flex: 'none' }}>
          {[
            ['users', '사용자', pendingCount > 0 ? pendingCount : null],
            ['ops',   '운영', null],
            ['stats', '사용 현황', null],
            ['audit', '활동 로그', null],
          ].map(([key, lbl, badge]) => (
            <button key={key}
              className={`seg-btn ${section === key ? 'active' : ''}`}
              onClick={() => setSection(key)} style={{ position: 'relative' }}>
              {lbl}
              {badge != null && (
                <span style={{
                  display: 'inline-block', marginLeft: 4,
                  background: 'var(--clr-neg)', color: '#fff',
                  fontSize: 9, fontWeight: 800, padding: '0 5px',
                  borderRadius: 8, lineHeight: '14px',
                }}>{badge}</span>
              )}
            </button>
          ))}
        </div>
      </div>

      <AnimatePresence mode="wait">
        {/* 운영 — 2026-10-11 설정 탭에서 옮겨 왔다.
          API 키와 AI 분석 관리는 '내 설정'이 아니라 앱을 돌리는 손잡이다.
          설정 탭에 있으면 두 탭 어디서 고쳐야 하는지 매번 헷갈린다. */}
      {section === 'ops' && (
        <>
          {/* 지출이 맨 위다 — 키를 넣는 일보다 '지금 얼마 나가는가'를 더 자주 본다 */}
          <AiSpendCard />
          <AdminApiKeyCard />
          <AnalysisAdminCard />
        </>
      )}

      {section === 'users' && (
          <motion.div key="users" initial={{ opacity: 0 }} animate={{ opacity: 1 }} exit={{ opacity: 0 }}>
            {/* 초대 코드 — 가입 게이트 (봇·낯선 가입 차단) */}
            <InviteCodeCard />
            {/* 승인 대기 배너 — 클릭 시 대기 목록만 필터 (발견성) */}
            {pendingCount > 0 && (
              <button onClick={() => setFilter('pending')}
                style={{ width: '100%', textAlign: 'left', cursor: 'pointer',
                  display: 'flex', alignItems: 'center', gap: 10, marginBottom: 10,
                  padding: '11px 14px', borderRadius: 4, fontFamily: 'inherit',
                  background: 'var(--clr-warn-bg)', border: '1px solid var(--clr-warn-border, #FED7AA)' }}>
                <span style={{ flex: 'none', minWidth: 22, height: 22, borderRadius: 11,
                  background: 'var(--clr-warn, #F59E0B)', color: '#fff', fontSize: 11, fontWeight: 900,
                  display: 'inline-flex', alignItems: 'center', justifyContent: 'center' }}>
                  {pendingCount}
                </span>
                <span style={{ flex: 1, fontSize: 12.5, fontWeight: 700,
                  color: 'var(--clr-warn-dark, #9A3412)' }}>
                  승인 대기 중인 가입 신청 {pendingCount}건 — 눌러서 확인하고 승인/거부하세요
                </span>
                <span style={{ flex: 'none', fontSize: 14, color: 'var(--clr-warn-dark, #9A3412)' }}>→</span>
              </button>
            )}
            {/* 상태 필터 */}
            <div className="seg-ctrl" style={{ marginBottom: 10 }}>
              {[
                ['all',       `전체 (${users.length})`],
                ['pending',   `승인대기 (${pendingCount})`],
                ['approved',  `승인됨 (${users.filter(u => u.status === 'approved').length})`],
                ['suspended', `정지 (${users.filter(u => u.status === 'suspended').length})`],
              ].map(([k, lbl]) => (
                <button key={k}
                  className={`seg-btn ${filter === k ? 'active' : ''}`}
                  onClick={() => setFilter(k)} style={{ fontSize: 11 }}>
                  {lbl}
                </button>
              ))}
            </div>

            {filteredUsers.length === 0 ? (
              <div style={{ textAlign: 'center', padding: 40,
                color: 'var(--clr-text-muted)', fontSize: 12 }}>
                해당 상태의 사용자가 없습니다
              </div>
            ) : (
              <div style={{ display: 'flex', flexDirection: 'column', gap: 8 }}>
                {filteredUsers.map(u => (
                  <UserCard key={u.user_id} user={u}
                    onChange={() => qc.invalidateQueries({ queryKey: ['admin-users'] })} />
                ))}
              </div>
            )}
          </motion.div>
        )}

        {section === 'stats' && (
          <motion.div key="stats" initial={{ opacity: 0 }} animate={{ opacity: 1 }} exit={{ opacity: 0 }}>
            <TabUsagePanel isAdmin />
            <StatsPanel />
          </motion.div>
        )}

        {section === 'audit' && (
          <motion.div key="audit" initial={{ opacity: 0 }} animate={{ opacity: 1 }} exit={{ opacity: 0 }}>
            <AuditLogPanel />
          </motion.div>
        )}
      </AnimatePresence>
    </div>
  )
}

/* ── 사용자 카드 ── */
function UserCard({ user, onChange }) {
  const currentUser = useStore(s => s.currentUser)
  const isSelf = user.user_id === currentUser?.user_id
  const [busy, setBusy] = useState('')
  const [err,  setErr]  = useState('')

  async function safe(fn, key) {
    setErr(''); setBusy(key)
    try { await fn(); onChange() }
    catch (e) { setErr(e.response?.data?.detail || '실패') }
    finally { setBusy('') }
  }
  const statusColor = {
    pending:   { bg: 'var(--clr-warn-bg)',   fg: 'var(--clr-warn-dark)',  text: '승인 대기' },
    approved:  { bg: 'var(--clr-pos-bg-soft)', fg: 'var(--clr-pos-darker)', text: '승인됨' },
    rejected:  { bg: 'var(--clr-neg-bg-soft)', fg: 'var(--clr-neg-dark)',   text: '거부됨' },
    suspended: { bg: '#FEF3C7', fg: '#92400E', text: '정지' },
  }[user.status] || { bg: 'var(--clr-bg)', fg: 'var(--clr-text-muted)', text: user.status }
  const lastSeen = user.last_seen_at
    ? new Date(user.last_seen_at * 1000).toLocaleString('ko-KR',
        { month: '2-digit', day: '2-digit', hour: '2-digit', minute: '2-digit' })
    : '—'

  return (
    <div style={{ background: 'var(--clr-surface)', border: '1px solid var(--clr-border-md)',
      borderRadius: 4, padding: 12 }}>
      <div style={{ display: 'flex', alignItems: 'flex-start', gap: 8, marginBottom: 8 }}>
        <div style={{ flex: 1, minWidth: 0 }}>
          <div style={{ display: 'flex', alignItems: 'center', gap: 6, flexWrap: 'wrap' }}>
            <span style={{ fontSize: 13, fontWeight: 800, color: 'var(--clr-text-strong)' }}>
              {displayNameOf(user)}
            </span>
            {user.is_admin && (
              <span style={{ padding: '1px 6px', background: 'var(--clr-ai)', color: '#fff',
                fontSize: 9, fontWeight: 800, borderRadius: 4 }}>관리자</span>
            )}
            {isSelf && (
              <span style={{ padding: '1px 6px', background: 'var(--clr-info-bg)',
                color: 'var(--clr-info-dark)', fontSize: 9, fontWeight: 800, borderRadius: 4 }}>본인</span>
            )}
            <span style={{ padding: '1px 7px', background: statusColor.bg, color: statusColor.fg,
              fontSize: 9, fontWeight: 800, borderRadius: 4 }}>{statusColor.text}</span>
          </div>
          <div style={{ fontSize: 11, color: 'var(--clr-text-muted)', marginTop: 2 }}>
            {user.email} · ID {user.user_id}
          </div>
          <div style={{ fontSize: 10, color: 'var(--clr-text-muted)', marginTop: 4 }}>
            보유 {user.holdings}종 · 관심 {user.watchlist}종 · 로그인 {user.login_count}회 ·
            AI 호출 {user.ai_call_count}회 · 마지막 접속 {lastSeen}
          </div>
        </div>
      </div>

      {err && <div style={{ fontSize: 11, color: 'var(--clr-neg-dark)', marginBottom: 6 }}>{err}</div>}

      <div style={{ display: 'flex', gap: 6, flexWrap: 'wrap' }}>
        {user.status === 'pending' && (
          <>
            <SmallBtn variant="primary" busy={busy === 'approve'}
              onClick={() => safe(() => adminApproveUser(user.user_id), 'approve')}>
              승인
            </SmallBtn>
            <SmallBtn variant="danger" busy={busy === 'reject'}
              onClick={() => safe(() => adminRejectUser(user.user_id), 'reject')}>
              거부
            </SmallBtn>
          </>
        )}
        {user.status === 'approved' && !isSelf && (
          <SmallBtn variant="warn" busy={busy === 'suspend'}
            onClick={() => safe(() => adminSuspendUser(user.user_id), 'suspend')}>
            정지
          </SmallBtn>
        )}
        {(user.status === 'suspended' || user.status === 'rejected') && (
          <SmallBtn variant="primary" busy={busy === 'reinstate'}
            onClick={() => safe(() => adminReinstateUser(user.user_id), 'reinstate')}>
            복원
          </SmallBtn>
        )}
        {user.status === 'approved' && (
          <SmallBtn variant={user.ai_enabled ? 'enabled' : 'outlined'} busy={busy === 'ai'}
            onClick={() => safe(() => adminToggleAi(user.user_id, !user.ai_enabled), 'ai')}>
            AI {user.ai_enabled ? '권한 회수' : '권한 부여'}
          </SmallBtn>
        )}
        {!isSelf && user.status === 'approved' && (
          <SmallBtn variant={user.is_admin ? 'enabled' : 'outlined'} busy={busy === 'promote'}
            onClick={() => safe(() => adminPromoteUser(user.user_id, !user.is_admin), 'promote')}>
            {user.is_admin ? '관리자 회수' : '관리자 승격'}
          </SmallBtn>
        )}
        {!isSelf && (
          <SmallBtn variant="danger-outlined" busy={busy === 'delete'}
            onClick={() => {
              if (window.confirm(`${user.email} 계정을 완전히 삭제합니다. 되돌릴 수 없습니다.`)) {
                safe(() => adminDeleteUser(user.user_id), 'delete')
              }
            }}>
            삭제
          </SmallBtn>
        )}
      </div>
    </div>
  )
}

function SmallBtn({ children, busy, variant = 'outlined', ...props }) {
  const styles = {
    primary:        { bg: 'var(--clr-pos)',          fg: '#fff', bd: 'var(--clr-pos)' },
    danger:         { bg: 'var(--clr-neg)',          fg: '#fff', bd: 'var(--clr-neg)' },
    'danger-outlined': { bg: 'transparent', fg: 'var(--clr-neg-dark)', bd: 'var(--clr-neg-dark)' },
    warn:           { bg: 'var(--clr-warn, #F59E0B)',fg: '#fff', bd: 'var(--clr-warn, #F59E0B)' },
    enabled:        { bg: 'var(--clr-info)',         fg: '#fff', bd: 'var(--clr-info)' },
    outlined:       { bg: 'transparent', fg: 'var(--clr-text-sub)', bd: 'var(--clr-border-md)' },
  }[variant]
  return (
    <button {...props} disabled={!!busy}
      style={{
        padding: '5px 11px', borderRadius: 7, fontSize: 11, fontWeight: 700,
        background: styles.bg, color: styles.fg, border: `1px solid ${styles.bd}`,
        cursor: busy ? 'wait' : 'pointer', fontFamily: 'inherit',
        opacity: busy ? 0.6 : 1, whiteSpace: 'nowrap',
      }}>
      {busy ? '...' : children}
    </button>
  )
}

/* ── 사용 현황 패널 ── */
function StatsPanel() {
  const { data, isLoading } = useQuery({
    queryKey: ['admin-stats'],
    queryFn: adminGetStats,
    refetchInterval: 60_000,
  })
  if (isLoading || !data) {
    return <div style={{ textAlign: 'center', padding: 40, color: 'var(--clr-text-muted)' }}>로딩 중...</div>
  }
  const t = data.totals || {}
  return (
    <div>
      {/* 핵심 지표 4개 */}
      <div style={{ display: 'grid', gridTemplateColumns: 'repeat(2, 1fr)', gap: 8, marginBottom: 12 }}>
        <StatTile label="전체 사용자" value={t.total_users} sub={`승인 ${t.approved_users || 0} · 대기 ${t.pending_users || 0}`} />
        <StatTile label="AI 권한 부여" value={t.ai_enabled_users} sub={`관리자 ${t.admin_users || 0}명 포함`} />
        <StatTile label="활성 (24h)" value={data.active_24h} sub={`7일 ${data.active_7d || 0}명`} />
        <StatTile label="총 AI 호출" value={t.total_ai_calls} sub={`로그인 ${t.total_logins || 0}회`} />
      </div>

      {/* 가입 추이 */}
      <div style={cardStyle}>
        <div style={cardTitleStyle}>최근 30일 가입 추이</div>
        <DailyBarChart data={data.signup_trend} barColor="var(--clr-info)" />
      </div>

      {/* AI 호출 추이 */}
      <div style={cardStyle}>
        <div style={cardTitleStyle}>최근 7일 AI 호출</div>
        <DailyBarChart data={data.ai_call_trend} barColor="var(--clr-ai)" />
      </div>
    </div>
  )
}

function StatTile({ label, value, sub }) {
  return (
    <div style={{ ...cardStyle, marginBottom: 0 }}>
      <div style={{ fontSize: 10, color: 'var(--clr-text-muted)', fontWeight: 700,
        letterSpacing: '.04em', textTransform: 'uppercase' }}>{label}</div>
      <div style={{ fontSize: 22, fontWeight: 900, color: 'var(--clr-text-strong)',
        letterSpacing: '-.02em', marginTop: 2, fontVariantNumeric: 'tabular-nums' }}>
        {value ?? 0}
      </div>
      <div className="ko-keep" style={{ fontSize: 10, color: 'var(--clr-text-muted)', marginTop: 2 }}>{sub}</div>
    </div>
  )
}

function DailyBarChart({ data = [], barColor = 'var(--clr-info)' }) {
  if (!data.length) {
    return <div style={{ fontSize: 11, color: 'var(--clr-text-muted)', padding: '10px 0' }}>
      데이터가 아직 없습니다
    </div>
  }
  const maxV = Math.max(...data.map(d => d.count), 1)
  return (
    <div style={{ display: 'flex', alignItems: 'flex-end', gap: 4, height: 70, marginTop: 8 }}>
      {data.map(d => {
        const h = Math.round((d.count / maxV) * 60)
        return (
          <div key={d.date} style={{ flex: 1, display: 'flex', flexDirection: 'column',
            alignItems: 'center', gap: 2 }} title={`${d.date}: ${d.count}`}>
            <div style={{ width: '100%', height: h, background: barColor, borderRadius: 2,
              minHeight: d.count > 0 ? 2 : 0 }} />
            <div style={{ fontSize: 8, color: 'var(--clr-text-muted)' }}>
              {d.date.slice(5)}
            </div>
          </div>
        )
      })}
    </div>
  )
}

/* ── 활동 로그 패널 ── */
function AuditLogPanel() {
  const [eventType, setEventType] = useState('')
  const { data, isLoading, refetch } = useQuery({
    queryKey: ['admin-audit', eventType],
    queryFn: () => adminGetAuditLog({ limit: 80, event_type: eventType }),
  })
  const events = data?.events || []
  const eventTypeLabels = {
    'register':           '🆕 가입',
    'login':              '🔐 로그인',
    'login_fail':         '⛔ 로그인 실패',
    'login_blocked':      '🚫 로그인 차단',
    'ai_call':            '◆ AI 호출',
    'admin_approve_user': '✓ 사용자 승인',
    'admin_reject_user':  '✗ 사용자 거부',
    'admin_suspend_user': '⏸ 사용자 정지',
    'admin_reinstate_user': '↻ 사용자 복원',
    'admin_ai_toggle':    '◆ AI 권한 변경',
    'admin_promote':      '⬆ 관리자 변경',
    'admin_delete_user':  '🗑 사용자 삭제',
  }

  return (
    <div>
      <div className="seg-ctrl" style={{ marginBottom: 10, flexWrap: 'wrap' }}>
        {[['', '전체'], ['login', '로그인'], ['ai_call', 'AI 호출'],
          ['register', '가입'], ['admin_approve_user', '승인']].map(([k, lbl]) => (
          <button key={k}
            className={`seg-btn ${eventType === k ? 'active' : ''}`}
            onClick={() => setEventType(k)} style={{ fontSize: 11 }}>
            {lbl}
          </button>
        ))}
        <button onClick={() => refetch()} className="seg-btn" style={{ fontSize: 11 }}>↻</button>
      </div>

      {isLoading ? (
        <div style={{ textAlign: 'center', padding: 40, color: 'var(--clr-text-muted)' }}>로딩 중...</div>
      ) : events.length === 0 ? (
        <div style={{ textAlign: 'center', padding: 40,
          color: 'var(--clr-text-muted)', fontSize: 12 }}>이벤트가 없습니다</div>
      ) : (
        <div style={{ display: 'flex', flexDirection: 'column', gap: 4 }}>
          {events.map(ev => (
            <div key={ev.id} style={{
              background: 'var(--clr-surface)', border: '1px solid var(--clr-border)',
              borderRadius: 8, padding: '7px 10px',
              fontSize: 11, fontFamily: 'Manrope, system-ui',
            }}>
              <div style={{ display: 'flex', justifyContent: 'space-between',
                alignItems: 'center', gap: 6 }}>
                <span style={{ fontWeight: 700, color: 'var(--clr-text-strong)' }}>
                  <span className="emoji-mute" style={{ marginRight: 4 }}>
                    {(eventTypeLabels[ev.event_type] || ev.event_type).split(' ')[0]}
                  </span>
                  {(eventTypeLabels[ev.event_type] || ev.event_type).split(' ').slice(1).join(' ')
                    || ev.event_type}
                </span>
                <span style={{ fontSize: 10, color: 'var(--clr-text-muted)',
                  fontVariantNumeric: 'tabular-nums' }}>
                  {new Date(ev.ts * 1000).toLocaleString('ko-KR',
                    { month: '2-digit', day: '2-digit', hour: '2-digit', minute: '2-digit' })}
                </span>
              </div>
              <div className="ko-keep" style={{ fontSize: 10.5, color: 'var(--clr-text-muted)',
                marginTop: 2 }}>
                {ev.email || ev.user_id || 'system'}
                {Object.keys(ev.details || {}).length > 0 && (
                  <span style={{ marginLeft: 6, color: 'var(--clr-text-sub)' }}>
                    · {Object.entries(ev.details).map(([k, v]) =>
                        `${k}=${typeof v === 'object' ? JSON.stringify(v) : v}`).join(', ')}
                  </span>
                )}
              </div>
            </div>
          ))}
        </div>
      )}
    </div>
  )
}

/* ── styles ── */
const lblStyle = { fontSize: 11, fontWeight: 700, color: 'var(--clr-text-sub)',
  display: 'block', marginBottom: 5, letterSpacing: '.04em', marginTop: 10 }
const errStyle = { background: 'var(--clr-neg-bg-soft)', borderRadius: 8,
  padding: '8px 10px', fontSize: 11, color: 'var(--clr-neg-dark)', marginTop: 8 }
const btnStyle = { width: '100%', padding: '11px', borderRadius: 4,
  background: 'var(--clr-info)', color: '#fff', border: 'none',
  fontSize: 13, fontWeight: 800, cursor: 'pointer', fontFamily: 'inherit', marginTop: 14 }
const cardStyle = { background: 'var(--clr-surface)',
  border: '1px solid var(--clr-border-md)', borderRadius: 4,
  padding: '12px 14px', marginBottom: 10 }
const cardTitleStyle = { fontSize: 11, fontWeight: 800, color: 'var(--clr-text-sub)',
  letterSpacing: '.05em', textTransform: 'uppercase' }
