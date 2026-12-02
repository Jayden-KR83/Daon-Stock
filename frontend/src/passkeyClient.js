/* 패스키(WebAuthn) 브라우저 쪽 — 2026-12-03
 *
 * 하는 일은 형 변환뿐이다. 서버가 주는 옵션은 JSON(base64url 문자열)이고
 * `navigator.credentials` 는 ArrayBuffer 를 요구한다. 그 사이를 옮긴다.
 *
 * 🟥 지문·얼굴은 **이 코드를 지나가지 않는다.** 기기가 혼자 확인하고
 *    "확인했다"는 서명만 내준다. 브라우저도 서버도 생체정보를 보지 못한다.
 */
import api from './api'

export function passkeySupported() {
  return typeof window !== 'undefined'
    && !!window.PublicKeyCredential
    && typeof navigator?.credentials?.create === 'function'
}

/** 이 기기에 '아이디 없는 로그인'이 가능한 패스키가 있을 법한지 — 버튼 노출 판단용 */
export async function passkeyAutofillLikely() {
  try {
    if (!passkeySupported()) return false
    const f = window.PublicKeyCredential.isConditionalMediationAvailable
    return typeof f === 'function' ? await f() : true
  } catch { return false }
}

const b64urlToBuf = (s) => {
  const pad = '='.repeat((4 - (s.length % 4)) % 4)
  const bin = atob((s + pad).replace(/-/g, '+').replace(/_/g, '/'))
  const out = new Uint8Array(bin.length)
  for (let i = 0; i < bin.length; i++) out[i] = bin.charCodeAt(i)
  return out.buffer
}
const bufToB64url = (buf) => {
  const bytes = new Uint8Array(buf)
  let s = ''
  for (let i = 0; i < bytes.length; i++) s += String.fromCharCode(bytes[i])
  return btoa(s).replace(/\+/g, '-').replace(/\//g, '_').replace(/=+$/, '')
}

/* 서버 JSON → navigator.credentials 가 받는 모양 */
function toCreateOptions(o) {
  return {
    ...o,
    challenge: b64urlToBuf(o.challenge),
    user: { ...o.user, id: b64urlToBuf(o.user.id) },
    excludeCredentials: (o.excludeCredentials || []).map(c => ({
      ...c, id: b64urlToBuf(c.id),
    })),
  }
}
function toGetOptions(o) {
  return {
    ...o,
    challenge: b64urlToBuf(o.challenge),
    allowCredentials: (o.allowCredentials || []).map(c => ({
      ...c, id: b64urlToBuf(c.id),
    })),
  }
}

/* navigator.credentials 결과 → 서버에 보낼 JSON.
   ⚠ 브라우저의 toJSON() 은 아직 전부 지원되지 않는다. 손으로 옮긴다. */
function regToJson(cred) {
  return {
    id: cred.id,
    rawId: bufToB64url(cred.rawId),
    type: cred.type,
    response: {
      clientDataJSON: bufToB64url(cred.response.clientDataJSON),
      attestationObject: bufToB64url(cred.response.attestationObject),
    },
    clientExtensionResults: cred.getClientExtensionResults?.() || {},
  }
}
function authToJson(cred) {
  return {
    id: cred.id,
    rawId: bufToB64url(cred.rawId),
    type: cred.type,
    response: {
      clientDataJSON: bufToB64url(cred.response.clientDataJSON),
      authenticatorData: bufToB64url(cred.response.authenticatorData),
      signature: bufToB64url(cred.response.signature),
      userHandle: cred.response.userHandle ? bufToB64url(cred.response.userHandle) : null,
    },
    clientExtensionResults: cred.getClientExtensionResults?.() || {},
  }
}

/** 로그인한 상태에서 이 기기를 등록한다. 성공하면 {ok, cred_id}. */
export async function registerPasskey(name = '') {
  const { data: start } = await api.post('/auth/passkey/register/options')
  const cred = await navigator.credentials.create({
    publicKey: toCreateOptions(start.options),
  })
  if (!cred) throw new Error('등록이 취소되었습니다.')
  const { data } = await api.post('/auth/passkey/register/verify', {
    handle: start.handle, credential: regToJson(cred), name,
  })
  return data
}

/** 아이디 없이 지문만으로 로그인. 성공하면 {token}. */
export async function loginWithPasskey() {
  const { data: start } = await api.post('/auth/passkey/login/options')
  const cred = await navigator.credentials.get({
    publicKey: toGetOptions(start.options),
  })
  if (!cred) throw new Error('로그인이 취소되었습니다.')
  const { data } = await api.post('/auth/passkey/login/verify', {
    handle: start.handle, credential: authToJson(cred),
  })
  return data
}
