import axios from 'axios'

const api = axios.create({
  baseURL: '/api',
  timeout: 20_000,
})

// 모든 요청에 Bearer 토큰 자동 첨부
api.interceptors.request.use(config => {
  const token = localStorage.getItem('authToken')
  if (token) config.headers.Authorization = `Bearer ${token}`
  return config
})

export const getPortfolio    = ()           => api.get('/portfolio').then(r => r.data)
export const savePortfolio   = (data)       => api.put('/portfolio', data).then(r => r.data)
export const addHolding      = (acct, h)    => api.post(`/portfolio/${acct}/add`, h).then(r => r.data)
export const deleteHolding   = (acct, tkr) => api.delete(`/portfolio/${acct}/${tkr}`).then(r => r.data)
export const addWatchlist    = (item)       => api.post('/watchlist/add', item).then(r => r.data)
export const deleteWatchlist = (tkr)        => api.delete(`/watchlist/${tkr}`).then(r => r.data)

export const getMarket       = ()           => api.get('/market').then(r => r.data)
export const getUsdKrw       = ()           => api.get('/usdkrw').then(r => r.data)
export const getStock        = (tkr)        => api.get(`/stock/${tkr}`).then(r => r.data)
export const getStockPrice   = (tkr)        => api.get(`/stock/${tkr}/price`).then(r => r.data)
export const getEarnings     = (tkr)        => api.get(`/stock/${tkr}/earnings`).then(r => r.data)
export const getNews         = (tkr)        => api.get(`/stock/${tkr}/news`).then(r => r.data)
export const searchStocks    = (q)          => api.get('/search', { params: { q } }).then(r => r.data)

export const getMostActiveUs = ()           => api.get('/most-active/us').then(r => r.data)
export const getMostActiveKr = ()           => api.get('/most-active/kr').then(r => r.data)
export const getSectorUs     = ()           => api.get('/sector/us').then(r => r.data)
export const getSectorKr     = ()           => api.get('/sector/kr').then(r => r.data)
export const getSectorStocks = (mkt, sec)  => api.get(`/sector/stocks/${mkt}/${encodeURIComponent(sec)}`).then(r => r.data)
export const getHeatmap      = ()           => api.get('/heatmap').then(r => r.data)
export const getTrendsNews   = ()           => api.get('/trends/news').then(r => r.data)
export const getDiscover     = (params)     => api.get('/discover', { params }).then(r => r.data)
export const rescanDiscover  = ()           => api.post('/discover/rescan').then(r => r.data)
export const discoverScanStatus = ()        => api.get('/discover/scan_status').then(r => r.data)
export const getDiscoverTrack = (days = 90) => api.get('/discover/track', { params: { days } }).then(r => r.data)

export const getPricesBatch   = (tickers)   => api.get('/prices', { params: { tickers: tickers.join(',') } }).then(r => r.data)
export const analyzePortfolio  = (body)      => api.post('/portfolio/analyze', body, { timeout: 90_000 }).then(r => r.data)
export const getPortfolioMetrics  = (body)   => api.post('/portfolio/metrics', body, { timeout: 120_000 }).then(r => r.data)
export const getPortfolioMetricsCached = (scope = 'ALL') =>
  api.get('/portfolio/metrics/cached', { params: { scope } }).then(r => r.data)
export const getPortfolioStrategy = (body)   => api.post('/portfolio/strategy', body, { timeout: 60_000 }).then(r => r.data)
export const getPortfolioStrategyCached = (scope = 'ALL') =>
  api.get('/portfolio/strategy/cached', { params: { scope } }).then(r => r.data)
// 비동기 전략 생성 폴링 — status: done(+data) | running | error(+error) | unknown
export const pollPortfolioStrategy = (fp, scope = 'ALL') =>
  api.get('/portfolio/strategy/poll', { params: { fp, scope } }).then(r => r.data)

// ETF 비교 도구
export const analyzeYoutube   = (body)      => api.post('/youtube/analyze', body, { timeout: 60_000 }).then(r => r.data)

export const getFundamentals = (tkr)  => api.get(`/stock/${tkr}/fundamentals`).then(r => r.data)
export const getPeers        = (tkr)  => api.get(`/stock/${tkr}/peers`).then(r => r.data)
export const getFinancialsTrend = (tkr) => api.get(`/stock/${tkr}/financials-trend`).then(r => r.data)

// 웹 검색 + Sonnet 4.6 분석은 30~120초 소요 — 200초 타임아웃
// body: { name?, force_refresh? }
export const analyzeStock = (tkr, body)   => api.post(`/stock/${tkr}/analyze`, body, { timeout: 200_000 }).then(r => r.data)

// 캐시된 분석 조회 (분석 트리거 안 함). 응답: {cached: bool, data?, computed_at?}
export const getCachedAnalysis = (tkr, name='') =>
  api.get(`/stock/${tkr}/analyze/cached`, { params: { name } }).then(r => r.data)

export const getApiKey  = ()      => api.get('/settings/apikey').then(r => r.data)
export const getApiKeyStatus = () => api.get('/settings/apikey/status').then(r => r.data)
export const saveApiKey = (key)   => api.put('/settings/apikey', { key }).then(r => r.data)

export const getAdminStatus = () => api.get('/admin/status').then(r => r.data)
export const adminUnlock    = (password) => api.post('/admin/unlock', { password }).then(r => r.data)
export const adminLock      = ()         => api.post('/admin/lock').then(r => r.data)
export const adminSetPassword = (current_password, new_password) =>
  api.post('/admin/set-password', { current_password, new_password }).then(r => r.data)

export const authRegister = (body) => api.post('/auth/register', body).then(r => r.data)
export const authLogin    = (body) => api.post('/auth/login', body).then(r => r.data)
export const authDemo     = ()     => api.post('/auth/demo').then(r => r.data)   // 로그인 없이 둘러보기
export const authLogout   = ()     => api.post('/auth/logout').then(r => r.data)
export const authMe       = ()     => api.get('/auth/me').then(r => r.data)
export const updateProfile = (nickname) => api.put('/auth/profile', { nickname }).then(r => r.data)

export const listUsers     = ()    => api.get('/admin/users').then(r => r.data)
export const getBackup     = ()    => api.get('/portfolio/backup').then(r => r.data)
export const restoreBackup = ()    => api.post('/portfolio/restore').then(r => r.data)

// 사용자 가입 승인/거부/AI 권한 (admin 전용)
export const adminApproveUser  = (uid, reason='') => api.post(`/admin/users/${uid}/approve`,  { reason }).then(r => r.data)
export const adminRejectUser   = (uid, reason='') => api.post(`/admin/users/${uid}/reject`,   { reason }).then(r => r.data)
export const adminSuspendUser  = (uid, reason='') => api.post(`/admin/users/${uid}/suspend`,  { reason }).then(r => r.data)
export const adminReinstateUser = (uid) => api.post(`/admin/users/${uid}/reinstate`).then(r => r.data)
export const adminToggleAi     = (uid, enabled)   => api.post(`/admin/users/${uid}/ai-toggle`, { enabled }).then(r => r.data)
export const adminPromoteUser  = (uid, is_admin)  => api.post(`/admin/users/${uid}/promote`,  { is_admin }).then(r => r.data)
export const adminDeleteUser   = (uid)            => api.delete(`/admin/users/${uid}`).then(r => r.data)
export const adminGetStats     = ()               => api.get('/admin/stats').then(r => r.data)
export const adminGetAuditLog  = (params = {})    => api.get('/admin/audit-log', { params }).then(r => r.data)
// API 지출 원장 — 어느 기능이 돈을 쓰는가 (2026-11-29)
export const adminAiSpend      = (days = 30)      => api.get('/admin/ai_spend', { params: { days } }).then(r => r.data)
export const adminSetAiCronMode = (mode)          => api.post('/admin/ai_cron_mode', { mode }).then(r => r.data)
export const getInviteCode     = ()               => api.get('/admin/invite_code').then(r => r.data)
export const setInviteCode     = (code)           => api.put('/admin/invite_code', { code }).then(r => r.data)

// 동적 계좌
export const getAccounts    = ()        => api.get('/accounts').then(r => r.data)
export const resolveTicker  = (ticker)  =>
  api.get('/ticker/resolve', { params: { ticker } }).then(r => r.data)
export const resolveByName  = (name)    =>
  api.get('/ticker/resolve', { params: { name } }).then(r => r.data)
export const addAccount     = (body)    => api.post('/accounts', body).then(r => r.data)
export const updateAccount  = (key, body) => api.put(`/accounts/${key}`, body).then(r => r.data)
export const deleteAccount  = (key)     => api.delete(`/accounts/${key}`).then(r => r.data)
// 예수금 — 금액은 그 계좌의 통화 기준(USD 계좌면 달러)
export const updateAccountCash = (key, cash) =>
  api.put(`/accounts/${key}/cash`, { cash }).then(r => r.data)

// 종목별 메모/투자노트 (P0-3)
export const getNote     = (ticker) => api.get(`/notes/${ticker}`).then(r => r.data)
export const listNotes   = ()       => api.get('/notes').then(r => r.data)
export const upsertNote  = (ticker, body) => api.put(`/notes/${ticker}`, body).then(r => r.data)
export const appendNote  = (ticker, body) => api.post(`/notes/${ticker}/append`, body).then(r => r.data)

// 거래내역 (P0-4)
export const listTransactions = (ticker = '', limit = 200) =>
  api.get('/transactions', { params: { ticker, limit } }).then(r => r.data)
export const addTransaction = (body) => api.post('/transactions', body).then(r => r.data)
export const deleteTransaction = (id) => api.delete(`/transactions/${id}`).then(r => r.data)

// 백테스트 (P1-2)
export const runBacktest = (body) => api.post('/backtest', body, { timeout: 60_000 }).then(r => r.data)

// Net Worth 스냅샷 (A1)
export const captureNetWorthSnapshot = (body) =>
  api.post('/snapshots/capture', body, { timeout: 10_000 }).then(r => r.data)
export const getNetWorthSnapshots = (days = 365) =>
  api.get('/snapshots/networth', { params: { days } }).then(r => r.data)

// Portfolio Health Score (B1)
export const getPortfolioHealth = (body) =>
  api.post('/portfolio/health', body, { timeout: 30_000 }).then(r => r.data)

// 룰 기반 리밸런싱 경고 (B3)
export const getPortfolioAlerts = (body) =>
  api.post('/portfolio/alerts', body, { timeout: 15_000 }).then(r => r.data)

// E안-A2 종목별 P/L 스냅샷
export const capturePnLSnapshot = (body) =>
  api.post('/snapshots/pnl/capture', body, { timeout: 10_000 }).then(r => r.data)
export const getPnLHistory = (ticker, days = 365) =>
  api.get(`/snapshots/pnl/${ticker}`, { params: { days } }).then(r => r.data)

// C안-C1 관심종목 그룹
export const updateWatchlistGroup = (ticker, group_name) =>
  api.put(`/watchlist/${ticker}/group`, { ticker, group_name }).then(r => r.data)
export const getWatchlistGroups = () =>
  api.get('/watchlist/groups').then(r => r.data)

// B안-B2 상관관계 매트릭스
export const getCorrelation = (body) =>
  api.post('/portfolio/correlation', body, { timeout: 40_000 }).then(r => r.data)

// B안-B4 실적 캘린더
export const getMarketBrief = () => api.get('/market/brief').then(r => r.data)
/* 생성은 즉시 반환하고 뒤에서 돈다(백엔드 _macro_jobs). 그래도 기본 20초
   타임아웃보다는 여유를 준다 — 스레드를 띄우기 전 DB 조회가 있다. */
export const runMacroBrief  = (force = false) =>
  api.post('/admin/macro_brief/run', null, { params: { force }, timeout: 30_000 })
     .then(r => r.data)
export const macroBriefStatus = () =>
  api.get('/admin/macro_brief/status').then(r => r.data)
export const getEarningsCalendar = (body) =>
  api.post('/earnings/calendar', body, { timeout: 30_000 }).then(r => r.data)

// B안-B5 차트 비교 시계열

// 배당금 이력 + 연간 예상 + 다가오는 ex-date
export const getPortfolioDividends = (body) =>
  api.post('/portfolio/dividends', body, { timeout: 40_000 }).then(r => r.data)

// AI 분석 결과 외부 import (admin) — Claude Code/채팅 등에서 만든 JSON inject
export const importAiCache = (items, overwrite = true) =>
  api.post('/admin/ai_cache/import', { items, overwrite }, { timeout: 30_000 }).then(r => r.data)
export const listAiCache = () =>
  api.get('/admin/ai_cache/list').then(r => r.data)

// 가격 알림 (목표가·손절가)
export const listAlerts = () =>
  api.get('/alerts').then(r => r.data)
export const upsertAlert = (body) =>
  api.post('/alerts', body).then(r => r.data)
export const deleteAlert = (id) =>
  api.delete(`/alerts/${id}`).then(r => r.data)

// 급등락 알림 (보유·관심 전체, 일간 변동률 ±N%)
export const getMovePrefs = () =>
  api.get('/alerts/move').then(r => r.data)
export const saveMovePrefs = (body) =>
  api.post('/alerts/move', body).then(r => r.data)
// 화면 사용 로그 — 탭 이름과 머문 시간만 보낸다.
// 앱이 닫히는 순간은 fetch(keepalive) 로 보낸다. sendBeacon 은 헤더를 못 붙여
// 토큰을 URL 에 실어야 하는데, 그러면 서버 접근 로그에 토큰이 남는다.
export const logTabDwell = (tab, dwellMs, closing = false) => {
  const body = JSON.stringify({ tab, dwell_ms: dwellMs })
  if (closing) {
    const t = localStorage.getItem('authToken') || ''
    return fetch(`${api.defaults.baseURL}/usage/tab`, {
      method: 'POST', keepalive: true, body,
      headers: { 'Content-Type': 'application/json', Authorization: `Bearer ${t}` },
    }).catch(() => {})
  }
  return api.post('/usage/tab', { tab, dwell_ms: dwellMs }).catch(() => {})
}
export const getUsageTabs = (days = 30, scope = 'me') =>
  api.get('/usage/tabs', { params: { days, scope } }).then(r => r.data)
// 중기 국면 — 200일선 기준 '지금 서 있는 자리'. 규칙·조건은 서버가 함께 준다.
export const getMidtermRegime = () =>
  api.get('/midterm/regime').then(r => r.data)
// 지수 알림 (상단 마켓바 지수, 임계는 지수별 — 서버가 기본값·범위를 함께 준다)
export const getIndexPrefs = () =>
  api.get('/alerts/index').then(r => r.data)
export const saveIndexPrefs = (body) =>
  api.post('/alerts/index', body).then(r => r.data)
export const listNotifications = (unreadOnly = false, limit = 50) =>
  api.get('/notifications', { params: { unread_only: unreadOnly, limit } }).then(r => r.data)
export const markNotificationRead = (id) =>
  api.post(`/notifications/${id}/read`).then(r => r.data)
export const markAllNotificationsRead = () =>
  api.post('/notifications/read_all').then(r => r.data)

// Web Push (V2) — 브라우저 종료 시에도 도달하는 푸시
export const getVapidPublicKey = () => api.get('/push/public_key').then(r => r.data)
export const subscribePush     = (sub) => api.post('/push/subscribe', sub).then(r => r.data)
export const unsubscribePush   = (endpoint) => api.post('/push/unsubscribe', { endpoint }).then(r => r.data)
/* 서버에 등록된 기기 수 — 브라우저 구독이 있다는 것과 **서버가 보낼 주소를 가졌다는
   것은 다른 사실**이다. 이 둘이 어긋나면 알림은 조용히 안 온다. */
export const getPushStatus     = () => api.get('/push/status').then(r => r.data)
export const sendTestPush      = () => api.post('/push/test').then(r => r.data)

// 목표 기반 포트폴리오 (Goal-Based Investing)
export const listGoals   = ()     => api.get('/goals').then(r => r.data)
export const upsertGoal  = (body) => api.post('/goals', body).then(r => r.data)
export const deleteGoal  = (id)   => api.delete(`/goals/${id}`).then(r => r.data)
export const projectGoal = (body) => api.post('/goals/project', body).then(r => r.data)

// 투자 나침반 — 최근 '판단이 바뀐' 신호 (종목 단위, 사용자 무관)
// 기본 7일 — 3일이면 주말·연휴를 끼고 신호를 통째로 놓친다.
// (2026-08-24: 실제로 5일 지난 신호 2건이 창 밖이라 배너가 안 떴다)
export const getCompassSignals = (days = 7) =>
  api.get('/compass/signals', { params: { days } }).then(r => r.data)

// 2단계 인증 (TOTP)
export const totpStatus  = ()     => api.get('/auth/2fa/status').then(r => r.data)
export const totpSetup   = ()     => api.post('/auth/2fa/setup').then(r => r.data)
export const totpEnable  = (body) => api.post('/auth/2fa/enable', body).then(r => r.data)
export const totpDisable = (body) => api.post('/auth/2fa/disable', body).then(r => r.data)

// 분석 관리 (admin) — 구독으로 분석을 채우는 왕복 지원
export const analysisGap    = ()               => api.get('/admin/analysis/gap').then(r => r.data)
export const analysisPrompt = (ticker, name='') =>
  api.get('/admin/analysis/prompt', { params: { ticker, name } }).then(r => r.data)

export default api

/* ── 다온 채팅 (2026-08-28) ────────────────────────────────────────────
   axios 를 쓰지 않고 fetch 를 직접 쓰는 이유: 응답이 SSE 스트림이라
   axios 의 "다 받고 나서 파싱" 모델과 맞지 않는다. 답이 다 나올 때까지
   몇십 초 빈 화면을 보여주면 그건 대화가 아니다. */
export const chatHistory = (scope = 'general') =>
  api.get('/chat/history', { params: { scope } }).then(r => r.data)
export const chatClear = (scope = 'general') =>
  api.delete('/chat/history', { params: { scope } }).then(r => r.data)

/** 채팅 한 턴을 스트리밍으로 받는다.
 *  onDelta(text)  — 조각이 올 때마다
 *  onDone(quota)  — 끝났을 때(월 사용량 포함)
 *  반환: abort 함수 (사용자가 중단하거나 화면을 떠날 때 호출) */
export function chatSend({ message, scope = 'general', useSearch = false,
                           onDelta, onDone, onError }) {
  const ctrl = new AbortController()
  ;(async () => {
    try {
      const res = await fetch('/api/chat', {
        method: 'POST',
        headers: {
          'Content-Type': 'application/json',
          Authorization: `Bearer ${localStorage.getItem('authToken') || ''}`,
        },
        body: JSON.stringify({ message, scope, use_search: useSearch }),
        signal: ctrl.signal,
      })
      if (!res.ok) {
        let msg = '요청에 실패했습니다.'
        try { msg = (await res.json())?.detail || msg } catch { /* 본문 없음 */ }
        onError?.(msg)
        return
      }
      const reader = res.body.getReader()
      const dec = new TextDecoder()
      let buf = ''
      let evt = ''
      for (;;) {
        const { done, value } = await reader.read()
        if (done) break
        buf += dec.decode(value, { stream: true })
        // SSE 는 빈 줄로 이벤트를 끊는다. 마지막 조각은 미완성일 수 있어 버퍼에 남긴다.
        const blocks = buf.split('\n\n')
        buf = blocks.pop() || ''
        for (const block of blocks) {
          evt = ''
          let dataLine = ''
          for (const line of block.split('\n')) {
            if (line.startsWith('event:')) evt = line.slice(6).trim()
            else if (line.startsWith('data:')) dataLine += line.slice(5).trim()
          }
          if (!dataLine) continue
          let payload
          try { payload = JSON.parse(dataLine) } catch { continue }
          if (evt === 'error') { onError?.(payload.message || '오류'); return }
          if (evt === 'done')  { onDone?.(payload); return }
          if (payload.t) onDelta?.(payload.t)
        }
      }
      onDone?.(null)
    } catch (e) {
      if (e?.name !== 'AbortError') onError?.('연결이 끊겼습니다.')
    }
  })()
  return () => ctrl.abort()
}

/* 인앱 피드백 — 화면·기기 정보는 서버가 아니라 프론트가 붙여 보낸다
   (서버는 요청 헤더만으로는 어느 탭이었는지 알 수 없다). */
export const sendFeedback  = (body) => api.post('/feedback', body).then(r => r.data)
export const listFeedback  = ()     => api.get('/feedback').then(r => r.data)

/* 섹터 분류 정본 — backend/sectors.py 가 주는 목록을 그대로 쓴다.
   프런트에 라벨을 다시 적지 않는 이유: 목록이 두 벌이 되면 반드시 어긋난다
   (2026-10-10 에 ETF 표와 보유종목 라벨이 갈라져 있던 것이 그 사례다). */
export const getSectors = () => api.get('/sectors').then(r => r.data)

/* 미분류 점검 — 정본에 없는 라벨을 쓰는 보유 종목.
   모르는 라벨은 '기타'로 묶여 **틀렸다는 사실이 화면에 안 보인다.** 그래서 따로 묻는다. */
export const getUnknownSectors = () => api.get('/sectors/unknown').then(r => r.data)
export const fixSector = (body) => api.post('/sectors/fix', body).then(r => r.data)

/* 능동 브리핑 — 비서가 **먼저** 건넬 말이 있는지 묻는다.
   신호가 없으면 서버가 {speak:false} 를 준다. 조용할 자유를 남겨 두는 게 핵심이다 —
   매번 뭔가 말하는 비서는 금방 꺼진다. */
export const getBriefing = (force = false) =>
  api.get('/assistant/briefing', { params: { force }, timeout: 25_000 }).then(r => r.data)

/* 투자 원칙 — 쌓인 대화에서 뽑아 다음 판단에 되먹이는 고리.
   오너가 직접 쓴 것(source:'owner')이 AI 가 뽑은 것보다 우선하고, 언제든 지울 수 있다. */
export const listPrinciples   = ()      => api.get('/principles').then(r => r.data)
export const addPrinciple     = (text, pinned = true) =>
  api.post('/principles', { text, pinned }).then(r => r.data)
export const deletePrinciple  = (id)    => api.delete(`/principles/${id}`).then(r => r.data)
export const distillPrinciples = ()     =>
  api.post('/principles/distill', {}, { timeout: 90_000 }).then(r => r.data)
/* 제안 승인 — 이때부터 비서의 모든 답변이 이 원칙을 전제로 깐다.
   거절 버튼은 따로 없다. deletePrinciple 이 곧 거절이다. */
export const approvePrinciple = (id) => api.post(`/principles/${id}/approve`).then(r => r.data)
