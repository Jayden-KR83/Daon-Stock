"""발굴 스캔이 **끝나지 않는 경로**를 막는다 (2026-12-02 사고).

무슨 일이 있었나:
  오너가 11-29 에 [지금 갱신] 을 눌렀다. 3일 뒤 "다온 앱 실행 안돼".
  서버는 `/` 200 을 멀쩡히 줬고 깨끗한 브라우저에서는 렌더 검사도 전부 통과했다.
  밖에서 본 진짜 증상은 이것이었다 —
    · Content-Length 는 정확(322,131)한데 본문이 45초에 151KB 에서 끊김
    · 끊기는 파일이 **매번 달랐다** → 파일 손상이 아니라 자원 고갈
    · API 응답이 0.2초 ~ 9초로 들쭉날쭉
  원인: 스캔 스레드가 3일째 살아서 1GB VM 의 메모리를 붙들고 있었다.
  페이지 캐시가 말라 콜드 파일을 못 읽었고, 서비스워커 프리캐시가 실패해
  홈 화면 앱이 안 떴다.

왜 안 끝났나 — 개별 호출에는 **전부 타임아웃이 있었다.** 그런데
  `with ThreadPoolExecutor(...) as ex: ex.map(...)`
의 종료는 `shutdown(wait=True)` 라서 멈춘 워커를 영원히 기다린다.
안쪽 타임아웃은 *결과를 포기할 뿐 스레드를 죽이지 못한다.*

그리고 두 번째 결함: `_discover_scan_busy['v']` 가 영구 latch 돼
[지금 갱신] 이 3일 내내 "이미 갱신 중입니다" 만 돌려줬다.
`scan_status` 는 25분이 넘으면 'stalled' 라고 **판정은 하고 있었다** —
판정만 하고 아무도 행동하지 않았다. 감지기를 문에 연결하지 않으면 감지기가 아니다.
"""
import importlib
import inspect
import re
import time

import pytest

main = importlib.import_module('main')
SRC = inspect.getsource(main)


# ── 데드라인 ────────────────────────────────────────────────────────
def test_scan_collect_returns_partial_on_deadline():
    """데드라인을 넘기면 **간 만큼** 돌려주고 빠져나온다. 영원히 기다리지 않는다."""
    def slow(i):
        time.sleep(5 if i >= 2 else 0.01)   # 2번부터 느리다
        return i

    t0 = time.time()
    out = main._scan_collect(slow, list(range(8)), deadline=t0 + 1.0, stage='t')
    el = time.time() - t0

    assert el < 4.0, f"데드라인 1초인데 {el:.1f}초 걸렸다 — 멈춘 워커를 기다렸다"
    assert len(out) < 8, "데드라인을 넘겼는데 전부 돌아왔다 — 검사가 눈먼 것"


def test_scan_collect_isolates_one_bad_item():
    """한 종목이 터져도 나머지는 살아야 한다(기존 '종목당 격리' 규약)."""
    def flaky(i):
        if i == 3:
            raise RuntimeError('boom')
        return i

    out = main._scan_collect(flaky, list(range(6)), deadline=time.time() + 30, stage='t')
    assert sorted(out) == [0, 1, 2, 4, 5]


def test_scan_collect_never_waits_on_shutdown():
    """`wait=False` 가 이 수정의 전부다. 빠지면 사고가 그대로 재현된다."""
    src = inspect.getsource(main._scan_collect)
    assert 'shutdown(wait=False' in src, \
        "shutdown(wait=False) 가 없다 — 멈춘 워커가 다시 전체를 붙든다"


def test_no_blocking_executor_left_in_the_scan():
    """`with ThreadPoolExecutor(...) as ex:` + ex.map 조합이 스캔에 남아 있으면 안 된다.

    못 보는 것: 다른 이름으로 만든 풀. 그래서 아래에서 세 단계가 전부
    _scan_collect 를 쓰는지도 따로 본다.
    """
    body = SRC[SRC.index('def _do_discover_scan'):]
    body = body[:body.index('@app.post("/api/cron/discover_scan")')]
    assert 'ThreadPoolExecutor' not in body, \
        "스캔 안에 직접 만든 스레드풀이 남아 있다 — _scan_collect 를 쓸 것"
    assert body.count('_scan_collect(') == 3, \
        f"세 단계(개별·ETF·저점발굴)가 전부 _scan_collect 를 써야 한다 " \
        f"(현재 {body.count('_scan_collect(')}곳)"


def test_deadline_is_about_double_the_normal_run():
    """정상 7~11분. 데드라인이 그보다 짧으면 멀쩡한 스캔을 자른다."""
    assert 15 * 60 <= main.DISCOVER_SCAN_DEADLINE_S <= 30 * 60


# ── 잠금 자동 해제 ──────────────────────────────────────────────────
def test_stale_lock_clears_itself():
    """25분을 넘긴 '도는 중'은 잠금을 푼다 — 다시 누를 수 있어야 한다."""
    st = main._discover_scan_busy
    saved = dict(st)
    try:
        st.update({'v': True,
                   'started_at': time.time() - 3 * 86400,   # 3일 전 = 이번 사고
                   'last_error': ''})
        assert main._scan_busy_min() is None, \
            "3일째 '도는 중'인데 여전히 잠겨 있다 — 오너가 영원히 못 누른다"
        assert st['v'] is False
        assert '중단' in st['last_error'], "왜 풀렸는지 사람이 읽을 수 있어야 한다"
    finally:
        st.clear(); st.update(saved)


def test_running_scan_is_still_protected():
    """정상 범위(예: 5분째)에서는 잠금이 유지돼야 한다. 두 번 돌면 OOM 위험."""
    st = main._discover_scan_busy
    saved = dict(st)
    try:
        st.update({'v': True, 'started_at': time.time() - 5 * 60, 'last_error': ''})
        el = main._scan_busy_min()
        assert el is not None and 4.5 < el < 5.5
        assert st['v'] is True
    finally:
        st.clear(); st.update(saved)


@pytest.mark.parametrize('entry', ['cron_discover_scan', 'discover_rescan'])
def test_both_entry_points_use_the_self_healing_guard(entry):
    """두 입구가 모두 _scan_busy_min() 을 거쳐야 한다.

    하나라도 raw 플래그를 보면 그 입구만 영구히 막힌다 — 이번에 그랬다.
    """
    src = inspect.getsource(getattr(main, entry))
    assert '_scan_busy_min()' in src, f"{entry} 가 자가해제 가드를 안 쓴다"
    assert "_discover_scan_busy['v']" not in src, \
        f"{entry} 가 raw 플래그를 직접 본다 — 멈추면 영구 차단된다"


def test_scan_status_no_longer_reports_a_state_it_cannot_fix():
    """'stalled' 를 말만 하던 상태는 없앴다. 이제 풀거나(running→failed) 유지한다."""
    src = inspect.getsource(main.discover_scan_status)
    # 🟥 오탐 고정: 첫 시도는 **문서화 문자열과 주석**에 적힌 'stalled' 를
    #   코드로 셌다. 왜 지웠는지 설명한 글 때문에 검사가 실패했다.
    #   검사기는 코드만 봐야 한다 — 주석은 그 반대말을 적는 자리다.
    body = re.sub(r'""".*?"""', '', src, flags=re.S)        # docstring 제거
    body = re.sub(r'(?m)#.*$', '', body)                     # 줄 주석 제거
    assert "'stalled'" not in body, \
        "판정만 하고 조치하지 않는 상태를 되살리지 말 것 — 그게 이번 사고의 절반이다"
    assert "_scan_busy_min()" in body, "자가해제 가드를 거쳐야 한다"
