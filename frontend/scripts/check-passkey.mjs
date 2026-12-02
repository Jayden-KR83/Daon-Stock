/**
 * 패스키 등록 → 로그인 왕복을 **진짜로 걸어 본다** (2026-12-03).
 *
 * 왜 이게 필요한가: 지문 리더 없이는 손으로 확인할 방법이 없다. 그래서
 * CDP 의 WebAuthn 가상 인증기를 붙여 실제 서명을 만들게 한다.
 * 이걸 안 하면 "코드는 썼고 테스트는 import 만 확인했다" 로 끝나는데,
 * 인증은 그렇게 내보내면 안 되는 자리다 — 틀리면 오너가 못 들어온다.
 *
 * 검사 내용
 *   1. 비밀번호로 로그인한 상태에서 패스키 등록이 성공하는가
 *   2. 로그아웃 뒤 **아이디 없이** 패스키만으로 로그인되는가
 *   3. 같은 챌린지를 두 번 쓰면 거부되는가 (재사용 방지)
 *
 * 사용: node scripts/check-passkey.mjs <BASE_URL>
 *   BASE 는 rp_id 허용 목록에 있어야 한다(localhost:4173/5173 또는 운영).
 */
import { chromium } from 'playwright-core'

const BASE = process.argv[2] || 'http://localhost:4173'
let failed = 0
const fail = (m) => { console.log('  FAIL ' + m); failed++ }
const ok = (m) => console.log('  OK   ' + m)

const browser = await chromium.launch({ channel: 'chromium' })
const ctx = await browser.newContext()
const page = await ctx.newPage()
const cdp = await ctx.newCDPSession(page)

// 가상 인증기 — 플랫폼 내장(지문) 흉내. resident key(아이디 없는 로그인) 필수.
await cdp.send('WebAuthn.enable')
const { authenticatorId } = await cdp.send('WebAuthn.addVirtualAuthenticator', {
  options: {
    protocol: 'ctap2', transport: 'internal',
    hasResidentKey: true, hasUserVerification: true,
    isUserVerified: true, automaticPresenceSimulation: true,
  },
})

await page.goto(BASE, { waitUntil: 'domcontentloaded' })

// ── 0. 데모 계정으로 로그인 상태를 만든다 ──────────────────────────
const token = await page.evaluate(async () => {
  const r = await fetch('/api/auth/demo', { method: 'POST' })
  const j = await r.json()
  localStorage.setItem('authToken', j.token)
  return j.token
})
if (!token) fail('데모 로그인 토큰을 못 받았다')
else ok('데모 로그인')

// ── 1. 등록 ────────────────────────────────────────────────────────
const reg = await page.evaluate(async (tk) => {
  const H = { 'Content-Type': 'application/json', Authorization: 'Bearer ' + tk }
  const b64urlToBuf = (s) => {
    const pad = '='.repeat((4 - (s.length % 4)) % 4)
    const bin = atob((s + pad).replace(/-/g, '+').replace(/_/g, '/'))
    const u = new Uint8Array(bin.length)
    for (let i = 0; i < bin.length; i++) u[i] = bin.charCodeAt(i)
    return u.buffer
  }
  const bufToB64url = (b) => {
    const u = new Uint8Array(b); let s = ''
    for (let i = 0; i < u.length; i++) s += String.fromCharCode(u[i])
    return btoa(s).replace(/\+/g, '-').replace(/\//g, '_').replace(/=+$/, '')
  }
  const r1 = await fetch('/api/auth/passkey/register/options', { method: 'POST', headers: H })
  if (!r1.ok) return { err: 'options ' + r1.status + ' ' + (await r1.text()).slice(0, 160) }
  const start = await r1.json()
  const o = start.options
  const cred = await navigator.credentials.create({
    publicKey: {
      ...o,
      challenge: b64urlToBuf(o.challenge),
      user: { ...o.user, id: b64urlToBuf(o.user.id) },
      excludeCredentials: (o.excludeCredentials || []).map(c => ({ ...c, id: b64urlToBuf(c.id) })),
    },
  })
  const body = {
    handle: start.handle, name: '검사용 가상기기',
    credential: {
      id: cred.id, rawId: bufToB64url(cred.rawId), type: cred.type,
      response: {
        clientDataJSON: bufToB64url(cred.response.clientDataJSON),
        attestationObject: bufToB64url(cred.response.attestationObject),
      },
      clientExtensionResults: cred.getClientExtensionResults?.() || {},
    },
  }
  const r2 = await fetch('/api/auth/passkey/register/verify',
    { method: 'POST', headers: H, body: JSON.stringify(body) })
  return r2.ok ? { ...(await r2.json()), handle: start.handle, body }
               : { err: 'verify ' + r2.status + ' ' + (await r2.text()).slice(0, 200) }
}, token)

if (reg.err) fail('등록: ' + reg.err)
else if (!reg.cred_id) fail('등록 응답에 cred_id 가 없다')
else ok('패스키 등록 (cred_id ' + reg.cred_id.slice(0, 12) + '…)')

// ── 3. 챌린지 재사용은 거부돼야 한다 ───────────────────────────────
if (!reg.err) {
  const again = await page.evaluate(async ({ tk, body }) => {
    const r = await fetch('/api/auth/passkey/register/verify', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json', Authorization: 'Bearer ' + tk },
      body: JSON.stringify(body),
    })
    return r.status
  }, { tk: token, body: reg.body })
  if (again === 200) fail('같은 챌린지가 두 번 통과했다 — 재사용 공격이 열린다')
  else ok('챌린지 재사용 거부 (' + again + ')')
}

// ── 2. 로그아웃 뒤 아이디 없이 로그인 ──────────────────────────────
const login = await page.evaluate(async () => {
  localStorage.removeItem('authToken')          // 로그아웃 상태
  const H = { 'Content-Type': 'application/json' }
  const b64urlToBuf = (s) => {
    const pad = '='.repeat((4 - (s.length % 4)) % 4)
    const bin = atob((s + pad).replace(/-/g, '+').replace(/_/g, '/'))
    const u = new Uint8Array(bin.length)
    for (let i = 0; i < bin.length; i++) u[i] = bin.charCodeAt(i)
    return u.buffer
  }
  const bufToB64url = (b) => {
    const u = new Uint8Array(b); let s = ''
    for (let i = 0; i < u.length; i++) s += String.fromCharCode(u[i])
    return btoa(s).replace(/\+/g, '-').replace(/\//g, '_').replace(/=+$/, '')
  }
  const r1 = await fetch('/api/auth/passkey/login/options', { method: 'POST', headers: H })
  if (!r1.ok) return { err: 'options ' + r1.status + ' ' + (await r1.text()).slice(0, 160) }
  const start = await r1.json()
  const o = start.options
  // allowCredentials 를 **비워서** 부른다 — 아이디 없는 로그인이 되는지 보는 것이다
  const cred = await navigator.credentials.get({
    publicKey: {
      ...o,
      challenge: b64urlToBuf(o.challenge),
      allowCredentials: (o.allowCredentials || []).map(c => ({ ...c, id: b64urlToBuf(c.id) })),
    },
  })
  if (!cred) return { err: '기기가 자격증명을 찾지 못했다 (resident key 실패)' }
  const body = {
    handle: start.handle,
    credential: {
      id: cred.id, rawId: bufToB64url(cred.rawId), type: cred.type,
      response: {
        clientDataJSON: bufToB64url(cred.response.clientDataJSON),
        authenticatorData: bufToB64url(cred.response.authenticatorData),
        signature: bufToB64url(cred.response.signature),
        userHandle: cred.response.userHandle ? bufToB64url(cred.response.userHandle) : null,
      },
      clientExtensionResults: cred.getClientExtensionResults?.() || {},
    },
  }
  const r2 = await fetch('/api/auth/passkey/login/verify',
    { method: 'POST', headers: H, body: JSON.stringify(body) })
  if (!r2.ok) return { err: 'verify ' + r2.status + ' ' + (await r2.text()).slice(0, 200) }
  const j = await r2.json()
  // 받은 토큰이 실제로 먹히는지까지 확인한다 — 토큰 문자열만 보고 믿지 않는다
  const me = await fetch('/api/auth/me', { headers: { Authorization: 'Bearer ' + j.token } })
  return { token: j.token, meOk: me.ok, meStatus: me.status }
})

if (login.err) fail('로그인: ' + login.err)
else if (!login.token) fail('로그인 응답에 token 이 없다')
else if (!login.meOk) fail('받은 토큰으로 /api/auth/me 가 안 된다 (' + login.meStatus + ')')
else ok('아이디 없이 패스키 로그인 → 세션 유효')

await cdp.send('WebAuthn.removeVirtualAuthenticator', { authenticatorId })
await browser.close()

console.log(failed ? `\n패스키 검사 실패 ${failed}건` : '\n패스키 검사 전부 통과')
process.exit(failed ? 1 : 0)
