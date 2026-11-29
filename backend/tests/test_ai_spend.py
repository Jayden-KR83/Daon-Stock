"""API 지출 원장 + AI 예약작업 자동/수기 전환 (2026-11-29).

배경: 카드에 $16.50 이 세 번 찍히는 동안 "어느 기능이 쓴 돈인지" 서버 어디에도
적혀 있지 않았다. 콘솔 사용량은 모델별로만 갈라 주는데 종목분석과 시황브리핑은
같은 Sonnet 을 쓴다. 결국 청구서 **간격을 역산**해서 범인을 찾았다 —
매일 도는 Opus 전략 리포트. 그건 추리지 측정이 아니다.

여기서 지키는 것은 세 가지다.
  ① 단가표가 실제 쓰는 모델을 전부 덮는가 (안 덮으면 원장이 조용히 틀린다)
  ② 모든 호출부에 job= 꼬리표가 붙어 있는가 (빠지면 'unknown' 으로 샌다)
  ③ 돈 쓰는 cron 이 전부 수기 스위치를 지나는가 (빠지면 그 작업만 계속 과금)

②③ 은 **정적 검사**다. 실행 경로를 다 타려면 API 키와 돈이 필요하기 때문이다.
검사기도 틀릴 수 있으므로(규약) 각 검사는 '무엇을 못 보는지' 주석에 적어 둔다.
"""
import importlib
import inspect
import re

import pytest

main = importlib.import_module('main')

SRC = inspect.getsource(main)


# ── ① 단가표 ────────────────────────────────────────────────────────
def test_price_table_covers_every_model_in_use():
    """실제로 쓰는 모델 상수 3개가 전부 단가표에 있어야 한다.

    못 보는 것: 문자열을 직접 박아 호출하는 곳. 그래서 아래에
    test_no_hardcoded_model_strings 를 따로 둔다.
    """
    for const in ('MODEL_ANALYSIS', 'MODEL_DEEP', 'MODEL_LIGHT'):
        model = getattr(main, const)
        assert model in main.AI_PRICES, (
            f"{const}={model} 이 AI_PRICES 에 없다 — 원장이 Sonnet 단가로 "
            f"대충 계산하게 된다. 모델을 바꾸면 단가표도 같이 고칠 것.")


def test_no_hardcoded_model_strings_at_call_sites():
    """모델 ID 를 호출부에 직접 박지 않는다(파일 상단 주석의 기존 규약)."""
    # 상수 선언줄과 단가표는 제외하고, 'claude-...' 리터럴이 남아 있는지 본다
    body = re.sub(r'^(MODEL_\w+\s*=|\s*"claude-[\w.-]+":).*$', '', SRC, flags=re.M)
    stray = re.findall(r'"(claude-[\w.-]+)"', body)
    assert not stray, f"호출부에 모델 ID 가 직접 박혀 있다: {set(stray)}"


def test_opus_daily_strategy_cost_matches_the_bill():
    """범인 계산을 고정한다 — 매일 Opus 전략 리포트 1회 ≈ $0.37.

    이 숫자가 청구서 간격 역산($16.50 / 44일 = $0.375/일)과 맞아떨어져서
    범인을 특정할 수 있었다. 단가가 바뀌면 여기서 먼저 깨진다.
    """
    cost = main._ai_cost_usd('claude-opus-5-5',
                             {'input_tokens': 8000, 'output_tokens': 17000})
    assert 0.33 < cost < 0.42, f"$0.37 근처여야 한다. 실제 ${cost}"
    assert round(cost * 30, 1) == pytest.approx(11.2, abs=0.6), \
        "월 환산이 청구서(월 $11 대)와 어긋난다"


def test_cache_read_is_much_cheaper_than_input():
    """캐시 읽기가 입력보다 싸야 한다. 뒤집히면 캐시를 쓸수록 비싸진다."""
    for model, (pin, _pout, pcr, _pcw) in main.AI_PRICES.items():
        assert pcr < pin, f"{model}: 캐시읽기 ${pcr} >= 입력 ${pin}"


def test_unknown_model_is_not_free():
    """모르는 모델을 0 원으로 치면 '새 모델이 공짜로 보이는' 최악이 난다."""
    cost = main._ai_cost_usd('claude-something-new-9',
                             {'input_tokens': 1_000_000, 'output_tokens': 1_000_000})
    assert cost > 0, "모르는 모델이 0 원으로 계산됐다"
    assert cost == main._ai_cost_usd('claude-sonnet-5-5',
                                     {'input_tokens': 1_000_000,
                                      'output_tokens': 1_000_000})


def test_web_search_is_billed_separately():
    """웹 검색은 토큰과 별도로 $10/1,000 회다. 빼먹으면 시황 비용이 과소계상된다."""
    base = main._ai_cost_usd('claude-sonnet-5-5', {'input_tokens': 1000})
    with_search = main._ai_cost_usd('claude-sonnet-5-5', {'input_tokens': 1000}, 3)
    assert round(with_search - base, 4) == 0.03


def test_zero_usage_costs_nothing():
    assert main._ai_cost_usd('claude-opus-5-5', {}) == 0
    assert main._ai_cost_usd('claude-opus-5-5', {}, 0) == 0


# ── ② 호출부 꼬리표 ─────────────────────────────────────────────────
def _call_sites() -> list[str]:
    """_call_claude / _call_claude_with_search 호출 **지점**의 소스 조각들.

    정의부(def ...)와 주석 속 언급은 뺀다.
    """
    out = []
    lines = SRC.split('\n')
    for i, line in enumerate(lines):
        if re.match(r'\s*(#|def |"""|\*)', line):
            continue
        if not re.search(r'_call_claude(_with_search)?\(', line):
            continue
        # 호출이 여러 줄에 걸칠 수 있으니 괄호가 닫힐 때까지 모은다
        chunk, depth = '', 0
        for j in range(i, min(i + 12, len(lines))):
            chunk += lines[j]
            depth += lines[j].count('(') - lines[j].count(')')
            if depth <= 0:
                break
        out.append(chunk)
    return out


def test_every_claude_call_site_is_tagged():
    """꼬리표가 없으면 그 지출은 원장에서 '미분류'가 된다 — 만든 보람이 없다."""
    sites = _call_sites()
    assert len(sites) >= 10, f"호출부를 {len(sites)}곳밖에 못 찾았다 — 검사기가 눈먼 것"
    untagged = [s.strip()[:90] for s in sites if "job=" not in s]
    assert not untagged, "job= 꼬리표가 없는 Claude 호출: " + " | ".join(untagged)


def test_every_job_tag_has_a_korean_label():
    """꼬리표는 있는데 이름표가 없으면 화면에 영문 키가 그대로 뜬다."""
    tags = set(re.findall(r"job='([a-z_]+)'", SRC))
    assert tags, "job 꼬리표를 하나도 못 찾았다"
    missing = sorted(t for t in tags if t not in main.AI_JOB_LABELS)
    assert not missing, f"AI_JOB_LABELS 에 없는 작업: {missing}"


def test_streaming_chat_is_recorded_too():
    """채팅은 _call_claude 를 안 타고 직접 스트리밍한다 — 따로 적어야 한다."""
    assert "_record_ai_spend('chat'" in SRC, \
        "채팅 지출이 원장에 안 적힌다. 2026-11 기준 Sonnet 호출 중 가장 잦은 자리다."


# ── ③ 수기 스위치 ───────────────────────────────────────────────────
AI_CRONS = ['macro_brief', 'weekly_rebalance',
            'refresh_holdings_analysis', 'refresh_strategy']
FREE_CRONS = ['discover_scan', 'check_alerts', 'earnings_alerts',
              'warm_prices', 'midterm_scan']


@pytest.mark.parametrize('job', AI_CRONS)
def test_ai_cron_passes_through_manual_switch(job):
    """돈 쓰는 cron 은 전부 스위치를 지나야 한다. 하나라도 빠지면 거기서만 샌다."""
    assert f"_skip_if_manual('{job}')" in SRC, \
        f"/api/cron/{job} 에 수기 스위치가 없다 — 수기 모드에서도 과금된다"


@pytest.mark.parametrize('job', FREE_CRONS)
def test_free_cron_is_not_gated(job):
    """무료 작업까지 막으면 알림·시세가 같이 죽는다. 오너 지시: 무료는 그대로."""
    assert f"_skip_if_manual('{job}')" not in SRC, \
        f"{job} 은 AI 를 안 쓰는데 수기 스위치가 걸렸다 — 알림이 멈춘다"


def test_skip_happens_before_any_spend():
    """스위치가 비밀키 검사 **직후**, API 키를 꺼내기 **전**에 와야 한다.

    순서가 뒤집히면 '건너뛰기로 했는데 이미 호출한' 상태가 된다.
    """
    for job in AI_CRONS:
        i_skip = SRC.index(f"_skip_if_manual('{job}')")
        tail = SRC[i_skip:i_skip + 4000]
        i_key = tail.find('_stored_api_key()')
        if i_key == -1:
            continue          # 그 라우트가 키를 직접 안 꺼내는 경우
        assert i_key > 0, f"{job}: API 키를 스위치보다 먼저 꺼낸다"


def test_default_mode_is_manual(tmp_path, monkeypatch):
    """설정이 없을 때 기본은 수기. 돈 나가는 쪽이 기본값일 수 없다."""
    monkeypatch.setattr(main, '_db', lambda: (_ for _ in ()).throw(RuntimeError('no db')))
    assert main._ai_cron_mode() == 'manual'


def test_skip_response_names_the_job():
    """건너뛴 이유와 작업 이름이 응답에 있어야 로그만 보고도 안다."""
    sig = inspect.getsource(main._skip_if_manual)
    assert "'skipped': 'manual_mode'" in sig
    assert "'job': job" in sig
    # 침묵과 구별되게 이벤트로도 남긴다 — 발굴 스캔이 25일 조용히 죽었던 교훈
    assert "'cron_skipped_manual'" in sig


# ── 개인정보 격리 (CLAUDE.md 강제 규약) ──────────────────────────────
def test_ledger_holds_no_personal_data():
    """원장에 user_id·티커·금액이 들어가면 그 순간 공유 불가 테이블이 된다."""
    ddl = SRC[SRC.index('CREATE TABLE IF NOT EXISTS ai_spend'):]
    ddl = ddl[:ddl.index(');')]
    for banned in ('user_id', 'ticker', 'amount', 'email', 'nickname'):
        assert banned not in ddl, f"ai_spend 에 개인 컬럼 '{banned}' 가 있다"


def test_record_never_raises():
    """장부 때문에 전략 리포트가 실패하면 고치려던 문제보다 나쁘다."""
    src = inspect.getsource(main._record_ai_spend)
    assert 'except Exception' in src and 'raise' not in src.split('except Exception')[1][:400]
