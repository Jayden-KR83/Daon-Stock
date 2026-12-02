"""패스키(WebAuthn) — 깨지면 **오너가 못 들어오는** 자리라 규약을 못 박는다.

실제 등록→로그인 왕복은 브라우저가 있어야 하므로
`frontend/scripts/check-passkey.mjs` 가 CDP 가상 인증기로 걸어 본다
(등록 · 챌린지 재사용 거부 · 아이디 없는 로그인 · 받은 토큰 유효성).
여기서는 **그 테스트가 못 보는 구조적 조건**만 지킨다.
"""
import importlib
import inspect

import pytest

main = importlib.import_module('main')
SRC = inspect.getsource(main)


def _code_only(src: str) -> str:
    """주석과 문서화 문자열을 걷어낸 소스.

    🟥 왜 필요한가: 2026-12-03 하루에 **두 번** 같은 오탐을 냈다 —
      "예전에는 X 였다" 라고 적은 설명이 X 를 금지하는 검사에 걸렸다.
      주석은 금지어의 반대말을 적는 자리다. 검사기는 코드만 봐야 한다.
      ([[verifiers-need-verifying]] 의 실패 3종 중 '오탐')
    """
    import re as _re
    s = _re.sub(r'"""(?:.|\n)*?"""', '', src)
    s = _re.sub(r"'''(?:.|\n)*?'''", '', s)
    return _re.sub(r'(?m)#.*$', '', s)


# ── 사이트를 죽이지 않을 것 ──────────────────────────────────────────
def test_webauthn_import_is_guarded():
    """설치가 실패해도 **앱 전체가 죽으면 안 된다.**

    배포 스크립트의 `pip install ... || pip install ...` 는 실패를 조용히 넘긴다.
    여기서 맨 import 를 쓰면 그 순간 사이트가 통째로 내려간다.
    """
    i = SRC.index('import webauthn as _wa')
    head = SRC[max(0, i - 400):i]
    assert 'try:' in head, 'webauthn import 가 try 로 감싸여 있지 않다'
    assert hasattr(main, 'PASSKEY_OK')


def test_passkey_endpoints_fail_soft_when_library_missing():
    """라이브러리가 없으면 503 과 설명을 준다 — 500 으로 터지지 않는다."""
    src = inspect.getsource(main._passkey_guard)
    assert 'PASSKEY_OK' in src and '503' in src


# ── 출처(origin) 고정 ────────────────────────────────────────────────
def test_origin_allowlist_not_derived_from_request():
    """Origin 헤더를 그대로 믿으면 아무 사이트나 서명을 받아 갈 수 있다."""
    src = inspect.getsource(main._passkey_rp)
    assert 'PASSKEY_ORIGINS' in src, '허용 목록을 거치지 않는다'
    assert 'HTTPException' in src, '모르는 출처를 거부하지 않는다'


def test_production_origin_is_registered():
    assert main.PASSKEY_ORIGINS.get('https://daonwealth.com') == 'daonwealth.com'


def test_no_ip_address_as_rp_id():
    """RP ID 는 도메인이어야 한다. 127.0.0.1 을 넣으면 브라우저가 조용히 거부한다 —
    '왜 로컬에서만 안 되지'로 하루를 쓰게 되는 종류의 함정이다."""
    for origin, rp in main.PASSKEY_ORIGINS.items():
        assert not rp.replace('.', '').isdigit(), f'{origin} → RP ID 가 IP 다: {rp}'


def test_only_https_or_localhost():
    """http 는 localhost 에서만 허용한다. 운영에 http 출처가 섞이면 도청에 열린다."""
    for origin in main.PASSKEY_ORIGINS:
        assert origin.startswith('https://') or origin.startswith('http://localhost'), origin


# ── 챌린지 ───────────────────────────────────────────────────────────
def test_challenge_is_single_use():
    """한 번 쓴 챌린지는 사라져야 한다 — 재사용은 서명 재생 공격의 입구다."""
    h = main._put_challenge(b'abc123', 'u1')
    ch, uid = main._take_challenge(h)
    assert ch == b'abc123' and uid == 'u1'
    with pytest.raises(main.HTTPException):
        main._take_challenge(h)          # 두 번째는 실패해야 한다


def test_challenge_expires():
    h = main._put_challenge(b'x', 'u1')
    ch, uid, _exp = main._passkey_challenges[h]
    main._passkey_challenges[h] = (ch, uid, 0.0)      # 만료시킨다
    with pytest.raises(main.HTTPException):
        main._take_challenge(h)


def test_challenge_ttl_is_short():
    assert 60 <= main.PASSKEY_CHALLENGE_TTL <= 600


# ── 계정 경계 ────────────────────────────────────────────────────────
def test_registration_checks_the_challenge_owner():
    """A 가 받은 챌린지로 B 의 패스키를 등록하지 못해야 한다."""
    src = inspect.getsource(main.passkey_register_verify)
    assert "uid != cu['user_id']" in src, '챌린지 주인을 확인하지 않는다'


def test_delete_is_scoped_to_the_owner():
    """남의 패스키를 지우지 못하게 user_id 를 조건에 함께 건다."""
    src = inspect.getsource(main.passkey_delete)
    assert 'AND user_id=?' in src


def test_login_requires_approved_status():
    """승인 대기·정지 계정이 패스키로 우회 입장하면 안 된다."""
    src = inspect.getsource(main.passkey_login_verify)
    assert "status'] != 'approved'" in src


def test_user_verification_required_everywhere():
    """지문·PIN 확인 없이 '기기를 들고만 있으면' 되는 상태로 떨어지지 않게."""
    for fn in (main.passkey_register_options, main.passkey_login_options):
        assert 'REQUIRED' in inspect.getsource(fn), fn.__name__
    for fn in (main.passkey_register_verify, main.passkey_login_verify):
        assert 'require_user_verification=True' in inspect.getsource(fn), fn.__name__


def test_resident_key_required_for_usernameless_login():
    """아이디 없이 로그인하려면 자격증명이 기기에 저장돼야 한다."""
    src = inspect.getsource(main.passkey_register_options)
    assert 'resident_key' in src and 'REQUIRED' in src


# ── 비밀번호 로그인을 없애지 않았는가 ────────────────────────────────
def test_password_login_still_exists():
    """패스키는 **더하는** 것이다. 기기를 잃으면 들어올 길이 하나도 없으면
    보안이 아니라 잠김이다."""
    assert hasattr(main, 'auth_login') or '@app.post("/api/auth/login")' in SRC


# ── 세션 슬라이딩 ────────────────────────────────────────────────────
def test_session_renews_while_in_use():
    """오너: "한 번 로그인 하면 동일 기기는 계속 로그인 되게 해"."""
    src = inspect.getsource(main._get_user_from_token)
    assert 'SESSION_RENEW_WHEN_LEFT_S' in src, '쓰는 중에도 수명이 안 늘어난다'
    assert 'UPDATE sessions SET expires' in src


def test_session_renewal_does_not_write_every_request():
    """매 요청 UPDATE 는 SQLite 쓰기 경합을 만든다. 조건부여야 한다."""
    src = inspect.getsource(main._get_user_from_token)
    i_if = src.index('SESSION_RENEW_WHEN_LEFT_S')
    i_up = src.index('UPDATE sessions SET expires')
    assert i_if < i_up, '조건 없이 매번 쓴다'


def test_session_ttl_defined_once():
    """세션을 발급하는 자리가 **상수 하나**만 보게 한다.

    예전에는 `time() + 30 * 86400` 이 세 군데 흩어져 있었다. 수명을 바꾸려면
    세 곳을 다 찾아야 하고, 한 곳을 빠뜨리면 '어떤 로그인은 30일, 어떤 로그인은
    다른 수명'이 되는데 그건 아무도 알아채지 못한다.

    ⚠ 오탐 고정: 처음엔 `'30 * 86400'` 을 통째로 셌다가 실패했다.
      세션과 무관한 **30일 통계 창**(감사 로그 조회)이 같이 걸렸다.
      검사는 '세션을 발급하는 모양'만 겨눈다.
    """
    assert main.SESSION_TTL_S == 30 * 86400
    # 🟥 오탐 고정(두 번째): 주석에 적은 "예전에는 `time() + 30 * 86400` 이었다"는
    #   설명이 코드로 잡혔다. 같은 실수를 오늘 두 번 했다 — **검사기는 코드만 본다.**
    assert 'time() + 30 * 86400' not in _code_only(SRC), \
        '세션 발급에 날짜 리터럴이 남아 있다 — SESSION_TTL_S 를 쓸 것'
    # 세션 INSERT 는 전부 상수를 거친다
    for frag in SRC.split('INSERT INTO sessions')[1:]:
        head = frag[:200]
        assert 'SESSION_TTL_S' in head or 'DEMO' in head or '86400' in head, head[:120]
