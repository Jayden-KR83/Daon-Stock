import React, { useEffect, useRef, Suspense, lazy } from 'react'
import { useQuery, useQueryClient } from '@tanstack/react-query'
import { AnimatePresence, motion } from 'motion/react'
import { useStore, THEME_META, THEME_ORDER } from './store'
import ChatPanel from './components/ChatPanel'
import { useSwipeNav } from './useSwipeNav'
import { getUsdKrw, getApiKeyStatus, authMe, getAdminStatus, getAccounts, getPortfolio, getPricesBatch, captureNetWorthSnapshot } from './api'
import MarketBar from './components/MarketBar'
import BottomNav, { navTabOrder } from './components/BottomNav'
import TopNavBar from './components/TopNavBar'
import SideNavBar from './components/SideNavBar'
import RightPanel from './components/RightPanel'
import InstallPrompt from './components/InstallPrompt'
import FeedbackButton from './components/FeedbackButton'
import NotificationsBell from './components/NotificationsBell'
import ErrorBoundary from './components/ErrorBoundary'
import HoldingsTab from './tabs/HoldingsTab'        // 첫 진입 즉시 필요 — eager
import LoginPage from './tabs/LoginPage'            // 인증 게이트 — eager
import KeyboardShortcuts from './components/KeyboardShortcuts'
import ChangelogModal from './components/ChangelogModal'
import Tour, { isTourDone } from './components/Tour'
import changelog from './changelog.json'
import { capturePnLSnapshot } from './api'
import './App.css'
import { useTabDwell } from './hooks/useTabDwell'
import DetailTabHeader from './components/DetailTabHeader'
import GuideFab from './components/GuideFab'

// 나머지 9개 탭은 lazy — 클릭 시 청크 다운로드 (초기 번들 ↓)
const WatchlistTab    = lazy(() => import('./tabs/WatchlistTab'))
const AllocationTab   = lazy(() => import('./tabs/AllocationTab'))
const ChartTab        = lazy(() => import('./tabs/ChartTab'))
const TrendsTab       = lazy(() => import('./tabs/TrendsTab'))
const AddTab          = lazy(() => import('./tabs/AddTab'))
const ManageTab       = lazy(() => import('./tabs/ManageTab'))
const GuideTab        = lazy(() => import('./tabs/GuideTab'))
const PresentationTab = lazy(() => import('./tabs/PresentationTab'))
const AdminTab        = lazy(() => import('./tabs/AdminTab'))
const DiscoverTab     = lazy(() => import('./tabs/DiscoverTab'))

// 탭 순서: 포트폴리오(0) 관심(1) 분석(2) 종목(3) 시장(4) 등록(5) 설정(6) 가이드(7) 여정(8) 관리자(9) 발굴(10)
const TABS = [HoldingsTab, WatchlistTab, AllocationTab, ChartTab, TrendsTab, AddTab, ManageTab, GuideTab, PresentationTab, AdminTab, DiscoverTab]

/* Suspense fallback — 탭 청크 로딩 중 잠깐 보이는 가벼운 스피너 */
function TabLoading() {
  return (
    <div style={{ display: 'flex', alignItems: 'center', justifyContent: 'center',
      padding: '60px 20px', color: 'var(--m-text-tertiary)',
      fontSize: 12, fontWeight: 600, letterSpacing: '.04em' }}>
      LOADING…
    </div>
  )
}

export default function App() {
  const activeTab          = useStore(s => s.activeTab)
  useTabDwell(activeTab)   // 탭 체류시간 기록 — 탭을 합칠 근거를 지금부터 쌓는다
  const setActiveTab       = useStore(s => s.setActiveTab)
  const setUsdKrw          = useStore(s => s.setUsdKrw)
  const setHasAnthropicKey = useStore(s => s.setHasAnthropicKey)
  const layoutMode         = useStore(s => s.layoutMode)
  const setLayoutMode      = useStore(s => s.setLayoutMode)
  const authToken          = useStore(s => s.authToken)
  const currentUser        = useStore(s => s.currentUser)
  const setAuth            = useStore(s => s.setAuth)
  const setAdminStatus     = useStore(s => s.setAdminStatus)
  const theme              = useStore(s => s.theme)
  const queryClient        = useQueryClient()

  // 🔒 사용자 전환(로그인/로그아웃/데모) 시 이전 세션의 React Query 캐시 전면 제거.
  // 누락 시 로그아웃 후 데모로 진입해도 직전 사용자의 보유/평가액이 그대로 노출됨(데이터 유출).
  const prevTokenRef = React.useRef(authToken)
  useEffect(() => {
    if (prevTokenRef.current !== authToken) {
      queryClient.clear()
      prevTokenRef.current = authToken
    }
  }, [authToken])

  /* 뷰포트 3단계 — 2026-10-11: 2단계(폰/데스크톱)로는 폴더블을 담지 못했다.
     갤럭시 Z Fold 를 펼치면 폭이 약 840px 이라 isMobile 이 false 가 되고,
     웹 모드 + viewport width=1180 으로 넘어가 **축소 렌더**된다. 손가락으로 쓰는
     기기인데 데스크톱 취급을 받는다.
       phone   < 768   앱 레이아웃(한 열 480)
       tablet  768~1179 앱 레이아웃이되 폭을 넓힌다(폴더블 펼침·태블릿)
       desktop >= 1180 웹 레이아웃
     펼치고 접을 때마다 resize 가 오므로 등급이 즉시 따라간다. */
  /* 폭만으로는 '폴더블 펼침'과 '데스크톱의 작은 창'을 구분할 수 없다.
     1024px 창을 쓰는 PC 사용자까지 앱 레이아웃으로 끌고 오면 안 되므로
     **포인터 종류**를 같이 본다 — 손가락(coarse)이면 태블릿, 마우스면 데스크톱. */
  const coarsePointer = () => {
    try { return window.matchMedia('(pointer: coarse)').matches } catch { return false }
  }
  const tierOf = (w) =>
    w < 768 ? 'phone' : (w < 1180 && coarsePointer()) ? 'tablet' : 'desktop'
  const [tier, setTier] = React.useState(
    typeof window !== 'undefined' ? tierOf(window.innerWidth) : 'phone'
  )
  useEffect(() => {
    const onResize = () => setTier(tierOf(window.innerWidth))
    window.addEventListener('resize', onResize)
    window.addEventListener('orientationchange', onResize)
    return () => {
      window.removeEventListener('resize', onResize)
      window.removeEventListener('orientationchange', onResize)
    }
  }, [])
  const isMobile = tier !== 'desktop'

  useEffect(() => {
    const el = document.getElementById('loading')
    if (el) el.style.display = 'none'
  }, [])

  // 레이아웃에 맞춰 viewport meta 교체.
  // 좁은 기기에서 '웹(데스크톱) 화면'을 고르면 width=device-width 로는 데스크톱 3열이
  // 390px 로 압축돼 금액이 한 글자씩 쪼개진다(2026-08-02 발생). 데스크톱 폭을 명시해
  // 브라우저가 축소 렌더하도록 한다 = 브라우저 '데스크톱 사이트 요청'과 같은 원리.
  // 앱 모드로 돌아오면 원래 값으로 복원한다(줌 금지 포함).
  //
  // ⚠️ isApp 을 쓰지 않고 layoutMode/isMobile 로 직접 계산한다. isApp 은 이 아래에서
  // const 로 선언되므로, 여기서 의존성 배열에 넣으면 렌더 중 TDZ ReferenceError 가
  // 나서 앱 전체가 백지가 된다(2026-08-02 실제로 배포까지 나갔던 사고).
  const wantsAppLayout = layoutMode === 'app' || (layoutMode === 'auto' && isMobile)
  useEffect(() => {
    const el = document.querySelector('meta[name="viewport"]')
    if (!el) return
    el.setAttribute('content', wantsAppLayout
      ? 'width=device-width, initial-scale=1.0, maximum-scale=1.0, user-scalable=no, viewport-fit=cover'
      : 'width=1180, user-scalable=yes')   // 데스크톱 폭 고정 + 핀치줌 허용
  }, [wantsAppLayout])

  // 탭 청크 유휴 프리페치 — 탭을 처음 누를 때 청크를 받느라 1~1.8초 걸리던 것을 없앤다.
  // 계측(2026-08-02): 종목 1047ms · 발굴 1840ms(콜드) → 프리페치 후 즉시 전환.
  // requestIdleCallback 으로 초기 렌더·첫 데이터 요청이 끝난 뒤에만 받는다.
  useEffect(() => {
    if (!authToken) return
    const idle = window.requestIdleCallback || (cb => setTimeout(cb, 1200))
    const handle = idle(() => {
      // 사용 빈도 순 — 먼저 받은 것이 먼저 캐시된다
      import('./tabs/AllocationTab')
      import('./tabs/ChartTab')
      import('./tabs/WatchlistTab')
      import('./tabs/DiscoverTab')
      import('./tabs/TrendsTab')
    }, { timeout: 4000 })
    return () => window.cancelIdleCallback?.(handle)
  }, [authToken])

  // 테마 적용: <html data-theme="..."> 로 CSS 변수 전체 스왑
  // 'auto' 는 OS prefers-color-scheme 따라감 (실시간 동기화)
  useEffect(() => {
    const apply = () => {
      let t = theme || 'light'
      if (t === 'auto') {
        t = window.matchMedia('(prefers-color-scheme: dark)').matches ? 'dark' : 'light'
      }
      document.documentElement.setAttribute('data-theme', t)
    }
    apply()
    if (theme === 'auto') {
      const mq = window.matchMedia('(prefers-color-scheme: dark)')
      const onChange = () => apply()
      mq.addEventListener?.('change', onChange)
      return () => mq.removeEventListener?.('change', onChange)
    }
  }, [theme])

  /* 🟥 2026-12-03 — "PC 켤 때마다 로그인해야 하나?" 의 원인이 여기였다.
     예전 코드는 `retry: false` + `if (meError) setAuth(null, null)` 이었다.
     즉 인증 확인 요청이 **어떤 이유로든 실패하면 로그아웃**시켰다 —
     네트워크 타임아웃, 서버 500, 심지어 부팅 직후 서버가 잠깐 느린 것까지.

     서버 세션은 원래 **30일**이고 토큰도 localStorage 에 멀쩡히 있었다.
     로그인이 풀린 게 아니라 **못 물어본 것**을 로그인 풀린 걸로 취급했다.
     12-02 사고(서버가 9초씩 멈춤) 동안 이게 매번 터졌다.

     "서버에 못 닿았다" 와 "너는 로그인돼 있지 않다" 는 다른 말이다.
       · 401/403  → 진짜로 세션이 죽었다. 로그아웃한다.
       · 그 밖(타임아웃·5xx·네트워크) → 서버 사정이다. **토큰을 지키고 다시 묻는다.** */
  const { data: meData, error: meErrObj } = useQuery({
    queryKey: ['auth-me'],
    queryFn: authMe,
    enabled: !!authToken,
    staleTime: 5 * 60_000,
    // 401/403 은 재시도해도 같은 답이다. 그 외에는 세 번까지 기다려 본다
    // (PC 부팅 직후 서버 콜드스타트가 20초 타임아웃에 걸리는 일이 실제로 있었다).
    retry: (count, err) => {
      const s = err?.response?.status
      if (s === 401 || s === 403) return false
      return count < 3
    },
    retryDelay: (count) => Math.min(1000 * 2 ** count, 8000),
  })
  useEffect(() => { if (meData) setAuth(authToken, meData) }, [meData])
  useEffect(() => {
    const s = meErrObj?.response?.status
    if (s === 401 || s === 403) setAuth(null, null)
    // 그 밖의 오류는 **아무것도 하지 않는다.** 화면은 마지막으로 받은
    // currentUser 로 계속 돌고, react-query 가 알아서 다시 물어본다.
  }, [meErrObj])

  const { data: rateData } = useQuery({
    queryKey: ['usdkrw'],
    queryFn: getUsdKrw,
    enabled: !!authToken,
    staleTime: 3_600_000,
  })
  useEffect(() => { if (rateData?.rate) setUsdKrw(rateData.rate) }, [rateData])

  const { data: apikeyData } = useQuery({
    queryKey: ['apikey-status'],
    queryFn: getApiKeyStatus,
    enabled: !!authToken,
    staleTime: 300_000,
  })
  useEffect(() => { if (apikeyData) setHasAnthropicKey(apikeyData.has_key) }, [apikeyData])

  // 동적 계좌 목록 로드 — 로그인 후 1회
  const setAccounts = useStore(s => s.setAccounts)
  const { data: acctData } = useQuery({
    queryKey: ['accounts'],
    queryFn: getAccounts,
    enabled: !!authToken,
    staleTime: 300_000,
    retry: false,
  })
  useEffect(() => { if (acctData?.accounts?.length) setAccounts(acctData.accounts) }, [acctData])

  // Net Worth 일별 스냅샷 — 세션당 1회, portfolio + prices 로드 완료 후
  const usdKrw = useStore(s => s.usdKrw)
  const snapshotDoneRef = React.useRef(false)
  const { data: snapPortfolio } = useQuery({
    queryKey: ['portfolio'], queryFn: getPortfolio,
    enabled: !!authToken, staleTime: 60_000,
  })
  const snapTickers = React.useMemo(() => {
    if (!snapPortfolio?.portfolios) return []
    const arr = []
    for (const acc of Object.keys(snapPortfolio.portfolios)) {
      for (const h of (snapPortfolio.portfolios[acc] || [])) {
        if (String(h.asset_type || "").toUpperCase() === "UNLISTED_FUND") continue
        arr.push(h.ticker)
      }
    }
    return [...new Set(arr)].filter(Boolean)
  }, [snapPortfolio])
  const { data: snapPrices } = useQuery({
    queryKey: ['prices-batch', snapTickers.join(',')],
    queryFn: () => getPricesBatch(snapTickers),
    enabled: snapTickers.length > 0,
    staleTime: 60_000,
  })
  useEffect(() => {
    if (snapshotDoneRef.current) return
    if (!snapPortfolio?.portfolios || !snapPrices) return
    if (snapTickers.length === 0) return
    // 모든 보유 종목에 대해 가격이 적어도 일부 로드되었으면 캡처
    const pricedCount = snapTickers.filter(t => snapPrices?.[t]?.current_price).length
    if (pricedCount < snapTickers.length * 0.5) return  // 50% 이상 로드 시 캡처
    snapshotDoneRef.current = true
    const payload = {
      portfolios: snapPortfolio.portfolios,
      prices:     snapPrices,
      usd_krw:    usdKrw,
    }
    captureNetWorthSnapshot(payload).catch(() => { snapshotDoneRef.current = false })
    // 종목별 P/L 스냅샷도 함께 (E안-A2)
    capturePnLSnapshot(payload).catch(() => {})
  }, [snapPortfolio, snapPrices, snapTickers, usdKrw])

  // ── 최초 로그인 온보딩 투어 ──
  // 사용자별로 1회만 자동 실행한다(localStorage). 계정을 바꾸면 그 계정 기준으로 다시 판단.
  // 첫 화면의 데이터가 어느 정도 자리잡은 뒤에 띄운다 — 빈 화면을 가리키면 설명이 헛돈다.
  const openTour = useStore(s => s.openTour)
  const tourOpen = useStore(s => s.tourOpen)
  const tourUserRef  = React.useRef(null)
  const tourTimerRef = React.useRef(0)
  // 투어를 띄울지 판단이 끝나기 전에는 '새 소식' 모달을 렌더하지 않는다.
  // 먼저 뜨면 신규 사용자가 읽는 도중 투어가 열려 모달을 빼앗는다.
  const [chromeReady, setChromeReady] = React.useState(false)
  useEffect(() => {
    const uid = currentUser?.user_id
    if (!authToken || !uid) return
    if (tourUserRef.current === uid) return
    tourUserRef.current = uid
    if (isTourDone(uid)) { setChromeReady(true); return }
    // 신규 사용자에게 '새 소식' 모달은 의미가 없다(전부 새 것). 투어와 겹치지 않게 본 것으로 처리.
    try { localStorage.setItem('daon_last_seen_version', changelog[0]?.version || '') } catch {}
    // ⚠️ 타이머를 이 effect 의 cleanup 으로 지우면 안 된다.
    // currentUser 는 authMe 응답마다 **새 객체**로 바뀌어 effect 가 재실행되는데,
    // 그때 cleanup 이 타이머를 취소하고 재실행분은 위 ref 가드에 걸려 조기 반환한다
    // → 투어가 영영 안 뜬다(2026-08-21 실제로 이 증상으로 안 열렸다).
    // 타이머는 ref 에 두고 언마운트에서만 정리한다.
    clearTimeout(tourTimerRef.current)
    tourTimerRef.current = setTimeout(() => openTour(), 900)
    setChromeReady(true)   // 이 시점엔 last_seen_version 을 이미 써 둬서 모달이 스스로 안 뜬다
  }, [authToken, currentUser, openTour])
  useEffect(() => () => clearTimeout(tourTimerRef.current), [])

  // 관리자 상태 폴링 (1분마다 — TTL이 1시간이라 짧게 폴링하지 않아도 됨)
  const { data: adminData } = useQuery({
    queryKey: ['admin-status'],
    queryFn: getAdminStatus,
    enabled: !!authToken,
    staleTime: 60_000,
    refetchInterval: 60_000,
    retry: false,
  })
  useEffect(() => { if (adminData) setAdminStatus(adminData) }, [adminData])

  // 'auto'는 화면 폭으로 결정. 사용자가 직접 고른 'web'/'app'은 폭과 무관하게 존중한다
  // (모바일에서도 웹 레이아웃을 볼 수 있어야 한다는 요구 — 좁은 화면은 가로 스크롤로 감당).
  const isApp = wantsAppLayout

  // 앱/모바일 좌우 스와이프 탭 전환 — 순서는 BottomNav에서 직접 가져온다.
  // (예전엔 배열을 여기 하드코딩해 하단바와 어긋날 수 있었다)
  //
  // ⚠️ 이 훅들은 아래 `if (!authToken)` 조기 반환보다 반드시 위에 있어야 한다.
  // 아래에 두면 로그아웃 상태(훅 N개) → 로그인 직후(훅 N+2개)로 개수가 바뀌어
  // React #310("Rendered more hooks than during the previous render")로 흰 화면이 된다.
  // 저장된 토큰으로 새로고침하면 첫 렌더부터 개수가 같아 드러나지 않던 잠복 버그였고,
  // 같은 세션에서 로그인/데모 진입할 때만 재현됐다.
  const appMainRef = useRef(null)
  const isAdminUser = !!currentUser?.is_admin
  const swipeOrder = React.useMemo(() => navTabOrder(isAdminUser), [isAdminUser])
  useSwipeNav(appMainRef, {
    order: swipeOrder, active: activeTab, onChange: setActiveTab,
    enabled: isApp && !!authToken,
  })

  if (!authToken) return <LoginPage />

  const TabComponent = TABS[activeTab] || HoldingsTab

  /* 탭 전환 모션 — 2026-10-11 가로·방향 전환으로 교체.
     예전에는 y: 8 → 0 → -4 세로 페이드였다. 좌우로 넘겼는데 화면은 아래에서 올라왔다가
     위로 빠지니 "움직였다가 제자리로 돌아온다"로 보였다(오너 지적).
     이제 **가는 방향**으로 민다: 오른쪽 탭이면 오른쪽에서 들어오고 왼쪽으로 빠진다.
     탭을 눌러도, 스와이프해도 같은 규칙이라 손끝의 방향과 화면의 방향이 일치한다. */
  const prevTabRef = useRef(activeTab)
  const slideDir = React.useMemo(() => {
    const from = swipeOrder.indexOf(prevTabRef.current)
    const to   = swipeOrder.indexOf(activeTab)
    return (from >= 0 && to >= 0 && to < from) ? -1 : 1
  }, [activeTab, swipeOrder])
  useEffect(() => { prevTabRef.current = activeTab }, [activeTab])

  const tabBody = (
    <AnimatePresence mode="wait" initial={false}>
      <motion.div
        key={activeTab}
        initial={{ opacity: 0, x: slideDir * 36 }}
        animate={{ opacity: 1, x: 0 }}
        exit={{ opacity: 0, x: slideDir * -36 }}
        transition={{ duration: 0.2, ease: [0.22, 0.61, 0.36, 1] }}
        style={{ minHeight: '100%' }}
      >
        <ErrorBoundary name={`Tab#${activeTab}`} key={`eb-${activeTab}`}>
          {/* 하단 바에 없는 화면이면 '어디서 왔는지'를 한 줄로 말해 준다 */}
          <DetailTabHeader />
          <Suspense fallback={<TabLoading />}>
            <TabComponent />
          </Suspense>
        </ErrorBoundary>
      </motion.div>
    </AnimatePresence>
  )

  /* ── 웹 모드 ──
     [SideNav(220)] | [TopNavBar + MarketBar + (MainCol(8) + RightPanel(4))]
  */
  if (!isApp) {
    return (
      <div className="web-root">
        <SideNavBar />
        <div className="web-right">
          <TopNavBar />
          <MarketBar />
          <div className="web-body-grid">
            <main className="web-main-col">
              {tabBody}
            </main>
            <RightPanel />
          </div>
        </div>
        <InstallPrompt />
        <KeyboardShortcuts />
        {chromeReady && !tourOpen && <ChangelogModal />}
        <Tour />
        <ChatPanel />
        <ChatFab />
        <FeedbackButton />
      </div>
    )
  }

  /* ── 앱 모드 ── */
  return (
    <div className={`app-root app-mode-app${tier === 'tablet' ? ' app-mode-wide' : ''}`}>
      <div className="app-top-controls">
        <PrivacyQuickToggle />
        <ChatTopButton />
        <NotificationsBell />
        <ThemeQuickToggle />
        {/* 모바일에서도 웹 레이아웃으로 전환 가능 (이전에는 버튼을 숨겨 되돌릴 수 없었다) */}
        <button className="app-web-hint" onClick={() => setLayoutMode('web')}
          title="웹(데스크톱) 화면으로 전환">
          <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2"
            strokeLinecap="round" strokeLinejoin="round" width="14" height="14">
            <rect x="2" y="3" width="20" height="14" rx="2"/>
            <line x1="8" y1="21" x2="16" y2="21"/>
            <line x1="12" y1="17" x2="12" y2="21"/>
          </svg>
          웹
        </button>
      </div>
      <MarketBar />
      <main className="app-main" ref={appMainRef}>
        {tabBody}
      </main>
      <BottomNav />
      <InstallPrompt />
      <KeyboardShortcuts />
      {chromeReady && !tourOpen && <ChangelogModal />}
      <Tour />
      <ChatPanel />
      <FeedbackButton />
      {/* 가이드는 하단 바에서 뺐다(2026-11-03) — 구석 책 버튼으로 연다.
          웹 모드에는 안 붙인다: 사이드 내비에 가이드가 그대로 있다. */}
      <GuideFab />
    </div>
  )
}

/* 가림(privacy) 빠른 전환 — 어느 탭에서든.
   지인 피드백 8: "포트폴리오에서 금액을 가렸더니 분석에서도 가려져 있는데,
   분석에도 가림 해제하는 버튼이 필요합니다."
   맞다. 가림은 앱 전체에 걸리는 모드인데 끄는 스위치는 포트폴리오 히어로 카드
   안에만 있었다. **모드는 전역인데 스위치가 한 화면에만 있으면 갇힌다.**
   → 탭과 무관한 상단 컨트롤 줄로 올린다. 분석·종목·설정 어디서든 끌 수 있다. */
function PrivacyQuickToggle() {
  const privacyMode   = useStore(s => s.privacyMode)
  const togglePrivacy = useStore(s => s.togglePrivacy)
  return (
    <button className="app-privacy-btn" onClick={togglePrivacy}
      aria-pressed={privacyMode}
      title={privacyMode ? '금액 보이기' : '금액 가리기'}
      aria-label={privacyMode ? '금액 보이기' : '금액 가리기'}>
      {privacyMode ? (
        <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2"
          strokeLinecap="round" strokeLinejoin="round" width="13" height="13">
          <path d="M17.94 17.94A10.07 10.07 0 0 1 12 20c-7 0-11-8-11-8a18.45 18.45 0 0 1 5.06-5.94"/>
          <path d="M9.9 4.24A9.12 9.12 0 0 1 12 4c7 0 11 8 11 8a18.5 18.5 0 0 1-2.16 3.19"/>
          <line x1="1" y1="1" x2="23" y2="23"/>
        </svg>
      ) : (
        <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2"
          strokeLinecap="round" strokeLinejoin="round" width="13" height="13">
          <path d="M1 12s4-8 11-8 11 8 11 8-4 8-11 8-11-8-11-8z"/>
          <circle cx="12" cy="12" r="3"/>
        </svg>
      )}
      {privacyMode ? '가림' : '표시'}
    </button>
  )
}

/* 앱 모드 상단의 '묻기' 버튼.
   원래는 우하단에 떠 있었는데, 화면 아래쪽의 장 시작/종료 배너를 가렸다.
   스크롤을 따라 내려가게 만들 수도 있지만, 그러면 필요할 때 화면 밖에 있다.
   → 알림·테마와 같은 '컨트롤 줄'로 옮긴다. 콘텐츠를 가리지 않으면서 항상 같은 자리다.
   (웹 모드는 우측에 여백이 넉넉해 떠 있는 버튼을 그대로 둔다) */
function ChatTopButton() {
  const openChat = useStore(s => s.openChat)
  const chatOpen = useStore(s => s.chatOpen)
  return (
    <button className="app-chat-btn" onClick={() => openChat('general')}
      title="다온에게 말 걸기" aria-label="다온에게 말 걸기"
      aria-expanded={chatOpen}>
      <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="1.7"
        strokeLinecap="round" strokeLinejoin="round" width="14" height="14">
        <path d="M20 11.5a7.8 7.8 0 0 1-8 7.7 8.6 8.6 0 0 1-3.2-.6L4 20l1.4-4.3A7.6 7.6 0 0 1 4 11.5a7.8 7.8 0 0 1 8-7.7 7.8 7.8 0 0 1 8 7.7z"/>
        <path d="M12 8.2v6.6M8.9 11.5h6.2"/>
      </svg>
      다온에게
    </button>
  )
}

/* 웹 모드 채팅 열기 버튼 — 우하단 고정.
   맥락 없이 열면 'general'(내 포트폴리오 전체)로 시작한다. 분석 리포트에서
   열면 그 리포트 맥락으로 열리도록 각 카드가 openChat(scope) 를 직접 부른다. */
function ChatFab() {
  const chatOpen = useStore(s => s.chatOpen)
  const openChat = useStore(s => s.openChat)
  if (chatOpen) return null
  return (
    <button className="chat-fab" onClick={() => openChat('general')}
      aria-label="다온에게 말 걸기">
      <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="1.7"
        strokeLinecap="round" strokeLinejoin="round" width="15" height="15">
        <path d="M20 11.5a7.8 7.8 0 0 1-8 7.7 8.6 8.6 0 0 1-3.2-.6L4 20l1.4-4.3A7.6 7.6 0 0 1 4 11.5a7.8 7.8 0 0 1 8-7.7 7.8 7.8 0 0 1 8 7.7z"/>
        <path d="M12 8.2v6.6M8.9 11.5h6.2"/>
      </svg>
      다온에게
    </button>
  )
}

/* 앱 모드 상단의 테마 빠른 전환.
   라벨은 store 의 THEME_META 하나만 본다 — 예전에는 여기서 'light/dark 가 아니면
   프로' 로 판정해 auto 일 때도 '📈 프로' 가 찍혔다.

   2026-11-05 오너: "앱 화면에서 다크모드 화이트 모드 전환 버튼이 없네?"
   버튼은 **있었다.** 그런데 '☀️ 화이트'라고만 적혀 있어서, 그 글자가 지금
   상태인지 누르면 될 상태인지 알 수 없었다 — 토글 스위치와 **똑같은 문제**다.
   보이지 않은 게 아니라 **무엇인지 못 알아본 것**이다.
   -> 다음에 무엇이 되는지를 화살표로 같이 보여 준다: `☀️ 화이트 → 🌙`.
      지금은 왼쪽, 누르면 오른쪽. 읽는 순서가 곧 일어날 일의 순서다. */
function ThemeQuickToggle() {
  const theme      = useStore(s => s.theme)
  const cycleTheme = useStore(s => s.cycleTheme)
  const meta  = THEME_META[theme] || THEME_META.light
  const nextKey = THEME_ORDER[(THEME_ORDER.indexOf(theme) + 1) % THEME_ORDER.length]
  const next    = THEME_META[nextKey] || THEME_META.dark
  return (
    <button className="app-theme-hint" onClick={cycleTheme}
      aria-label={`테마 ${meta.label} — 누르면 ${next.label}`}
      title={`지금 테마: ${meta.label}${theme === 'auto' ? ' (OS 설정을 따름)' : ''}`
        + ` · 누르면 ${next.label} 로 바뀝니다 · 전체 목록은 설정 > 테마 모드`}>
      {/* 이모지 크기도 타이포 사다리를 쓴다 — 래칫은 '글자'와 '아이콘 글리프'를
          구분하지 못하고, 구분할 이유도 없다. 예외를 한 번 열면 사다리가 샌다. */}
      <span style={{ fontSize: 'var(--fs-body-sm)', lineHeight: 1 }}>{meta.icon}</span>
      {meta.label}
      <span aria-hidden="true" style={{ opacity: 0.55, fontWeight: 700 }}>→</span>
      <span aria-hidden="true" style={{ fontSize: 'var(--fs-body-sm)', lineHeight: 1, opacity: 0.85 }}>
        {next.icon}</span>
    </button>
  )
}
