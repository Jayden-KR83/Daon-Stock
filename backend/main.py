"""
다온 포트폴리오 — FastAPI 백엔드 v2
Yahoo Finance v8 chart API 직접 호출 (yfinance 429 문제 완전 해결)
"""
from __future__ import annotations

import base64, hashlib, hmac, json, os, re, secrets, sqlite3, struct, urllib.parse, math, uuid
import concurrent.futures as _cf
from contextlib import contextmanager


def _as_completed_safe(futs, timeout):
    """concurrent.futures.as_completed의 전체 타임아웃을 삼키고, 그때까지 완료된 future만 yield.
    51종목처럼 일부 yfinance 호출이 느려 미완료로 남아도 TimeoutError가 엔드포인트를
    죽이지 않게 한다(배당·Health·전략 공통 셧다운 방지). 미완료 종목은 자연스럽게 누락."""
    try:
        for f in _cf.as_completed(futs, timeout=timeout):
            yield f
    except Exception:
        return

from datetime import datetime
from functools import wraps
from threading import Lock
from time import time, sleep, strftime, gmtime
from typing import Any, Dict, List, Optional

import requests
from bs4 import BeautifulSoup
from fastapi import Depends, FastAPI, Header, HTTPException, Body, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

# ─── App ──────────────────────────────────────────────────────────────
app = FastAPI(title="다온 포트폴리오 API", version="2.0.0")

# ── 동시 접속 한계 완화 ────────────────────────────────────────────────
# 이 앱의 엔드포인트는 전부 동기(def)다 — 320개 중 async 는 0개. FastAPI 는
# 동기 엔드포인트를 anyio 스레드풀에서 돌리는데, 기본 슬롯이 40 개다.
# yfinance·네이버 같은 **블로킹 네트워크 호출이 슬롯을 붙잡고 있는 동안**
# 41 번째 요청부터 줄을 선다. 100 명 동시 접속에서 먼저 무너지는 지점이 여기다.
#
# 왜 워커를 늘리지 않는가: 프로세스를 2 개로 쪼개면 _demo_ai_calls(데모 AI
# 일일 상한 40)가 프로세스마다 따로 세어져 상한이 조용히 80 이 되고,
# ttl_cache 적중률이 반으로 떨어져 외부 호출이 오히려 늘어난다.
# 지금 병목은 CPU 가 아니라 대기다 — 대기하는 쪽을 넓히는 게 맞다.
#
# ⚠ 스레드는 공짜가 아니다. 128 은 RAM 956MB 기준으로 잡은 값이다.
#   더 늘리려면 메모리를 먼저 키워야 한다(Ampere A1 이전 시 재조정).
@app.on_event("startup")
def _widen_threadpool():
    try:
        import anyio
        limiter = anyio.to_thread.current_default_thread_limiter()
        limiter.total_tokens = 128
        print(f"[startup] 스레드풀 슬롯 {limiter.total_tokens}")
    except Exception as e:
        print(f"[startup] 스레드풀 조정 실패(기본값 유지): {e}")

# CORS: 운영 도메인으로 제한 (이전 "*" → 상용 공개 후 출처 제한).
# 프론트는 daonwealth.com 동일 출처에서 서빙되므로 앱 동작엔 영향 없음.
# 로컬 개발은 Vite 프록시(동일 출처)라 CORS 미적용.
app.add_middleware(CORSMiddleware,
                   allow_origins=["https://daonwealth.com", "https://www.daonwealth.com"],
                   allow_credentials=True, allow_methods=["*"], allow_headers=["*"])

BASE_DIR   = os.path.dirname(os.path.abspath(__file__))
DATA_FILE  = os.path.join(BASE_DIR, "..", "portfolio_data.json")   # 마이그레이션 소스
USERS_FILE = os.path.join(BASE_DIR, "..", "users.json")            # 마이그레이션 소스
DB_FILE    = os.path.join(BASE_DIR, "..", "daon.db")               # SQLite DB
STATIC_DIR = os.path.join(BASE_DIR, "static")

# ─── SQLite DB ────────────────────────────────────────────────────────
@contextmanager
def _db():
    conn = sqlite3.connect(DB_FILE, check_same_thread=False, timeout=10)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA foreign_keys=ON")
    try:
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()

def _init_db():
    with _db() as conn:
        conn.executescript("""
        CREATE TABLE IF NOT EXISTS users (
            user_id    TEXT PRIMARY KEY,
            email      TEXT UNIQUE NOT NULL,
            name       TEXT NOT NULL DEFAULT '',
            pw_hash    TEXT NOT NULL,
            created_at TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS sessions (
            token      TEXT PRIMARY KEY,
            user_id    TEXT NOT NULL,
            expires    REAL NOT NULL,
            FOREIGN KEY(user_id) REFERENCES users(user_id)
        );
        CREATE TABLE IF NOT EXISTS portfolios (
            user_id    TEXT NOT NULL,
            account    TEXT NOT NULL,
            ticker     TEXT NOT NULL,
            name       TEXT NOT NULL DEFAULT '',
            avg_price  REAL NOT NULL DEFAULT 0,
            quantity   REAL NOT NULL DEFAULT 0,
            sector     TEXT NOT NULL DEFAULT '',
            PRIMARY KEY(user_id, account, ticker),
            FOREIGN KEY(user_id) REFERENCES users(user_id)
        );
        CREATE TABLE IF NOT EXISTS watchlist (
            user_id    TEXT NOT NULL,
            ticker     TEXT NOT NULL,
            name       TEXT NOT NULL DEFAULT '',
            exchange   TEXT NOT NULL DEFAULT '',
            qtype      TEXT NOT NULL DEFAULT '',
            PRIMARY KEY(user_id, ticker),
            FOREIGN KEY(user_id) REFERENCES users(user_id)
        );
        CREATE TABLE IF NOT EXISTS settings (
            key        TEXT PRIMARY KEY,
            value      TEXT NOT NULL DEFAULT ''
        );
        CREATE TABLE IF NOT EXISTS metrics_cache (
            user_id      TEXT NOT NULL,
            scope        TEXT NOT NULL,
            fingerprint  TEXT NOT NULL,
            result_json  TEXT NOT NULL,
            computed_at  REAL NOT NULL,
            PRIMARY KEY(user_id, scope),
            FOREIGN KEY(user_id) REFERENCES users(user_id)
        );
        CREATE TABLE IF NOT EXISTS strategy_cache (
            user_id      TEXT NOT NULL,
            scope        TEXT NOT NULL,
            fingerprint  TEXT NOT NULL,
            result_json  TEXT NOT NULL,
            computed_at  REAL NOT NULL,
            PRIMARY KEY(user_id, scope),
            FOREIGN KEY(user_id) REFERENCES users(user_id)
        );
        /* 채팅 대화 (2026-08-28)
           ⚠ 반드시 user_id 스코프다. 공유 캐시(ai_cache)에 절대 넣지 않는다 —
             대화에는 보유·평가액이 그대로 들어간다(CLAUDE.md 필수확인 4번).
           scope: 'general' | 'stock:<TICKER>' | 'strategy'
                  대화를 화면 맥락에 묶어 두는 열쇠. 종목 분석을 보다 물은 질문은
                  그 종목에 남아야 나중에 다시 찾을 수 있다. */
        CREATE TABLE IF NOT EXISTS chat_messages (
            id          INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id     TEXT NOT NULL,
            scope       TEXT NOT NULL DEFAULT 'general',
            role        TEXT NOT NULL,
            content     TEXT NOT NULL,
            created_at  REAL NOT NULL,
            FOREIGN KEY(user_id) REFERENCES users(user_id)
        );
        CREATE INDEX IF NOT EXISTS idx_chat_user_scope
            ON chat_messages(user_id, scope, id);
        /* 인앱 피드백 — 지인 10건을 카톡으로 받아 적던 것을 앱 안으로 들인다.
           화면·기기·앱 버전을 자동으로 붙여, "어디서요?" 를 되묻지 않는다.
           그 왕복 한 번이 대부분의 피드백을 사라지게 만든다. */
        CREATE TABLE IF NOT EXISTS feedback (
            id          INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id     TEXT NOT NULL,
            kind        TEXT NOT NULL DEFAULT 'etc',   -- bug | idea | etc
            message     TEXT NOT NULL,
            tab         TEXT NOT NULL DEFAULT '',
            context     TEXT NOT NULL DEFAULT '',      -- JSON: UA·화면크기·레이아웃·버전
            created_at  REAL NOT NULL,
            status      TEXT NOT NULL DEFAULT 'open',  -- open | done
            FOREIGN KEY(user_id) REFERENCES users(user_id)
        );
        CREATE INDEX IF NOT EXISTS idx_feedback_created
            ON feedback(created_at DESC);
        CREATE TABLE IF NOT EXISTS accounts (
            user_id     TEXT NOT NULL,
            key         TEXT NOT NULL,
            label       TEXT NOT NULL,
            currency    TEXT NOT NULL DEFAULT 'KRW',
            sort_order  INTEGER NOT NULL DEFAULT 0,
            PRIMARY KEY(user_id, key),
            FOREIGN KEY(user_id) REFERENCES users(user_id)
        );
        CREATE TABLE IF NOT EXISTS audit_log (
            id          INTEGER PRIMARY KEY AUTOINCREMENT,
            ts          REAL NOT NULL,
            user_id     TEXT NOT NULL DEFAULT '',
            event_type  TEXT NOT NULL,
            details     TEXT NOT NULL DEFAULT '{}'
        );
        CREATE INDEX IF NOT EXISTS idx_audit_ts ON audit_log(ts DESC);
        CREATE INDEX IF NOT EXISTS idx_audit_user ON audit_log(user_id);
        CREATE TABLE IF NOT EXISTS holding_notes (
            user_id     TEXT NOT NULL,
            ticker      TEXT NOT NULL,
            note        TEXT NOT NULL DEFAULT '',
            stop_loss   REAL,
            target      REAL,
            updated_at  REAL NOT NULL,
            PRIMARY KEY(user_id, ticker)
        );
        CREATE TABLE IF NOT EXISTS transactions (
            id          INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id     TEXT NOT NULL,
            account     TEXT NOT NULL,
            ticker      TEXT NOT NULL,
            name        TEXT NOT NULL DEFAULT '',
            side        TEXT NOT NULL,          -- 'BUY' | 'SELL'
            quantity    REAL NOT NULL,
            price       REAL NOT NULL,
            fee         REAL NOT NULL DEFAULT 0,
            tax         REAL NOT NULL DEFAULT 0,
            traded_at   REAL NOT NULL,
            memo        TEXT NOT NULL DEFAULT '',
            created_at  REAL NOT NULL
        );
        CREATE INDEX IF NOT EXISTS idx_tx_user_ticker ON transactions(user_id, ticker, traded_at);
        CREATE INDEX IF NOT EXISTS idx_tx_user_traded ON transactions(user_id, traded_at DESC);
        CREATE TABLE IF NOT EXISTS net_worth_snapshots (
            user_id        TEXT NOT NULL,
            snapshot_date  TEXT NOT NULL,        -- 'YYYY-MM-DD' (KST 기준)
            total_krw      INTEGER NOT NULL,
            holdings_count INTEGER NOT NULL DEFAULT 0,
            breakdown      TEXT NOT NULL DEFAULT '{}',  -- {account: krw_value, ...}
            usd_krw        REAL NOT NULL DEFAULT 1380,
            created_at     REAL NOT NULL,
            PRIMARY KEY(user_id, snapshot_date)
        );
        CREATE INDEX IF NOT EXISTS idx_snap_user_date ON net_worth_snapshots(user_id, snapshot_date DESC);
        CREATE TABLE IF NOT EXISTS holding_pnl_snapshots (
            user_id        TEXT NOT NULL,
            snapshot_date  TEXT NOT NULL,
            ticker         TEXT NOT NULL,
            quantity       REAL NOT NULL,
            avg_price      REAL NOT NULL,
            current_price  REAL NOT NULL,
            value_krw      INTEGER NOT NULL,
            pnl_krw        INTEGER NOT NULL,
            pnl_pct        REAL NOT NULL,
            created_at     REAL NOT NULL,
            PRIMARY KEY(user_id, snapshot_date, ticker)
        );
        CREATE INDEX IF NOT EXISTS idx_hpnl_user_ticker ON holding_pnl_snapshots(user_id, ticker, snapshot_date DESC);
        CREATE TABLE IF NOT EXISTS price_alerts (
            id           INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id      TEXT NOT NULL,
            ticker       TEXT NOT NULL,
            name         TEXT NOT NULL DEFAULT '',
            target_high  REAL,                    -- 도달 시 (>=) 트리거
            target_low   REAL,                    -- 도달 시 (<=) 트리거
            enabled      INTEGER NOT NULL DEFAULT 1,
            triggered_at REAL,                    -- 마지막 트리거 epoch (재발화 방지 24h)
            created_at   REAL NOT NULL
        );
        CREATE INDEX IF NOT EXISTS idx_alerts_user ON price_alerts(user_id, enabled);
        CREATE INDEX IF NOT EXISTS idx_alerts_ticker ON price_alerts(ticker);
        -- 급등락 알림(일간 변동률 ±N%) — 종목별 등록 없이 보유·관심 전체에 자동 적용.
        -- 행이 없는 사용자는 MOVE_ALERT_DEFAULTS(켜짐·5%·보유+관심)로 동작한다.
        CREATE TABLE IF NOT EXISTS move_alert_prefs (
            user_id       TEXT PRIMARY KEY,
            enabled       INTEGER NOT NULL DEFAULT 1,
            threshold_pct REAL    NOT NULL DEFAULT 5.0,   -- 절대값 임계 (예: 5.0 = ±5%)
            scope         TEXT    NOT NULL DEFAULT 'both',-- 'both'|'holdings'|'watchlist'
            updated_at    REAL    NOT NULL DEFAULT 0
        );
        -- 재발화 제어용 상태. |변동률|<임계로 돌아오면 행을 지워 '재무장'한다.
        CREATE TABLE IF NOT EXISTS move_alert_state (
            user_id   TEXT NOT NULL,
            ticker    TEXT NOT NULL,
            last_kind TEXT NOT NULL,          -- 'surge' | 'plunge'
            last_pct  REAL NOT NULL,          -- 마지막 발화 시점의 변동률
            fired_at  REAL NOT NULL,
            PRIMARY KEY(user_id, ticker)
        );
        -- 지수 알림: 상단 마켓바의 지수(VIX·KOSPI·USD/KRW·BTC 등) 일간 변동률.
        -- 종목과 달리 임계를 지수별로 둔다 — VIX 는 ±5% 가 평범한 날이고
        -- USD/KRW 는 ±1% 면 큰 날이다. 하나의 숫자로는 둘 다 거짓이 된다.
        -- 마스터 스위치는 별도 테이블로 둔다. move_alert_prefs 에 컬럼으로 붙이면
        -- 그쪽 INSERT OR REPLACE 가 행을 갈아끼울 때 조용히 기본값으로 돌아간다.
        CREATE TABLE IF NOT EXISTS index_alert_prefs (
            user_id    TEXT PRIMARY KEY,
            enabled    INTEGER NOT NULL DEFAULT 1,
            updated_at REAL    NOT NULL DEFAULT 0
        );
        -- 지수별 사용자 override. 행이 없으면 INDEX_ALERT_RULES 의 내장 기본값.
        CREATE TABLE IF NOT EXISTS index_alert_rules (
            user_id       TEXT NOT NULL,
            ticker        TEXT NOT NULL,          -- MARKET_TICKERS 의 티커 ('^VIX' 등)
            enabled       INTEGER NOT NULL DEFAULT 1,
            threshold_pct REAL    NOT NULL,       -- 절대값 임계 (예: 10.0 = ±10%)
            updated_at    REAL    NOT NULL DEFAULT 0,
            PRIMARY KEY(user_id, ticker)
        );
        -- 재발화 제어. move_alert_state 와 같은 규칙이지만 테이블을 나눈다 —
        -- 급등락 설정 저장이 상태를 통째로 지우므로(재무장) 섞으면 지수가 덤으로 울린다.
        CREATE TABLE IF NOT EXISTS index_alert_state (
            user_id   TEXT NOT NULL,
            ticker    TEXT NOT NULL,
            last_kind TEXT NOT NULL,          -- 'surge' | 'plunge'
            last_pct  REAL NOT NULL,
            fired_at  REAL NOT NULL,
            PRIMARY KEY(user_id, ticker)
        );
        -- 중기 국면 상태. 나침반(compass_signals)과 같은 규율 — **바뀐 것만** 말한다.
        -- 오너 결정(2026-10-31): 국면이 바뀐 날에만 알린다. 매주 같은 말을 보내면
        -- 읽히지 않고, 읽히지 않는 알림은 중요한 날에도 무시당한다.
        -- 예수금 변동 이력 (오너 결정 2026-10-31).
        -- "매달 입출금을 손으로 적지는 않겠다. 다온에서 예수금을 고치면 그게 입금이다."
        -- 그래서 예수금이 바뀔 때마다 그 사실만 남긴다. **해석은 나중에 한다** —
        -- 예수금은 입금으로도, 매매로도, 배당으로도 변하기 때문이다(아래 cost_krw 참조).
        -- 지금 안 적으면 영영 복구할 수 없는 값이라 기록부터 시작한다.
        CREATE TABLE IF NOT EXISTS cash_ledger (
            id         INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id    TEXT NOT NULL,
            account    TEXT NOT NULL,
            prev       REAL NOT NULL,        -- 바뀌기 전 (계좌 통화 기준)
            curr       REAL NOT NULL,        -- 바뀐 뒤
            delta      REAL NOT NULL,        -- curr - prev
            currency   TEXT NOT NULL DEFAULT 'KRW',
            changed_at REAL NOT NULL
        );
        CREATE INDEX IF NOT EXISTS idx_cash_ledger_user
            ON cash_ledger(user_id, changed_at DESC);
        -- 화면 사용 로그 (오너 결정 2026-10-31): 탭을 합칠 때 **느낌이 아니라 체류시간**을
        -- 기준으로 삼는다. 어느 탭에 오래 머물렀는지는 지금부터 쌓아야 알 수 있다.
        CREATE TABLE IF NOT EXISTS usage_events (
            id       INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id  TEXT NOT NULL,
            tab      TEXT NOT NULL,
            dwell_ms INTEGER NOT NULL,
            at       REAL NOT NULL
        );
        CREATE INDEX IF NOT EXISTS idx_usage_user_at ON usage_events(user_id, at DESC);
        CREATE TABLE IF NOT EXISTS midterm_state (
            user_id    TEXT NOT NULL,
            ticker     TEXT NOT NULL,
            phase      TEXT NOT NULL,        -- 마지막으로 알린 국면
            changed_at REAL NOT NULL,
            PRIMARY KEY(user_id, ticker)
        );
        CREATE TABLE IF NOT EXISTS earnings_alert_state (
            user_id    TEXT NOT NULL,
            ticker     TEXT NOT NULL,
            earn_date  TEXT NOT NULL,          -- 'YYYY-MM-DD' 발표일
            fired_at   REAL NOT NULL,
            PRIMARY KEY(user_id, ticker, earn_date)
        );
        CREATE TABLE IF NOT EXISTS notifications (
            id            INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id       TEXT NOT NULL,
            ticker        TEXT NOT NULL,
            name          TEXT NOT NULL DEFAULT '',
            kind          TEXT NOT NULL,          -- 'high'|'low'|'info'|'surge'|'plunge'
            target_price  REAL,
            current_price REAL,
            message       TEXT NOT NULL DEFAULT '',
            change_pct    REAL,                   -- surge/plunge 발화 시 일간 변동률
            created_at    REAL NOT NULL,
            read_at       REAL                    -- NULL이면 미확인
        );
        CREATE INDEX IF NOT EXISTS idx_notif_user_read ON notifications(user_id, read_at);
        CREATE INDEX IF NOT EXISTS idx_notif_user_ts ON notifications(user_id, created_at DESC);
        CREATE TABLE IF NOT EXISTS push_subscriptions (
            endpoint   TEXT PRIMARY KEY,       -- 브라우저 push endpoint (고유)
            user_id    TEXT NOT NULL,
            p256dh     TEXT NOT NULL,           -- 구독 공개키
            auth       TEXT NOT NULL,           -- 구독 auth secret
            created_at REAL NOT NULL
        );
        CREATE INDEX IF NOT EXISTS idx_push_user ON push_subscriptions(user_id);
        CREATE TABLE IF NOT EXISTS goals (
            id                   INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id              TEXT NOT NULL,
            name                 TEXT NOT NULL DEFAULT '목표',
            target_amount        REAL NOT NULL,          -- 목표 금액(KRW)
            target_date          TEXT NOT NULL,          -- 'YYYY-MM-DD'
            monthly_contribution REAL NOT NULL DEFAULT 0, -- 월 납입(KRW)
            expected_return      REAL NOT NULL DEFAULT 0.06, -- 연 기대수익률
            volatility           REAL NOT NULL DEFAULT 0.15, -- 연 변동성
            created_at           REAL NOT NULL
        );
        CREATE INDEX IF NOT EXISTS idx_goals_user ON goals(user_id);
        CREATE TABLE IF NOT EXISTS ai_cache (
            cache_key    TEXT PRIMARY KEY,         -- 'stock_v2:{TICKER}:{name}'
            value_json   TEXT NOT NULL,
            computed_at  REAL NOT NULL,
            source       TEXT NOT NULL DEFAULT 'api'   -- 'api' | 'manual_import' | 'claude_code'
        );
        CREATE INDEX IF NOT EXISTS idx_aicache_ts ON ai_cache(computed_at DESC);
        CREATE TABLE IF NOT EXISTS discovery_scores (
            ticker            TEXT PRIMARY KEY,         -- universe 중복 종목은 1행 (INSERT OR REPLACE)
            market            TEXT NOT NULL,            -- 'US' | 'KR'
            name              TEXT NOT NULL DEFAULT '',
            sector            TEXT NOT NULL DEFAULT '',
            -- raw 지표 (없으면 NULL — 가짜값 절대 금지)
            peg               REAL,
            rel_per           REAL,                     -- 시장 내 상대 PER (median 대비)
            eps_growth        REAL,                     -- YoY %
            rev_growth        REAL,                     -- YoY %
            roe               REAL,
            debt_to_equity    REAL,                     -- KR=NULL (Naver 미제공)
            near_52w_high     REAL,                     -- 현재가/52주고가 (0~1)
            analyst_upside    REAL,                     -- (target_mean-cur)/cur %, KR=NULL
            -- 투자판단용 표시 지표
            current_price     REAL,
            target_price      REAL,                     -- 애널리스트 평균 목표가 (US)
            trailing_pe       REAL,                     -- 후행 PER
            forward_pe        REAL,                     -- 선행(추정) PER
            profit_margin     REAL,                     -- 순이익률 % (US)
            exchange          TEXT NOT NULL DEFAULT '', -- NMS/NYQ/KSC/KOE 등
            quote_type        TEXT NOT NULL DEFAULT '', -- EQUITY/ETF
            expense_ratio     REAL,                     -- ETF 보수율 % (US)
            aum               REAL,                     -- ETF 순자산 (US)
            ret_6m            REAL,                     -- 6개월 수익률 % (ETF)
            psr               REAL,                     -- 주가매출비율 (저점발굴)
            rnd_intensity     REAL,                     -- R&D/매출 (저점발굴)
            runway_years      REAL,                     -- 현금런웨이 연수 (저점발굴)
            -- 축별 백분위 (0~100, 시장 내 정규화). N/A 축은 NULL
            pct_value         REAL,
            pct_growth        REAL,
            pct_quality       REAL,
            pct_momentum      REAL,
            pct_sentiment     REAL,
            -- 종합
            composite_score   REAL NOT NULL DEFAULT 0,  -- 가용 축 재정규화 가중합 (0~100)
            gate_pass         INTEGER NOT NULL DEFAULT 0,
            gate_fail_reason  TEXT NOT NULL DEFAULT '',
            data_completeness INTEGER NOT NULL DEFAULT 0,-- 5축 중 데이터 확보 축 수 (0~5)
            -- 2026-11-04 제3자 검증 수용 3종
            num_analysts      INTEGER,                  -- 목표가를 낸 애널리스트 수 (US). 3 미만이면 목표가 자체를 안 만든다
            pct_sector        REAL,                     -- **같은 섹터 안에서의** 백분위 (시장 내 백분위와 별개)
            risk_flags        TEXT NOT NULL DEFAULT '', -- 쉼표 구분 위험 플래그. 점수에 섞지 않는다
            computed_at       REAL NOT NULL
        );
        CREATE INDEX IF NOT EXISTS idx_discovery_score ON discovery_scores(gate_pass DESC, composite_score DESC);
        CREATE INDEX IF NOT EXISTS idx_discovery_market ON discovery_scores(market, composite_score DESC);
        CREATE TABLE IF NOT EXISTS discovery_history (
            snapshot_date   TEXT NOT NULL,           -- KST 날짜 'YYYY-MM-DD'
            ticker          TEXT NOT NULL,
            market          TEXT NOT NULL,
            sector          TEXT NOT NULL DEFAULT '',
            composite_score REAL NOT NULL DEFAULT 0,
            price           REAL,                     -- 스냅샷 시점 종가. **추적은 이 값이 쌓인 날부터** 가능하다
            gate_pass       INTEGER NOT NULL DEFAULT 0,
            PRIMARY KEY(snapshot_date, ticker)        -- 일자별 랭킹 스냅샷 → 포워드테스트 토대
        );
        CREATE INDEX IF NOT EXISTS idx_dischist_date ON discovery_history(snapshot_date, composite_score DESC);
        -- 투자 나침반 신호 (설계안 A) — 일 1회 분석 갱신에서 '판단이 바뀐 순간'만 남긴다.
        -- 종목 단위(사용자 무관)라 개인정보가 없다. '내 포트폴리오 의미'는 프론트가
        -- 보유·시세와 교차해 비중을 계산하는 방식으로 붙인다.
        -- 왜 신호만 남기나: 매일 쏟아지는 요약을 다 보여주면 그게 곧 정보 과부하다.
        -- '어제 보유 → 오늘 매도'처럼 **바뀐 것**만이 행동을 바꾼다.
        CREATE TABLE IF NOT EXISTS compass_signals (
            ticker      TEXT NOT NULL,
            changed_at  REAL NOT NULL,
            name        TEXT NOT NULL DEFAULT '',
            prev_reco   TEXT NOT NULL DEFAULT '',   -- 직전 추천 ('' = 첫 분석)
            new_reco    TEXT NOT NULL DEFAULT '',
            headline    TEXT NOT NULL DEFAULT '',   -- 근거 1문장 (분석 summary 첫 문장)
            source_url  TEXT NOT NULL DEFAULT '',   -- 출처 없으면 표시하지 않는다는 규율
            PRIMARY KEY(ticker, changed_at)
        );
        CREATE INDEX IF NOT EXISTS idx_compass_time ON compass_signals(changed_at DESC);
        -- 로그인 시도 기록 (무차별 대입 차단). 성공 시 해당 이메일 기록은 지운다.
        -- 사용자 1명짜리 앱이라 '계정 하나 뚫림 = 전 재산 내역 유출'이다.
        CREATE TABLE IF NOT EXISTS login_attempts (
            id   INTEGER PRIMARY KEY AUTOINCREMENT,
            key  TEXT NOT NULL,          -- 'email:foo@bar.com' | 'ip:1.2.3.4'
            ts   REAL NOT NULL
        );
        CREATE INDEX IF NOT EXISTS idx_login_attempts ON login_attempts(key, ts);
        -- 거시 시황 브리핑 (2026-11-05) — 지수·금리·환율·원자재·코인을 하루 2번 읽고
        -- '투자자가 오늘 무엇을 확인해야 하는가'를 쓴다.
        --
        -- 왜 ai_cache 에 넣지 않았나: ai_cache 는 **종목 분석(stock_v2) 전용**이라는
        -- 규약이 있고 회귀 테스트가 그것을 지킨다. 거시 브리핑도 개인정보가 아니라
        -- 넣을 수야 있지만, 그 순간 "공유 캐시 = 종목 분석"이라는 한 줄 규칙이
        -- "종목 분석과 거시"가 된다. 규칙이 늘어나면 다음 사람이 또 늘린다.
        -- 테이블 하나가 더 싸다.
        CREATE TABLE IF NOT EXISTS macro_brief (
            session_key  TEXT PRIMARY KEY,      -- 'YYYY-MM-DD:pre' | 'YYYY-MM-DD:post'
            created_at   REAL NOT NULL,
            payload_json TEXT NOT NULL
        );
        CREATE INDEX IF NOT EXISTS idx_macro_brief_ts ON macro_brief(created_at DESC);
        -- 같은 브리핑을 **내 종목에 비춘 한 줄**. 개인 스코프라 user_id 가 PK 에 들어간다.
        CREATE TABLE IF NOT EXISTS macro_brief_user (
            user_id      TEXT NOT NULL,
            session_key  TEXT NOT NULL,
            created_at   REAL NOT NULL,
            payload_json TEXT NOT NULL,
            PRIMARY KEY(user_id, session_key)
        );
        -- ── API 지출 원장 (2026-11-29) ──────────────────────────────────
        -- 왜 만드나: 카드에 $16.50 이 세 번 찍히는 동안 "어느 기능이 쓴 돈인지"
        -- 서버 어디에도 적혀 있지 않았다. 사용량은 콘솔에만 있고, 콘솔은 모델별로만
        -- 갈라 준다 — 같은 Sonnet 을 쓰는 종목분석과 시황브리핑을 구별하지 못한다.
        -- 범인(매일 도는 Opus 전략 리포트)을 찾는 데 청구서 간격 역산이 필요했다.
        -- 그건 추리지 측정이 아니다. 측정은 호출하는 쪽에서 해야 한다.
        --
        -- 🟥 개인 데이터는 **일부러** 넣지 않는다. 작업 이름과 토큰 수만 적는다.
        --    user_id·티커·금액이 없으므로 이 표는 공유해도 아무것도 새지 않는다.
        --    (CLAUDE.md '개인 데이터 격리' — 새 테이블을 만들 때마다 먼저 따진다)
        CREATE TABLE IF NOT EXISTS ai_spend (
            id            INTEGER PRIMARY KEY AUTOINCREMENT,
            ts            REAL NOT NULL,
            job           TEXT NOT NULL,      -- 'strategy' | 'stock_analysis' | ...
            model         TEXT NOT NULL,
            input_tokens  INTEGER NOT NULL DEFAULT 0,
            output_tokens INTEGER NOT NULL DEFAULT 0,
            cache_read    INTEGER NOT NULL DEFAULT 0,
            cache_write   INTEGER NOT NULL DEFAULT 0,
            web_searches  INTEGER NOT NULL DEFAULT 0,
            cost_usd      REAL    NOT NULL DEFAULT 0
        );
        CREATE INDEX IF NOT EXISTS idx_ai_spend_ts ON ai_spend(ts DESC);
        -- ── 패스키(WebAuthn) 자격증명 (2026-12-03) ──────────────────────
        -- 오너: "2단계 인증 그럼 패스키(지문)로 변경하자"
        -- 저장하는 것은 **공개키**다. 지문·얼굴 데이터는 기기 밖으로 나오지 않고
        -- 서버는 그것을 받지도, 볼 수도 없다 — 생체정보를 보관하는 게 아니다.
        CREATE TABLE IF NOT EXISTS passkeys (
            cred_id      TEXT PRIMARY KEY,   -- base64url credential id
            user_id      TEXT NOT NULL,
            public_key   BLOB NOT NULL,
            sign_count   INTEGER NOT NULL DEFAULT 0,
            name         TEXT NOT NULL DEFAULT '',   -- '내 노트북' 같은 별명
            created_at   REAL NOT NULL,
            last_used_at REAL
        );
        CREATE INDEX IF NOT EXISTS idx_passkeys_user ON passkeys(user_id);
        """)

_init_db()

# 스키마 진화: users 테이블에 컬럼 점진적 추가
def _migrate_schema():
    with _db() as conn:
        cols = {row['name'] for row in conn.execute("PRAGMA table_info(users)").fetchall()}
        if 'nickname' not in cols:
            conn.execute("ALTER TABLE users ADD COLUMN nickname TEXT NOT NULL DEFAULT ''")
        if 'is_admin' not in cols:
            conn.execute("ALTER TABLE users ADD COLUMN is_admin INTEGER NOT NULL DEFAULT 0")
        # 신규: 가입 승인 체계 + AI 사용 권한 + 활동 지표
        added_status = False
        if 'status' not in cols:
            # 'pending' | 'approved' | 'rejected' | 'suspended'
            conn.execute("ALTER TABLE users ADD COLUMN status TEXT NOT NULL DEFAULT 'pending'")
            added_status = True
        if 'ai_enabled' not in cols:
            conn.execute("ALTER TABLE users ADD COLUMN ai_enabled INTEGER NOT NULL DEFAULT 0")
        if 'last_seen_at' not in cols:
            conn.execute("ALTER TABLE users ADD COLUMN last_seen_at REAL NOT NULL DEFAULT 0")
        if 'login_count' not in cols:
            conn.execute("ALTER TABLE users ADD COLUMN login_count INTEGER NOT NULL DEFAULT 0")
        if 'ai_call_count' not in cols:
            conn.execute("ALTER TABLE users ADD COLUMN ai_call_count INTEGER NOT NULL DEFAULT 0")
        if 'approved_at' not in cols:
            conn.execute("ALTER TABLE users ADD COLUMN approved_at REAL NOT NULL DEFAULT 0")
        # 2단계 인증(TOTP). 비밀번호가 통째로 유출돼도 계정이 열리지 않게 하는 마지막 방어선.
        # ⚠️ 복구 코드를 반드시 함께 발급한다 — 오너는 2026-07 GitHub 2FA 분실로 3주간
        #    푸시가 막힌 전례가 있다. 인증 앱을 잃으면 끝나는 설계는 이 프로젝트에선 금물이다.
        if 'totp_secret' not in cols:
            conn.execute("ALTER TABLE users ADD COLUMN totp_secret TEXT NOT NULL DEFAULT ''")
        if 'totp_enabled' not in cols:
            conn.execute("ALTER TABLE users ADD COLUMN totp_enabled INTEGER NOT NULL DEFAULT 0")
        if 'totp_recovery' not in cols:
            # 복구코드 해시 JSON 배열. 1회용 — 쓰면 목록에서 제거된다
            conn.execute("ALTER TABLE users ADD COLUMN totp_recovery TEXT NOT NULL DEFAULT '[]'")
        # watchlist 그룹화 (C1)
        wl_cols = {row['name'] for row in conn.execute("PRAGMA table_info(watchlist)").fetchall()}
        if 'group_name' not in wl_cols:
            conn.execute("ALTER TABLE watchlist ADD COLUMN group_name TEXT NOT NULL DEFAULT '기본'")
        # 발굴: 투자판단용 추가 지표 (현재가·목표가·밸류·거래소·유형)
        ds_cols = {row['name'] for row in conn.execute("PRAGMA table_info(discovery_scores)").fetchall()}
        for col, decl in (('current_price', 'REAL'), ('target_price', 'REAL'),
                          ('trailing_pe', 'REAL'), ('forward_pe', 'REAL'),
                          ('profit_margin', 'REAL'), ('exchange', "TEXT NOT NULL DEFAULT ''"),
                          ('quote_type', "TEXT NOT NULL DEFAULT ''"),
                          ('expense_ratio', 'REAL'), ('aum', 'REAL'), ('ret_6m', 'REAL'),
                          ('psr', 'REAL'), ('rnd_intensity', 'REAL'), ('runway_years', 'REAL'),
                          # 2026-11-04 제3자 검증 수용: 목표가 신뢰도·섹터 내 순위·위험 플래그
                          ('num_analysts', 'INTEGER'), ('pct_sector', 'REAL'),
                          ('risk_flags', "TEXT NOT NULL DEFAULT ''")):
            if ds_cols and col not in ds_cols:
                conn.execute(f"ALTER TABLE discovery_scores ADD COLUMN {col} {decl}")
        # 발굴 추적: 스냅샷 시점 가격. 이게 있어야 "그때 상위였던 종목이 그 뒤 어땠나"를
        # 뒤늦게라도 계산할 수 있다. 없는 날은 계산 대상에서 빠진다(추정하지 않는다).
        dh_cols = {row['name'] for row in conn.execute("PRAGMA table_info(discovery_history)").fetchall()}
        if dh_cols and 'price' not in dh_cols:
            conn.execute("ALTER TABLE discovery_history ADD COLUMN price REAL")
        # 수동 기준가: 외부 시세 미조회 종목(한국 비상장 펀드 등)에 사용자가 직접 입력한 참고가
        pf_cols = {row['name'] for row in conn.execute("PRAGMA table_info(portfolios)").fetchall()}
        if pf_cols and 'manual_price' not in pf_cols:
            conn.execute("ALTER TABLE portfolios ADD COLUMN manual_price REAL NOT NULL DEFAULT 0")
        # 급등락 알림: 기존 notifications 테이블에 변동률 컬럼 추가
        nt_cols = {row['name'] for row in conn.execute("PRAGMA table_info(notifications)").fetchall()}
        if nt_cols and 'change_pct' not in nt_cols:
            conn.execute("ALTER TABLE notifications ADD COLUMN change_pct REAL")
        # 예수금은 스냅샷에 아예 없었다 — 그래서 '자산 추이'가 주식 평가액만 그리면서
        # 포트폴리오 탭의 총자산과 어긋났다(2026-09-14). 과거는 되살릴 수 없으니
        # total_krw(주식만)는 그대로 두고 현금을 별도 칸에 오늘부터 쌓는다.
        # NULL = '그날은 현금을 몰랐다' 이고 0 = '현금이 0이었다' 이다. 둘을 섞지 않는다.
        nw_cols = {row['name'] for row in conn.execute("PRAGMA table_info(net_worth_snapshots)").fetchall()}
        if nw_cols and 'cash_krw' not in nw_cols:
            conn.execute("ALTER TABLE net_worth_snapshots ADD COLUMN cash_krw INTEGER")
        # 매입원가 합계. 예수금 변동이 '입금'인지 '매수'인지 가르는 유일한 단서다 —
        # 100만원어치를 사면 예수금은 100만 줄고 **원가는 100만 는다**(합이 0).
        # 입금이면 예수금만 는다. 평가액으로는 못 가른다(시세가 같이 움직이므로).
        # 과거는 복구할 수 없다. NULL = '그날은 몰랐다'.
        if nw_cols and 'cost_krw' not in nw_cols:
            conn.execute("ALTER TABLE net_worth_snapshots ADD COLUMN cost_krw INTEGER")
        # 자산 타입 분기 — 비상장 펀드는 거래소 시세가 없어 실시간 조회 대상이 아니다.
        # nav = 기준가(1좌당), nav_date = 그 기준가의 기준일. 둘 다 nullable.
        # manual_price 와 역할 분리: manual_price = 상장종목의 사용자 수동 override,
        # nav = 펀드의 기준가(추후 협회/판매사 API로 자동 수신 예정).
        if pf_cols:
            if 'asset_type' not in pf_cols:
                conn.execute("ALTER TABLE portfolios ADD COLUMN asset_type TEXT "
                             "NOT NULL DEFAULT ''")   # ''=미지정(=상장으로 간주)
            if 'nav' not in pf_cols:
                conn.execute("ALTER TABLE portfolios ADD COLUMN nav REAL")
            if 'nav_date' not in pf_cols:
                conn.execute("ALTER TABLE portfolios ADD COLUMN nav_date TEXT")
        # 계좌별 예수금(현금 잔고). 계좌 통화 기준 금액이며, 총자산·현금비중 계산에 쓰인다.
        # 주식 평가액과 섞지 않고 별도 컬럼으로 둔다 — 손익률은 여전히 '주식만' 기준이어야
        # 하기 때문이다(현금은 사거나 판 것이 아니라 수익률 분모가 될 수 없다).
        ac_cols = {row['name'] for row in conn.execute("PRAGMA table_info(accounts)").fetchall()}
        if ac_cols and 'cash' not in ac_cols:
            conn.execute("ALTER TABLE accounts ADD COLUMN cash REAL NOT NULL DEFAULT 0")
        if ac_cols and 'cash_updated_at' not in ac_cols:
            conn.execute("ALTER TABLE accounts ADD COLUMN cash_updated_at REAL NOT NULL DEFAULT 0")

        # 마이그레이션 직후, 기존 사용자(이미 가입된 자)는 자동 approved + ai_enabled (legacy compat)
        if added_status:
            conn.execute(
                "UPDATE users SET status='approved', ai_enabled=1, approved_at=? "
                "WHERE status='pending'", (time(),)
            )

_migrate_schema()

# 기존 사용자의 ACCOUNTS 데이터를 accounts 테이블에 시드 (1회)
def _seed_existing_accounts():
    """legacy ACCOUNTS(['US','KR_RETIRE','KR_PERSONAL','KR_ISA'])를 모든 기존 사용자에게 시드.
    포트폴리오에 이미 존재하는 계좌만 만들어 정리. 빈 사용자는 4개 모두 기본 생성."""
    with _db() as conn:
        # 이미 accounts 시드 완료 flag
        flag = conn.execute("SELECT value FROM settings WHERE key='accounts_seeded'").fetchone()
        if flag:
            return
        users = conn.execute("SELECT user_id FROM users").fetchall()
        labels = {'US': '미국', 'KR_RETIRE': '퇴직', 'KR_PERSONAL': '개별', 'KR_ISA': 'ISA'}
        currencies = {'US': 'USD', 'KR_RETIRE': 'KRW', 'KR_PERSONAL': 'KRW', 'KR_ISA': 'KRW'}
        order = {'US': 0, 'KR_RETIRE': 1, 'KR_PERSONAL': 2, 'KR_ISA': 3}
        for u in users:
            uid = u['user_id']
            for key, label in labels.items():
                try:
                    conn.execute(
                        "INSERT OR IGNORE INTO accounts(user_id, key, label, currency, sort_order) "
                        "VALUES (?,?,?,?,?)",
                        (uid, key, label, currencies[key], order[key])
                    )
                except Exception:
                    pass
        conn.execute("INSERT OR REPLACE INTO settings(key,value) VALUES('accounts_seeded','1')")

_seed_existing_accounts()

_migrate_lock = Lock()

def _migrate_from_json():
    """최초 1회: JSON 파일 → SQLite 마이그레이션"""
    with _migrate_lock:
        with _db() as conn:
            done = conn.execute("SELECT value FROM settings WHERE key='migrated'").fetchone()
            if done:
                return

        # users.json 마이그레이션
        if os.path.exists(USERS_FILE):
            try:
                with open(USERS_FILE, 'r', encoding='utf-8') as f:
                    ud = json.load(f)
                with _db() as conn:
                    for email, u in ud.get("users", {}).items():
                        try:
                            conn.execute(
                                "INSERT OR IGNORE INTO users(user_id,email,name,pw_hash,created_at) VALUES(?,?,?,?,?)",
                                (u["user_id"], email, u.get("name",""), u["password_hash"],
                                 u.get("created_at", datetime.now().isoformat()))
                            )
                        except Exception:
                            pass
                    for token, s in ud.get("sessions", {}).items():
                        if s.get("expires", 0) > time():
                            try:
                                conn.execute(
                                    "INSERT OR IGNORE INTO sessions(token,user_id,expires) VALUES(?,?,?)",
                                    (token, s["user_id"], s["expires"])
                                )
                            except Exception:
                                pass
            except Exception as e:
                print(f"users.json 마이그레이션 오류: {e}")

        # portfolio_data.json 마이그레이션
        if os.path.exists(DATA_FILE):
            try:
                with open(DATA_FILE, 'r', encoding='utf-8') as f:
                    pd_data = json.load(f)

                # Anthropic API 키
                api_key = pd_data.get("settings", {}).get("anthropic_key", "")
                if api_key:
                    with _db() as conn:
                        conn.execute("INSERT OR REPLACE INTO settings(key,value) VALUES('anthropic_key',?)", (api_key,))

                # 사용자별 포트폴리오
                up = pd_data.get("user_portfolios", {})
                if not up:
                    # 구버전: 루트 레벨 portfolios
                    root_p = pd_data.get("portfolios", {})
                    root_w = pd_data.get("watchlist", [])
                    if any(bool(v) for v in root_p.values()) or root_w:
                        up = {"__legacy__": {"portfolios": root_p, "watchlist": root_w}}

                with _db() as conn:
                    for uid, udata in up.items():
                        for acc, holdings in udata.get("portfolios", {}).items():
                            for h in holdings:
                                try:
                                    conn.execute(
                                        "INSERT OR IGNORE INTO portfolios(user_id,account,ticker,name,avg_price,quantity,sector) VALUES(?,?,?,?,?,?,?)",
                                        (uid, acc, h.get("ticker",""), h.get("name",""),
                                         h.get("avg_price",0), h.get("quantity",0), h.get("sector",""))
                                    )
                                except Exception:
                                    pass
                        for w in udata.get("watchlist", []):
                            try:
                                conn.execute(
                                    "INSERT OR IGNORE INTO watchlist(user_id,ticker,name,exchange,qtype) VALUES(?,?,?,?,?)",
                                    (uid, w.get("ticker",""), w.get("name",""),
                                     w.get("exchange",""), w.get("qtype",""))
                                )
                            except Exception:
                                pass
            except Exception as e:
                print(f"portfolio_data.json 마이그레이션 오류: {e}")

        with _db() as conn:
            conn.execute("INSERT OR REPLACE INTO settings(key,value) VALUES('migrated','1')")
        print("✅ JSON → SQLite 마이그레이션 완료")

_migrate_from_json()

# ─── React 정적 파일 서빙 ─────────────────────────────────────────────
_assets_dir = os.path.join(STATIC_DIR, "assets")
if os.path.exists(_assets_dir):
    app.mount("/assets", StaticFiles(directory=_assets_dir), name="assets")

# PWA 아이콘 디렉토리 (/icons)
_icons_dir = os.path.join(STATIC_DIR, "icons")
if os.path.exists(_icons_dir):
    app.mount("/icons", StaticFiles(directory=_icons_dir), name="icons")

# PWA 루트 정적 파일 (manifest, sw, workbox-*.js)
@app.get("/manifest.webmanifest", include_in_schema=False)
def pwa_manifest():
    p = os.path.join(STATIC_DIR, "manifest.webmanifest")
    if not os.path.exists(p):
        raise HTTPException(404, "manifest not found")
    return FileResponse(p, media_type="application/manifest+json")

@app.get("/sw.js", include_in_schema=False)
def pwa_sw():
    p = os.path.join(STATIC_DIR, "sw.js")
    if not os.path.exists(p):
        raise HTTPException(404, "sw.js not found")
    return FileResponse(p, media_type="application/javascript",
                        headers={"Service-Worker-Allowed": "/", "Cache-Control": "no-cache"})

@app.get("/build.json", include_in_schema=False)
def pwa_build_id():
    """지금 서버에 올라가 있는 빌드 식별자.

    설정 탭이 이 값과 자기 번들의 __BUILD_ID__ 를 비교해 '최신인지'를 말한다.
    **절대 캐시하면 안 된다** — 캐시된 build.json 은 "최신입니다"라고 거짓말한다.
    (2026-10-30: 이 라우트가 없어 배포 스모크가 404 로 잡아냈다. /assets·/icons 만
     마운트돼 있고 루트의 파일은 라우트를 따로 둬야 한다.)
    """
    p = os.path.join(STATIC_DIR, "build.json")
    if not os.path.exists(p):
        raise HTTPException(404, "build.json not found")
    return FileResponse(p, media_type="application/json",
                        headers={"Cache-Control": "no-store, max-age=0"})


@app.get("/registerSW.js", include_in_schema=False)
def pwa_register_sw():
    p = os.path.join(STATIC_DIR, "registerSW.js")
    if not os.path.exists(p):
        raise HTTPException(404)
    return FileResponse(p, media_type="application/javascript")

@app.get("/push-sw.js", include_in_schema=False)
def pwa_push_sw():
    # sw.js가 importScripts('push-sw.js')로 로드하는 Web Push 핸들러
    p = os.path.join(STATIC_DIR, "push-sw.js")
    if not os.path.exists(p):
        raise HTTPException(404, "push-sw.js not found")
    return FileResponse(p, media_type="application/javascript",
                        headers={"Service-Worker-Allowed": "/", "Cache-Control": "no-cache"})

# workbox-{hash}.js — sw.js가 같은 디렉토리에서 import 하므로 별도 마운트 필요
# vite-plugin-pwa가 backend/static 루트에 workbox-XXX.js를 출력하므로
# 빌드 시 /assets 디렉토리로 복사하여 sw.js의 import 경로도 같이 수정
# → 더 간단한 방법: 정확한 파일명 매칭 라우트
from fastapi.responses import Response as _FResponse
@app.get("/workbox-{hash}.js", include_in_schema=False)
def pwa_workbox_file(hash: str):
    fname = f"workbox-{hash}.js"
    p = os.path.join(STATIC_DIR, fname)
    if not os.path.exists(p):
        raise HTTPException(404)
    return FileResponse(p, media_type="application/javascript")

# ─── HTTP Session ─────────────────────────────────────────────────────
_session = requests.Session()
_session.headers.update({
    'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 '
                  'Chrome/120.0.0.0 Safari/537.36',
    'Accept': 'application/json',
    'Accept-Language': 'en-US,en;q=0.9',
})

# ─── Constants ────────────────────────────────────────────────────────
ACCOUNTS = ['US', 'KR_RETIRE', 'KR_PERSONAL', 'KR_ISA']
MARKET_TICKERS = [
    ('S&P500','^GSPC'), ('Dow','^DJI'), ('Nasdaq','^IXIC'), ('VIX','^VIX'),
    ('Russell','^RUT'), ('KOSPI','^KS11'), ('BTC','BTC-USD'), ('ETH','ETH-USD'),
    ('Gold','GC=F'), ('Silver','SI=F'), ('USD/KRW','KRW=X'), ('10Y채권','^TNX'),
]
SECTOR_ETFS = {
    '기술':('XLK',30),'헬스케어':('XLV',12),'금융':('XLF',13),
    '통신서비스':('XLC',9),'소비재':('XLY',10),'산업재':('XLI',9),
    '에너지':('XLE',4),'필수소비재':('XLP',6),'유틸리티':('XLU',3),
    '소재':('XLB',3),'부동산':('XLRE',2),
}
US_SECTOR_TOP = {
    '기술':      [('AAPL','Apple'),('NVDA','NVIDIA'),('MSFT','Microsoft'),('AVGO','Broadcom'),
                  ('ORCL','Oracle'),('CRM','Salesforce'),('CSCO','Cisco'),('ACN','Accenture'),
                  ('IBM','IBM'),('ADBE','Adobe')],
    '헬스케어':   [('LLY','Eli Lilly'),('UNH','UnitedHealth'),('JNJ','Johnson & Johnson'),
                  ('ABBV','AbbVie'),('MRK','Merck'),('ABT','Abbott'),
                  ('TMO','Thermo Fisher'),('DHR','Danaher'),('AMGN','Amgen'),('BMY','Bristol Myers')],
    '금융':      [('BRK-B','Berkshire Hath.'),('JPM','JPMorgan Chase'),('V','Visa'),
                  ('MA','Mastercard'),('BAC','Bank of America'),('GS','Goldman Sachs'),
                  ('MS','Morgan Stanley'),('WFC','Wells Fargo'),('SPGI','S&P Global'),('AXP','AmEx')],
    '통신서비스': [('META','Meta'),('GOOGL','Alphabet A'),('GOOG','Alphabet C'),
                  ('NFLX','Netflix'),('DIS','Disney'),('CMCSA','Comcast'),
                  ('T','AT&T'),('VZ','Verizon'),('TMUS','T-Mobile'),('CHTR','Charter Comm.')],
    '소비재':    [('AMZN','Amazon'),('TSLA','Tesla'),('HD','Home Depot'),
                  ('MCD','McDonald\'s'),('NKE','Nike'),('LOW','Lowe\'s'),
                  ('SBUX','Starbucks'),('BKNG','Booking'),('TJX','TJX Cos.'),('CMG','Chipotle')],
    '산업재':    [('GE','GE Aerospace'),('RTX','RTX Corp'),('HON','Honeywell'),
                  ('CAT','Caterpillar'),('UPS','UPS'),('BA','Boeing'),
                  ('LMT','Lockheed'),('DE','Deere'),('UNP','Union Pacific'),('MMM','3M')],
    '에너지':    [('XOM','ExxonMobil'),('CVX','Chevron'),('COP','ConocoPhillips'),
                  ('SLB','SLB'),('EOG','EOG Resources'),('MPC','Marathon Petro.'),
                  ('PSX','Phillips 66'),('FANG','Diamondback'),('VLO','Valero'),('OXY','Occidental')],
    '필수소비재': [('WMT','Walmart'),('PG','Procter & Gamble'),('COST','Costco'),
                  ('KO','Coca-Cola'),('PEP','PepsiCo'),('PM','Philip Morris'),
                  ('MO','Altria'),('CL','Colgate'),('MDLZ','Mondelez'),('GIS','General Mills')],
    '유틸리티':  [('NEE','NextEra Energy'),('SO','Southern Co.'),('DUK','Duke Energy'),
                  ('AEP','AEP'),('SRE','Sempra'),('D','Dominion'),
                  ('EXC','Exelon'),('XEL','Xcel Energy'),('ES','Eversource'),('ED','Con Edison')],
    '소재':      [('LIN','Linde'),('APD','Air Products'),('SHW','Sherwin-Williams'),
                  ('ECL','Ecolab'),('NEM','Newmont'),('FCX','Freeport'),
                  ('NUE','Nucor'),('VMC','Vulcan Materials'),('MLM','Martin Marietta'),('ALB','Albemarle')],
    '부동산':    [('PLD','Prologis'),('AMT','American Tower'),('EQIX','Equinix'),
                  ('WELL','Welltower'),('SPG','Simon Property'),('PSA','Public Storage'),
                  ('DLR','Digital Realty'),('O','Realty Income'),('AVB','AvalonBay'),('EQR','Equity Res.')],
}
KR_SECTOR_TOP = {
    'IT·반도체': [('005930','삼성전자'),('000660','SK하이닉스'),('035420','NAVER'),
                  ('035720','카카오'),('066570','LG전자'),('042700','한미반도체'),
                  ('009150','삼성전기'),('034220','LG디스플레이'),('000990','DB하이텍'),('240810','원익IPS')],
    '2차전지':   [('373220','LG에너지솔루션'),('247540','에코프로비엠'),('086520','에코프로'),
                  ('006400','삼성SDI'),('051910','LG화학'),('003670','포스코퓨처엠'),
                  ('357780','솔브레인'),('278280','천보'),('452400','포스코DX'),('298040','효성첨단소재')],
    '금융·은행':  [('105560','KB금융'),('055550','신한지주'),('086790','하나금융지주'),
                  ('316140','우리금융지주'),('024110','기업은행'),('175330','JB금융지주'),
                  ('138040','메리츠금융지주'),('000810','삼성화재'),('005830','DB손해보험'),('001450','현대해상')],
    '자동차':    [('005380','현대차'),('000270','기아'),('012330','현대모비스'),
                  ('204320','HL만도'),('011210','현대위아'),('064960','S&T모티브'),
                  ('108670','LG이노텍'),('161390','한국타이어앤테크놀로지'),('005850','에스엘'),('002960','쌍용C&E')],
    '헬스케어':   [('207940','삼성바이오로직스'),('068270','셀트리온'),('128940','한미약품'),
                  ('000100','유한양행'),('069620','대웅제약'),('185750','종근당'),
                  ('326030','SK바이오사이언스'),('141080','레고켐바이오'),('237690','에스티팜'),('000520','삼일제약')],
    '방산·우주':  [('012450','한화에어로스페이스'),('047810','한국항공우주'),('000880','한화'),
                  ('272210','한화시스템'),('064350','현대로템'),('079550','LIG넥스원')],
    # 조선·중공업: 본질이 상선·LNGC 위주 시클리컬 → '방산·우주' 멀티플 오적용 방지(섹터중립 밸류 정합).
    # (군함 매출 일부 있으나 상업 조선이 본질. HD한국조선해양은 조선 지주사.)
    '조선·중공업':[('009540','HD한국조선해양'),('329180','HD현대중공업'),
                  ('042660','한화오션'),('010140','삼성중공업')],
    '화학·에너지':[('051910','LG화학'),('003670','포스코퓨처엠'),('010950','S-Oil'),
                  ('096770','SK이노베이션'),('011170','롯데케미칼'),('005490','POSCO홀딩스'),
                  ('004020','현대제철'),('078930','GS'),('267250','HD현대'),('011790','SKC')],
    '통신':      [('017670','SK텔레콤'),('030200','KT'),('032640','LG유플러스'),
                  ('033780','KT&G'),('021240','코웨이'),('036570','엔씨소프트'),
                  ('293490','카카오게임즈'),('112040','위메이드'),('263750','펄어비스'),('251270','넷마블')],
    '건설':      [('000720','현대건설'),('047040','대우건설'),('006360','GS건설'),
                  ('375500','DL이앤씨'),('034020','두산에너빌리티'),('028050','삼성엔지니어링'),
                  ('012630','HDC'),('000120','CJ대한통운'),('097230','한진'),('047050','포스코인터내셔널')],
    '철강·소재':  [('005490','POSCO홀딩스'),('004020','현대제철'),('010130','고려아연'),
                  ('001230','동국제강'),('010060','OCI'),('002380','KCC'),
                  ('011790','SKC'),('298040','효성첨단소재'),('009150','삼성전기'),('000590','CS홀딩스')],
    '유통·소비':  [('004170','신세계'),('069960','현대백화점'),('023530','롯데쇼핑'),
                  ('282330','BGF리테일'),('007070','GS리테일'),('035760','CJ ENM'),
                  ('271560','오리온'),('000080','하이트진로'),('004990','롯데지주'),('033780','KT&G')],
}
KOSPI_SECTOR_ETFS = {
    'IT·반도체':('091160.KS',25),'2차전지':('305720.KS',15),
    '금융·은행':('091220.KS',12),'자동차':('091180.KS',10),
    '화학·에너지':('117460.KS',8),'헬스케어':('143860.KS',7),
    '방산·우주':('310080.KS',6),
    '건설':('117700.KS',5),'철강·소재':('102960.KS',4),'유통·소비':('091170.KS',3),
    # '통신':('098560.KS',5) — 2026-10-11 제거. 상장폐지된 코드다(네이버 실시간 API 가
    # datas:[] 를 준다). 죽은 줄 모르고 남아 있던 탓에 섹터 조회가 매번 이 하나 때문에
    # 폴백 경로로 떨어져 4.4초를 더 썼다. 대체 ETF 는 오너가 고를 일이라 비워 둔다 —
    # 코드를 추측해 넣으면 틀린 섹터 등락을 화면에 띄우게 된다.
}
# 섹터 분류 정본은 backend/sectors.py 한 곳이다 — 라벨·대분류·ETF 표가 모두 거기 있다.
# 여기서 다시 적지 않는 이유: 표가 두 벌이 되는 순간 반드시 어긋난다(2026-10-10 실제 발생).
from sectors import (KR_ETF_SECTOR, US_ETF_SECTOR, SECTOR_GROUPS,
                     LABEL_TO_GROUP, LEGACY_ALIASES, USD_EXPOSED_KR_ETF,
                     sector_group, labels_by_group, unknown_labels, currency_of)
from indicators import attach_indicators, INDICATOR_BASIS
from midterm import (midterm_regime, portfolio_regime, MIDTERM_BASIS,
                     change_trigger, flip_requirement)

# ─── TTL Cache ────────────────────────────────────────────────────────
_cache: Dict[str, Any] = {}
_cache_ts: Dict[str, float] = {}
_cache_ttl: Dict[str, int] = {}
_lock = Lock()

# TTL 은 '신선한가'만 판단할 뿐 항목을 지우지 않는다. 2026-09-23 실측: 8일 가동에
# 앱이 1.4GB(RSS 445MB + 스왑 985MB)를 잡아 1GB VM 의 스왑을 가득 채웠다.
# 키에 종목·인자가 들어가므로 종목 수만큼 무한히 는다. 그래서 상한을 둔다.
# 상한은 넉넉하게 — 좁히면 적중률이 떨어져 외부 호출이 오히려 는다(§워커 증설 금지와 같은 이유).
_CACHE_MAX_ITEMS = 1200
_CACHE_SWEEP_EVERY = 100          # 삽입 N 회마다 만료분 청소 (매번 훑으면 삽입이 O(n))
_cache_inserts = 0


def _sweep_ttl_cache_locked():
    """만료된 항목을 버리고, 그래도 상한을 넘으면 오래된 순으로 버린다. _lock 안에서 호출."""
    now = time()
    for k in [k for k, ts in _cache_ts.items()
              if now - ts >= _cache_ttl.get(k, 0)]:
        _cache.pop(k, None); _cache_ts.pop(k, None); _cache_ttl.pop(k, None)
    over = len(_cache) - _CACHE_MAX_ITEMS
    if over > 0:
        for k, _ in sorted(_cache_ts.items(), key=lambda kv: kv[1])[:over]:
            _cache.pop(k, None); _cache_ts.pop(k, None); _cache_ttl.pop(k, None)


def ttl_cache(ttl: int):
    def dec(fn):
        @wraps(fn)
        def wrapper(*args, **kwargs):
            key = f"{fn.__name__}:{args}:{sorted(kwargs.items())}"
            with _lock:
                if key in _cache and time() - _cache_ts[key] < ttl:
                    return _cache[key]
            result = fn(*args, **kwargs)
            with _lock:
                global _cache_inserts
                _cache[key] = result
                _cache_ts[key] = time()
                _cache_ttl[key] = ttl
                _cache_inserts += 1
                if _cache_inserts % _CACHE_SWEEP_EVERY == 0 or len(_cache) > _CACHE_MAX_ITEMS:
                    _sweep_ttl_cache_locked()
            return result
        return wrapper
    return dec


def _trim_ts_dict(store: dict, max_items: int, ts_of=lambda v: v[0]):
    """value 안에 타임스탬프를 갖는 캐시(_earnings_cache 등)를 오래된 순으로 잘라낸다.
    호출부가 이미 락을 잡고 있지 않은 캐시들이라 각자의 삽입 지점에서만 부른다."""
    if len(store) <= max_items:
        return
    for k, _ in sorted(store.items(), key=lambda kv: ts_of(kv[1]))[:len(store) - max_items]:
        store.pop(k, None)

# ─── AI 분석 24h 캐시 (in-memory + SQLite persist) ─────────────────────
# 서버 재시작 시에도 캐시 보존 + 외부 도구(Claude Code/채팅)로 만든 분석을
# import endpoint로 inject 가능. in-memory는 빠른 read, DB는 영속성.
_ai_cache: Dict[str, Any]      = {}
_ai_cache_ts: Dict[str, float] = {}
_AI_TTL = 86400  # 24시간
_AI_CACHE_MAX_ITEMS = 500   # DB 가 정본이므로 메모리는 잘라도 된다(2026-09-23 메모리 상한)

# ai_cache 는 **모든 사용자가 공유**하는 캐시다(stock_v2 = 종목 분석, 개인정보 아님).
# 여기에 개인 스코프 결과(전략 리포트·포트폴리오 분석)를 넣으면 안 된다.
#
# 2026-08-26 사고: 오너의 전략 리포트 전문(총자산·계좌별 금액 포함)이 이 테이블에
# 7행 저장돼 있었다. 조회는 정확한 키를 요구해 당장 새지는 않았지만,
# 같은 파일에 이미 `stock_v2:{TICKER}:%` 로 **접두 검색**하는 함수가 있다.
# 누군가 접두 검색을 하나만 더 추가하면 그 순간 남의 재무 리포트가 나간다.
# → 개인 스코프 키는 이 테이블에 저장도 조회도 되지 않도록 원천 차단한다.
_PRIVATE_CACHE_PREFIXES = ('strategy:', 'portfolio_analyze:', 'metrics:')


def _is_private_cache_key(key: str) -> bool:
    k = str(key or '')
    return any(k.startswith(p) for p in _PRIVATE_CACHE_PREFIXES)


def _get_ai_cache(key: str):
    if _is_private_cache_key(key):
        # 개인 결과는 사용자별 테이블(strategy_cache 등)에서만 읽는다.
        return None
    now = time()
    # 1) in-memory hit
    with _lock:
        if key in _ai_cache and now - _ai_cache_ts[key] < _AI_TTL:
            return _ai_cache[key]
    # 2) DB fallback — 서버 재시작 후 첫 조회
    try:
        with _db() as conn:
            row = conn.execute(
                "SELECT value_json, computed_at FROM ai_cache WHERE cache_key=?",
                (key,)
            ).fetchone()
        if row and now - float(row['computed_at']) < _AI_TTL:
            value = json.loads(row['value_json'])
            with _lock:
                _ai_cache[key]    = value
                _ai_cache_ts[key] = float(row['computed_at'])
            return value
    except Exception:
        pass
    return None

def _get_stock_cache_by_ticker(ticker: str):
    """종목 분석(stock_v2) 조회 — 이름 변형으로 캐시 키가 갈려도, 그리고 24h TTL과 무관하게
    stock_v2:{TICKER}:* 중 '가장 최근' 분석을 반환한다.
    (자동 만료하지 않음 — 사용자가 분석 날짜를 보고 직접 갱신 여부를 판단.)
    반환: (value, computed_at) | (None, 0.0)"""
    prefix = f"stock_v2:{ticker.upper()}:"
    # 접두 검색은 stock_v2(공유 가능한 종목 분석)에만 허용한다.
    # 이 함수가 다른 접두까지 뒤지도록 확장되면 개인 데이터가 새어나간다.
    assert prefix.startswith('stock_v2:'), '접두 검색은 stock_v2 전용'
    best_val, best_ts = None, -1.0
    # 1) 메모리 (최신 ts) — TTL 무시
    with _lock:
        for k, ts in list(_ai_cache_ts.items()):
            if k.startswith(prefix) and ts > best_ts:
                best_val, best_ts = _ai_cache.get(k), ts
    # 2) DB가 더 최신일 수 있으니 확인 (서버 재시작 후 등)
    try:
        with _db() as conn:
            row = conn.execute(
                "SELECT value_json, computed_at FROM ai_cache "
                "WHERE cache_key LIKE ? ORDER BY computed_at DESC LIMIT 1",
                (prefix + '%',)
            ).fetchone()
        if row and float(row['computed_at']) > best_ts:
            best_val = json.loads(row['value_json'])
            best_ts  = float(row['computed_at'])
    except Exception:
        pass
    if best_val is None:
        return None, 0.0
    return best_val, best_ts

def _set_ai_cache(key: str, value, source: str = 'api'):
    if _is_private_cache_key(key):
        # 공유 캐시에 개인 재무 데이터를 남기지 않는다(2026-08-26 사고 재발 방지).
        return
    now = time()
    with _lock:
        _ai_cache[key]    = value
        _ai_cache_ts[key] = now
        # 메모리는 DB(ai_cache 테이블)의 앞단 캐시일 뿐이라 잘라내도 데이터는 남는다.
        # 값이 분석 전문(JSON 수 KB~수십 KB)이라 항목 수가 곧 메모리다.
        if len(_ai_cache) > _AI_CACHE_MAX_ITEMS:
            for k, _ in sorted(_ai_cache_ts.items(),
                               key=lambda kv: kv[1])[:len(_ai_cache) - _AI_CACHE_MAX_ITEMS]:
                _ai_cache.pop(k, None); _ai_cache_ts.pop(k, None)
    # DB persist (best-effort)
    try:
        with _db() as conn:
            conn.execute(
                "INSERT OR REPLACE INTO ai_cache (cache_key, value_json, computed_at, source) "
                "VALUES (?,?,?,?)",
                (key, json.dumps(value, ensure_ascii=False), now, source)
            )
    except Exception:
        pass

# ─── Helpers ──────────────────────────────────────────────────────────
# KRX 단축코드: 6자리. 전통적으로 숫자 6자리(005930)지만, 최근 상장 종목은
# 영숫자 혼합(예: 0131V0 = 1Q 미국우주항공테크)도 쓴다.
# '첫 글자가 숫자'를 판별자로 삼는다 — 미국 티커는 숫자로 시작하지 않는다.
KR_TICKER_RE = re.compile(r'^A?\d[0-9A-Z]{5}$')


def is_kr(ticker: str) -> bool:
    # A005930, 005930, 0131V0 모두 한국 종목 (KRX A접두사·영숫자 코드 포함)
    return bool(KR_TICKER_RE.match(str(ticker).upper()))

def kr_code(ticker: str) -> str:
    """Naver/yfinance 호출 시 A접두사 제거"""
    t = str(ticker)
    return t[1:] if re.match(r'^A\d[0-9A-Z]{5}$', t.upper()) else t


# ─── 자산 타입 ────────────────────────────────────────────────────
# LISTED_STOCK / LISTED_ETF : 거래소 상장 → 실시간 시세 파이프라인 대상
# UNLISTED_FUND             : 비상장 공모펀드 → 시세 조회 제외, nav(기준가)로 평가
ASSET_LISTED_STOCK = 'LISTED_STOCK'
ASSET_LISTED_ETF   = 'LISTED_ETF'
ASSET_UNLISTED_FUND = 'UNLISTED_FUND'
ASSET_CRYPTO        = 'CRYPTO'
ASSET_TYPES = (ASSET_LISTED_STOCK, ASSET_LISTED_ETF, ASSET_UNLISTED_FUND, ASSET_CRYPTO)

# ─── 암호화폐 ──────────────────────────────────────────────────────
# 야후 표기는 'BTC-USD' 형태. 'BTC' 만 저장하면 검증은 통과하지만 시세가 안 나와
# 조용히 무시세 보유가 된다(447180 사고와 같은 유형) → 저장 시 정규화한다.
#
# ⚠️ 원화쌍('BTC-KRW')도 야후가 주지만 채택하지 않는다. 그 티커가 KRW 표시임을
# 앱 전체(환율 곱하는 자리 전부)에 알려야 하는데, is_kr 은 '한국 상장 종목'
# (→ Naver 스크래핑 경로) 판정도 겸하고 있어 두 의미를 섞으면 위험하다.
# 실측(2026-08-02) 두 방식 차이는 0.06% 로, 그 위험을 감수할 이득이 없다.
CRYPTO_SYMBOLS = {
    'BTC': '비트코인', 'ETH': '이더리움', 'XRP': '리플', 'SOL': '솔라나',
    'ADA': '에이다', 'DOGE': '도지코인', 'AVAX': '아발란체', 'LINK': '체인링크',
    'DOT': '폴카닷', 'MATIC': '폴리곤', 'TRX': '트론', 'BCH': '비트코인캐시',
    'LTC': '라이트코인', 'ATOM': '코스모스', 'UNI': '유니스왑', 'ETC': '이더리움클래식',
}


def normalize_crypto(ticker: str) -> str:
    """'BTC' / 'btc-usd' → 'BTC-USD'. 암호화폐가 아니면 원본 그대로(대문자화만)."""
    t = str(ticker or '').strip().upper()
    if t in CRYPTO_SYMBOLS:
        return f'{t}-USD'
    if t.endswith('-USD') and t[:-4] in CRYPTO_SYMBOLS:
        return t
    return t


def is_crypto(ticker: str) -> bool:
    t = str(ticker or '').upper()
    base = t[:-4] if t.endswith('-USD') else t
    return base in CRYPTO_SYMBOLS


def crypto_name(ticker: str) -> str:
    t = str(ticker or '').upper()
    base = t[:-4] if t.endswith('-USD') else t
    return CRYPTO_SYMBOLS.get(base, '')


def is_unlisted(asset_type: str) -> bool:
    """시세 조회에서 제외해야 하는가. 빈 값은 '미지정'이며 상장으로 간주한다
    (기존 데이터 호환 — 마이그레이션 시 기본값 '')."""
    return str(asset_type or '').upper() == ASSET_UNLISTED_FUND


# ─── 종목코드 검증 (마스터 대조) ────────────────────────────────────
# 왜 필요한가: 447180·470000 처럼 '존재하지 않는 코드'가 저장돼 있어도 앱은
# 조용히 시세만 비워 보여줬다. 사용자는 몇 달간 그게 오류인지 몰랐다.
# → 저장 시점에 실재 여부를 확인하고, 없는 코드는 저장 자체를 거부한다.
#
# 마스터 소스는 네이버 모바일 API 를 쓴다. KRX(data.krx.co.kr)는 JSON 파싱이
# 불안정했고(2026-08-02 확인), 네이버는 실재=200+종목명 / 부재=409 로 명확히 갈린다.
_TICKER_MASTER: dict = {}          # 정규화코드 -> (검증시각, {name, type, exch} | None)
TICKER_MASTER_TTL = 86400          # 기본 24시간. settings 로 조정 가능


def _master_ttl() -> int:
    try:
        with _db() as conn:
            row = conn.execute(
                "SELECT value FROM settings WHERE key='ticker_master_ttl'").fetchone()
        return int(row['value']) if row and row['value'] else TICKER_MASTER_TTL
    except Exception:
        return TICKER_MASTER_TTL


def lookup_kr_master(ticker: str) -> dict | None:
    """KR 종목 마스터 조회. 실재하면 dict, 없으면 None. TTL 캐시.

    A접두 유무는 kr_code() 로 정규화하므로 'A447770' 과 '447770' 이 같은 키를 쓴다.
    """
    code = kr_code(str(ticker).strip())
    now = time()
    hit = _TICKER_MASTER.get(code)
    if hit and now - hit[0] < _master_ttl():
        return hit[1]
    info = None
    try:
        r = _session.get(f'https://m.stock.naver.com/api/stock/{code}/basic',
                         headers={'User-Agent': 'Mozilla/5.0'}, timeout=6)
        if r.status_code == 200:
            j = r.json()
            if j.get('stockName'):
                info = {'name': j.get('stockName'),
                        'type': j.get('stockEndType') or '',
                        'exchange': (j.get('stockExchangeType') or {}).get('code') or ''}
    except Exception:
        # 네트워크 실패는 '없음'이 아니다 → 캐시하지 않고 None 반환(검증은 통과시킨다)
        return None
    _TICKER_MASTER[code] = (now, info)
    return info


_FOREIGN_EXISTS: dict = {}      # 티커 -> (검증시각, True/False)


def _foreign_ticker_exists(ticker: str):
    """해외 티커에 실제 시세가 있는가. True/False, 네트워크 실패 시 None(판단 보류).

    TTL 캐시 — 같은 티커를 반복 저장해도 야후를 매번 두드리지 않는다.
    """
    t = str(ticker).upper()
    now = time()
    hit = _FOREIGN_EXISTS.get(t)
    if hit and now - hit[0] < _master_ttl():
        return hit[1]
    try:
        res = _yf_chart(t, '5d', '1d')
        exists = bool(res and (res.get('indicators', {}) or {}).get('quote'))
    except Exception:
        return None                     # 네트워크 실패는 '없음'이 아니다
    _FOREIGN_EXISTS[t] = (now, exists)
    return exists


def validate_ticker(ticker: str, asset_type: str = '') -> tuple[bool, str]:
    """(통과여부, 사유). 저장 전 호출.

    - 비상장 펀드(UNLISTED_FUND)는 거래소 마스터에 없는 게 정상 → 검증 면제.
      면제하지 않으면 404610 같은 정상 보유를 등록할 수 없게 된다.
    - 미국 종목은 이 마스터의 대상이 아니므로 형식만 본다.
    - 네트워크 실패 시에는 통과시킨다(가용성 우선 — 조회 불가를 '없는 코드'로
      단정해 사용자의 정상 등록을 막으면 안 된다).
    """
    t = str(ticker or '').strip().upper()
    if not t:
        return False, '종목코드가 비어 있습니다'
    if is_unlisted(asset_type):
        return True, '비상장 펀드 — 거래소 마스터 대조 면제'
    if not is_kr(t):
        # 숫자로 시작하는데 KR 형식이 아니면 '잘못 입력한 한국 코드'다.
        # 해외 티커로 흘려보내면 검증을 그냥 통과해 버린다(예: '0131V' 5자리).
        if t[0].isdigit() or (t.startswith('A') and len(t) > 1 and t[1].isdigit()):
            return False, f'한국 종목코드 형식이 아닙니다(A접두 제외 6자리): {t}'
        if not re.match(r'^[A-Z0-9.\-]{1,12}$', t):
            return False, f'올바르지 않은 티커 형식입니다: {t}'
        # 형식만 보고 통과시키면 'BTC'(→ BTC-USD 여야 함)나 오타 티커가
        # 조용히 무시세 보유로 남는다(447180 사고와 같은 유형).
        # 야후에 실제로 시세가 있는지 1회 확인하고 캐시한다.
        ok_live = _foreign_ticker_exists(t)
        if ok_live is False:
            hint = ''
            if is_crypto(t) and not t.endswith('-USD'):
                hint = f" 암호화폐는 '{t}-USD' 형식으로 입력하세요."
            return False, f'시세를 조회할 수 없는 티커입니다: {t}.{hint}'
        return True, '해외 종목 — 시세 확인됨' if ok_live else '해외 종목 — 확인 보류(통과)'
    if not is_kr(t):
        return False, f'한국 종목코드 형식이 아닙니다(6자리): {t}'
    info = lookup_kr_master(t)
    if info is None:
        code = kr_code(t)
        cached = _TICKER_MASTER.get(code)
        if cached and cached[1] is None:
            return False, (f'존재하지 않는 종목코드입니다: {t}. '
                           f'단축코드를 확인하거나, 비상장 펀드라면 자산 타입을 '
                           f'"비상장 펀드"로 지정하세요.')
        return True, '마스터 조회 불가 — 검증 보류(통과)'
    return True, f"확인됨: {info['name']}"

def has_korean(text: str) -> bool:
    return any('\uAC00' <= c <= '\uD7A3' or '\u3131' <= c <= '\u318E' for c in text)

def _nan(v) -> bool:
    try:
        if v is None: return True
        f = float(v)
        return math.isnan(f) or math.isinf(f)
    except Exception:
        return True

def _f(v, d=4):
    return None if _nan(v) else round(float(v), d)

def get_eff_sector(s: dict) -> str:
    sec = s.get('sector', '')
    if sec and str(sec) not in ('N/A', 'nan', 'None', ''):
        return str(sec)
    tkr = str(s.get('ticker', '')).upper()
    return US_ETF_SECTOR.get(tkr) or KR_ETF_SECTOR.get(tkr) or ''

# ─── Yahoo Finance v8 API ─────────────────────────────────────────────
def _yf_chart(ticker: str, range_: str = '1y', interval: str = '1d',
              prepost: bool = False) -> dict | None:
    """Yahoo Finance v8 chart — 직접 호출, 429 없음.

    prepost=True 면 프리마켓·애프터마켓 체결까지 포함한다(분봉에서만 의미 있음).
    """
    url = (f'https://query1.finance.yahoo.com/v8/finance/chart/{ticker}'
           f'?interval={interval}&range={range_}'
           + ('&includePrePost=true' if prepost else ''))
    try:
        r = _session.get(url, timeout=12)
        if r.status_code != 200:
            return None
        data = r.json()
        res = data.get('chart', {}).get('result')
        return res[0] if res else None
    except Exception:
        return None

def _yf_search(query: str, count: int = 8) -> list:
    url = (f'https://query1.finance.yahoo.com/v1/finance/search'
           f'?q={urllib.parse.quote(query)}&quotesCount={count}&newsCount=0&enableFuzzyQuery=false')
    try:
        r = _session.get(url, timeout=8)
        if r.status_code != 200:
            return []
        data = r.json()
        results = []
        for q in data.get('quotes', []):
            qt = q.get('quoteType', '')
            if qt in ('EQUITY', 'ETF', 'CRYPTOCURRENCY', 'FUTURE', 'CURRENCY', 'INDEX'):
                results.append({
                    'symbol':    q.get('symbol', ''),
                    'shortname': q.get('shortname') or q.get('longname', ''),
                    'exchange':  q.get('exchange', ''),
                    'quoteType': qt,
                })
        return results
    except Exception:
        return []

def _chart_to_price(res: dict) -> dict | None:
    """v8 결과 → 일간 가격 요약.

    중요: range=1mo 호출 시 chartPreviousClose는 '1개월 전' 종가이므로 일간 변동률 계산에
    사용하면 안 됨. 일간 변동률은 closes[-2] (직전 거래일 종가)와 비교해야 정확.
    """
    try:
        meta   = res.get('meta', {})
        closes = res.get('indicators', {}).get('quote', [{}])[0].get('close', [])
        closes = [c for c in closes if c is not None]
        if not closes:
            return None
        cur  = closes[-1]
        # 일간 변동률: 직전 거래일 종가(closes[-2]) 우선. 데이터 부족 시 regularMarketPreviousClose.
        if len(closes) >= 2:
            prev = float(closes[-2])
        else:
            prev_meta = meta.get('regularMarketPreviousClose') or meta.get('previousClose')
            prev = float(prev_meta) if prev_meta else cur
        chg  = cur - prev
        pct  = (chg / prev * 100) if prev != 0 else 0.0
        return {
            'current_price': round(cur, 4),
            'change':        round(chg, 4),
            'change_pct':    round(pct, 4),
            'spark':         [round(float(c), 4) for c in closes[-30:]],
        }
    except Exception:
        return None

def _chart_to_full(ticker: str, res: dict) -> dict | None:
    """v8 결과 → 전체 차트 데이터"""
    try:
        import pandas as pd, numpy as np
        meta   = res['meta']
        q0     = res['indicators']['quote'][0]
        ts     = res.get('timestamp', [])
        closes = q0.get('close', [])
        opens  = q0.get('open', [])
        highs  = q0.get('high', [])
        lows   = q0.get('low', [])
        vols   = q0.get('volume', [])

        if not ts or not closes:
            return None

        df = pd.DataFrame({
            'close': closes, 'open': opens, 'high': highs,
            'low': lows, 'volume': vols,
        }, index=pd.to_datetime(ts, unit='s'))
        df = df.dropna(subset=['close'])

        # 이동평균·RSI 는 backend/indicators.py 정본이 계산한다.
        # 2026-11-02 이전에는 여기와 _kr_history 에 **같은 식이 복붙**돼 있었고,
        # RSI 가 단순이동평균 버전이라 증권사 앱·트레이딩뷰와 값이 달랐다.
        hist_data = []
        for idx, row in df.iterrows():
            hist_data.append({
                'date':   str(idx)[:10],
                'open':   _f(row['open']),
                'high':   _f(row['high']),
                'low':    _f(row['low']),
                'close':  _f(row['close']),
                'volume': int(row['volume']) if not _nan(row['volume']) else None,
            })
        attach_indicators(hist_data)

        cur  = _f(df['close'].iloc[-1])
        prev = _f(df['close'].iloc[-2]) if len(df) > 1 else cur
        chg  = round(cur - prev, 4) if cur and prev else 0
        pct  = round(chg / prev * 100, 4) if prev else 0

        return {
            'ticker':        ticker.upper(),
            'short_name':    meta.get('shortName') or meta.get('symbol', ticker),
            'current_price': cur,
            'change':        chg,
            'change_pct':    pct,
            'week_52_high':  _f(df['high'].max()),
            'week_52_low':   _f(df['low'].min()),
            'prev_close':    _f(meta.get('chartPreviousClose') or prev),
            'volume':        int(meta.get('regularMarketVolume') or 0),
            'market_cap':    0,
            'pe_ratio':      0.0,
            'sector':        'N/A',
            'target_mean':   None,
            'target_high':   None,
            'target_low':    None,
            'recommendation': 'N/A',
            'num_analysts':  0,
            'hist':          hist_data,
        }
    except Exception as e:
        return None

# ─── Portfolio CRUD (SQLite) ──────────────────────────────────────────
def _load_user_portfolio(user_id: str) -> dict:
    with _db() as conn:
        rows = conn.execute(
            "SELECT account,ticker,name,avg_price,quantity,sector,manual_price,"
            "       asset_type,nav,nav_date FROM portfolios WHERE user_id=?",
            (user_id,)
        ).fetchall()
        wl = conn.execute(
            "SELECT ticker,name,exchange,qtype FROM watchlist WHERE user_id=?",
            (user_id,)
        ).fetchall()
    portfolios = {k: [] for k in ACCOUNTS}
    for r in rows:
        acc = r['account']
        if acc in portfolios:
            portfolios[acc].append({
                'ticker': r['ticker'], 'name': r['name'],
                'avg_price': r['avg_price'], 'quantity': r['quantity'],
                'sector': r['sector'],
                'manual_price': (r['manual_price'] if 'manual_price' in r.keys() else 0) or 0,
                'asset_type': r['asset_type'] or '',
                'nav': r['nav'],            # 비상장 펀드 기준가(1좌당). None = 미수신
                'nav_date': r['nav_date'],  # 그 기준가의 기준일 'YYYY-MM-DD'
            })
    watchlist = [{'ticker': w['ticker'], 'name': w['name'],
                  'exchange': w['exchange'], 'qtype': w['qtype']} for w in wl]
    return {'portfolios': portfolios, 'watchlist': watchlist}

def _save_user_portfolio(user_id: str, user_data: dict):
    """포트폴리오 전체 저장 (PUT /portfolio 용)"""
    with _db() as conn:
        conn.execute("DELETE FROM portfolios WHERE user_id=?", (user_id,))
        conn.execute("DELETE FROM watchlist WHERE user_id=?", (user_id,))
        for acc, holdings in user_data.get('portfolios', {}).items():
            for h in holdings:
                conn.execute(
                    "INSERT INTO portfolios(user_id,account,ticker,name,avg_price,quantity,"
                    "                       sector,manual_price,asset_type,nav,nav_date) "
                    "VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                    (user_id, acc, h.get('ticker',''), h.get('name',''),
                     h.get('avg_price',0), h.get('quantity',0), h.get('sector',''),
                     h.get('manual_price',0) or 0,
                     (h.get('asset_type') or '').upper(), h.get('nav'), h.get('nav_date'))
                )
        for w in user_data.get('watchlist', []):
            conn.execute(
                "INSERT INTO watchlist(user_id,ticker,name,exchange,qtype) VALUES(?,?,?,?,?)",
                (user_id, w.get('ticker',''), w.get('name',''),
                 w.get('exchange',''), w.get('qtype',''))
            )

# ─── 하위 호환: settings (API key) ────────────────────────────────────
def _load() -> dict:
    """settings 접근 전용 (마이그레이션 이후에는 API key만 사용)"""
    with _db() as conn:
        key = conn.execute("SELECT value FROM settings WHERE key='anthropic_key'").fetchone()
    return {'settings': {'anthropic_key': key['value'] if key else ''}}

def _save(data: dict):
    """settings 저장 전용"""
    key = data.get('settings', {}).get('anthropic_key', '')
    with _db() as conn:
        conn.execute("INSERT OR REPLACE INTO settings(key,value) VALUES('anthropic_key',?)", (key,))

# ─── Auth Helpers (SQLite) ────────────────────────────────────────────
def _hash_password(password: str) -> str:
    salt = secrets.token_hex(16)
    h = hashlib.pbkdf2_hmac('sha256', password.encode(), salt.encode(), 100_000)
    return f"{salt}:{h.hex()}"

def _verify_password(password: str, stored: str) -> bool:
    try:
        salt, h = stored.split(':', 1)
        check = hashlib.pbkdf2_hmac('sha256', password.encode(), salt.encode(), 100_000)
        return check.hex() == h
    except Exception:
        return False

# 세션 수명과 갱신 기준. 발급·갱신이 이 두 상수만 본다 —
# 예전에는 `time() + 30 * 86400` 이 세 군데에 흩어져 있었다.
SESSION_TTL_S             = 30 * 86400
SESSION_RENEW_WHEN_LEFT_S = 20 * 86400   # 남은 수명이 이보다 짧으면 밀어 준다


def _get_user_from_token(token: str) -> Optional[dict]:
    with _db() as conn:
        row = conn.execute(
            "SELECT s.user_id, s.expires, u.email, u.name, u.nickname, u.is_admin, "
            "u.status, u.ai_enabled FROM sessions s "
            "JOIN users u ON u.user_id=s.user_id WHERE s.token=?", (token,)
        ).fetchone()
    now = time()
    if not row or row['expires'] < now:
        return None

    # ─── 쓰는 기기는 로그인이 안 풀린다 (2026-12-03, 오너 요청) ───────────
    # 오너: "한 번 로그인 하면 동일 기기는 계속 로그인 되게 해"
    #
    # 세션은 원래 30일 고정이었다. 매일 쓰는 기기도 30일째에 한 번은 반드시
    # 튕긴다 — 만료가 **발급 시점 기준**이라 쓰는 것과 무관하게 흐르기 때문이다.
    # 쓰는 동안 수명을 밀어 준다(sliding). 안 쓰면 30일 뒤 자연히 만료된다.
    #
    # ⚠ 매 요청마다 UPDATE 하면 SQLite 쓰기 경합이 생긴다. 남은 수명이
    #   갱신 기준보다 짧을 때만 쓴다 — 기기 하나당 약 10일에 한 번이다.
    if row['expires'] - now < SESSION_RENEW_WHEN_LEFT_S:
        try:
            with _db() as conn:
                conn.execute("UPDATE sessions SET expires=? WHERE token=?",
                             (now + SESSION_TTL_S, token))
        except Exception:
            pass        # 갱신 실패가 로그인을 막아서는 안 된다
    return {
        "user_id":    row['user_id'],
        "email":      row['email'],
        "name":       row['name'],
        # 🟥 nickname 자리에 name 을 대신 채우지 않는다.
        #    이 한 줄 때문에, 화면이 nickname 만 보도록 고쳐도 닉네임을 안 정한
        #    사용자에게는 여전히 실명이 내려갔다. 프론트에서 아무리 막아도
        #    서버가 실명을 담아 보내면 소용이 없다(2026-09-10).
        #    비면 빈 채로 보낸다 — 화면은 이메일 앞부분으로 대신 부른다.
        "nickname":   row['nickname'] or '',
        "is_admin":   bool(row['is_admin']),
        "status":     row['status'] if 'status' in row.keys() else 'approved',
        "ai_enabled": bool(row['ai_enabled']) if 'ai_enabled' in row.keys() else False,
    }

def get_current_user(authorization: Optional[str] = Header(None)) -> dict:
    if not authorization or not authorization.startswith("Bearer "):
        raise HTTPException(401, "로그인이 필요합니다")
    token = authorization[7:].strip()
    user = _get_user_from_token(token)
    if not user:
        raise HTTPException(401, "세션이 만료되었습니다. 다시 로그인해주세요")
    # 승인되지 않은 사용자는 보호된 endpoint 접근 차단 (단 auth/me, auth/logout 제외 — 라우터에서 분기)
    return user

def require_approved(cu: dict = Depends(get_current_user)) -> dict:
    """승인 완료된 사용자만 허용 (pending/rejected/suspended는 차단)."""
    st = cu.get('status', 'approved')
    if st == 'pending':
        raise HTTPException(403, "가입 승인 대기 중입니다 — 관리자 승인 후 이용 가능합니다")
    if st == 'rejected':
        raise HTTPException(403, "가입이 거부되었습니다")
    if st == 'suspended':
        raise HTTPException(403, "계정이 일시 정지되었습니다 — 관리자에게 문의하세요")
    return cu

def require_ai_enabled(cu: dict = Depends(require_approved)) -> dict:
    """AI 비용 발생 기능 — 관리자가 사용자별로 ai_enabled=1로 켜야 호출 가능."""
    if cu.get('is_admin'):
        return cu  # 관리자는 항상 허용
    if not cu.get('ai_enabled'):
        raise HTTPException(
            403,
            "AI 분석 기능이 비활성화되어 있습니다 — 관리자에게 사용 권한 요청을 부탁드립니다"
        )
    return cu

def _log_event(user_id: str, event_type: str, details: dict = None):
    """감사 로그 — 가벼운 best-effort (실패해도 메인 로직 안 막음)."""
    try:
        with _db() as conn:
            conn.execute(
                "INSERT INTO audit_log(ts, user_id, event_type, details) VALUES(?,?,?,?)",
                (time(), user_id or '', event_type, json.dumps(details or {}, ensure_ascii=False))
            )
    except Exception:
        pass

def _bump_login(user_id: str):
    try:
        with _db() as conn:
            conn.execute(
                "UPDATE users SET login_count = login_count + 1, last_seen_at = ? WHERE user_id=?",
                (time(), user_id)
            )
    except Exception:
        pass

def _bump_ai_call(user_id: str):
    try:
        with _db() as conn:
            conn.execute(
                "UPDATE users SET ai_call_count = ai_call_count + 1, last_seen_at = ? WHERE user_id=?",
                (time(), user_id)
            )
    except Exception:
        pass

# 하위 호환 alias (기존 코드에서 _load_user_data / _save_user_data 호출 부분)
def _load_user_data(user_id: str) -> dict:
    return _load_user_portfolio(user_id)

def _save_user_data(user_id: str, user_data: dict):
    _save_user_portfolio(user_id, user_data)

# ─── Auth Models & Endpoints ──────────────────────────────────────────
class RegisterReq(BaseModel):
    email: str
    password: str
    name: str = ''
    invite_code: str = ''

class LoginReq(BaseModel):
    email: str
    password: str
    totp_code: str = ''      # 2FA 활성 계정만 필요. 복구 코드도 이 필드로 받는다

def _seed_default_accounts(uid: str):
    """신규 사용자에게 기본 계좌 4종을 시드. 관리자가 승인 시점에 호출."""
    defaults = [
        ('US',           '미국',  'USD', 0),
        ('KR_RETIRE',    '퇴직',  'KRW', 1),
        ('KR_PERSONAL',  '개별',  'KRW', 2),
        ('KR_ISA',       'ISA',  'KRW', 3),
    ]
    with _db() as conn:
        for key, label, cur, ordr in defaults:
            try:
                conn.execute(
                    "INSERT OR IGNORE INTO accounts(user_id,key,label,currency,sort_order) VALUES(?,?,?,?,?)",
                    (uid, key, label, cur, ordr)
                )
            except Exception:
                pass

@app.post("/api/auth/register")
def auth_register(req: RegisterReq):
    email = req.email.lower().strip()
    if not email or '@' not in email:
        raise HTTPException(400, "유효한 이메일을 입력해주세요")
    if len(req.password) < 6:
        raise HTTPException(400, "비밀번호는 6자 이상이어야 합니다")
    uid  = str(uuid.uuid4())[:8]
    name = req.name or email.split('@')[0]

    # 첫 가입자 부트스트랩: 기존 사용자가 0명이면 자동 super-admin + approved + ai_enabled
    with _db() as conn:
        count = conn.execute("SELECT COUNT(*) AS c FROM users").fetchone()['c']
    is_first = (count == 0)

    # 초대 코드 게이트 (첫 사용자 제외) — settings에 코드가 설정돼 있으면 일치해야 가입.
    # 코드 미설정(빈 값)이면 게이트 비활성(누구나 가입 → 기존 승인 게이트만 작동).
    if not is_first:
        with _db() as conn:
            row = conn.execute("SELECT value FROM settings WHERE key='invite_code'").fetchone()
        required = ((row['value'] if row else '') or '').strip()
        if required and (req.invite_code or '').strip() != required:
            _log_event('', 'register_blocked', {'email': email, 'reason': 'bad_invite_code'})
            raise HTTPException(403, "초대 코드가 올바르지 않습니다 — 관리자에게 코드를 요청하세요.")

    try:
        with _db() as conn:
            conn.execute(
                # 가입 폼은 닉네임만 받는다(실명 수집 안 함). 같은 값을 nickname 에도
                # 넣어, 화면이 name 을 볼 일이 없게 한다 — 2026-09-10 실명 노출 정리.
                "INSERT INTO users(user_id,email,name,nickname,pw_hash,created_at,status,ai_enabled,is_admin,approved_at) "
                "VALUES(?,?,?,?,?,?,?,?,?,?)",
                (uid, email, name, name, _hash_password(req.password), datetime.now().isoformat(),
                 'approved' if is_first else 'pending',
                 1 if is_first else 0,
                 1 if is_first else 0,
                 time() if is_first else 0)
            )
    except sqlite3.IntegrityError:
        raise HTTPException(400, "이미 등록된 이메일입니다")

    _log_event(uid, 'register', {'email': email, 'first_user': is_first})

    if is_first:
        # 첫 사용자: 즉시 세션 발급 + 계좌 시드
        _seed_default_accounts(uid)
        token = secrets.token_hex(32)
        with _db() as conn:
            conn.execute(
                "INSERT INTO sessions(token,user_id,expires) VALUES(?,?,?)",
                (token, uid, time() + SESSION_TTL_S)
            )
        _bump_login(uid)
        _log_event(uid, 'login', {'auto_first_user': True})
        return {
            "token": token,
            "user": {"user_id": uid, "email": email, "name": name},
            "status": "approved",
            "message": "첫 사용자로서 관리자 권한이 부여되었습니다",
        }

    # 일반 가입: 토큰 없이 pending 상태만 반환 — 관리자 승인 후 로그인 가능
    return {
        "token": None,
        "status": "pending",
        "message": "가입 신청이 접수되었습니다. 관리자 승인 후 로그인할 수 있습니다.",
        "email": email,
    }

# ─── 데모 모드 (로그인 없이 둘러보기 — 외부 UI/UX 검증용) ────────────────
DEMO_UID = 'demo'
_DEMO_HOLDINGS = {
    'US': [
        {'ticker': 'AAPL',  'name': 'Apple',     'quantity': 30, 'avg_price': 210, 'sector': 'Technology'},
        {'ticker': 'MSFT',  'name': 'Microsoft', 'quantity': 15, 'avg_price': 410, 'sector': 'Technology'},
        {'ticker': 'NVDA',  'name': 'NVIDIA',    'quantity': 40, 'avg_price': 120, 'sector': 'Technology'},
        {'ticker': 'GOOGL', 'name': 'Alphabet',  'quantity': 20, 'avg_price': 165, 'sector': 'Communication'},
        {'ticker': 'TSLA',  'name': 'Tesla',     'quantity': 12, 'avg_price': 240, 'sector': 'Consumer'},
        {'ticker': 'AMZN',  'name': 'Amazon',    'quantity': 18, 'avg_price': 185, 'sector': 'Consumer'},
    ],
    'KR_RETIRE': [
        {'ticker': '005930', 'name': '삼성전자',         'quantity': 100, 'avg_price': 72000,  'sector': '반도체'},
        {'ticker': '000660', 'name': 'SK하이닉스',       'quantity': 20,  'avg_price': 180000, 'sector': '반도체'},
        {'ticker': '373220', 'name': 'LG에너지솔루션',   'quantity': 8,   'avg_price': 410000, 'sector': '2차전지'},
    ],
    'KR_PERSONAL': [
        {'ticker': '035420', 'name': 'NAVER', 'quantity': 15, 'avg_price': 195000, 'sector': '인터넷'},
        {'ticker': '035720', 'name': '카카오', 'quantity': 30, 'avg_price': 48000,  'sector': '인터넷'},
    ],
    'KR_ISA': [
        {'ticker': '005380', 'name': '현대차', 'quantity': 10, 'avg_price': 240000, 'sector': '자동차'},
        {'ticker': '000270', 'name': '기아',   'quantity': 25, 'avg_price': 105000, 'sector': '자동차'},
    ],
}
_DEMO_WATCHLIST = [
    {'ticker': 'META', 'name': 'Meta Platforms'},
    {'ticker': 'AVGO', 'name': 'Broadcom'},
    {'ticker': 'RXRX', 'name': 'Recursion Pharma'},
]

def _is_demo(cu: dict) -> bool:
    return bool(cu) and cu.get('user_id') == DEMO_UID

# 데모 공개 체험의 라이브 AI 생성(캐시 미스 시에만 소모) 24h 롤링 상한 — 비용 폭주 방지.
_demo_ai_calls: list = []
_DEMO_AI_DAILY_CAP = 40

def _demo_ai_budget_ok() -> bool:
    """데모용 라이브 AI 호출 예산 확인 + 차감. 한도 초과면 False (캐시만 제공)."""
    global _demo_ai_calls
    cutoff = time() - 86400
    _demo_ai_calls = [t for t in _demo_ai_calls if t > cutoff]
    if len(_demo_ai_calls) >= _DEMO_AI_DAILY_CAP:
        return False
    _demo_ai_calls.append(time())
    return True

# ─── Tier 0/1/2 종목분석 게이팅 ────────────────────────────────────────
# Tier 0 (승인된 전 유저): 이미 분석된 종목 열람 = 무료·무제한 (비용 0 — /analyze/cached)
# Tier 1 (일반 승인 유저): 신규 종목 분석/재분석 = 월 STOCK_ANALYZE_FREE_QUOTA건 무료
#                          (캐시 미스 = 실제 생성 비용 발생분만 차감)
# Tier 2 (ai_enabled=1 / 관리자 / 데모): 무제한
STOCK_ANALYZE_FREE_QUOTA = 30

# ─── 사용 모델 (2026-08-28) ───────────────────────────────────────────────
# 모델 ID 를 호출부에 흩어 두지 않는다. 예전에는 sonnet-4-6 이 두 군데,
# haiku 가 네 군데 하드코딩돼 있어 "지금 뭘 쓰고 있는지" 를 grep 해야 알았다.
#
# MODEL_ANALYSIS: 종목 분석·전략 리포트 — 품질이 결과물 그 자체인 자리.
#   Sonnet 4.6 → Sonnet 5. 단가 $3/$15 → $2/$10 (33% 인하)인데 지식 컷오프는 더 최신.
#   토크나이저: 4.7 세대부터 바뀌어 문서상 "같은 텍스트가 약 30% 더 많은 토큰" 이지만,
#   우리 프롬프트로 실측하니 차이가 거의 없었다 (종목분석 프롬프트 3,093자 기준
#   2,727 → 2,822 토큰, +3.5%). 한국어 비중이 높아서로 보인다.
#   → 실질 절감 약 31%. 다만 출력 길이가 조금 밀릴 수 있어 max_tokens 에 여유를 줬다
#     (max_tokens 는 상한일 뿐 생성한 만큼만 과금되므로 올려둬도 비용이 늘지 않는다).
#   ⚠ Sonnet 5 는 temperature/top_p/top_k/budget_tokens 를 받으면 400 이다.
#     현재 _call_claude 는 이들을 보내지 않는다 — 추가하지 말 것.
# ── 2026-11-03 모델 갱신 ────────────────────────────────────────────
# 가격(1M 토큰, 입력/출력): Opus 5.5 $4/$20 · Sonnet 5.5 $2/$10 · Haiku 5.5 $0.10/$0.50
#   · Sonnet 5 → 5.5 : **가격이 같다**. 안 바꿀 이유가 없다.
#   · Haiku 4.5 → 5.5: $1/$5 → $0.10/$0.50 — **10배 저렴**하고 컨텍스트도 200K→1M.
#   · 전략 리포트만 Opus 5.5 (오너 결정: "월 $2은 가치있는 투자").
# ⚠ 셋 다 temperature/top_p/top_k/budget_tokens 를 받으면 400 이다.
#   _call_claude 는 이들을 보내지 않는다 — 추가하지 말 것.
MODEL_ANALYSIS = "claude-sonnet-5-5"
# MODEL_DEEP: 전략 리포트 전용. 보유 전체를 한 번에 읽고 5년 배분까지 쓰는 자리라
# 품질 차이가 결과물에 그대로 남는다. 다른 곳에 쓰지 말 것 — 단가가 2배다.
# ⚠ Opus 5.5 는 **사고(thinking)를 끌 수 없고** 그 토큰이 출력으로 과금된다.
#   그래서 단순 "2배"보다 더 나올 수 있다 → effort 를 명시하고 사용량을 기록한다.
MODEL_DEEP     = "claude-opus-5-5"
# MODEL_LIGHT: 요약·분류·짧은 판정 — 정확도보다 응답속도·단가가 중요한 자리.
MODEL_LIGHT    = "claude-haiku-5-5"

def _month_start_epoch() -> float:
    """이번 달 1일 0시(로컬)의 epoch — 월 단위 쿼터 리셋 기준."""
    n = datetime.now()
    return datetime(n.year, n.month, 1).timestamp()

def _monthly_fresh_analyze_count(user_id: str) -> int:
    """이번 달 해당 유저의 '신규 종목분석 생성' 횟수. 캐시 미스만 ai_call로 기록되므로
    캐시 열람(Tier 0)은 집계에 잡히지 않는다."""
    try:
        with _db() as conn:
            row = conn.execute(
                "SELECT COUNT(*) AS c FROM audit_log "
                "WHERE user_id=? AND event_type='ai_call' AND ts>=? "
                "AND details LIKE '%stock_analyze%'",
                (user_id, _month_start_epoch())
            ).fetchone()
        return int(row['c']) if row else 0
    except Exception:
        return 0

def _stock_analyze_tier(cu: dict) -> str:
    """종목분석 티어: 'unlimited'(admin/ai_enabled/demo) | 'quota'(일반 승인 유저)."""
    if cu.get('is_admin') or cu.get('ai_enabled') or _is_demo(cu):
        return 'unlimited'
    return 'quota'

def _ai_quota_status(cu: dict) -> dict:
    """프론트 표시용 종목분석 쿼터 현황."""
    if _stock_analyze_tier(cu) == 'unlimited':
        return {'tier': 'unlimited', 'unlimited': True, 'used': 0,
                'limit': STOCK_ANALYZE_FREE_QUOTA, 'remaining': None}
    used = _monthly_fresh_analyze_count(cu['user_id'])
    return {'tier': 'quota', 'unlimited': False, 'used': used,
            'limit': STOCK_ANALYZE_FREE_QUOTA,
            'remaining': max(0, STOCK_ANALYZE_FREE_QUOTA - used)}

def _seed_demo_user():
    """데모 유저 생성 + 샘플 포트폴리오로 리셋. 승인됨·AI 체험 on·비관리자 (안전한 샌드박스).
    AI는 캐시 우선 + 24h 롤링 한도로 비용 상한 (force_refresh 무시)."""
    with _db() as conn:
        conn.execute(
            "INSERT OR IGNORE INTO users(user_id,email,name,nickname,pw_hash,created_at,"
            "status,ai_enabled,is_admin,approved_at) VALUES(?,?,?,?,?,?, 'approved', 1, 0, ?)",
            (DEMO_UID, 'demo@daon.app', '데모 사용자', '데모',
             _hash_password(secrets.token_hex(16)), datetime.now().isoformat(), time())
        )
        # 기존 데모 행(과거 ai_enabled=0으로 생성됨)도 체험 가능하도록 강제 갱신
        conn.execute("UPDATE users SET ai_enabled=1, status='approved', is_admin=0 WHERE user_id=?",
                     (DEMO_UID,))
    _seed_default_accounts(DEMO_UID)
    # 예수금도 샘플로 리셋 (계좌 통화 기준: US 는 달러, 나머지는 원)
    with _db() as conn:
        for k, v in (('US', 3200.0), ('KR_RETIRE', 1250000.0),
                     ('KR_PERSONAL', 480000.0), ('KR_ISA', 0.0)):
            conn.execute("UPDATE accounts SET cash=? WHERE user_id=? AND key=?",
                         (v, DEMO_UID, k))
    # 매 진입마다 샘플로 리셋 — 외부 검증자가 데이터를 바꿔도 다음 진입 시 깨끗
    ud = _load_user_data(DEMO_UID)
    ud['portfolios'] = {acc: [dict(h) for h in hs] for acc, hs in _DEMO_HOLDINGS.items()}
    ud['watchlist']  = [{'ticker': w['ticker'], 'name': w['name'], 'group_name': '기본'}
                        for w in _DEMO_WATCHLIST]
    _save_user_data(DEMO_UID, ud)

@app.post("/api/auth/demo")
def auth_demo():
    """로그인 없이 둘러보기 — 데모 세션 토큰 발급 (샘플 데이터·AI off·비관리자)."""
    try:
        _seed_demo_user()
    except Exception as e:
        raise HTTPException(500, f"데모 준비 실패: {str(e)[:80]}")
    token = secrets.token_hex(32)
    with _db() as conn:
        conn.execute("INSERT INTO sessions(token,user_id,expires) VALUES(?,?,?)",
                     (token, DEMO_UID, time() + 7 * 86400))
    _log_event(DEMO_UID, 'login', {'demo': True})
    return {
        "token": token,
        "user": {"user_id": DEMO_UID, "email": "demo@daon.app", "name": "데모 사용자",
                 "nickname": "데모", "ai_enabled": True, "is_admin": False, "status": "approved"},
        "status": "approved",
        "demo": True,
    }

# ─── 2단계 인증 (TOTP, RFC 6238) ──────────────────────────────────
# 외부 라이브러리를 쓰지 않는다: 서버에 pip 설치를 추가하면 배포·의존성 관리가 늘고,
# 알고리즘 자체는 표준 hmac/hashlib 로 20줄이면 끝난다(RFC 테스트벡터로 검증).
TOTP_STEP    = 30    # 초. 인증 앱 표준
TOTP_DIGITS  = 6
TOTP_DRIFT   = 1     # 앞뒤 1스텝(±30초) 허용 — 폰 시계 오차 흡수
RECOVERY_N   = 8     # 복구 코드 개수


def _b32_secret() -> str:
    """인증 앱에 넣을 base32 시크릿 (패딩 없이 — 앱들이 패딩을 싫어한다)."""
    return base64.b32encode(secrets.token_bytes(20)).decode().rstrip('=')


def _totp_at(secret_b32: str, counter: int) -> str:
    key = base64.b32decode(secret_b32 + '=' * (-len(secret_b32) % 8), casefold=True)
    mac = hmac.new(key, struct.pack('>Q', counter), hashlib.sha1).digest()
    off = mac[-1] & 0x0F
    code = (struct.unpack('>I', mac[off:off + 4])[0] & 0x7FFFFFFF) % (10 ** TOTP_DIGITS)
    return str(code).zfill(TOTP_DIGITS)


def _totp_verify(secret_b32: str, code: str, now: float = None) -> bool:
    """시계 오차 ±1스텝 허용. 비교는 compare_digest 로 — 자릿수 일치 여부가
    응답 시간으로 새어나가지 않게 한다."""
    code = ''.join(ch for ch in str(code or '') if ch.isdigit())
    if len(code) != TOTP_DIGITS or not secret_b32:
        return False
    ctr = int((now if now is not None else time()) // TOTP_STEP)
    for d in range(-TOTP_DRIFT, TOTP_DRIFT + 1):
        if secrets.compare_digest(_totp_at(secret_b32, ctr + d), code):
            return True
    return False


def _make_recovery_codes() -> tuple:
    """(사용자에게 보여줄 평문 목록, DB 에 넣을 해시 JSON) — 평문은 이때 딱 한 번만 나간다."""
    plain = ['-'.join(secrets.token_hex(2) for _ in range(3)) for _ in range(RECOVERY_N)]
    return plain, json.dumps([_hash_password(c) for c in plain])


def _consume_recovery_code(user_id: str, code: str, stored_json: str) -> bool:
    """복구 코드는 1회용 — 맞으면 목록에서 즉시 제거한다."""
    code = str(code or '').strip().lower()
    if not code:
        return False
    try:
        hashes = json.loads(stored_json or '[]')
    except Exception:
        return False
    for h in list(hashes):
        if _verify_password(code, h):
            hashes.remove(h)
            with _db() as conn:
                conn.execute("UPDATE users SET totp_recovery=? WHERE user_id=?",
                             (json.dumps(hashes), user_id))
            return True
    return False


def _totp_uri(email: str, secret_b32: str) -> str:
    label = urllib.parse.quote(f"다온:{email}")
    return (f"otpauth://totp/{label}?secret={secret_b32}&issuer="
            f"{urllib.parse.quote('다온')}&algorithm=SHA1&digits={TOTP_DIGITS}&period={TOTP_STEP}")


class TotpCodeReq(BaseModel):
    code: str = ''
    password: str = ''


@app.post("/api/auth/2fa/setup")
def totp_setup(cu: dict = Depends(get_current_user)):
    """시크릿 발급(아직 켜지 않음). 사용자가 코드 1회를 맞혀야 enable 로 넘어간다 —
    앱에 제대로 등록됐는지 확인하지 않고 켜면 그 자리에서 잠긴다."""
    with _db() as conn:
        row = conn.execute("SELECT totp_enabled, email FROM users WHERE user_id=?",
                           (cu['user_id'],)).fetchone()
    if row and row['totp_enabled']:
        raise HTTPException(400, "이미 2단계 인증이 켜져 있습니다. 끄고 다시 설정하세요.")
    secret = _b32_secret()
    with _db() as conn:
        conn.execute("UPDATE users SET totp_secret=? WHERE user_id=?", (secret, cu['user_id']))
    return {"secret": secret, "otpauth_uri": _totp_uri(row['email'] if row else '', secret),
            "digits": TOTP_DIGITS, "period": TOTP_STEP}


@app.post("/api/auth/2fa/enable")
def totp_enable(req: TotpCodeReq, cu: dict = Depends(get_current_user)):
    """코드 검증 후 활성화 + 복구 코드 발급. 복구 코드는 **이 응답에서만** 볼 수 있다."""
    with _db() as conn:
        row = conn.execute("SELECT totp_secret, totp_enabled FROM users WHERE user_id=?",
                           (cu['user_id'],)).fetchone()
    if not row or not row['totp_secret']:
        raise HTTPException(400, "먼저 2단계 인증 설정을 시작하세요.")
    if row['totp_enabled']:
        raise HTTPException(400, "이미 켜져 있습니다.")
    if not _totp_verify(row['totp_secret'], req.code):
        raise HTTPException(400, "코드가 올바르지 않습니다. 인증 앱의 6자리를 다시 확인하세요.")
    plain, hashed = _make_recovery_codes()
    with _db() as conn:
        conn.execute("UPDATE users SET totp_enabled=1, totp_recovery=? WHERE user_id=?",
                     (hashed, cu['user_id']))
    _log_event(cu['user_id'], '2fa_enabled', {})
    return {"ok": True, "recovery_codes": plain,
            "warning": "이 복구 코드는 지금만 볼 수 있습니다. 인증 앱을 잃으면 이것만이 유일한 복구 수단입니다."}


@app.post("/api/auth/2fa/disable")
def totp_disable(req: TotpCodeReq, cu: dict = Depends(get_current_user)):
    """끄려면 비밀번호 + (코드 또는 복구코드). 세션만 탈취한 공격자가 못 끄게 한다."""
    with _db() as conn:
        row = conn.execute(
            "SELECT pw_hash, totp_secret, totp_enabled, totp_recovery FROM users WHERE user_id=?",
            (cu['user_id'],)).fetchone()
    if not row or not row['totp_enabled']:
        raise HTTPException(400, "2단계 인증이 켜져 있지 않습니다.")
    if not _verify_password(req.password, row['pw_hash']):
        raise HTTPException(401, "비밀번호가 올바르지 않습니다.")
    ok = _totp_verify(row['totp_secret'], req.code) or          _consume_recovery_code(cu['user_id'], req.code, row['totp_recovery'])
    if not ok:
        raise HTTPException(400, "코드가 올바르지 않습니다.")
    with _db() as conn:
        conn.execute("UPDATE users SET totp_enabled=0, totp_secret='', totp_recovery='[]' "
                     "WHERE user_id=?", (cu['user_id'],))
    _log_event(cu['user_id'], '2fa_disabled', {})
    return {"ok": True}


@app.get("/api/auth/2fa/status")
def totp_status(cu: dict = Depends(get_current_user)):
    with _db() as conn:
        row = conn.execute("SELECT totp_enabled, totp_recovery FROM users WHERE user_id=?",
                           (cu['user_id'],)).fetchone()
    try:
        left = len(json.loads(row['totp_recovery'] or '[]')) if row else 0
    except Exception:
        left = 0
    return {"enabled": bool(row and row['totp_enabled']), "recovery_left": left}


# ─── 로그인 무차별 대입 차단 ──────────────────────────────────────
# 2026-06 보안 감사에서 권고됐으나 미이행 상태로 남아 있던 항목(2026-08-18 구현).
# 위협모델: 사용자가 사실상 1명이라 '대규모 유출'이 아니라 **계정 하나 탈취 = 전부 상실**이다.
# Cloudflare WAF 는 조악한 자동화만 막고, 느리게 분산된 시도는 그대로 통과한다.
LOGIN_WINDOW_SEC   = 15 * 60
LOGIN_MAX_PER_MAIL = 5     # 한 계정에 대한 시도 — 오탈자 여유는 주되 자동화는 막는 선
LOGIN_MAX_PER_IP   = 20    # 여러 계정을 훑는 시도까지 잡는 상위 그물


def _client_ip(request: Request) -> str:
    """실제 클라이언트 IP. Cloudflare 뒤에 있으므로 CF 헤더를 우선한다.

    주의: 이 헤더들은 위조 가능하다. 앞단이 Cloudflare 라는 전제에서만 신뢰할 수 있고,
    위조하면 자기 카운터만 흩뜨릴 뿐 남의 계정 잠금(LOGIN_MAX_PER_MAIL)은 못 피한다.
    """
    for h in ('cf-connecting-ip', 'x-real-ip'):
        v = (request.headers.get(h) or '').strip()
        if v:
            return v[:64]
    xff = (request.headers.get('x-forwarded-for') or '').strip()
    if xff:
        return xff.split(',')[0].strip()[:64]
    return (getattr(request.client, 'host', '') or 'unknown')[:64]


def _login_lock_remaining(keys: list) -> float:
    """잠겨 있으면 남은 초, 아니면 0. keys = [('email:x', 5), ('ip:y', 20)]"""
    now = time()
    since = now - LOGIN_WINDOW_SEC
    worst = 0.0
    with _db() as conn:
        conn.execute("DELETE FROM login_attempts WHERE ts < ?", (since,))
        for key, limit in keys:
            rows = conn.execute(
                "SELECT ts FROM login_attempts WHERE key=? AND ts>=? ORDER BY ts ASC",
                (key, since)
            ).fetchall()
            if len(rows) >= limit:
                # 가장 오래된 시도가 창을 벗어나야 다시 시도할 수 있다
                worst = max(worst, (rows[0]['ts'] + LOGIN_WINDOW_SEC) - now)
    return max(0.0, worst)


def _record_login_failure(email: str, ip: str):
    now = time()
    with _db() as conn:
        conn.executemany("INSERT INTO login_attempts(key,ts) VALUES(?,?)",
                         [(f'email:{email}', now), (f'ip:{ip}', now)])


def _clear_login_failures(email: str):
    """성공 로그인은 그 계정의 실패 기록을 지운다.

    IP 기록은 **일부러 남긴다** — 한 계정 비밀번호를 아는 공격자가 로그인 성공으로
    IP 카운터를 초기화한 뒤 다른 계정을 계속 훑는 걸 막는다.
    """
    with _db() as conn:
        conn.execute("DELETE FROM login_attempts WHERE key=?", (f'email:{email}',))


# ═══════════════════════════════════════════════════════════════════════════
# 패스키 (WebAuthn) — 2026-12-03, 오너 요청
# ═══════════════════════════════════════════════════════════════════════════
# 오너: "2단계 인증 그럼 패스키(지문)로 변경하자"
#
# 왜 TOTP 보다 나은가: TOTP 는 '아는 것(비밀번호) + 가진 것(6자리)' 인데 6자리는
# 피싱 사이트에 그대로 옮겨 적을 수 있다. 패스키는 서명이 **도메인에 묶여** 있어
# 가짜 사이트에서는 애초에 동작하지 않는다. 그리고 타이핑이 없다 —
# 오너가 같은 날 말한 "매번 로그인은 불편해" 와 방향이 같다.
#
# 🟥 서버는 **공개키만** 저장한다. 지문·얼굴은 기기를 떠나지 않고 서버로 오지 않는다.
#
# 🟥 비밀번호 로그인을 없애지 않는다. 패스키는 **더하는** 것이다.
#   기기를 잃거나 브라우저 데이터를 지우면 들어올 길이 하나뿐인 상태가 되는데,
#   그건 보안이 아니라 잠김이다. 오너가 패스키만 쓰기로 결정하는 것은 그 다음 문제다.
#
# 🟥 import 를 감싼다. 설치가 실패해도 **앱 전체가 죽으면 안 된다** —
#   배포 스크립트가 pip install 을 조용히 넘기는 경로가 있어, 여기서 ImportError 가
#   나면 사이트가 통째로 내려간다. 없으면 패스키 기능만 꺼진다.
try:
    import webauthn as _wa
    from webauthn.helpers.structs import (
        AuthenticatorSelectionCriteria as _WaSel,
        ResidentKeyRequirement as _WaRK,
        UserVerificationRequirement as _WaUV,
        PublicKeyCredentialDescriptor as _WaDesc,
    )
    PASSKEY_OK = True
    PASSKEY_ERR = ''
except Exception as _e:          # noqa: BLE001
    _wa = None
    PASSKEY_OK = False
    PASSKEY_ERR = str(_e)[:160]

# RP ID 는 **출처(origin)의 도메인과 정확히 같아야** 한다. 서로 다르면 브라우저가
# 조용히 거부한다. 운영과 로컬 개발 두 가지만 허용한다.
# ⚠ IP 주소(127.0.0.1)는 RP ID 가 될 수 없다 — 브라우저가 거부한다.
#   로컬 검사도 반드시 'localhost' 이름으로 접속해야 한다.
PASSKEY_ORIGINS = {
    'https://daonwealth.com':  'daonwealth.com',
    'http://localhost:8501':   'localhost',   # 로컬 백엔드(정적까지 같이 서빙)
    'http://localhost:5173':   'localhost',   # vite dev
    'http://localhost:4173':   'localhost',   # vite preview
}
PASSKEY_CHALLENGE_TTL = 300          # 5분. 짧게 둔다 — 재사용을 막는 게 핵심이다
_passkey_challenges: dict = {}       # {handle: (challenge_bytes, user_id|'', expires)}
_passkey_lock = Lock()               # 이 파일은 `from threading import Lock` 만 들여온다


def _b64url(raw: bytes) -> str:
    """패딩 없는 base64url. WebAuthn 이 자격증명 id 를 주고받는 형식이다."""
    return base64.urlsafe_b64encode(raw).rstrip(b'=').decode()


def _passkey_rp(request: Request) -> tuple[str, str]:
    """요청 Origin → (rp_id, origin). 허용 목록에 없으면 거부한다.

    Origin 을 그대로 믿지 않고 **허용 목록으로 좁힌다** — 믿으면 아무 사이트나
    자기 도메인으로 서명을 받아 갈 수 있다.
    """
    origin = request.headers.get('origin') or ''
    rp_id = PASSKEY_ORIGINS.get(origin)
    if not rp_id:
        raise HTTPException(400, f"이 주소에서는 패스키를 쓸 수 없습니다: {origin or '(없음)'}")
    return rp_id, origin


def _passkey_guard():
    if not PASSKEY_OK:
        raise HTTPException(503, "패스키 기능을 쓸 수 없습니다 — 서버에 webauthn "
                                 f"라이브러리가 설치되지 않았습니다. ({PASSKEY_ERR})")


def _put_challenge(challenge: bytes, user_id: str = '') -> str:
    handle = secrets.token_urlsafe(18)
    now = time()
    with _passkey_lock:
        # 만료된 것은 들어올 때마다 치운다 — 따로 청소기를 두지 않는다
        for k in [k for k, v in _passkey_challenges.items() if v[2] < now]:
            _passkey_challenges.pop(k, None)
        _passkey_challenges[handle] = (challenge, user_id, now + PASSKEY_CHALLENGE_TTL)
    return handle


def _take_challenge(handle: str) -> tuple[bytes, str]:
    """한 번 쓰면 사라진다. 같은 챌린지를 두 번 쓰지 못하게 하는 것이 요점이다."""
    with _passkey_lock:
        item = _passkey_challenges.pop(handle or '', None)
    if not item or item[2] < time():
        raise HTTPException(400, "인증 요청이 만료됐습니다. 다시 시도해주세요.")
    return item[0], item[1]


class PasskeyVerifyReq(BaseModel):
    handle: str = ''
    credential: dict = {}
    name: str = ''


@app.get("/api/auth/passkey/status")
def passkey_status(cu: dict = Depends(get_current_user)):
    """이 계정에 등록된 패스키 목록. 기능 가용 여부도 함께 — 화면이 숨길지 정한다."""
    with _db() as conn:
        rows = conn.execute(
            "SELECT cred_id, name, created_at, last_used_at FROM passkeys "
            "WHERE user_id=? ORDER BY created_at DESC", (cu['user_id'],)).fetchall()
    return {
        'available': PASSKEY_OK,
        'reason': '' if PASSKEY_OK else PASSKEY_ERR,
        'keys': [{'id': r['cred_id'][:16], 'cred_id': r['cred_id'], 'name': r['name'],
                  'created_at': r['created_at'], 'last_used_at': r['last_used_at']}
                 for r in rows],
    }


@app.post("/api/auth/passkey/register/options")
def passkey_register_options(request: Request, cu: dict = Depends(get_current_user)):
    """등록 1단계 — 브라우저에 넘길 옵션. 로그인한 상태에서만 부를 수 있다."""
    _passkey_guard()
    rp_id, _ = _passkey_rp(request)
    with _db() as conn:
        rows = conn.execute("SELECT cred_id FROM passkeys WHERE user_id=?",
                            (cu['user_id'],)).fetchall()
    opts = _wa.generate_registration_options(
        rp_id=rp_id,
        rp_name='다온',
        # user_id 는 바이트다. 이메일을 넣지 않는다 — 인증기에 남는 값이라
        # 기기 분실 시 계정 식별자가 그대로 노출된다.
        user_id=cu['user_id'].encode(),
        user_name=cu.get('nickname') or (cu.get('email') or '').split('@')[0] or '다온',
        user_display_name=cu.get('nickname') or '다온',
        # 같은 기기에 두 번 만들지 않게 이미 있는 것을 제외한다
        exclude_credentials=[_WaDesc(id=_wa.base64url_to_bytes(r['cred_id'])) for r in rows],
        authenticator_selection=_WaSel(
            # resident_key=REQUIRED → **아이디 없이** 지문만으로 로그인된다.
            # 이게 오너가 원한 "지문" 경험의 핵심이다.
            resident_key=_WaRK.REQUIRED,
            user_verification=_WaUV.REQUIRED,
        ),
    )
    handle = _put_challenge(opts.challenge, cu['user_id'])
    return {'handle': handle, 'options': json.loads(_wa.options_to_json(opts))}


@app.post("/api/auth/passkey/register/verify")
def passkey_register_verify(req: PasskeyVerifyReq, request: Request,
                            cu: dict = Depends(get_current_user)):
    """등록 2단계 — 브라우저가 만든 자격증명을 검증하고 공개키를 저장한다."""
    _passkey_guard()
    rp_id, origin = _passkey_rp(request)
    challenge, uid = _take_challenge(req.handle)
    if uid != cu['user_id']:
        raise HTTPException(400, "다른 계정의 등록 요청입니다.")
    try:
        v = _wa.verify_registration_response(
            credential=req.credential,
            expected_challenge=challenge,
            expected_rp_id=rp_id,
            expected_origin=origin,
            require_user_verification=True,
        )
    except Exception as e:                      # noqa: BLE001
        raise HTTPException(400, f"패스키 등록을 확인하지 못했습니다: {str(e)[:140]}")

    cred_id = _b64url(v.credential_id)
    with _db() as conn:
        conn.execute(
            "INSERT OR REPLACE INTO passkeys "
            "(cred_id, user_id, public_key, sign_count, name, created_at) "
            "VALUES (?,?,?,?,?,?)",
            (cred_id, cu['user_id'], v.credential_public_key, v.sign_count,
             (req.name or '이 기기')[:40], time()))
    _log_event(cu['user_id'], 'passkey_registered', {'name': (req.name or '이 기기')[:40]})
    return {'ok': True, 'cred_id': cred_id}


@app.post("/api/auth/passkey/login/options")
def passkey_login_options(request: Request):
    """로그인 1단계 — 아이디를 묻지 않는다(discoverable credential)."""
    _passkey_guard()
    rp_id, _ = _passkey_rp(request)
    opts = _wa.generate_authentication_options(
        rp_id=rp_id, user_verification=_WaUV.REQUIRED)
    handle = _put_challenge(opts.challenge)
    return {'handle': handle, 'options': json.loads(_wa.options_to_json(opts))}


@app.post("/api/auth/passkey/login/verify")
def passkey_login_verify(req: PasskeyVerifyReq, request: Request):
    """로그인 2단계 — 서명을 검증하고 세션을 발급한다."""
    _passkey_guard()
    rp_id, origin = _passkey_rp(request)
    challenge, _ = _take_challenge(req.handle)
    cred_id = str((req.credential or {}).get('id') or '')
    if not cred_id:
        raise HTTPException(400, "자격증명이 비어 있습니다.")
    with _db() as conn:
        row = conn.execute(
            "SELECT p.user_id, p.public_key, p.sign_count, u.status "
            "FROM passkeys p JOIN users u ON u.user_id=p.user_id "
            "WHERE p.cred_id=?", (cred_id,)).fetchone()
    if not row:
        raise HTTPException(401, "등록되지 않은 패스키입니다.")
    if row['status'] != 'approved':
        raise HTTPException(403, "승인 대기 중이거나 정지된 계정입니다.")
    try:
        v = _wa.verify_authentication_response(
            credential=req.credential,
            expected_challenge=challenge,
            expected_rp_id=rp_id,
            expected_origin=origin,
            credential_public_key=row['public_key'],
            credential_current_sign_count=row['sign_count'],
            require_user_verification=True,
        )
    except Exception as e:                      # noqa: BLE001
        raise HTTPException(401, f"패스키 인증에 실패했습니다: {str(e)[:140]}")

    now = time()
    token = secrets.token_urlsafe(32)
    with _db() as conn:
        # sign_count 는 복제 탐지용이다. 라이브러리가 역행을 막아 주므로
        # 여기서는 올라간 값을 저장만 한다.
        conn.execute("UPDATE passkeys SET sign_count=?, last_used_at=? WHERE cred_id=?",
                     (v.new_sign_count, now, cred_id))
        conn.execute("INSERT INTO sessions(token,user_id,expires) VALUES(?,?,?)",
                     (token, row['user_id'], now + SESSION_TTL_S))
    _log_event(row['user_id'], 'passkey_login', {})
    return {'token': token}


@app.delete("/api/auth/passkey/{cred_id:path}")
def passkey_delete(cred_id: str, cu: dict = Depends(get_current_user)):
    """패스키 삭제. 남의 것을 지우지 못하게 user_id 를 조건에 함께 건다."""
    with _db() as conn:
        cur = conn.execute("DELETE FROM passkeys WHERE cred_id=? AND user_id=?",
                           (cred_id, cu['user_id']))
        n = cur.rowcount
    if not n:
        raise HTTPException(404, "그런 패스키가 없습니다.")
    _log_event(cu['user_id'], 'passkey_deleted', {})
    return {'ok': True}


@app.post("/api/auth/login")
def auth_login(req: LoginReq, request: Request):
    email = req.email.lower().strip()
    ip    = _client_ip(request)

    # 비밀번호를 검사하기 **전에** 잠금부터 본다 — 검사 자체가 비용(PBKDF2 10만회)이다
    remain = _login_lock_remaining([(f'email:{email}', LOGIN_MAX_PER_MAIL),
                                    (f'ip:{ip}',       LOGIN_MAX_PER_IP)])
    if remain > 0:
        mins = max(1, int(remain // 60) + 1)
        _log_event('', 'login_locked', {'email': email, 'ip': ip})
        raise HTTPException(
            429,
            f"로그인 시도가 너무 많습니다 — 약 {mins}분 후 다시 시도해주세요.",
            headers={"Retry-After": str(int(remain))},
        )

    with _db() as conn:
        row = conn.execute(
            "SELECT user_id, name, pw_hash, status, totp_enabled, totp_secret, totp_recovery "
            "FROM users WHERE email=?", (email,)
        ).fetchone()
    if not row or not _verify_password(req.password, row['pw_hash']):
        _record_login_failure(email, ip)
        _log_event('', 'login_fail', {'email': email, 'ip': ip})
        raise HTTPException(401, "이메일 또는 비밀번호가 올바르지 않습니다")

    # ── 2단계 인증 ── 비밀번호가 맞아도 여기서 한 번 더 막는다
    keys = row.keys()
    if 'totp_enabled' in keys and row['totp_enabled']:
        code = str(req.totp_code or '').strip()
        if not code:
            # 프론트가 '코드 입력' 화면으로 전환할 수 있도록 식별 가능한 detail 을 준다.
            # 비밀번호가 맞았다는 사실은 이미 알려진 셈이지만, 2FA 의 목적이 바로
            # '비밀번호를 알아도 못 들어온다'이므로 이 노출은 설계상 허용된다.
            raise HTTPException(401, "2FA_REQUIRED")
        ok = _totp_verify(row['totp_secret'], code) or              _consume_recovery_code(row['user_id'], code, row['totp_recovery'])
        if not ok:
            _record_login_failure(email, ip)   # 6자리 무차별 대입도 잠금 대상이다
            _log_event(row['user_id'], 'login_fail_2fa', {'ip': ip})
            raise HTTPException(401, "인증 코드가 올바르지 않습니다")

    status = row['status'] if 'status' in row.keys() else 'approved'
    if status == 'pending':
        _log_event(row['user_id'], 'login_blocked', {'reason': 'pending'})
        raise HTTPException(403, "가입 승인 대기 중입니다 — 관리자 승인 후 로그인할 수 있습니다")
    if status == 'rejected':
        _log_event(row['user_id'], 'login_blocked', {'reason': 'rejected'})
        raise HTTPException(403, "가입이 거부되었습니다")
    if status == 'suspended':
        _log_event(row['user_id'], 'login_blocked', {'reason': 'suspended'})
        raise HTTPException(403, "계정이 일시 정지되었습니다 — 관리자에게 문의하세요")

    token = secrets.token_hex(32)
    with _db() as conn:
        conn.execute(
            "INSERT INTO sessions(token,user_id,expires) VALUES(?,?,?)",
            (token, row['user_id'], time() + SESSION_TTL_S)
        )
    _clear_login_failures(email)
    _bump_login(row['user_id'])
    _log_event(row['user_id'], 'login', {})
    return {"token": token, "user": {"user_id": row['user_id'], "email": email, "name": row['name']}}

@app.post("/api/auth/logout")
def auth_logout(authorization: Optional[str] = Header(None)):
    if authorization and authorization.startswith("Bearer "):
        token = authorization[7:].strip()
        with _db() as conn:
            conn.execute("DELETE FROM sessions WHERE token=?", (token,))
    return {"ok": True}

@app.get("/api/auth/me")
def auth_me(current_user: dict = Depends(get_current_user)):
    out = dict(current_user)
    try:
        out['ai_quota'] = _ai_quota_status(current_user)
    except Exception:
        pass
    return out

# ─── 인앱 피드백 (2026-09-10) ──────────────────────────────────────────
# 왜 앱 안에 두는가: 지인 피드백 10 건은 전부 맞는 말이었는데 카톡으로 왔다.
# 밖에서 오면 ① 어느 화면인지 되물어야 하고 ② 대부분은 아예 오지 않는다.
# 불편을 느낀 그 자리에서 한 번에 보내야 남는다.
class FeedbackReq(BaseModel):
    message: str
    kind:    str = 'etc'          # bug | idea | etc
    tab:     str = ''
    context: dict = {}

_FEEDBACK_KINDS = {'bug', 'idea', 'etc'}
_FEEDBACK_COOLDOWN_SEC = 20       # 실수로 두 번 누르는 것만 막는다

@app.post("/api/feedback")
def submit_feedback(req: FeedbackReq, cu: dict = Depends(require_approved)):
    msg = (req.message or '').strip()
    if len(msg) < 5:
        raise HTTPException(400, "조금만 더 적어 주세요(5자 이상).")
    msg = msg[:2000]
    kind = req.kind if req.kind in _FEEDBACK_KINDS else 'etc'

    # 컨텍스트는 우리가 붙이는 것만 남긴다. 프론트가 보낸 걸 통째로 저장하면
    # 나중에 무엇이 들어 있는지 아무도 모르게 된다.
    ctx = req.context if isinstance(req.context, dict) else {}
    safe = {k: str(ctx.get(k, ''))[:200] for k in
            ('ua', 'viewport', 'layout', 'theme', 'version', 'path')}

    with _db() as conn:
        last = conn.execute(
            "SELECT created_at FROM feedback WHERE user_id=? ORDER BY id DESC LIMIT 1",
            (cu['user_id'],)).fetchone()
        if last and (time() - float(last['created_at'])) < _FEEDBACK_COOLDOWN_SEC:
            raise HTTPException(429, "방금 보냈습니다. 잠시 후 다시 시도해 주세요.")
        conn.execute(
            "INSERT INTO feedback(user_id, kind, message, tab, context, created_at) "
            "VALUES(?,?,?,?,?,?)",
            (cu['user_id'], kind, msg, str(req.tab or '')[:40],
             json.dumps(safe, ensure_ascii=False), time()))
    _log_event(cu['user_id'], 'feedback', {'kind': kind})
    return {"ok": True}


@app.get("/api/feedback")
def list_feedback(cu: dict = Depends(require_approved)):
    """관리자는 전부, 그 외에는 자기가 보낸 것만 본다."""
    with _db() as conn:
        if cu.get('is_admin'):
            rows = conn.execute(
                "SELECT f.id, f.kind, f.message, f.tab, f.context, f.created_at, f.status, "
                "       COALESCE(NULLIF(u.nickname,''), u.email) AS who "
                "FROM feedback f LEFT JOIN users u ON u.user_id = f.user_id "
                "ORDER BY f.id DESC LIMIT 200").fetchall()
        else:
            rows = conn.execute(
                "SELECT id, kind, message, tab, context, created_at, status, '' AS who "
                "FROM feedback WHERE user_id=? ORDER BY id DESC LIMIT 50",
                (cu['user_id'],)).fetchall()
    return {"items": [dict(r) for r in rows]}


@app.get("/api/ai/quota")
def ai_quota(cu: dict = Depends(require_approved)):
    """현재 유저의 종목분석 티어/월 쿼터 현황 (프론트 버튼 게이팅용)."""
    return _ai_quota_status(cu)

# ─── 관리자 암호 (절대 권한) ─────────────────────────────────────────
# admin 암호로 잠금 해제한 세션만 관리 기능 접근 가능
_admin_sessions: Dict[str, float] = {}  # {user_id: unlock_expires_ts}
_ADMIN_UNLOCK_TTL = 3600  # 1시간

def _admin_pw_hash() -> str:
    with _db() as conn:
        row = conn.execute("SELECT value FROM settings WHERE key='admin_password_hash'").fetchone()
    return row['value'] if row else ''

def _set_admin_pw(password: str):
    h = _hash_password(password)
    with _db() as conn:
        conn.execute("INSERT OR REPLACE INTO settings(key, value) VALUES('admin_password_hash', ?)", (h,))

def _is_admin_unlocked(user_id: str) -> bool:
    exp = _admin_sessions.get(user_id)
    return bool(exp and exp > time())

def require_admin(cu: dict = Depends(get_current_user)) -> dict:
    if not cu.get('is_admin'):
        raise HTTPException(403, "관리자 권한이 필요합니다")
    if not _is_admin_unlocked(cu['user_id']):
        raise HTTPException(401, "관리자 모드가 잠겨 있습니다 - 암호를 입력하세요")
    return cu

class AdminUnlockReq(BaseModel):
    password: str

class AdminSetPwReq(BaseModel):
    current_password: str = ''  # 기존 암호 (변경 시 필수)
    new_password: str

@app.get("/api/admin/status")
def admin_status(cu: dict = Depends(get_current_user)):
    """현재 사용자의 관리자 상태 및 잠금 여부"""
    return {
        'is_admin':      bool(cu.get('is_admin')),
        'unlocked':      _is_admin_unlocked(cu['user_id']) if cu.get('is_admin') else False,
        'password_set':  bool(_admin_pw_hash()),
        'unlock_expires': _admin_sessions.get(cu['user_id']) if cu.get('is_admin') else None,
    }

# ── 예약 작업 건강 상태 (2026-11-07) ─────────────────────────────
# 왜 필요한가: 발굴 스캔이 **3일 넘게 멈춰 있었는데** 앱 안에서는 알 길이 없었다.
# 서버 로그를 읽어야만 알 수 있는 고장은, 로그를 읽지 않는 날에는 없는 고장이다.
# audit_log 에 남은 cron 이벤트를 모아 "마지막으로 돈 때"와 "그때 어땠나"를 준다.
#
# 🟥 "마지막 성공" 하나만 보면 안 된다. 돌다가 실패하는 것과 아예 안 도는 것은
#    고칠 곳이 다르다(전자는 코드, 후자는 crontab). 시작·성공·실패를 따로 센다.
CRON_JOBS = {
    'discover_scan':  ('발굴 스캔',      24),   # (표시 이름, 기대 주기 시간)
    'macro_brief':    ('시황 브리핑',    12),
    'earnings_alerts': ('실적 알림',     24),
    'refresh_strategy': ('전략 리포트',  24),
    'midterm_scan':   ('중기 국면',      24),
}


# 원장의 job 키 → 사람이 읽는 이름. 키는 호출부에 박혀 있고 이름은 여기에만 있다.
# (같은 이름을 두 곳에 적으면 반드시 어긋난다 — '섹터 규약' 1번과 같은 이유)
AI_JOB_LABELS = {
    'strategy':            '전략 리포트',
    'stock_analysis':      '종목 분석',
    'macro_brief':         '시황 브리핑',
    'macro_brief_note':    '시황 — 내 종목 한 줄',
    'chat':                'AI 비서 대화',
    'portfolio_analyze':   '포트폴리오 진단',
    'weekly_rebalance':    '주간 리밸런싱',
    'assistant_briefing':  '비서 브리핑',
    'principles':          '원칙 정제',
    'youtube':             '유튜브 분석',
    'unknown':             '미분류',
}


@app.get("/api/admin/ai_spend")
def admin_ai_spend(days: int = 30, cu: dict = Depends(require_admin)):
    """이번 달 API 지출 — 작업별.

    왜 필요한가(2026-11-29): 카드에 $16.50 이 세 번 찍히는 동안 어느 기능이
    쓴 돈인지 서버 어디에도 없었다. 콘솔 사용량은 **모델별**로만 갈라 주는데,
    종목 분석과 시황 브리핑은 같은 Sonnet 을 쓴다 — 구별이 안 된다.
    결국 청구서 간격을 역산해서 범인(매일 도는 Opus 전략 리포트)을 찾았다.
    그건 추리지 측정이 아니다.

    🟥 원장은 **배포 시점부터** 쌓인다. 그 전 지출은 여기 없다. 화면이
       '이번 달 $0.4' 라고 말하면 청구서와 어긋나 보이므로, 집계 시작 시각을
       같이 돌려준다 — 숫자를 줄 때는 기간도 같이 준다(숫자 규약 1번).
    """
    days = max(1, min(int(days or 30), 365))
    now = time()
    since = now - days * 86400
    month_start = _month_start_epoch()

    with _db() as conn:
        first = conn.execute("SELECT MIN(ts) AS t FROM ai_spend").fetchone()
        by_job = conn.execute(
            "SELECT job, model, COUNT(*) AS calls,"
            " SUM(input_tokens) AS tin, SUM(output_tokens) AS tout,"
            " SUM(cache_read) AS tcr, SUM(web_searches) AS tsearch,"
            " SUM(cost_usd) AS usd, MAX(ts) AS last_ts"
            " FROM ai_spend WHERE ts >= ?"
            " GROUP BY job, model ORDER BY usd DESC", (since,)).fetchall()
        month = conn.execute(
            "SELECT COUNT(*) AS calls, COALESCE(SUM(cost_usd), 0) AS usd"
            " FROM ai_spend WHERE ts >= ?", (month_start,)).fetchone()
        daily = conn.execute(
            "SELECT CAST((ts - ?) / 86400 AS INTEGER) AS bucket,"
            " COALESCE(SUM(cost_usd), 0) AS usd"
            " FROM ai_spend WHERE ts >= ? GROUP BY bucket ORDER BY bucket",
            (since, since)).fetchall()

    total = sum(float(r['usd'] or 0) for r in by_job) or 0.0
    jobs = [{
        'job':      r['job'],
        'label':    AI_JOB_LABELS.get(r['job'], r['job']),
        'model':    r['model'],
        'calls':    r['calls'],
        'input':    int(r['tin'] or 0),
        'output':   int(r['tout'] or 0),
        'cache_read': int(r['tcr'] or 0),
        'searches': int(r['tsearch'] or 0),
        'usd':      round(float(r['usd'] or 0), 4),
        'pct':      round(float(r['usd'] or 0) / total * 100) if total else 0,
        'last_h':   round((now - r['last_ts']) / 3600, 1) if r['last_ts'] else None,
    } for r in by_job]

    return {
        'mode':        _ai_cron_mode(),
        'since_days':  days,
        'ledger_from': (first['t'] if first and first['t'] else None),
        'month_label': datetime.now().strftime('%Y-%m'),
        'month_usd':   round(float(month['usd'] or 0), 4),
        'month_calls': int(month['calls'] or 0),
        'window_usd':  round(total, 4),
        'jobs':        jobs,
        'daily':       [{'day': int(r['bucket']), 'usd': round(float(r['usd'] or 0), 4)}
                        for r in daily],
        # 이 작업들은 수기 모드에서 돈을 쓰지 않는다. 화면이 무엇이 멈추는지 밝힌다.
        'paused_jobs': ['refresh_strategy', 'macro_brief',
                        'weekly_rebalance', 'refresh_holdings_analysis'],
    }


class AiCronModeReq(BaseModel):
    mode: str


@app.post("/api/admin/ai_cron_mode")
def admin_set_ai_cron_mode(req: AiCronModeReq, cu: dict = Depends(require_admin)):
    """AI 예약 작업 자동/수기 전환. 기본은 수기 — 돈이 나가는 쪽이 기본일 수 없다."""
    mode = 'auto' if str(req.mode or '').strip() == 'auto' else 'manual'
    with _db() as conn:
        conn.execute("INSERT OR REPLACE INTO settings (key, value) VALUES (?,?)",
                     (AI_CRON_MODE_KEY, mode))
    _log_event(cu.get('user_id', '?'), 'ai_cron_mode_changed', {'mode': mode})
    return {'mode': mode}


@app.get("/api/admin/cron_health")
def admin_cron_health(cu: dict = Depends(require_admin)):
    """예약 작업이 **실제로 돌고 있는가.**

    기대 주기의 1.5배를 넘겨 소식이 없으면 'stale'. 1.5배인 이유: 한 번 거르는
    것은 흔하고(일시적 네트워크·OOM), 두 번째부터가 신호다.
    """
    now = time()
    with _db() as conn:
        rows = conn.execute(
            "SELECT event_type, ts, details FROM audit_log "
            "WHERE event_type LIKE 'cron_%' OR event_type LIKE 'discover_scan%' "
            "ORDER BY ts DESC LIMIT 400").fetchall()

    seen: dict = {}
    for r in rows:
        et = r['event_type']
        for key in CRON_JOBS:
            if key not in et:
                continue
            kind = ('failed' if et.endswith('_failed')
                    else 'start' if et.endswith('_start') else 'done')
            slot = seen.setdefault(key, {})
            if kind not in slot:
                try:
                    det = json.loads(r['details'] or '{}')
                except Exception:
                    det = {}
                slot[kind] = {'ts': r['ts'], 'ago_h': round((now - r['ts']) / 3600, 1),
                              'details': det}
            break

    out = []
    for key, (label, period_h) in CRON_JOBS.items():
        slot = seen.get(key) or {}
        done = slot.get('done')
        started = slot.get('start')
        failed = slot.get('failed')
        last_ok_h = done['ago_h'] if done else None
        if last_ok_h is None:
            status = 'never'          # 기록 자체가 없다 — 배선이 안 됐거나 로깅 전
        elif last_ok_h > period_h * 1.5:
            status = 'stale'
        else:
            status = 'ok'
        # 돌긴 했는데 끝나지 않았다면(시작 기록이 성공보다 최근) 중간에 죽은 것이다
        if started and done and started['ts'] > done['ts']:
            status = 'died_midway' if (now - started['ts']) > 3600 else 'running'
        out.append({
            'job': key, 'label': label, 'period_h': period_h, 'status': status,
            'last_ok_h': last_ok_h,
            'last_start_h': started['ago_h'] if started else None,
            'last_fail_h': failed['ago_h'] if failed else None,
            'last_fail': (failed or {}).get('details'),
            'last_ok_details': (done or {}).get('details'),
        })

    # 발굴 스캔은 결과물 시각이 따로 있다 — 이벤트가 없어도 이건 믿을 수 있다.
    with _db() as conn:
        row = conn.execute(
            "SELECT MAX(computed_at) AS t FROM discovery_scores").fetchone()
    scan_age_h = (round((now - float(row['t'])) / 3600, 1)
                  if row and row['t'] else None)

    return {'jobs': out, 'discover_data_age_h': scan_age_h,
            'note': ('로깅은 2026-11-07 부터 쌓인다 — 그 전 실행은 기록이 없어 '
                     "'never' 로 보인다. discover_data_age_h 는 그 전에도 믿을 수 있다.")}


@app.post("/api/admin/unlock")
def admin_unlock(req: AdminUnlockReq, cu: dict = Depends(get_current_user)):
    """admin 암호를 검증하고 세션 해제 (1시간 유효)"""
    if not cu.get('is_admin'):
        raise HTTPException(403, "관리자 권한이 없습니다")
    pw_hash = _admin_pw_hash()
    if not pw_hash:
        raise HTTPException(400, "관리자 암호가 설정되지 않았습니다 - 먼저 설정해주세요")
    if not _verify_password(req.password, pw_hash):
        raise HTTPException(401, "관리자 암호가 일치하지 않습니다")
    _admin_sessions[cu['user_id']] = time() + _ADMIN_UNLOCK_TTL
    return {'ok': True, 'unlock_expires': _admin_sessions[cu['user_id']]}

@app.post("/api/admin/lock")
def admin_lock(cu: dict = Depends(get_current_user)):
    """현재 세션의 관리자 모드 해제"""
    _admin_sessions.pop(cu['user_id'], None)
    return {'ok': True}

@app.post("/api/admin/set-password")
def admin_set_password(req: AdminSetPwReq, cu: dict = Depends(get_current_user)):
    """관리자 암호 최초 설정 또는 변경 (is_admin 필수)"""
    if not cu.get('is_admin'):
        raise HTTPException(403, "관리자 권한이 없습니다")
    if len(req.new_password) < 6:
        raise HTTPException(400, "새 암호는 6자 이상이어야 합니다")
    existing = _admin_pw_hash()
    if existing:
        # 변경: 기존 암호 검증 필요
        if not _verify_password(req.current_password, existing):
            raise HTTPException(401, "현재 관리자 암호가 일치하지 않습니다")
    _set_admin_pw(req.new_password)
    _admin_sessions[cu['user_id']] = time() + _ADMIN_UNLOCK_TTL  # 설정 직후 자동 해제
    return {'ok': True}

# ─── 프로필 업데이트 (닉네임 변경) ─────────────────────────────────────
class ProfileUpdateReq(BaseModel):
    nickname: str

@app.put("/api/auth/profile")
def update_profile(req: ProfileUpdateReq, cu: dict = Depends(get_current_user)):
    nick = (req.nickname or '').strip()[:30]
    if not nick:
        raise HTTPException(400, "닉네임은 비워둘 수 없습니다")
    with _db() as conn:
        conn.execute("UPDATE users SET nickname=? WHERE user_id=?", (nick, cu['user_id']))
    return {"ok": True, "nickname": nick}

# ─── 사용자 관리 (admin 전용) ─────────────────────────────────────────
@app.get("/api/admin/users")
def list_users(cu: dict = Depends(require_admin)):
    """사용자 목록 조회 — admin 잠금 해제 필수. 가입 승인 상태/AI 권한/활동 지표 포함."""
    with _db() as conn:
        rows = conn.execute(
            "SELECT u.user_id, u.email, u.name, u.nickname, u.is_admin, u.created_at, "
            "u.status, u.ai_enabled, u.last_seen_at, u.login_count, u.ai_call_count, u.approved_at, "
            "(SELECT COUNT(*) FROM portfolios p WHERE p.user_id=u.user_id) AS holdings, "
            "(SELECT COUNT(*) FROM watchlist w WHERE w.user_id=u.user_id) AS watchlist_cnt "
            "FROM users u ORDER BY "
            "CASE u.status WHEN 'pending' THEN 0 WHEN 'approved' THEN 1 ELSE 2 END, "
            "u.created_at DESC"
        ).fetchall()
    return {
        'is_admin': True,
        'users': [
            {
                'user_id':       r['user_id'],
                'email':         r['email'],
                'name':          r['name'],
                'nickname':      r['nickname'] or r['name'],
                'is_admin':      bool(r['is_admin']),
                'created_at':    r['created_at'],
                'holdings':      r['holdings'],
                'watchlist':     r['watchlist_cnt'],
                'status':        r['status'],
                'ai_enabled':    bool(r['ai_enabled']),
                'last_seen_at':  r['last_seen_at'],
                'login_count':   r['login_count'],
                'ai_call_count': r['ai_call_count'],
                'approved_at':   r['approved_at'],
            } for r in rows
        ]
    }


class InviteCodeReq(BaseModel):
    code: str = ''

@app.get("/api/admin/invite_code")
def get_invite_code(cu: dict = Depends(require_admin)):
    """현재 공통 초대 코드 조회 (admin). 빈 값이면 게이트 비활성."""
    with _db() as conn:
        row = conn.execute("SELECT value FROM settings WHERE key='invite_code'").fetchone()
    code = ((row['value'] if row else '') or '').strip()
    return {'code': code, 'enabled': bool(code)}

@app.put("/api/admin/invite_code")
def set_invite_code(req: InviteCodeReq, cu: dict = Depends(require_admin)):
    """공통 초대 코드 설정/변경 (admin). 빈 값으로 저장하면 게이트 해제(누구나 가입)."""
    code = (req.code or '').strip()
    with _db() as conn:
        conn.execute("INSERT OR REPLACE INTO settings(key,value) VALUES('invite_code',?)", (code,))
    _log_event(cu['user_id'], 'admin_set_invite_code', {'enabled': bool(code)})
    return {'ok': True, 'enabled': bool(code), 'code': code}


class UserActionReq(BaseModel):
    reason: str = ''


def _admin_target_user(user_id: str) -> sqlite3.Row:
    with _db() as conn:
        row = conn.execute("SELECT * FROM users WHERE user_id=?", (user_id,)).fetchone()
    if not row:
        raise HTTPException(404, "사용자를 찾을 수 없습니다")
    return row


@app.post("/api/admin/users/{user_id}/approve")
def admin_approve(user_id: str, req: UserActionReq = UserActionReq(),
                  cu: dict = Depends(require_admin)):
    """가입 승인 — pending → approved 전환 + 기본 계좌 시드."""
    target = _admin_target_user(user_id)
    if target['status'] == 'approved':
        return {'ok': True, 'already': True}
    with _db() as conn:
        conn.execute(
            "UPDATE users SET status='approved', approved_at=? WHERE user_id=?",
            (time(), user_id)
        )
    _seed_default_accounts(user_id)
    _log_event(cu['user_id'], 'admin_approve_user', {
        'target_user': user_id, 'target_email': target['email'], 'reason': req.reason})
    return {'ok': True, 'user_id': user_id, 'status': 'approved'}


@app.post("/api/admin/users/{user_id}/reject")
def admin_reject(user_id: str, req: UserActionReq = UserActionReq(),
                 cu: dict = Depends(require_admin)):
    """가입 거부 — pending → rejected 전환."""
    target = _admin_target_user(user_id)
    if target['user_id'] == cu['user_id']:
        raise HTTPException(400, "자신을 거부할 수 없습니다")
    with _db() as conn:
        conn.execute("UPDATE users SET status='rejected' WHERE user_id=?", (user_id,))
        # 활성 세션 삭제
        conn.execute("DELETE FROM sessions WHERE user_id=?", (user_id,))
    _log_event(cu['user_id'], 'admin_reject_user', {
        'target_user': user_id, 'target_email': target['email'], 'reason': req.reason})
    return {'ok': True, 'user_id': user_id, 'status': 'rejected'}


@app.post("/api/admin/users/{user_id}/suspend")
def admin_suspend(user_id: str, req: UserActionReq = UserActionReq(),
                  cu: dict = Depends(require_admin)):
    """일시 정지 — approved → suspended."""
    target = _admin_target_user(user_id)
    if target['user_id'] == cu['user_id']:
        raise HTTPException(400, "자신을 정지할 수 없습니다")
    with _db() as conn:
        conn.execute("UPDATE users SET status='suspended' WHERE user_id=?", (user_id,))
        conn.execute("DELETE FROM sessions WHERE user_id=?", (user_id,))
    _log_event(cu['user_id'], 'admin_suspend_user', {
        'target_user': user_id, 'target_email': target['email'], 'reason': req.reason})
    return {'ok': True, 'user_id': user_id, 'status': 'suspended'}


@app.post("/api/admin/users/{user_id}/reinstate")
def admin_reinstate(user_id: str, cu: dict = Depends(require_admin)):
    """정지 해제 — suspended/rejected → approved."""
    target = _admin_target_user(user_id)
    with _db() as conn:
        conn.execute("UPDATE users SET status='approved' WHERE user_id=?", (user_id,))
    _log_event(cu['user_id'], 'admin_reinstate_user', {
        'target_user': user_id, 'target_email': target['email']})
    return {'ok': True, 'user_id': user_id, 'status': 'approved'}


class AiToggleReq(BaseModel):
    enabled: bool


@app.post("/api/admin/users/{user_id}/ai-toggle")
def admin_ai_toggle(user_id: str, req: AiToggleReq, cu: dict = Depends(require_admin)):
    """AI 사용 권한 부여/회수 (비용 발생 기능 게이트)."""
    target = _admin_target_user(user_id)
    with _db() as conn:
        conn.execute(
            "UPDATE users SET ai_enabled=? WHERE user_id=?",
            (1 if req.enabled else 0, user_id)
        )
    _log_event(cu['user_id'], 'admin_ai_toggle', {
        'target_user': user_id, 'target_email': target['email'], 'enabled': req.enabled})
    return {'ok': True, 'user_id': user_id, 'ai_enabled': req.enabled}


class PromoteReq(BaseModel):
    is_admin: bool


@app.post("/api/admin/users/{user_id}/promote")
def admin_promote(user_id: str, req: PromoteReq, cu: dict = Depends(require_admin)):
    """관리자 권한 부여/회수. 자기 자신 권한 회수는 불가."""
    target = _admin_target_user(user_id)
    if not req.is_admin and target['user_id'] == cu['user_id']:
        raise HTTPException(400, "자신의 관리자 권한을 회수할 수 없습니다 — 다른 관리자에게 부탁하세요")
    with _db() as conn:
        conn.execute("UPDATE users SET is_admin=? WHERE user_id=?",
                     (1 if req.is_admin else 0, user_id))
    _log_event(cu['user_id'], 'admin_promote', {
        'target_user': user_id, 'target_email': target['email'], 'is_admin': req.is_admin})
    return {'ok': True, 'user_id': user_id, 'is_admin': req.is_admin}


@app.delete("/api/admin/users/{user_id}")
def admin_delete_user(user_id: str, cu: dict = Depends(require_admin)):
    """사용자 완전 삭제 (자기 자신 불가). 모든 데이터 cascading 삭제."""
    target = _admin_target_user(user_id)
    if target['user_id'] == cu['user_id']:
        raise HTTPException(400, "자신을 삭제할 수 없습니다")
    with _db() as conn:
        conn.execute("DELETE FROM portfolios WHERE user_id=?", (user_id,))
        conn.execute("DELETE FROM watchlist WHERE user_id=?", (user_id,))
        conn.execute("DELETE FROM sessions WHERE user_id=?", (user_id,))
        conn.execute("DELETE FROM accounts WHERE user_id=?", (user_id,))
        conn.execute("DELETE FROM metrics_cache WHERE user_id=?", (user_id,))
        conn.execute("DELETE FROM strategy_cache WHERE user_id=?", (user_id,))
        conn.execute("DELETE FROM users WHERE user_id=?", (user_id,))
    _log_event(cu['user_id'], 'admin_delete_user', {
        'target_user': user_id, 'target_email': target['email']})
    return {'ok': True}


@app.get("/api/admin/stats")
def admin_stats(cu: dict = Depends(require_admin)):
    """앱 사용 현황 — 사용자 수·로그인·AI 호출 집계."""
    now = time()
    with _db() as conn:
        totals = conn.execute(
            "SELECT "
            "  COUNT(*) AS total_users, "
            "  SUM(CASE WHEN status='pending' THEN 1 ELSE 0 END) AS pending_users, "
            "  SUM(CASE WHEN status='approved' THEN 1 ELSE 0 END) AS approved_users, "
            "  SUM(CASE WHEN status='suspended' THEN 1 ELSE 0 END) AS suspended_users, "
            "  SUM(CASE WHEN status='rejected' THEN 1 ELSE 0 END) AS rejected_users, "
            "  SUM(CASE WHEN ai_enabled=1 THEN 1 ELSE 0 END) AS ai_enabled_users, "
            "  SUM(CASE WHEN is_admin=1 THEN 1 ELSE 0 END) AS admin_users, "
            "  SUM(login_count) AS total_logins, "
            "  SUM(ai_call_count) AS total_ai_calls "
            "FROM users"
        ).fetchone()
        active_24h = conn.execute(
            "SELECT COUNT(*) AS c FROM users WHERE last_seen_at > ?",
            (now - 86400,)
        ).fetchone()['c']
        active_7d = conn.execute(
            "SELECT COUNT(*) AS c FROM users WHERE last_seen_at > ?",
            (now - 86400 * 7,)
        ).fetchone()['c']
        # 일별 가입자 추이 (최근 30일)
        signup_rows = conn.execute(
            "SELECT DATE(created_at) AS d, COUNT(*) AS c FROM users "
            "WHERE created_at >= ? GROUP BY DATE(created_at) ORDER BY d",
            (datetime.fromtimestamp(now - 30 * 86400).isoformat(),)
        ).fetchall()
        # 최근 7일 AI 호출 (audit_log 기반)
        ai_calls_7d = conn.execute(
            "SELECT DATE(ts, 'unixepoch') AS d, COUNT(*) AS c FROM audit_log "
            "WHERE event_type='ai_call' AND ts > ? GROUP BY DATE(ts, 'unixepoch') ORDER BY d",
            (now - 86400 * 7,)
        ).fetchall()
    return {
        'totals': {k: (totals[k] or 0) for k in totals.keys()},
        'active_24h': active_24h,
        'active_7d':  active_7d,
        'signup_trend':   [{'date': r['d'], 'count': r['c']} for r in signup_rows],
        'ai_call_trend':  [{'date': r['d'], 'count': r['c']} for r in ai_calls_7d],
    }


@app.get("/api/admin/audit-log")
def admin_audit_log(limit: int = 50, event_type: str = '', cu: dict = Depends(require_admin)):
    """최근 활동 로그 (가입·로그인·AI 호출·관리자 액션 등)."""
    limit = min(max(limit, 1), 500)
    with _db() as conn:
        if event_type:
            rows = conn.execute(
                "SELECT a.id, a.ts, a.user_id, a.event_type, a.details, u.email "
                "FROM audit_log a LEFT JOIN users u ON u.user_id=a.user_id "
                "WHERE a.event_type=? ORDER BY a.ts DESC LIMIT ?",
                (event_type, limit)
            ).fetchall()
        else:
            rows = conn.execute(
                "SELECT a.id, a.ts, a.user_id, a.event_type, a.details, u.email "
                "FROM audit_log a LEFT JOIN users u ON u.user_id=a.user_id "
                "ORDER BY a.ts DESC LIMIT ?",
                (limit,)
            ).fetchall()
    return {
        'events': [
            {
                'id': r['id'], 'ts': r['ts'],
                'user_id': r['user_id'], 'email': r['email'] or '',
                'event_type': r['event_type'],
                'details': (lambda d: json.loads(d) if d else {})(r['details']),
            } for r in rows
        ]
    }


# ─── 동적 계좌 (Dynamic Accounts) ─────────────────────────────────────
class AccountUpsertReq(BaseModel):
    key:        str           # 영문/숫자/언더스코어 (예: 'BR_MAIN'); 새 계좌 생성 시 필수
    label:      str           # 사용자에게 보일 한글 라벨 (예: '브라질 메인')
    currency:   str = 'KRW'   # 'KRW' | 'USD' | 'BRL' | 'JPY' 등
    sort_order: int = 0


@app.get("/api/sectors")
def list_sectors():
    """섹터 분류 정본을 그대로 내보낸다 — 신규 종목 등록 드롭다운이 쓴다.

    프런트에 라벨을 다시 적지 않는 이유: 목록이 두 벌이 되면 반드시 어긋난다.
    backend/sectors.py 를 고치면 화면도 같이 바뀐다.
    """
    return {'groups': SECTOR_GROUPS, 'by_group': labels_by_group()}


@app.get("/api/sectors/unknown")
def sectors_unknown(cu: dict = Depends(require_approved)):
    """정본에 없는 라벨을 쓰는 보유 종목 — 미분류 점검의 입력.

    왜 필요한가: 모르는 라벨은 `sector_group()` 이 '기타'로 떨군다. 배분 탭에는
    '기타' 덩어리로 보일 뿐이라 **틀렸다는 사실 자체가 화면에 나타나지 않는다.**
    2026-10-11 에 정본과 함께 `unknown_labels()` 를 만들어 두고도 호출하는 곳이
    없어 11일간 죽은 코드였다 — 돌리지 않는 감지기는 감지기가 아니다.

    `suggestion` 은 ETF 표에 있을 때만 채운다. 개별주의 영어 업종('Technology' 등)은
    종목마다 맞는 중분류가 달라(데이터 소스는 NVDA 에도 'Technology' 를 준다)
    추측하지 않는다 — 고르는 것은 오너의 몫이고, 틀린 제안은 '기타'보다 나쁘다.
    """
    with _db() as conn:
        rows = conn.execute(
            "SELECT account, ticker, name, sector, quantity FROM portfolios "
            "WHERE user_id=? AND quantity > 0", (cu['user_id'],)).fetchall()
    bad   = set(unknown_labels([r['sector'] for r in rows]))
    items = []
    for r in rows:
        sec = (r['sector'] or '').strip()
        if sec and sec not in bad:
            continue                      # 정본에 있는 라벨 — 볼 것 없다
        tkr = (r['ticker'] or '').strip().upper()
        items.append({
            'account':    r['account'],
            'ticker':     r['ticker'],
            'name':       r['name'] or '',
            'sector':     sec,            # 빈칸이면 애초에 안 적힌 것
            'group':      sector_group(sec),
            'suggestion': US_ETF_SECTOR.get(tkr) or KR_ETF_SECTOR.get(tkr) or '',
        })
    # 빈칸을 먼저 — 잘못 적힌 것보다 아예 안 적힌 것이 급하다
    items.sort(key=lambda x: (x['sector'] != '', x['sector'], x['ticker']))
    return {'items': items, 'count': len(items), 'labels': sorted(bad)}


class SectorFixReq(BaseModel):
    ticker:  str = ''
    sector:  str = ''
    account: str = ''      # 비우면 그 티커가 든 모든 계좌


@app.post("/api/sectors/fix")
def sectors_fix(req: SectorFixReq, cu: dict = Depends(require_approved)):
    """한 종목의 섹터만 고친다.

    전체 저장(`PUT /api/portfolio`)을 쓰지 않는 이유: 그것은 포트폴리오를 통째로
    덮어쓴다. 라벨 하나 고치자고 쓰기에는 사고 반경이 너무 크다 — 증권사 임포트가
    표 전체를 덮어써서 계좌 4개 중 마지막 것만 남던 결함이 바로 그 모양이었다.

    정본에 등록된 라벨만 받는다. 자유 입력을 열어 두면 '반도체'와 '반도체 '와
    '반도체(AI)'가 각각 생기고, 그 순간 정본은 정본이 아니게 된다.
    """
    label = (req.sector or '').strip()
    tkr   = (req.ticker or '').strip().upper()
    if not tkr:
        raise HTTPException(400, "ticker 가 필요합니다")
    if label not in LABEL_TO_GROUP or label in LEGACY_ALIASES:
        raise HTTPException(400, f"정본에 없는 섹터입니다: {label or '(빈 값)'}")
    with _db() as conn:
        if req.account:
            cur = conn.execute(
                "UPDATE portfolios SET sector=? "
                "WHERE user_id=? AND UPPER(ticker)=? AND account=?",
                (label, cu['user_id'], tkr, req.account))
        else:
            cur = conn.execute(
                "UPDATE portfolios SET sector=? WHERE user_id=? AND UPPER(ticker)=?",
                (label, cu['user_id'], tkr))
        n = cur.rowcount
    if not n:
        raise HTTPException(404, f"보유 종목에 없습니다: {tkr}")
    return {'ok': True, 'updated': n, 'sector': label, 'group': sector_group(label)}

@app.get("/api/accounts")
def get_accounts(cu: dict = Depends(require_approved)):
    """현재 사용자의 계좌 목록 — 없으면 기본 4종 자동 시드."""
    with _db() as conn:
        rows = conn.execute(
            "SELECT key, label, currency, sort_order, cash, cash_updated_at FROM accounts "
            "WHERE user_id=? ORDER BY sort_order, key",
            (cu['user_id'],)
        ).fetchall()
    if not rows:
        _seed_default_accounts(cu['user_id'])
        with _db() as conn:
            rows = conn.execute(
                "SELECT key, label, currency, sort_order, cash, cash_updated_at FROM accounts "
                "WHERE user_id=? ORDER BY sort_order, key",
                (cu['user_id'],)
            ).fetchall()
    return {'accounts': [dict(r) for r in rows]}


@app.post("/api/accounts")
def add_account(req: AccountUpsertReq, cu: dict = Depends(require_approved)):
    """계좌 추가. key는 영문/숫자/언더스코어로 자동 정규화."""
    key = re.sub(r'[^A-Za-z0-9_]', '_', (req.key or '').upper().strip())[:32]
    if not key:
        raise HTTPException(400, "계좌 키가 비어 있습니다")
    label = (req.label or '').strip()[:30]
    if not label:
        raise HTTPException(400, "계좌 이름이 비어 있습니다")
    currency = (req.currency or 'KRW').upper()[:8]
    try:
        with _db() as conn:
            conn.execute(
                "INSERT INTO accounts(user_id,key,label,currency,sort_order) VALUES(?,?,?,?,?)",
                (cu['user_id'], key, label, currency, req.sort_order)
            )
    except sqlite3.IntegrityError:
        raise HTTPException(400, "동일한 키의 계좌가 이미 있습니다")
    return {'ok': True, 'account': {'key': key, 'label': label, 'currency': currency, 'sort_order': req.sort_order}}


@app.put("/api/accounts/{key}")
def update_account(key: str, req: AccountUpsertReq, cu: dict = Depends(require_approved)):
    """계좌 정보 수정 (key 자체는 변경 불가 — 별도 endpoint 미제공으로 단순화)."""
    label = (req.label or '').strip()[:30]
    if not label:
        raise HTTPException(400, "계좌 이름이 비어 있습니다")
    currency = (req.currency or 'KRW').upper()[:8]
    with _db() as conn:
        cur = conn.execute(
            "UPDATE accounts SET label=?, currency=?, sort_order=? WHERE user_id=? AND key=?",
            (label, currency, req.sort_order, cu['user_id'], key)
        )
    if cur.rowcount == 0:
        raise HTTPException(404, "계좌를 찾을 수 없습니다")
    return {'ok': True}


class AccountCashReq(BaseModel):
    cash: float = 0.0      # 계좌 통화 기준 금액 (USD 계좌면 달러)


@app.put("/api/accounts/{key}/cash")
def update_account_cash(key: str, req: AccountCashReq, cu: dict = Depends(require_approved)):
    """계좌 예수금 갱신.

    금액은 **그 계좌의 통화 기준**이다(USD 계좌면 달러). 원화 환산은 프론트가
    표시 시점 환율로 처리한다 — 서버가 환산해 저장하면 환율이 바뀔 때마다
    과거 입력값이 왜곡된다.

    음수도 허용한다. 미수금·마이너스 잔고가 실제로 존재하기 때문이다.
    """
    try:
        cash = float(req.cash)
    except (TypeError, ValueError):
        raise HTTPException(400, "금액이 올바르지 않습니다")
    if cash != cash or cash in (float('inf'), float('-inf')):   # NaN·무한대 차단
        raise HTTPException(400, "금액이 올바르지 않습니다")
    if abs(cash) > 1e15:
        raise HTTPException(400, "금액이 너무 큽니다")

    now = time()
    with _db() as conn:
        row = conn.execute(
            "SELECT cash, currency FROM accounts WHERE user_id=? AND key=?",
            (cu['user_id'], key)).fetchone()
        if row is None:
            raise HTTPException(404, "계좌를 찾을 수 없습니다")
        prev = float(row['cash'] or 0)
        conn.execute(
            "UPDATE accounts SET cash=?, cash_updated_at=? WHERE user_id=? AND key=?",
            (cash, now, cu['user_id'], key))
        # 값이 실제로 바뀐 때만 남긴다 — 같은 값 저장을 '입금 0원'으로 적으면 소음이다.
        if cash != prev:
            conn.execute(
                "INSERT INTO cash_ledger "
                "(user_id, account, prev, curr, delta, currency, changed_at) "
                "VALUES (?,?,?,?,?,?,?)",
                (cu['user_id'], key, prev, cash, cash - prev,
                 row['currency'] or 'KRW', now))
    return {'ok': True, 'key': key, 'cash': cash,
            'prev': prev, 'delta': round(cash - prev, 2)}


@app.delete("/api/accounts/{key}")
def delete_account(key: str, cu: dict = Depends(require_approved)):
    """계좌 삭제. 해당 계좌에 보유 종목이 있으면 거부."""
    with _db() as conn:
        cnt = conn.execute(
            "SELECT COUNT(*) AS c FROM portfolios WHERE user_id=? AND account=?",
            (cu['user_id'], key)
        ).fetchone()['c']
        if cnt > 0:
            raise HTTPException(400, f"이 계좌에 {cnt}개 종목이 있어 삭제할 수 없습니다 — 먼저 종목을 다른 계좌로 옮기세요")
        conn.execute("DELETE FROM accounts WHERE user_id=? AND key=?", (cu['user_id'], key))
    return {'ok': True}

# ─── 포트폴리오 백업/원복 ─────────────────────────────────────────────
class PortfolioBackup(BaseModel):
    portfolios: dict = {}
    watchlist:  list = []

@app.get("/api/portfolio/backup")
def get_backup(cu: dict = Depends(get_current_user)):
    """최근 자동 백업 스냅샷 조회"""
    with _db() as conn:
        row = conn.execute(
            "SELECT value FROM settings WHERE key=?", (f"backup:{cu['user_id']}",)
        ).fetchone()
    if not row:
        return {"has_backup": False}
    try:
        data = json.loads(row['value'])
        return {"has_backup": True, **data}
    except Exception:
        return {"has_backup": False}

@app.post("/api/portfolio/restore")
def restore_backup(cu: dict = Depends(get_current_user)):
    """최근 백업으로 원복"""
    with _db() as conn:
        row = conn.execute(
            "SELECT value FROM settings WHERE key=?", (f"backup:{cu['user_id']}",)
        ).fetchone()
    if not row:
        raise HTTPException(404, "복원할 백업이 없습니다")
    try:
        data = json.loads(row['value'])
    except Exception:
        raise HTTPException(500, "백업 데이터 파싱 실패")
    _save_user_data(cu['user_id'], {
        'portfolios': data.get('portfolios', {}),
        'watchlist':  data.get('watchlist', []),
    })
    return {"ok": True}

def _stored_api_key() -> str:
    """SQLite settings 테이블에서 Anthropic API 키 반환"""
    with _db() as conn:
        row = conn.execute("SELECT value FROM settings WHERE key='anthropic_key'").fetchone()
    return row['value'] if row else ''

def _ai_error_message(status_code: int, body_excerpt: str = "") -> str:
    """Anthropic API 상태코드를 한국어 사용자 안내로 변환."""
    if status_code == 429:
        return ("AI 요청 한도 초과 (429) — Anthropic API의 분당 토큰/요청 한도를 잠시 넘었습니다. "
                "20~60초 뒤 다시 시도해주세요. 자주 발생하면 console.anthropic.com 에서 사용 한도(Tier)를 확인하세요.")
    if status_code == 401:
        return "API Key 인증 실패 (401) — 관리 탭에서 Anthropic API Key를 다시 확인해주세요."
    if status_code == 400:
        low = (body_excerpt or '').lower()
        # 잔액 소진은 '형식 오류'가 아니다. 2026-09-10~11 며칠 동안 사용자 화면에
        # 영문 JSON 이 그대로 노출되면서 원인까지 틀리게 안내됐다.
        # 원문을 그대로 흘리면 ① 읽을 수 없고 ② 내부 사정이 밖으로 나간다.
        if 'credit balance' in low or 'purchase credits' in low:
            return ("AI 사용량이 모두 소진되었습니다 — 관리자가 크레딧을 충전하면 "
                    "바로 다시 쓸 수 있습니다. 잠시 뒤 다시 시도해 주세요.")
        if 'rate_limit' in low or 'quota' in low:
            return "AI 요청이 몰려 잠시 제한되었습니다 — 1분 뒤 다시 시도해 주세요."
        # 그 밖의 400 은 우리 코드 문제일 가능성이 크다. 사용자에게는 짧게 알리고,
        # 원문은 서버 로그로만 남긴다.
        if body_excerpt:
            print(f"[ai-400] {body_excerpt[:400]}")
        return "AI 요청을 처리하지 못했습니다 (400) — 반복되면 관리자에게 알려 주세요."
    if status_code == 529:
        return "AI 서버 과부하 (529) — Anthropic이 일시적으로 혼잡합니다. 30~90초 뒤 다시 시도해주세요."
    if status_code in (500, 502, 503, 504):
        return f"AI 서버 일시 장애 ({status_code}) — 잠시 후 다시 시도해주세요."
    return f"AI 비서가 잠시 자리를 비웠습니다 ({status_code})"

# 종목당 AI 입력 텍스트(뉴스/공시 등 가변 데이터) 상한 — 페이로드 과대로 인한 API 400/413 방어
MAX_STOCK_PAYLOAD_CHARS = 50_000


def _sanitize_unicode(s):
    """JSON 직렬화 불가 문자(lone surrogate 등)를 제거.

    BeautifulSoup으로 긁은 뉴스/공시 텍스트에 깨진 서로게이트(\\ud800~\\udfff 단독)가
    섞이면 requests의 json.dumps가 'no low surrogate in string' 에러로 400을 유발한다.
    encode('utf-8','ignore') → decode 로 강제 정제."""
    if not isinstance(s, str):
        return s
    return s.encode('utf-8', 'ignore').decode('utf-8', 'ignore')


def _truncate_head(s, limit: int = MAX_STOCK_PAYLOAD_CHARS):
    """텍스트가 limit를 넘으면 상위(최신) 내용만 남기고 잘라냄.

    뉴스/공시는 최신순으로 쌓이므로 앞부분(head)을 유지하고 뒤를 버린다."""
    if not isinstance(s, str) or len(s) <= limit:
        return s
    return s[:limit] + "\n…(이하 생략 — 입력 길이 제한)"


def _sanitize_payload(obj):
    """payload 내 모든 문자열 값을 재귀적으로 유니코드 정제 (json.dumps 전처리)."""
    if isinstance(obj, str):
        return _sanitize_unicode(obj)
    if isinstance(obj, dict):
        return {k: _sanitize_payload(v) for k, v in obj.items()}
    if isinstance(obj, list):
        return [_sanitize_payload(v) for v in obj]
    return obj


# ═══════════════════════════════════════════════════════════════════════════
# API 지출 원장 — 쓴 돈을 쓴 자리에서 적는다 (2026-11-29)
# ═══════════════════════════════════════════════════════════════════════════
# 단가 (USD / 100만 토큰). 출처: Anthropic 공식 가격표 2026-11.
# ⚠ 이 표가 틀리면 원장 전체가 조용히 틀린다. 모델을 바꿀 때 **같이** 고친다.
#   (MODEL_ANALYSIS/DEEP/LIGHT 상수 바로 아래 주석에도 교차 표시를 남겨 뒀다)
AI_PRICES = {
    #                    입력   출력   캐시읽기  캐시쓰기(=입력×1.25)
    "claude-opus-5-5":   (4.00, 20.00, 0.20,    5.00),
    "claude-sonnet-5-5": (2.00, 10.00, 0.10,    2.50),
    "claude-haiku-5-5":  (0.10,  0.50, 0.01,    0.125),
    # 예전 모델 — 과거 기록을 되읽을 때만 쓰인다
    "claude-sonnet-5":   (2.00, 10.00, 0.20,    2.50),
    "claude-haiku-4-5":  (1.00,  5.00, 0.10,    1.25),
}
WEB_SEARCH_USD = 10.0 / 1000      # 검색 1회당 $0.01


def _ai_cost_usd(model: str, usage: dict, searches: int = 0) -> float:
    """토큰 사용량 → 달러. 모르는 모델은 0 이 아니라 Sonnet 단가로 친다.

    0 으로 치면 "새 모델을 썼는데 공짜로 보이는" 최악의 실패가 난다 —
    원장을 보는 이유가 바로 그걸 잡기 위해서다. 모르면 과소평가하지 않는다.
    """
    # 폴백은 MODEL_ANALYSIS 단가. 문자열을 또 박으면 모델을 바꿀 때 둘이 갈라진다.
    pin, pout, pcr, pcw = (AI_PRICES.get(model)
                           or AI_PRICES.get(MODEL_ANALYSIS)
                           or (2.00, 10.00, 0.10, 2.50))
    g = lambda k: int(usage.get(k) or 0)      # noqa: E731
    return round(
        g('input_tokens')                / 1e6 * pin
        + g('output_tokens')             / 1e6 * pout
        + g('cache_read_input_tokens')   / 1e6 * pcr
        + g('cache_creation_input_tokens') / 1e6 * pcw
        + max(0, int(searches or 0)) * WEB_SEARCH_USD,
        6)


def _record_ai_spend(job: str, model: str, usage: dict, searches: int = 0) -> None:
    """한 번의 Claude 호출을 원장에 적는다. **절대 예외를 올리지 않는다.**

    기록이 본 기능을 죽이면 안 된다 — 장부 때문에 전략 리포트가 실패하는 건
    고치려던 문제보다 나쁘다. 실패하면 조용히 넘어가되 이벤트로는 남긴다.
    """
    try:
        usage = usage or {}
        with _db() as conn:
            conn.execute(
                "INSERT INTO ai_spend (ts, job, model, input_tokens, output_tokens,"
                " cache_read, cache_write, web_searches, cost_usd)"
                " VALUES (?,?,?,?,?,?,?,?,?)",
                (time(), (job or 'unknown')[:40], model,
                 int(usage.get('input_tokens') or 0),
                 int(usage.get('output_tokens') or 0),
                 int(usage.get('cache_read_input_tokens') or 0),
                 int(usage.get('cache_creation_input_tokens') or 0),
                 int(searches or 0),
                 _ai_cost_usd(model, usage, searches)))
    except Exception as e:
        try:
            _log_event('__system__', 'ai_spend_write_failed',
                       {'job': job, 'error': str(e)[:160]})
        except Exception:
            pass


# ─── 자동/수기 전환 (2026-11-29, 오너 결정) ──────────────────────────────
# 사용자가 오너 한 명인데 cron 이 매일 Opus 전략 리포트를 만들고 있었다.
# 아무도 안 볼 수 있는 리포트에 월 $11 이 나갔다. "쓸 때 만든다"로 바꾼다.
#
# 🟥 왜 crontab 을 지우지 않고 서버 스위치로 막는가:
#   ① crontab 을 지우면 되돌릴 때 서버에 다시 들어가야 한다. 스위치는 앱에서 끝난다.
#   ② cron 이 계속 깨어나므로 "작업이 살아 있다"는 신호가 끊기지 않는다.
#      발굴 스캔이 25일 동안 조용히 죽어 있던 사고가 **흔적이 없어서** 늦게 발견됐다.
#      건너뛴 것도 기록으로 남는다 — 침묵과 구별된다.
#   ③ 돈은 한 줄도 안 나간다. 비밀키 검사 직후, AI 를 부르기 전에 돌아선다.
AI_CRON_MODE_KEY = 'ai_cron_mode'


def _ai_cron_mode() -> str:
    """'manual'(기본) | 'auto'. 설정이 없으면 manual — 안전한 쪽이 기본값이다."""
    try:
        with _db() as conn:
            row = conn.execute("SELECT value FROM settings WHERE key=?",
                               (AI_CRON_MODE_KEY,)).fetchone()
        return 'auto' if (row and row['value'] == 'auto') else 'manual'
    except Exception:
        return 'manual'


def _skip_if_manual(job: str) -> dict | None:
    """수기 모드면 건너뛸 응답을 돌려준다(= 호출부는 즉시 return). 자동이면 None."""
    if _ai_cron_mode() == 'auto':
        return None
    _log_event('__cron__', 'cron_skipped_manual', {'job': job})
    return {'skipped': 'manual_mode', 'job': job,
            'hint': '관리 탭 → API 지출에서 자동 실행을 켤 수 있습니다'}


def _anthropic_post(payload: dict, api_key: str, timeout: int) -> requests.Response:
    """Anthropic /v1/messages 호출 — 429/529 시 1회 자동 재시도 (Retry-After 헤더 존중, 최대 8초 대기)."""
    url = "https://api.anthropic.com/v1/messages"
    headers = {"x-api-key": api_key, "anthropic-version": "2023-06-01",
               "content-type": "application/json"}
    # json.dumps(requests 내부) 전에 깨진 유니코드를 강제 정제 — 'no low surrogate' 400 차단
    payload = _sanitize_payload(payload)
    resp = requests.post(url, headers=headers, json=payload, timeout=timeout)
    if resp.status_code in (429, 529):
        # Retry-After 헤더가 있으면 그 값(초)을, 없으면 6초 대기. 단 8초로 상한.
        retry_after = 6
        ra_hdr = resp.headers.get("retry-after") or resp.headers.get("Retry-After")
        if ra_hdr:
            try:
                retry_after = min(8, max(2, int(float(ra_hdr))))
            except Exception:
                pass
        sleep(retry_after)
        resp = requests.post(url, headers=headers, json=payload, timeout=timeout)
    return resp


def _call_claude(api_key: str, model: str, prompt: str, max_tokens: int, timeout: int,
                 return_meta: bool = False, system: str | None = None,
                 effort: str | None = None, job: str = ''):
    """Claude API 호출 — system 프롬프트로 순수 JSON 반환 강제. 429/529는 1회 자동 재시도.

    return_meta=True 면 (text, {'stop_reason': ...}) 를 준다.
    2026-11-01: 이 함수가 stop_reason 을 **버리고 있었다.** 길이 상한에서 잘려도
    호출부는 알 길이 없었고, 잘린 JSON 은 파서 4단계를 전부 통과하지 못해
    화면에는 'JSON 파싱 실패'만 떴다 — 진짜 원인(답이 길었다)은 어디에도 없었다.
    """
    payload = {
        "model": model,
        "max_tokens": max_tokens,
        # 기본은 JSON 강제. 산문이 필요한 호출(주간 리밸런싱 알림 등)은 system 을 바꿔
        # 넘긴다 — 2026-11-02 사고: 산문 불릿을 요청했는데 이 시스템 프롬프트가
        # JSON 을 강제해, 알림에 ```json {...}``` 가 통째로 찍혔다.
        "system": system if system else (
            "You are a financial analyst AI. "
            "IMPORTANT: Respond with valid JSON ONLY. "
            "Do NOT use markdown code blocks (no ```json). "
            "Do NOT use actual newline characters inside JSON string values — use a space instead. "
            "Do NOT use unescaped double quotes inside string values. "
            "Your entire response must be a single valid JSON object starting with { and ending with }."
        ),
        "messages": [{"role": "user", "content": prompt}],
    }
    # Opus 5.5 는 effort 기본이 medium 이다(Sonnet 계열은 high). 품질이 결과물인
    # 자리에서는 명시해야 한다 — 안 적으면 조용히 한 단계 낮게 돈다.
    if effort:
        payload["output_config"] = {"effort": effort}
    resp = _anthropic_post(payload, api_key, timeout)
    if resp.status_code != 200:
        body_excerpt = ""
        try:
            body_excerpt = (resp.json().get("error") or {}).get("message", "") or resp.text[:200]
        except Exception:
            body_excerpt = resp.text[:200]
        raise HTTPException(resp.status_code, _ai_error_message(resp.status_code, body_excerpt))

    # 2026-10-11: 여기가 `resp.json()["content"][0]["text"]` 한 줄이었다.
    # content[0] 이 text 블록이 아니면(thinking 등) KeyError 가 나고, 그 str(e) 는
    # 따옴표 붙은 'text' 한 단어다 — 화면에 빨간 'text' 만 뜨던 것이 이것이다.
    # 아래 _call_claude_with_search 는 "응답에 블록이 여러 개 온다"는 걸 이미 알고
    # 처리하고 있었는데, 이 함수만 첫 블록을 맹신했다.
    # 마지막 text 블록을 쓰는 이유도 같다 — 앞쪽 블록은 추론 과정일 수 있고,
    # 최종 JSON 은 늘 마지막 text 블록에 온다.
    data = resp.json()
    # 본문을 꺼내기 **전에** 적는다. 아래 파싱이 실패해도 돈은 이미 나갔다 —
    # 실패한 호출이 원장에서 빠지면 "청구서보다 장부가 적은" 상태가 된다.
    _record_ai_spend(job or 'unknown', model, data.get('usage') or {})
    texts = [b.get("text", "") for b in (data.get("content") or [])
             if isinstance(b, dict) and b.get("type") == "text"]
    texts = [t for t in texts if t.strip()]
    if not texts:
        kinds = ", ".join(sorted({b.get("type", "?") for b in (data.get("content") or [])
                                  if isinstance(b, dict)})) or "(빈 응답)"
        stop = data.get("stop_reason") or "?"
        raise HTTPException(502, "AI 응답에 본문이 없습니다 — 받은 블록: "
                                 f"{kinds} / stop_reason: {stop}. 잠시 후 다시 시도해주세요.")
    if return_meta:
        return texts[-1], {'stop_reason': data.get('stop_reason') or '',
                           'usage': data.get('usage') or {}}
    return texts[-1]


def _call_claude_with_search(api_key: str, model: str, prompt: str,
                             max_tokens: int = 8192, max_searches: int = 4,
                             timeout: int = 180,
                             errors_out: list | None = None,
                             job: str = '') -> tuple[str, list]:
    """Claude API 호출 + web_search 도구 사용. (마지막 텍스트 블록, 인용 출처 리스트) 반환.

    중요: web_search를 쓰면 응답에 thinking-text 블록이 여러 개 포함됨.
    JSON 응답만 안정적으로 추출하기 위해 '마지막 text 블록'을 우선 반환한다.
    429/529는 1회 자동 재시도 (Retry-After 존중).
    """
    payload = {
        "model": model,
        "max_tokens": max_tokens,
        "tools": [{
            # 2026-11-03: 모델을 Sonnet 5.5 로 올리며 신형 변종으로. 구형도 동작하지만
            # 신형은 동적 필터링이 들어 있다. (Haiku 계열은 신형 미지원 — 거긴 웹 검색을 안 쓴다.)
            "type": "web_search_20260209",
            "name": "web_search",
            "max_uses": max_searches,
            # 🟥 2026-11-05: `_20260209` 는 `allowed_callers` 기본값이
            #   ["code_execution_20260120"] 다 — 검색이 **코드 실행 안에서** 돌며
            #   결과를 걸러 준다(동적 필터링). 그 경로가 provisioning 에 실패하면
            #   검색 자체가 에러 블록으로 돌아온다. 실제로 시황 브리핑이
            #   "검색 도구 오류"를 본문에 적어 내보냈다.
            #   우리는 CPI·기준금리 같은 **짧은 사실 3개**만 찾는다. 결과를 걸러 줄
            #   만큼 양이 많지 않아 동적 필터링의 이득이 없다. 직접 호출로 고정한다.
            "allowed_callers": ["direct"],
        }],
        "system": (
            "You are a senior equity research analyst writing in KOREAN.\n"
            "Use the web_search tool to gather recent factual data, then produce ONE final JSON answer.\n"
            "STRICT RULES for the FINAL response:\n"
            "1. The final response MUST be a single valid JSON object — nothing before {, nothing after }.\n"
            "2. Do NOT include any reasoning, search notes, English narration, or markdown fences.\n"
            "3. ALL field values inside the JSON must be written in Korean (한국어). "
            "   Numbers, percentages, currency symbols, ticker symbols are allowed as-is.\n"
            "4. Inside JSON string values, replace actual newlines with a space, escape any double quotes.\n"
            "5. If a fact is not confirmed by search, write '확인 필요' for that field — never fabricate."
        ),
        "messages": [{"role": "user", "content": prompt}],
    }
    resp = _anthropic_post(payload, api_key, timeout)
    if resp.status_code != 200:
        body_excerpt = ""
        try:
            body_excerpt = (resp.json().get("error") or {}).get("message", "") or resp.text[:200]
        except Exception:
            body_excerpt = resp.text[:200]
        raise HTTPException(resp.status_code, _ai_error_message(resp.status_code, body_excerpt))

    data = resp.json()
    # 원장 기록 — 검색은 토큰과 별도로 과금된다($10/1,000회). usage 안의
    # server_tool_use.web_search_requests 가 **실제로 돈 횟수**다. max_uses 는
    # 상한일 뿐이라 그걸로 세면 늘 과대계상된다.
    _usage = data.get('usage') or {}
    _searches = int(((_usage.get('server_tool_use') or {}).get('web_search_requests')) or 0)
    _record_ai_spend(job or 'unknown', model, _usage, _searches)
    text_blocks: list[str] = []   # 모든 text 블록 순서대로
    citations: list[dict] = []
    seen_urls: set[str] = set()
    search_errors: list[str] = []   # web_search 가 in-band 로 돌려주는 오류 코드

    for block in data.get("content", []):
        btype = block.get("type")
        if btype == "text":
            text_blocks.append(block.get("text", ""))
            for cit in (block.get("citations") or []):
                if cit.get("type") in ("web_search_result_location", "web_fetch_result_location"):
                    url = cit.get("url", "")
                    if url and url not in seen_urls:
                        seen_urls.add(url)
                        citations.append({
                            "title":   (cit.get("title") or "")[:140],
                            "url":     url,
                            "snippet": (cit.get("cited_text") or "")[:240],
                        })
        elif btype == "web_search_tool_result":
            # 🟥 검색이 실패하면 content 가 **리스트가 아니라 객체**로 온다
            #   ({"type": "web_search_tool_result_error", "error_code": ...}).
            #   예전 코드는 그냥 `for r in content` 를 돌았다 — dict 를 순회하면
            #   키 문자열이 나오고 `r.get` 에서 조용히 넘어간다. 그래서 검색이
            #   통째로 실패해도 **아무 데도 기록되지 않았고**, 유일한 흔적은
            #   모델이 본문에 쓴 "검색 도구 오류" 한 줄이었다(2026-11-05).
            #   HTTP 는 200 이라 예외도 안 난다.
            _c = block.get("content")
            if isinstance(_c, dict):
                if _c.get("type") == "web_search_tool_result_error":
                    search_errors.append(_c.get("error_code") or "unknown")
                continue
            for r in (_c or []):
                if not isinstance(r, dict):
                    continue
                if r.get("type") == "web_search_result":
                    url = r.get("url", "")
                    if url and url not in seen_urls:
                        seen_urls.add(url)
                        citations.append({
                            "title":   (r.get("title") or "")[:140],
                            "url":     url,
                            "snippet": "",
                        })

    # 마지막 text 블록을 우선 반환 (web_search 사용 시 그것이 최종 JSON)
    # 만약 마지막 블록이 너무 짧거나 JSON처럼 안 보이면, 마지막 '{...}' 블록을 모든 text 합본에서 추출
    final_text = text_blocks[-1].strip() if text_blocks else ""
    if not (final_text.startswith("{") and final_text.endswith("}")):
        merged = "\n".join(text_blocks)
        # 가장 마지막 '{...}' 매치 (greedy, multi-line)
        matches = list(re.finditer(r'\{[\s\S]*\}', merged))
        if matches:
            final_text = matches[-1].group()
        else:
            final_text = merged   # 최후의 수단 — 파서에서 처리

    # 검색 오류를 **호출부에 돌려준다.** 반환 튜플을 늘리면 기존 호출부가 전부
    # 깨지므로 선택적 출력 리스트로 받는다(넘기지 않은 호출부는 그대로 동작).
    # 🟥 로그에도 남긴다 — 넘기지 않은 호출부에서 검색이 죽어도 흔적은 남아야 한다.
    if search_errors:
        if errors_out is not None:
            errors_out.extend(search_errors)
        try:
            _log_event('__ai__', 'web_search_error',
                       {'model': model, 'codes': search_errors[:5]})
        except Exception:
            pass

    return final_text, citations

def _parse_claude_json(text: str) -> dict:
    """Claude 응답 → dict 변환. 4단계 시도."""
    candidates = [text]
    m = re.search(r'\{.*\}', text, re.DOTALL)
    if m and m.group() != text:
        candidates.append(m.group())

    # 선언이 '-> dict' 다. 스칼라나 리스트를 통과시키면 호출부가 전부
    # result['x'] = ... 를 하므로 **엉뚱한 자리에서** TypeError 로 터진다.
    # (2026-11-01 확인: 'null' 한 단어가 그대로 None 이 되어 나갔다.)
    def _obj(v):
        if isinstance(v, dict):
            return v
        raise ValueError('JSON 최상위가 객체가 아니다')

    for raw in candidates:
        # 시도 1: 직접 파싱
        try:
            return _obj(json.loads(raw))
        except Exception:
            pass

        # 시도 2: 문자열 안의 제어문자만 공백으로 치환 (상태머신)
        try:
            out, in_str, i = [], False, 0
            while i < len(raw):
                c = raw[i]
                if c == '\\' and in_str and i + 1 < len(raw):
                    out.append(c); out.append(raw[i+1]); i += 2; continue
                if c == '"':
                    in_str = not in_str
                elif in_str and ord(c) < 0x20:
                    out.append(' '); i += 1; continue
                out.append(c); i += 1
            return _obj(json.loads(''.join(out)))
        except Exception:
            pass

        # 시도 3: 공격적 — 모든 제어문자 공백 치환
        try:
            return _obj(json.loads(re.sub(r'[\x00-\x1f\x7f]', ' ', raw)))
        except Exception:
            pass

        # 시도 4: max_tokens 잘림 대응 — 마지막 완전한 '}'까지 잘라서 닫기 시도
        try:
            # 열린 중괄호/대괄호 수를 추적해 마지막 완전한 위치 찾기
            cleaned = re.sub(r'[\x00-\x1f\x7f]', ' ', raw)
            depth = 0
            last_complete = -1
            in_s, i = False, 0
            while i < len(cleaned):
                c = cleaned[i]
                if c == '\\' and in_s:
                    i += 2; continue
                if c == '"':
                    in_s = not in_s
                elif not in_s:
                    if c in '{[':
                        depth += 1
                    elif c in '}]':
                        depth -= 1
                        if depth == 0:
                            last_complete = i
                i += 1
            if last_complete > 0:
                return _obj(json.loads(cleaned[:last_complete + 1]))
        except Exception:
            pass

        # 시도 5: **끊긴 응답 되살리기** (2026-11-01).
        # 시도 4 는 "완결된 최상위 객체가 어딘가에 있다"를 전제한다. 길이 상한에서
        # 잘린 응답에는 그런 것이 없다 — depth 가 0 으로 돌아오지 않아 통째로 실패했다.
        # 여기서는 반대로 **끝에서부터 거슬러 올라가며** 값이 온전히 끝난 지점을 찾아
        # 거기서 자르고, 열려 있던 괄호를 닫아 준다. 뒷부분은 잃지만 앞부분은 살린다.
        # 잃은 사실을 숨기지 않으려고 '_truncated' 를 표시해 호출부가 알리게 한다.
        try:
            salvaged = _salvage_truncated_json(raw)
            if salvaged is not None:
                return salvaged
        except Exception:
            pass

    raise ValueError(f"JSON 파싱 실패 (text[:80]={text[:80]!r})")


def _salvage_truncated_json(raw: str):
    """길이 상한에서 잘린 JSON 을 **앞부분만이라도** 살린다. 못 살리면 None.

    되살린 결과에는 `_truncated: True` 를 넣는다 — 잘린 답을 완성된 답처럼
    보여주지 않기 위해서다(🟥 AI 응답 파싱 규약). 값을 조용히 지어내지 않는다.
    """
    cleaned = re.sub(r'[\x00-\x1f\x7f]', ' ', raw).strip()
    if not cleaned.startswith('{'):
        return None

    # 한 번 훑으며 "값이 온전히 끝난 지점"과 그때 열려 있던 괄호를 기록한다.
    cuts: list[tuple[int, tuple]] = []
    stack: list[str] = []
    in_s = esc = False
    for i, c in enumerate(cleaned):
        if in_s:
            if esc:
                esc = False
            elif c == '\\':
                esc = True
            elif c == '"':
                in_s = False
                cuts.append((i + 1, tuple(stack)))      # 문자열 값이 끝난 자리
            continue
        if c == '"':
            in_s = True
        elif c in '{[':
            stack.append('}' if c == '{' else ']')
        elif c in '}]':
            if stack:
                stack.pop()
            cuts.append((i + 1, tuple(stack)))          # 객체·배열이 닫힌 자리
    # ① 문자열 **한가운데서** 끊긴 경우 — 가장 흔하다(오너 사례 2026-11-01).
    #    살릴 '완결된 값'이 하나도 없으므로 아래 ②로는 못 건진다.
    #    문장을 닫아서라도 살린다. 반 토막 문장을 버리고 리포트 전체를 잃는 것보다
    #    낫다 — 다만 말줄임표를 붙여 **읽는 사람이 잘렸음을 보게** 한다.
    if in_s:
        head = cleaned.rstrip()
        if head.endswith('\\'):         # 이스케이프가 반쪽 — 떼어낸다
            head = head[:-1]
        candidate = head + '…"' + ''.join(reversed(stack))
        try:
            obj = json.loads(candidate)
            if isinstance(obj, dict) and obj:
                obj['_truncated'] = True
                return obj
        except Exception:
            pass

    if not cuts:
        return None

    # ② 뒤에서부터 — 가장 많이 살아남는 지점이 먼저다. 과한 탐색은 막는다.
    for cut, open_stack in reversed(cuts[-80:]):
        frag = cleaned[:cut].rstrip()
        frag = re.sub(r',\s*$', '', frag)                      # 매달린 쉼표
        frag = re.sub(r',?\s*"[^"]*"\s*:\s*$', '', frag)       # 값 없는 키
        frag = re.sub(r',\s*"[^"]*"$', '', frag)                # 콜론도 없는 키
        candidate = frag + ''.join(reversed(open_stack))
        try:
            obj = json.loads(candidate)
        except Exception:
            continue
        if isinstance(obj, dict) and obj:
            obj['_truncated'] = True
            return obj
    return None

# ─── AI 인사이트 품질 가드 (결정론) ────────────────────────────────────
# Karpathy 지식베이스 §A2(model collapse): LLM 출력은 좁은 분포로 수렴 —
# "농담 10개 요청 → 같은 3개". 금융 인사이트에서는 종목마다 같은 상투어로
# 뭉개져 신뢰를 잃는다. 이 가드는 LLM 심판이 아니라 *결정론 규칙*으로
# slop을 계량한다(§B3: LLM 심판은 게이밍당한다 — dhdhdhdh). 응답을 막지
# 않고 관측만 한다(_log_event로 축적) → 시간에 따라 붕괴 추세를 감지.
_INSIGHT_SLOP_TERMS = (
    "견고한", "견조한", "주목할 만한", "주목할만한", "장기적으로", "장기적 관점",
    "긍정적", "부정적", "신중한 접근", "지속적인 관심", "면밀히", "예의주시",
    "밸류에이션 부담", "매력적인", "성장 잠재력", "리스크 관리", "변동성 확대",
    "펀더멘털", "모멘텀", "전반적으로", "다각화", "균형 잡힌",
)

def _insight_slop_hits(res: dict) -> dict:
    """AI 인사이트 dict의 모든 문자열 값을 훑어 상투어 출현 횟수를 센다.
    반환: {"total": 총출현, "unique": 서로 다른 상투어 수, "terms": {term: n}}.
    결정론(외부 호출·무작위 없음) → pytest로 회귀 보호 가능."""
    text_parts = []
    def _walk(v):
        if isinstance(v, str):
            text_parts.append(v)
        elif isinstance(v, dict):
            for x in v.values():
                _walk(x)
        elif isinstance(v, (list, tuple)):
            for x in v:
                _walk(x)
    _walk(res)
    blob = " ".join(text_parts)
    hits = {}
    for term in _INSIGHT_SLOP_TERMS:
        n = blob.count(term)
        if n:
            hits[term] = n
    return {"total": sum(hits.values()), "unique": len(hits), "terms": hits}

# ─── Data Functions ───────────────────────────────────────────────────
@ttl_cache(300)
def _market_data():
    """12개 마켓 지수를 병렬 HTTP 호출 — 순차 합산 대기 없음."""
    def _fetch_one(name_ticker):
        name, ticker = name_ticker
        try:
            res = _yf_chart(ticker, '1mo', '1d')
            if not res:
                return None
            p = _chart_to_price(res)
            if p:
                return {
                    'name': name, 'ticker': ticker,
                    'price': p['current_price'],
                    'pct':   p['change_pct'],
                    **p,
                }
        except Exception:
            pass
        return None

    results_map = {}
    with _cf.ThreadPoolExecutor(max_workers=12) as ex:
        futs = {ex.submit(_fetch_one, nt): nt for nt in MARKET_TICKERS}
        for fut in _as_completed_safe(futs, timeout=15):
            try:
                item = fut.result(timeout=0)
                if item:
                    results_map[item['ticker']] = item
            except Exception:
                pass
    # MARKET_TICKERS 순서 유지
    return [results_map[t] for _, t in MARKET_TICKERS if t in results_map]

@ttl_cache(3600)
def _usd_krw() -> float:
    res = _yf_chart('KRW=X', '1d', '1m')
    if res:
        p = _chart_to_price(res)
        if p:
            return p['current_price']
    return 1300.0

# ─── 프리마켓 / 애프터마켓 (2026-08-28) ──────────────────────────────
# 왜 필요한가: 정규장 밖에서는 일봉의 마지막 값이 '어제 종가' 다. 그래서 프리장에
# 앱을 열면 어제의 변동률(예: NVDA +8.7%)이 오늘의 실시간 수치처럼 보였다.
# 숫자 자체는 어제 것이 맞지만, 지금 화면을 보는 사람에게는 틀린 정보다.
#
# 설계 원칙 두 가지:
#  ① 평가액·손익 계산의 기준은 계속 '정규장 종가' 다.
#     프리장은 거래가 얇아 호가가 크게 튄다. 총자산이 새벽에 출렁이면 그 숫자는
#     의사결정에 쓸 수 없다. 확장시간 가격은 '참고 표시' 로만 덧붙인다.
#  ② 정규장 변동률에는 '언제 기준인지' 를 항상 같이 준다(regular_at).
#     라벨 없이 숫자만 주면 이번과 똑같은 오해가 반복된다.

_US_SESSIONS = (   # (이름, 시작, 끝) — 미 동부 기준. DST 는 zoneinfo 가 처리한다.
    ('pre',     (4, 0),  (9, 30)),
    ('regular', (9, 30), (16, 0)),
    ('post',    (16, 0), (20, 0)),
)


def us_market_session(now_utc: float | None = None) -> str:
    """미국장 세션 — 'pre' | 'regular' | 'post' | 'closed'.

    시계만으로 판단한다(추가 API 호출 0). 휴장일은 구분하지 않지만, 휴장일에는
    확장시간 체결 자체가 없어서 아래 _ext_quote 가 빈 결과를 돌려주므로
    화면에는 아무 배지도 붙지 않는다 — 잘못된 정보가 뜨지는 않는다.
    """
    try:
        from zoneinfo import ZoneInfo
        et = datetime.fromtimestamp(now_utc if now_utc else time(),
                                    ZoneInfo('America/New_York'))
    except Exception:
        return 'closed'
    if et.weekday() >= 5:          # 토·일
        return 'closed'
    hm = et.hour * 60 + et.minute
    for name, (sh, sm), (eh, em) in _US_SESSIONS:
        if sh * 60 + sm <= hm < eh * 60 + em:
            return name
    return 'closed'


@ttl_cache(60)
def _ext_quote(ticker: str) -> dict | None:
    """확장시간(프리/애프터) 체결가 — 정규장 종가 대비 변동률까지.

    1분봉 + includePrePost 로 받아 마지막 체결을 쓴다. 기준가는 meta 의
    regularMarketPrice(= 직전 정규장 종가)다. 일봉 closes[-2] 를 쓰면 안 된다 —
    애프터마켓에서는 그게 '전전일' 종가가 되어 변동률이 두 배로 부풀려진다.
    """
    res = _yf_chart(ticker, '1d', '1m', prepost=True)
    if not res:
        return None
    try:
        meta  = res.get('meta', {})
        base  = meta.get('regularMarketPrice')
        ts    = res.get('timestamp', []) or []
        close = res.get('indicators', {}).get('quote', [{}])[0].get('close', []) or []
        pairs = [(t, c) for t, c in zip(ts, close) if c is not None]
        if not base or not pairs:
            return None
        at, last = pairs[-1]
        # 확장시간 체결이 정규장 종가 시각보다 앞서면(=아직 프리장 체결 없음) 표시하지 않는다
        reg_time = meta.get('regularMarketTime') or 0
        if reg_time and at <= reg_time:
            return None
        base = float(base)
        return {
            'price':      round(float(last), 4),
            'change':     round(float(last) - base, 4),
            'change_pct': round((float(last) - base) / base * 100, 4) if base else 0.0,
            'at':         int(at),
        }
    except Exception:
        return None


def kr_market_session(now_utc: float | None = None) -> str:
    """한국장 세션 — 'pre' | 'regular' | 'post' | 'closed'.

    ⚠ 한국은 확장시간 '가격' 을 붙이지 않는다. 시간외 단일가는 야후에 없고
      네이버 스크래핑을 하나 더 늘리는 만큼 깨질 곳이 늘어난다. 대신 세션만
      알려줘서 화면이 "이 숫자는 종가다" 라고 말할 수 있게 한다.
      없는 데이터를 지어내는 것보다, 무슨 시각의 값인지 밝히는 편이 정확하다.
    """
    try:
        from zoneinfo import ZoneInfo
        kst = datetime.fromtimestamp(now_utc if now_utc else time(),
                                     ZoneInfo('Asia/Seoul'))
    except Exception:
        return 'closed'
    if kst.weekday() >= 5:
        return 'closed'
    hm = kst.hour * 60 + kst.minute
    if 8 * 60 <= hm < 9 * 60:        return 'pre'      # 장전 시간외
    if 9 * 60 <= hm < 15 * 60 + 30:  return 'regular'  # 정규장
    if 15 * 60 + 30 <= hm < 18 * 60: return 'post'     # 장후 시간외
    return 'closed'


def _attach_ext(ticker: str, d: dict | None) -> dict | None:
    """정규장 시세 dict 에 확장시간 정보를 덧붙인다(정규장 값은 건드리지 않는다)."""
    if not d:
        return d
    session = us_market_session()
    d['session'] = session
    if session not in ('pre', 'post'):
        return d
    ext = _ext_quote(ticker)
    if ext:
        d['ext'] = {**ext, 'session': session}
    return d


@ttl_cache(90)
@ttl_cache(86400)
def _etf_top_holdings(ticker: str, top_n: int = 10) -> dict | None:
    """ETF 구성종목 Top N — 없으면 None.

    ETF 를 분석할 때 "이 안에 뭐가 들어 있나"가 첫 질문인데, 그동안 앱은 이걸
    보여주지 않았다. 개별 종목처럼 PER·실적만 나열하면 ETF 분석으로는 공허하다.

    · 구성종목은 거의 안 바뀌므로 24시간 캐시로 충분하다.
    · 한국 ETF(379800 등)는 야후가 펀드 데이터를 주지 않는다. 지어내지 않고
      None 을 돌려 화면에서 '미제공'이라고 밝힌다.
    """
    try:
        import yfinance as yf
        sym = ticker if not is_kr(ticker) else f"{ticker}.KS"
        with _cf.ThreadPoolExecutor(max_workers=1) as ex:
            fd = ex.submit(lambda: yf.Ticker(sym).funds_data).result(timeout=10)
        df = fd.top_holdings
        if df is None or getattr(df, 'empty', True):
            return None
        rows = []
        for sym_i, r in df.head(top_n).iterrows():
            try:
                pct = float(r.get('Holding Percent') or 0) * 100.0
            except Exception:
                pct = 0.0
            rows.append({'ticker': str(sym_i),
                         'name': str(r.get('Name') or sym_i),
                         'weight_pct': round(pct, 2)})
        if not rows:
            return None
        return {'holdings': rows,
                'top_n_weight_pct': round(sum(x['weight_pct'] for x in rows), 2)}
    except Exception:
        return None


def _price_fast(ticker: str) -> dict | None:
    res = _yf_chart(ticker, '1mo', '1d')
    return _attach_ext(ticker, _chart_to_price(res) if res else None)

def _yf_info_safe(ticker: str, timeout: int = 8) -> dict:
    """yf.Ticker.info를 별도 스레드에서 실행 — 무한 hang 방지."""
    try:
        import yfinance as yf
        with _cf.ThreadPoolExecutor(max_workers=1) as ex:
            future = ex.submit(lambda: yf.Ticker(ticker).info)
            return future.result(timeout=timeout)
    except Exception:
        return {}

def _yf_history_safe(ticker: str, period: str = '1y', timeout: int = 12):
    """yf.Ticker.history를 별도 스레드에서 실행 — 무한 hang 방지."""
    try:
        import yfinance as yf
        with _cf.ThreadPoolExecutor(max_workers=1) as ex:
            future = ex.submit(lambda: yf.Ticker(ticker).history(period=period))
            return future.result(timeout=timeout)
    except Exception:
        return None

@ttl_cache(120)
def _stock_full(ticker: str) -> dict | None:
    # chart 와 meta 를 병렬 실행 → 합산 대기 없음
    with _cf.ThreadPoolExecutor(max_workers=2) as ex:
        chart_fut = ex.submit(_yf_chart, ticker, '5y', '1d')
        info_fut  = ex.submit(_yf_info_safe, ticker, 6)   # timeout=6s
        try:
            res = chart_fut.result(timeout=13)
        except Exception:
            res = None
        try:
            info = info_fut.result(timeout=7)
        except Exception:
            info = {}
    if not res:
        return None
    data = _chart_to_full(ticker, res)
    if not data:
        return None
    # 추가 메타 (analyst target 등)
    try:
        if info:
            data['market_cap']    = int(info.get('marketCap') or 0)
            data['pe_ratio']      = float(info.get('trailingPE') or 0)
            data['sector']        = info.get('sector', 'N/A')
            data['short_name']    = info.get('shortName', data['short_name'])
            data['target_mean']   = info.get('targetMeanPrice')
            data['target_high']   = info.get('targetHighPrice')
            data['target_low']    = info.get('targetLowPrice')
            data['recommendation']= info.get('recommendationKey', 'N/A')
            data['num_analysts']  = int(info.get('numberOfAnalystOpinions') or 0)
            data['exchange']      = info.get('exchange', '')          # NMS/NYQ 등
            data['quote_type']    = info.get('quoteType', '')         # EQUITY/ETF
            data['profit_margin'] = (round(float(info['profitMargins']) * 100, 2)
                                     if info.get('profitMargins') is not None
                                     and not _nan(info.get('profitMargins')) else None)
    except Exception:
        pass  # meta 실패해도 chart는 표시
    return data

# 한국 종목 가격 이중화 — fresh(5분) + stale(30분 fallback) 캐시
_kr_price_cache: dict = {}      # ticker -> (fresh_until_epoch, data)
_kr_price_stale: dict = {}      # ticker -> (last_ok_epoch, data)  — 마지막 정상값 보관
_kr_price_neg:   dict = {}      # ticker -> retry_after_epoch — 어느 소스에도 없는 코드
_KR_FRESH_TTL = 300             # 5분 — 정상 응답을 캐시
_KR_STALE_TTL = 1800            # 30분 — Naver/yfinance 모두 실패 시 마지막 정상값 반환
_KR_NEG_TTL   = 1800            # 30분 — 실패 코드 재시도 억제(아래 주석 참조)

def _kr_price_batch(codes: list) -> dict:
    """KR 종목 현재가를 **한 번의 요청으로** 여러 개 가져온다. {code: {...}}

    네이버 실시간 폴링 엔드포인트는 쉼표로 코드를 이어 붙이면 한 번에 답한다
    (실측: 3종목 0.01초). ETF·개별주 모두 된다.
    예전 구현은 종목마다 HTML 페이지를 하나씩 긁었다 — 섹터 11개면 요청 11번이었고,
    2026-10-11 에 네이버가 그 페이지를 SPA 로 바꾸면서 전부 파싱 실패했다.

    반환 단위를 dict 로 둔 이유: 호출부가 종목 수와 무관하게 같은 코드를 쓰게 하려고.
    한 개짜리 호출도 이 함수를 지나간다(= 경로가 하나뿐이라 한쪽만 썩지 않는다).
    """
    codes = [str(c).strip() for c in codes if str(c).strip()]
    if not codes:
        return {}
    out: dict = {}
    # 한 번에 너무 많이 보내면 거절당한다. 50개씩 끊는다.
    for i in range(0, len(codes), 50):
        chunk = codes[i:i + 50]
        try:
            r = _session.get(
                'https://polling.finance.naver.com/api/realtime/domestic/stock/'
                + ','.join(chunk),
                headers={'User-Agent': 'Mozilla/5.0',
                         'Referer': 'https://finance.naver.com/'},
                timeout=6)
            if r.status_code != 200:
                continue
            for d in (r.json().get('datas') or []):
                code = str(d.get('itemCode') or '').strip()
                try:
                    cur = float(str(d.get('closePriceRaw')
                                    or str(d.get('closePrice', '')).replace(',', '')))
                except (TypeError, ValueError):
                    continue
                if cur <= 0:
                    continue
                try:
                    pct = float(d.get('fluctuationsRatio'))
                except (TypeError, ValueError):
                    pct = 0.0
                # 등락 '폭'은 부호가 빠져 오기도 한다 — 비율의 부호를 따른다
                try:
                    chg = abs(float(str(d.get('compareToPreviousClosePrice', '0'))
                                    .replace(',', '')))
                except (TypeError, ValueError):
                    chg = 0.0
                if pct < 0:
                    chg = -chg
                out[code] = {
                    'current_price': round(cur), 'change': round(chg),
                    'change_pct': round(pct, 4),
                    'name': str(d.get('stockName') or '').strip(),
                    '_source': 'naver-realtime',
                }
        except Exception:
            continue
    return out


def _kr_price(ticker: str) -> dict | None:
    """KR 종목 현재가 — Naver 1차 → yfinance 2차 → stale 3차.
    HTML 구조 변경/네트워크 오류 시에도 마지막 정상값(30분 내) 반환해 한국 종목 전체 0 표시를 방지."""
    now = time()
    # 1) fresh 캐시 hit
    if ticker in _kr_price_cache:
        until, data = _kr_price_cache[ticker]
        if now < until:
            return data

    # 1-b) 네거티브 캐시 — 상장폐지·미상장 코드는 Naver + yfinance(.KS/.KQ)를 매번
    #      다 두드려도 결과가 없다. 실측: 죽은 코드 3개가 콜드 배치의 7.7초를 차지.
    #      30분간 재시도를 건너뛴다. (stale 값이 있으면 그걸 먼저 돌려준다)
    if ticker in _kr_price_neg and now < _kr_price_neg[ticker]:
        if ticker in _kr_price_stale:
            last_ok, data = _kr_price_stale[ticker]
            if now - last_ok < _KR_STALE_TTL:
                stale = dict(data)
                stale['_stale'] = True
                return stale
        return None

    code = kr_code(ticker)
    fetched = None

    # 2-1) 1차 — Naver 실시간 JSON API
    #
    # 2026-10-11: 여기가 `finance.naver.com/item/main.nhn` HTML 스크래핑이었다.
    # 네이버가 그 주소를 **302 로 stock.naver.com SPA 에 넘기기** 시작했다. 응답은 200 이라
    # 코드가 성공으로 보지만, 본문은 JS 셸이라 `.no_today .blind` 가 없어 파싱이 늘 실패했다
    # (실측: 11개 종목 전부 PARSE-FAIL, 본문 크기까지 133036 로 동일 = 같은 셸).
    # 그래서 매 호출이 2차 yfinance 로 떨어졌는데 그쪽은 **429**였다 — 한국 종목 전부가 멈췄다.
    # HTML 을 긁지 않는다. 같은 데이터를 JSON 으로 주는 공개 폴링 엔드포인트를 쓴다.
    batch = _kr_price_batch([code])
    fetched = batch.get(code)

    # 2-2) 2차 — yfinance fallback (.KS / .KQ)
    # 변경점: Naver가 200 응답이지만 element 못 찾는 경우(HTML 구조 변경)에도 fallback 시도
    if fetched is None:
        for sfx in ['.KS', '.KQ']:
            try:
                hist = _yf_history_safe(f"{code}{sfx}", period='2d', timeout=3)
                if hist is not None and not hist.empty:
                    cur  = float(hist['Close'].iloc[-1])
                    prev = float(hist['Close'].iloc[-2]) if len(hist) > 1 else cur
                    chg  = cur - prev
                    fetched = {
                        'current_price': round(cur), 'change': round(chg),
                        'change_pct': round(chg / prev * 100, 4) if prev > 0 else 0.0,
                        '_source': f'yfinance{sfx}',
                    }
                    break
            except Exception:
                pass

    # 3) 정상 응답 — fresh + stale 캐시 모두 갱신 (네거티브 캐시는 해제)
    if fetched is not None:
        _kr_price_cache[ticker] = (now + _KR_FRESH_TTL, fetched)
        _kr_price_stale[ticker] = (now, fetched)
        _kr_price_neg.pop(ticker, None)
        # 발굴 스캔이 한국 전 종목을 훑으므로 종목 수만큼 쌓인다. 항목은 작지만 상한은 둔다.
        _trim_ts_dict(_kr_price_cache, 4000)
        _trim_ts_dict(_kr_price_stale, 4000)
        _trim_ts_dict(_kr_price_neg, 4000, ts_of=lambda v: v)
        return fetched

    # 4) Stale fallback — 30분 내 마지막 정상값 반환 (0 표시 방지)
    if ticker in _kr_price_stale:
        last_ok, data = _kr_price_stale[ticker]
        if now - last_ok < _KR_STALE_TTL:
            stale = dict(data)
            stale['_stale'] = True
            stale['_stale_age_sec'] = int(now - last_ok)
            return stale

    # 5) 어느 소스에도 없음 → 30분간 재시도 억제
    _kr_price_neg[ticker] = now + _KR_NEG_TTL
    return None

@ttl_cache(1800)
def _kr_history(ticker: str) -> list | None:
    """직접 Yahoo Finance v8 chart API 호출 — yfinance 라이브러리 hang 없음."""
    import pandas as pd, numpy as np
    code = kr_code(ticker)
    for sfx in ['.KS', '.KQ']:
        try:
            res = _yf_chart(f"{code}{sfx}", '5y', '1d')
            if not res:
                continue
            q0 = res.get('indicators', {}).get('quote', [{}])[0]
            ts = res.get('timestamp', [])
            closes = q0.get('close', [])
            if not ts or not closes:
                continue
            df = pd.DataFrame({
                'close':  closes,
                'open':   q0.get('open',   [None]*len(ts)),
                'high':   q0.get('high',   [None]*len(ts)),
                'low':    q0.get('low',    [None]*len(ts)),
                'volume': q0.get('volume', [None]*len(ts)),
            }, index=pd.to_datetime(ts, unit='s'))
            df = df.dropna(subset=['close'])
            if len(df) < 5:
                continue
            # 지표는 indicators.py 정본이 붙인다 — 미국 경로와 같은 식이어야 한다
            rows = [{'date':   str(idx)[:10],
                     'open':   _f(row['open']),   'high':   _f(row['high']),
                     'low':    _f(row['low']),    'close':  _f(row['close']),
                     'volume': int(row['volume']) if not _nan(row['volume']) else None}
                    for idx, row in df.iterrows()]
            return attach_indicators(rows)
        except Exception:
            pass
    return None

@ttl_cache(300)
def _search_kr(query: str) -> list:
    # Naver mobile API
    try:
        url = f'https://m.stock.naver.com/api/search/all?keyword={urllib.parse.quote(query)}'
        r = _session.get(url, headers={'User-Agent': 'Mozilla/5.0'}, timeout=6)
        data = r.json()
        items = (data.get('result', {}).get('d', {}).get('stock', {}).get('items') or
                 data.get('result', {}).get('stock', {}).get('items', []))
        if items:
            return [{'symbol': str(x.get('code', x.get('ticker',''))),
                     'shortname': str(x.get('name', x.get('stockName',''))),
                     'exchange': 'KRX', 'quoteType': 'EQUITY'}
                    for x in items[:8] if x.get('code') or x.get('ticker')]
    except Exception:
        pass
    # ac.stock.naver fallback
    try:
        url2 = f'https://ac.stock.naver.com/ac?q={urllib.parse.quote(query)}&q_enc=UTF-8&target=stock,etf'
        r2 = _session.get(url2, headers={'User-Agent': 'Mozilla/5.0'}, timeout=6)
        data2 = r2.json()
        items2 = data2.get('items', [])
        if items2:
            return [{'symbol': str(x.get('code', '')), 'shortname': str(x.get('name', '')),
                     'exchange': x.get('typeCode', 'KRX'), 'quoteType': 'EQUITY'}
                    for x in items2[:8] if isinstance(x, dict) and x.get('code')]
    except Exception:
        pass
    return []

@ttl_cache(300)
def _search(query: str) -> list:
    if has_korean(query):
        return _search_kr(query)
    results = _yf_search(query)
    if not results:
        # 직접 티커 조회 fallback
        res = _yf_chart(query.upper(), '5d', '1d')
        if res:
            meta = res.get('meta', {})
            results = [{'symbol': meta.get('symbol', query.upper()),
                        'shortname': meta.get('shortName', query.upper()),
                        'exchange': meta.get('exchangeName', ''),
                        'quoteType': 'EQUITY'}]
    return results

@ttl_cache(1800)
def _fetch_spark(ticker: str) -> list:
    """5일 일봉 종가만 추출 — 트렌드 sparkline용. 실패 시 빈 리스트."""
    try:
        res = _yf_chart(ticker, '5d', '1d')
        if not res:
            return []
        q0 = (res.get('indicators', {}).get('quote', [{}]) or [{}])[0]
        closes = [c for c in (q0.get('close') or []) if c is not None]
        return closes[-20:]  # 최근 20포인트
    except Exception:
        return []


def _most_active_us() -> list:
    try:
        url = ('https://query1.finance.yahoo.com/v1/finance/screener/predefined/saved'
               '?formatted=false&scrIds=most_actives&count=10&start=0')
        r = _session.get(url, timeout=10)
        if r.status_code != 200:
            return []
        quotes = r.json()['finance']['result'][0]['quotes']
        items = [{'ticker': q['symbol'], 'name': q.get('shortName', q['symbol']),
                  'price': q.get('regularMarketPrice', 0),
                  'change_pct': q.get('regularMarketChangePercent', 0),
                  'volume': q.get('regularMarketVolume', 0),
                  'spark': []} for q in quotes[:10]]
        # spark 병렬 fetch
        with _cf.ThreadPoolExecutor(max_workers=10) as ex:
            futs = {ex.submit(_fetch_spark, it['ticker']): i for i, it in enumerate(items)}
            for fut in _as_completed_safe(futs, timeout=12):
                try:
                    items[futs[fut]]['spark'] = fut.result(timeout=0)
                except Exception:
                    pass
        return items
    except Exception:
        pass
    return []

# 시총 상위 몇 종을 받아 거래량으로 다시 세울지. 크게 잡을수록 '진짜 거래량
# 상위'에 가까워지지만 응답이 느려진다. 국내 상장 2,481종 중 상위 200종(시장당 100).
MOST_ACTIVE_KR_POOL = 100


@ttl_cache(1800)
def _most_active_kr() -> dict:
    """국내 거래 활발 종목 — **네이버 모바일 증권 JSON API**를 쓴다.

    2026-10-30: 원래는 finance.naver.com/sise/sise_quant 페이지를 BeautifulSoup 으로
    긁었다. 그 페이지가 SPA 로 바뀌면서 HTML 에 테이블이 **0개**가 됐고
    (`table.type_2` 도 `a.tltle` 도 못 찾음), 함수는 조용히 `items: []` 를 돌려줬다.
    화면은 "KR 토글을 눌러도 아무것도 안 나온다"가 됐다 — 에러도 로그도 없이.
    2026-10-11 에 `_kr_price` 가 같은 이유로 깨졌던 것과 **같은 종류**다.

    ⚠️ 거래량 정렬 파라미터는 열려 있지 않다(tradingVolume·tradingValue 모두 404).
    marketValue(시총) 정렬만 받을 수 있어, **시총 상위를 받아 거래량으로 다시
    세운다.** 따라서 이것은 '시장 전체 거래량 1~10위'가 아니다 —
    그 사실을 `basis` 로 함께 내보내 화면이 기준을 적게 한다(추측하지 않게).
    """
    fetch_date = datetime.now().strftime('%Y-%m-%d')
    pool = []
    headers = {
        'User-Agent': 'Mozilla/5.0 (iPhone; CPU iPhone OS 17_0 like Mac OS X)',
        'Referer': 'https://m.stock.naver.com/',
    }
    for market in ('KOSPI', 'KOSDAQ'):
        try:
            r = _session.get(
                'https://m.stock.naver.com/api/stocks/marketValue/%s?page=1&pageSize=%d'
                % (market, MOST_ACTIVE_KR_POOL), headers=headers, timeout=10)
            if r.status_code != 200:
                continue
            for it in (r.json().get('stocks') or []):
                code = str(it.get('itemCode') or '').strip()
                if not code:
                    continue
                try: vol = int(it.get('accumulatedTradingVolumeRaw') or 0)
                except (TypeError, ValueError): vol = 0
                try: price = int(float(it.get('closePriceRaw') or 0))
                except (TypeError, ValueError): price = 0
                try: pct = float(it.get('fluctuationsRatio') or 0)
                except (TypeError, ValueError): pct = 0.0
                pool.append({'ticker': code, 'name': it.get('stockName') or code,
                             'price': price, 'change_pct': pct, 'volume': vol,
                             'market': market, 'spark': []})
        except Exception:
            continue

    pool.sort(key=lambda x: x['volume'], reverse=True)
    return {
        'items': pool[:10],
        'date':  fetch_date,
        # 숫자와 **그 숫자의 기준**을 같이 보낸다(2026-10-30 규약).
        'basis': 'KOSPI·KOSDAQ 시총 상위 %d종 중 거래량 순' % (MOST_ACTIVE_KR_POOL * 2),
        'pool_size': len(pool),
    }

@ttl_cache(1800)
def _sector_us() -> list:
    def _fetch(name_etf_weight):
        name, (etf, weight) = name_etf_weight
        res = _yf_chart(etf, '5d', '1d')
        if res:
            p = _chart_to_price(res)
            if p:
                return {'sector': name, 'pct': round(p['change_pct'], 2), 'weight': weight}
        return None
    results = []
    with _cf.ThreadPoolExecutor(max_workers=11) as ex:
        futs = [ex.submit(_fetch, item) for item in SECTOR_ETFS.items()]
        for fut in _as_completed_safe(futs, timeout=15):
            try:
                r = fut.result(timeout=0)
                if r: results.append(r)
            except Exception: pass
    return sorted(results, key=lambda x: -x['weight'])

@ttl_cache(1800)
def _sector_kr() -> list:
    """코스피 섹터 등락 — 요청 **한 번**으로 11개를 전부 받는다.

    2026-10-11 이전: 스레드 11개가 각자 네이버 HTML 페이지를 긁었다. 네이버가 그 페이지를
    SPA 로 바꾼 뒤로는 11개가 전부 파싱 실패 → yfinance 폴백(429) → 20초 타임아웃까지
    기다렸다가 빈 목록을 돌려줬다. "하세월"의 정체가 이것이다.
    지금은 폴링 API 한 번으로 끝난다 — 스레드풀이 필요 없다.
    """
    codes = [etf.replace('.KS', '').replace('.KQ', '')
             for etf, _w in KOSPI_SECTOR_ETFS.values()]
    prices = _kr_price_batch(codes)

    # 배치에 없는 코드는 **개별 재시도하지 않는다.** 폴백은 죽은 코드 하나당 4초를 먹고,
    # 섹터 표는 하루에 바뀌지 않는 고정 목록이라 빠진 건 일시 장애가 아니라 상장폐지다.
    # 조용히 빼지 말고 로그로 남긴다 — 그래야 표를 고쳐야 한다는 걸 안다.
    missing = [etf for etf, _w in KOSPI_SECTOR_ETFS.values()
               if etf.replace('.KS', '').replace('.KQ', '') not in prices]
    if missing:
        print(f"[sector_kr] 시세를 못 받은 섹터 ETF: {missing} — 상장폐지 여부 확인 필요")

    results = []
    for name, (etf, weight) in KOSPI_SECTOR_ETFS.items():
        d = prices.get(etf.replace('.KS', '').replace('.KQ', ''))
        if d:
            results.append({'sector': name, 'pct': round(d['change_pct'], 2),
                            'weight': weight})
    return sorted(results, key=lambda x: -x['weight'])

# 시장 탭 뉴스에 쓰는 대표 종목.
# 2026-11-03 오너 지적: "왜 미국 기사만 있어? 국장은?" — 맞다. 미국 심볼
# 네 개(QQQ·NVDA·MSFT·SPY)만 조회하고 있었다. 다온은 한·미를 같이 보는 앱인데
# 시장 화면의 뉴스는 반쪽이었다.
NEWS_US_SYMBOLS = ['QQQ', 'NVDA', 'MSFT', 'SPY']
NEWS_KR_TICKERS = ['005930', '000660', '373220']   # 삼성전자·SK하이닉스·LG에너지솔루션


@ttl_cache(3600)
def _tech_news() -> list:
    """시장 탭 뉴스 — **한국과 미국을 섞는다.**

    미국은 야후 파이낸스 search API, 한국은 네이버 금융(`_naver_news`) 이다.
    한쪽 소스가 죽어도 다른 쪽은 나오도록 각각 격리한다.
    섞는 방식은 **번갈아**다 — 앞에서 자르면 한쪽이 통째로 밀린다.
    `market` 필드로 어느 시장인지 밝혀 화면이 표시할 수 있게 한다.
    """
    us, kr, seen = [], [], set()

    for sym in NEWS_US_SYMBOLS:
        try:
            url = (f'https://query1.finance.yahoo.com/v1/finance/search'
                   f'?q={sym}&quotesCount=0&newsCount=4&enableFuzzyQuery=false')
            r = _session.get(url, timeout=6)
            if r.status_code != 200:
                continue
            for n in r.json().get('news', []):
                title = n.get('title', '')
                link  = n.get('link', '')
                pub   = n.get('publisher', '')
                if title and title not in seen and link:
                    seen.add(title)
                    us.append({'title': title, 'link': link,
                               'publisher': pub, 'market': 'US'})
        except Exception:
            pass

    for tkr in NEWS_KR_TICKERS:
        try:
            for n in (_naver_news(tkr) or []):
                title = n.get('title', '')
                link  = n.get('link', '')
                if title and title not in seen and link:
                    seen.add(title)
                    kr.append({'title': title, 'link': link,
                               'publisher': n.get('publisher', '') or '네이버 금융',
                               'market': 'KR'})
        except Exception:
            pass

    # 번갈아 담는다 — 한쪽이 비면 남은 쪽으로 채워진다
    out = []
    for i in range(max(len(kr), len(us))):
        if i < len(kr):
            out.append(kr[i])
        if i < len(us):
            out.append(us[i])
    return out[:10]

# 2026-11-03: 데코레이터가 **두 겹**이었다(@ttl_cache(3600) 위에 @ttl_cache(900)).
# 바깥 1시간 캐시가 안쪽을 감싸 15분 캐시는 한 번도 일하지 않았고, 주석만
# "15분"이라고 적혀 있었다 — 이름이 거짓말을 하면 아무도 의심하지 않는다.
@ttl_cache(900)   # 15분
def _naver_news(ticker: str) -> list:
    """한국 종목 뉴스 — 네이버 **모바일 JSON API**.

    2026-11-03: 옛 경로(`finance.naver.com/item/news_news.naver`)가 **HTTP 410 Gone**
    이었다. 네이버가 폐지한 것이다. 함수는 예외를 삼키고 **빈 리스트**를 돌려줬고,
    화면은 "뉴스 없음"으로 보였다 — 조용히 죽어 있었고 아무도 몰랐다.
    (2026-10-30 의 거래량 목록과 **같은 종류의 고장**이다. 그때도 SPA 전환으로
     스크래핑이 죽었고 모바일 JSON API 로 옮겨서 살렸다.)

    ⚠ 코드는 **A접두 없이** 보내야 한다 — 'A005930' 으로 부르면 200 에 빈 배열이 온다.
    """
    news = []
    try:
        code = kr_code(ticker)        # A접두 제거가 여기서 일어난다
        url = (f'https://m.stock.naver.com/api/news/stock/{code}'
               f'?pageSize=6&page=1')
        r = _session.get(url, timeout=6)
        if r.status_code != 200:
            return news
        data = r.json()
        # 응답은 [{total, items:[...]}, ...] 묶음 형태다
        groups = data if isinstance(data, list) else [data]
        for g in groups:
            for it in (g or {}).get('items', []):
                title = (it.get('title') or '').strip()
                office = it.get('officeId') or ''
                art = it.get('articleId') or ''
                if not title or not office or not art:
                    continue
                title = re.sub(r'<[^>]+>', '', title)      # 굵게 표시 태그 제거
                if title in {x['title'] for x in news}:
                    continue
                dt = str(it.get('datetime') or '')
                news.append({
                    'title': title,
                    'link': f'https://n.news.naver.com/mnews/article/{office}/{art}',
                    'publisher': it.get('officeName') or '네이버 금융',
                    'date': f'{dt[0:4]}-{dt[4:6]}-{dt[6:8]}' if len(dt) >= 8 else '',
                })
                if len(news) >= 6:
                    return news
    except Exception:
        pass
    return news

def _stock_news(ticker: str) -> dict:
    """종목 뉴스 — KR 티커면 Naver 금융, 아니면 Yahoo Finance."""
    # KR 종목: Naver 금융 우선
    if is_kr(ticker):
        kr_news = _naver_news(ticker)
        if kr_news:
            return {'news': kr_news, 'recs': []}
        # Naver 실패 시 Yahoo로 fallback

    news_list = []
    try:
        q = ticker
        url = (f'https://query1.finance.yahoo.com/v1/finance/search'
               f'?q={urllib.parse.quote(q)}&quotesCount=0&newsCount=8&enableFuzzyQuery=false')
        r = _session.get(url, timeout=8)
        if r.status_code == 200:
            for n in r.json().get('news', []):
                title   = n.get('title', '')
                link    = n.get('link', '')
                pub     = n.get('publisher', '')
                pub_ts  = n.get('providerPublishTime', '')
                if not title or not link:
                    continue
                if title in {x['title'] for x in news_list}:
                    continue
                date_str = ''
                try:
                    date_str = (datetime.fromtimestamp(pub_ts).strftime('%m/%d')
                                if isinstance(pub_ts, (int, float)) else str(pub_ts)[:10])
                except Exception:
                    pass
                news_list.append({'title': title, 'link': link, 'publisher': pub, 'date': date_str})
                if len(news_list) >= 5:
                    break
    except Exception:
        pass
    return {'news': news_list, 'recs': []}

@ttl_cache(1800)
def _sp500_heatmap() -> list:
    HMAP = [
        ('AAPL','기술',7.0),('MSFT','기술',6.5),('NVDA','기술',5.8),
        ('META','통신서비스',2.5),('GOOGL','통신서비스',2.0),('NFLX','통신서비스',0.9),
        ('JPM','금융',1.7),('V','금융',1.5),('MA','금융',1.2),
        ('UNH','헬스케어',1.4),('LLY','헬스케어',1.3),('JNJ','헬스케어',1.1),
        ('AMZN','소비재',3.5),('TSLA','소비재',1.0),('HD','소비재',0.8),
        ('CAT','산업재',0.6),('RTX','산업재',0.5),('LMT','산업재',0.5),
        ('XOM','에너지',1.2),('CVX','에너지',0.9),
        ('WMT','필수소비재',0.8),('COST','필수소비재',0.7),('PG','필수소비재',0.7),
        ('NEE','유틸리티',0.5),('DUK','유틸리티',0.3),
        ('LIN','소재',0.5),('FCX','소재',0.2),
        ('PLD','부동산',0.4),('AMT','부동산',0.3),
    ]
    def _fetch(row):
        tkr, sector, weight = row
        try:
            res = _yf_chart(tkr, '5d', '1d')
            if res:
                p = _chart_to_price(res)
                if p:
                    return {'ticker': tkr, 'sector': sector, 'weight': weight,
                            'price': p['current_price'], 'pct': p['change_pct']}
        except Exception:
            pass
        return None
    result = []
    with _cf.ThreadPoolExecutor(max_workers=29) as ex:
        futs = [ex.submit(_fetch, row) for row in HMAP]
        for fut in _as_completed_safe(futs, timeout=20):
            try:
                r = fut.result(timeout=0)
                if r: result.append(r)
            except Exception:
                pass
    return result

# ─── Batch prices ─────────────────────────────────────────────────────
def _fetch_us_price(t: str):
    try:
        p = _price_fast(t)
        return (t, p) if p else (t, None)
    except Exception:
        return (t, None)

def _get_cached_kr_history(ticker: str):
    """_kr_history 캐시 히트 시에만 반환, 미스면 None (네트워크 호출 없음)."""
    key = f"_kr_history:('{ticker}',):{sorted({}.items())}"
    with _lock:
        if key in _cache and time() - _cache_ts.get(key, 0) < 1800:
            return _cache[key]
    return None

@ttl_cache(1800)
def _kr_spark(ticker: str) -> list | None:
    """KR 종목 30일 스파크라인 — Yahoo v8 chart API 직접 호출 (yfinance hang 없음)"""
    code = kr_code(ticker)
    for sfx in ['.KS', '.KQ']:
        try:
            res = _yf_chart(f"{code}{sfx}", '1mo', '1d')
            if not res:
                continue
            q0 = res.get('indicators', {}).get('quote', [{}])[0]
            closes = [c for c in (q0.get('close') or []) if c is not None]
            if len(closes) >= 3:
                return [round(float(c), 2) for c in closes[-30:]]
        except Exception:
            continue
    return None

def _fetch_kr_price(t: str):
    try:
        p = _kr_price(t)
        if not p:
            return (t, None)
        # 한국장은 확장시간 가격을 붙이지 않는다(위 kr_market_session 주석 참조).
        # 세션만 실어 보내 화면이 '종가 기준' 임을 밝힐 수 있게 한다.
        p = {**p, 'session': kr_market_session()}
        # 스파크라인: 먼저 캐시, 없으면 v8 chart API로 짧은 타임아웃 내 실시간 페치
        try:
            hist = _get_cached_kr_history(t)
            if hist:
                closes = [row['close'] for row in hist[-30:] if row.get('close') is not None]
                if closes:
                    p['spark'] = closes
            else:
                spark = _kr_spark(t)
                if spark:
                    p['spark'] = spark
        except Exception:
            pass
        return (t, p)
    except Exception:
        return (t, None)

def _batch_prices(tickers: list, max_workers: int = 20, timeout: int = 15) -> dict:
    """모든 종목 가격을 병렬로 가져옵니다. 상장폐지 종목으로 인한 hang 완전 방지.

    ⚠️ `with ThreadPoolExecutor(...)` 를 쓰면 안 된다. __exit__ 가 shutdown(wait=True)라
    as_completed 가 15초에 끊고 나와도 남은 future 가 끝날 때까지 블록된다 →
    실측 47종목 콜드 19.6초(예산 15초 초과). 죽은 종목 3개가 그중 7.7초를 먹었다.
    타임아웃을 실제로 지키려면 대기 없이 shutdown 해야 한다.
    """
    result = {}
    us = [t for t in tickers if not is_kr(t)]
    kr = [t for t in tickers if is_kr(t)]

    ex = _cf.ThreadPoolExecutor(max_workers=max_workers)
    try:
        us_futs = {ex.submit(_fetch_us_price, t): t for t in us}
        kr_futs = {ex.submit(_fetch_kr_price, t): t for t in kr}
        all_futs = {**us_futs, **kr_futs}
        try:
            for fut in _as_completed_safe(all_futs, timeout=timeout):
                try:
                    ticker, p = fut.result(timeout=0)
                    if p:
                        result[ticker] = p
                except Exception:
                    pass
        except _cf.TimeoutError:
            pass  # 타임아웃 시 수집된 결과만 반환 (500 에러 방지)
    finally:
        # 미완료 future 는 취소하고 즉시 반환 (스레드는 백그라운드에서 정리됨)
        ex.shutdown(wait=False, cancel_futures=True)
    return result

@ttl_cache(3600)
def _parse_kr_num(s) -> Optional[float]:
    """Naver 텍스트 숫자 파싱: '26.03'→26.03, '12,372'→12372.0, '-'/''→None."""
    try:
        s = str(s).replace(',', '').strip()
        if not s or s in ('-', 'N/A'):
            return None
        return float(s)
    except Exception:
        return None

@ttl_cache(1800)
def _kr_fundamentals(ticker: str) -> dict:
    """한국 종목 Valuation — 네이버 모바일 **JSON API**.

    🟥 2026-11-05 사고. 이 함수는 네이버 PC 종목 페이지의 HTML 을 긁어
    `_per`/`_pbr`/`_eps`/`_cns_per`/`_market_sum` ID 로 값을 뽑았다.
    네이버가 그 페이지를 **클라이언트 렌더링으로 바꾸면서 그 ID 들이 전부
    사라졌다.** 함수는 설계대로 조용히 `{}` 를 돌려줬고 — 주석에도
    "HTML 구조 변경 시 빈 dict 반환"이라고 적혀 있다 — 아무 에러도 안 났다.

    결과: **발굴 유니버스의 한국 종목 75종 전부가 '가치' 축을 잃었다.**
    가치는 한국 가중치 35%, 가장 무거운 축이다. 그런데 점수는 결측 감점
    (x완성도/5)이 흡수해 그럴듯한 숫자로 나왔고, 화면에는 '데이터 없음'
    한 줄만 떴다. **조용한 실패가 가장 비싸다.**

    어떻게 찾았나: 제3자 2차 검증(Gemini)이 "결측 감점이 축 가중치를 무시한다"
    고 지적해 민감도 분석을 돌렸더니 **KR 가치 축 결측률이 100%** 로 나왔다.
    100% 는 '데이터 부족'이 아니라 **수집 고장**이다. 지적은 공식에 대한
    것이었는데, 숫자를 재 보니 공식이 아니라 파이프가 끊겨 있었다.

    그래서 바꾼 것 둘:
      1) HTML 스크래핑 -> 모바일 JSON API (구조가 훨씬 안정적이고 값도 많다)
      2) 회귀 감지기 — `test_kr_value_axis_is_collected` 가 **한 시장의 한 축이
         통째로 비면** 실패한다. 조용히 다시 끊기지 않게.
    """
    code = kr_code(ticker)
    try:
        r = _session.get(
            f'https://m.stock.naver.com/api/stock/{code}/integration',
            headers={'User-Agent': 'Mozilla/5.0', 'Referer': 'https://m.stock.naver.com/'},
            timeout=6)
        if r.status_code != 200:
            return {}
        d = r.json()
    except Exception:
        return {}

    # totalInfos: [{code, key, value}, ...] — code 로 찾는다(키 이름은 한글이라 바뀔 수 있다)
    vals = {}
    for it in (d.get('totalInfos') or []):
        c = it.get('code')
        if c:
            vals[c] = it.get('value')

    # API 값에는 단위가 붙어 온다: '9.04배' · '22,292원' · '0.83%'.
    # 옛 HTML 은 맨숫자였기 때문에 `_parse_kr_num` 은 단위를 모른다.
    # 공유 함수를 고치면 '1,178조 251억' 같은 값이 '1178251' 로 잘못 읽히므로
    # 여기서만 벗긴다 — 벗길 단위를 **명시적으로 나열**한다(모르는 단위는 통과시켜
    # `_parse_kr_num` 이 None 을 내게 둔다. 조용히 틀린 숫자보다 없는 편이 낫다).
    _UNITS = ('배', '원', '%', '주', '포인트')

    def num(c):
        v = vals.get(c)
        if v in (None, '', '-', 'N/A'):
            return None
        t = str(v).strip()
        for u in _UNITS:
            if t.endswith(u):
                t = t[:-len(u)].strip()
                break
        return _parse_kr_num(t)

    # 시총 — "1,178조 251억" 또는 "921,881,364"(백만원 단위) 두 형태가 온다
    mc = None
    msum = vals.get('marketValue')
    if msum:
        txt = str(msum)
        jo = re.search(r'([\d,]+)\s*조', txt)
        if jo:
            rest = re.sub(r'[\d,]+\s*조', '', txt)
            ok = re.search(r'([\d,]+)', rest)
            mc = int(jo.group(1).replace(',', '')) * 10**12 \
                 + (int(ok.group(1).replace(',', '')) if ok else 0) * 10**8
        else:
            ok = re.search(r'([\d,]+)', txt)
            if ok:
                mc = int(ok.group(1).replace(',', '')) * 10**6   # 백만원 단위

    out = {
        'market_cap':    int(mc) if mc else None,
        'trailing_pe':   num('per'),
        'forward_pe':    num('cnsPer'),      # 추정 PER(컨센서스)
        'price_to_book': num('pbr'),
        'diluted_eps':   num('eps'),
        'div_yield':     num('dividendYieldRatio'),
        # ROE 는 이 API 에 없다. 지어내지 않고 비워 둔다 —
        # _discovery_raw_metrics 가 yfinance 쪽에서 따로 채운다.
        'roe':           None,
    }
    return out if any(v is not None for v in out.values()) else {}


def _stock_fundamentals(ticker: str) -> dict:
    if is_kr(ticker):
        return _kr_fundamentals(ticker)
    try:
        info = _yf_info_safe(ticker.upper(), timeout=10)
        def safe_pct(v):
            try:
                f = float(v)
                return None if (math.isnan(f) or math.isinf(f)) else round(f * 100, 2)
            except: return None
        def safe_f(v):
            try:
                f = float(v)
                return None if (math.isnan(f) or math.isinf(f)) else round(f, 4)
            except: return None
        def safe_i(v):
            try: return int(v) if v and not _nan(v) else None
            except: return None
        return {
            'market_cap':       safe_i(info.get('marketCap')),
            'enterprise_value': safe_i(info.get('enterpriseValue')),
            'trailing_pe':      safe_f(info.get('trailingPE')),
            'forward_pe':       safe_f(info.get('forwardPE')),
            'peg_ratio':        safe_f(info.get('pegRatio')),
            'price_to_sales':   safe_f(info.get('priceToSalesTrailing12Months')),
            'price_to_book':    safe_f(info.get('priceToBook')),
            'ev_revenue':       safe_f(info.get('enterpriseToRevenue')),
            'ev_ebitda':        safe_f(info.get('enterpriseToEbitda')),
            'profit_margin':    safe_pct(info.get('profitMargins')),
            'roa':              safe_pct(info.get('returnOnAssets')),
            'roe':              safe_pct(info.get('returnOnEquity')),
            'revenue_growth':   safe_pct(info.get('revenueGrowth')),   # YoY 분기 매출성장 (발굴 Growth축)
            'revenue':          safe_i(info.get('totalRevenue')),
            'net_income':       safe_i(info.get('netIncomeToCommon')),
            'diluted_eps':      safe_f(info.get('trailingEps')),
            'total_cash':       safe_i(info.get('totalCash')),
            'debt_to_equity':   safe_f(info.get('debtToEquity')),
            'free_cash_flow':   safe_i(info.get('freeCashflow')),
        }
    except Exception:
        return {}

# ─── 신규 종목 발굴 (GARP 스크리닝) ───────────────────────────────────
# 깔때기: universe(하드코딩 재활용) → 정량 스크리닝(이 섹션) → 랭킹.
# GARP = 성장 대비 안 비싼 종목(PEG 중심). 게이트는 정적(투명·정직),
# 스코어는 시장(US/KR)별 백분위(동적 상대평가). KR은 데이터 구멍을
# N/A 처리 후 가용 축만 재정규화 — 가짜값 절대 금지(정직성 원칙).

GARP_WEIGHTS = {'value': 0.30, 'growth': 0.25, 'quality': 0.20,
                'momentum': 0.15, 'sentiment': 0.10}
# 한국은 개별주 중기 모멘텀이 reversal(역전)이 지배적(IAJ 2024, 1983-2023) →
# 모멘텀 가중을 0.15→0.05로 낮추고 펀더멘털(가치·체력)로 재배분. 미국은 모멘텀 유지.
GARP_WEIGHTS_KR = {'value': 0.35, 'growth': 0.25, 'quality': 0.25,
                   'momentum': 0.05, 'sentiment': 0.10}

def _weights_for(market: str) -> dict:
    return GARP_WEIGHTS_KR if market == 'KR' else GARP_WEIGHTS

# 경기민감주 함정 방지: PEG 계산 시 성장률 상한(winsorize). 저점 회복으로
# 성장률 497% 같은 값이 찍히면 PEG가 0에 수렴해 밸류가 과대평가됨 → 50%로 캡.
_GROWTH_CAP_FOR_PEG = 50.0

# 신호 → (raw 키, higher_better)  — higher_better=False면 낮을수록 우수
_GARP_SIGNALS = {
    'peg':            ('peg', False),
    'rel_per':        ('rel_per', False),       # 후행 PER 섹터 상대
    'rel_fwd_pe':     ('rel_fwd_pe', False),    # 포워드(추정) PER 섹터 상대 — 경기민감주 함정 완화
    'eps_growth':     ('eps_growth', True),
    'rev_growth':     ('rev_growth', True),
    'roe':            ('roe', True),
    'debt_to_equity': ('debt_to_equity', False),
    'near_52w_high':  ('near_52w_high', True),
    'analyst_upside': ('analyst_upside', True),
    'est_rev_mag':    ('est_rev_mag', True),     # 90일 +1y EPS 추정치 변화% (revision drift)
    'est_rev_breadth':('est_rev_breadth', True), # 상향-하향 애널리스트 비율 (breadth)
}
# 축 = 소속 신호 백분위 평균(가용분만)
_GARP_AXIS_SIGNALS = {
    'value':     ['peg', 'rel_per', 'rel_fwd_pe'],
    'growth':    ['eps_growth', 'rev_growth'],
    'quality':   ['roe', 'debt_to_equity'],
    'momentum':  ['near_52w_high'],
    # 센티먼트 = 목표가 + 추정치 상향(magnitude·breadth) 합성. raw revision 단독은
    # 사후 감쇠하나 합성은 GFC 이후도 유의(Guerard CTEF) — 가장 검증된 단기 알파.
    'sentiment': ['analyst_upside', 'est_rev_mag', 'est_rev_breadth'],
}


def _median(xs: list):
    s = sorted(xs); n = len(s)
    if n == 0:
        return None
    return s[n // 2] if n % 2 else (s[n // 2 - 1] + s[n // 2]) / 2


def _pct_rank(vals: list, v, higher_better: bool) -> float:
    """vals: 동일 신호의 가용값(None 제외, v 포함). 0~100, 높을수록 우수.
    higher_better=False(낮을수록 좋음)는 더 큰 값을 '열등'으로 카운트."""
    n = len(vals)
    if n <= 1:
        return 50.0   # 단일 표본 — 순위 불가, 중립
    if higher_better:
        worse = sum(1 for x in vals if x < v)
    else:
        worse = sum(1 for x in vals if x > v)
    return round(worse / (n - 1) * 100, 2)


def _garp_gate(m: dict):
    """필수 게이트(정적). raw 값 기준. 데이터 없음(None)은 탈락 아님(면제 — 정직성).
    반환 (pass: bool, reason: str)."""
    peg = m.get('peg')
    if peg is not None and peg > 1.5:
        return False, 'PEG>1.5'
    eg = m.get('eps_growth')
    if eg is not None and eg <= 0:
        return False, 'EPS성장≤0'
    dte = m.get('debt_to_equity')
    if dte is not None and dte >= 200:
        return False, '부채비율≥200'
    # 가치 함정 방지: 싸도 매출이 급감하는 사양산업은 제외
    rev = m.get('rev_growth')
    if rev is not None and rev <= -15:
        return False, '매출 급감'
    return True, ''


def _garp_score(rows: list) -> list:
    """universe 전체 raw dict 리스트 입력 → pct_*·composite_score·gate_* 부여 후 반환.
    백분위·rel_per는 시장(US/KR)별로 분리 계산. 순수함수 (I/O·전역상태 없음)."""
    rows = [dict(r) for r in rows]   # 비파괴
    by_market: dict = {}
    for r in rows:
        by_market.setdefault(r.get('market', 'US'), []).append(r)

    for group in by_market.values():
        # rel_per·rel_fwd_pe 파생: 같은 섹터 median PER 대비 (낮을수록 상대적으로 쌈).
        # 시장 전체가 아닌 '섹터 내' 비교 → 은행(저PER)을 반도체(고PER)와 직접 안 비교(2-B 섹터중립).
        sectors: dict = {}
        for r in group:
            sectors.setdefault(r.get('sector', ''), []).append(r)
        for srows in sectors.values():
            med_t = _median([r['trailing_pe'] for r in srows
                             if r.get('trailing_pe') and r['trailing_pe'] > 0])
            med_f = _median([r['forward_pe'] for r in srows
                             if r.get('forward_pe') and r['forward_pe'] > 0])
            for r in srows:
                pe = r.get('trailing_pe'); fpe = r.get('forward_pe')
                r['rel_per']    = round(pe / med_t, 3) if (pe and pe > 0 and med_t) else None
                r['rel_fwd_pe'] = round(fpe / med_f, 3) if (fpe and fpe > 0 and med_f) else None

        # 신호별 가용값 리스트 (시장 내)
        sig_vals = {sig: [r[key] for r in group if r.get(key) is not None]
                    for sig, (key, _hb) in _GARP_SIGNALS.items()}

        for r in group:
            sig_pct = {}
            for sig, (key, hb) in _GARP_SIGNALS.items():
                v = r.get(key)
                sig_pct[sig] = None if v is None else _pct_rank(sig_vals[sig], v, hb)
            axis_pct = {}
            for axis, sigs in _GARP_AXIS_SIGNALS.items():
                avail = [sig_pct[s] for s in sigs if sig_pct[s] is not None]
                axis_pct[axis] = round(sum(avail) / len(avail), 2) if avail else None
            r['pct_value']     = axis_pct['value']
            r['pct_growth']    = axis_pct['growth']
            r['pct_quality']   = axis_pct['quality']
            r['pct_momentum']  = axis_pct['momentum']
            r['pct_sentiment'] = axis_pct['sentiment']
            r['data_completeness'] = sum(1 for a in axis_pct.values() if a is not None)

            passed, reason = _garp_gate(r)
            # 평가 불가 종목 제외: 현재가 없음(상폐/죽은 티커) 또는 5요소 중 3개 미만.
            # → 데이터 없어서 게이트를 '면제로 통과'하던 깡통/상폐 종목이 추천에 끼는 것 차단.
            if r.get('current_price') is None or r['data_completeness'] < 3:
                passed, reason = False, '데이터 부족'
            r['gate_pass'] = 1 if passed else 0
            r['gate_fail_reason'] = reason

            # 가용 축만 가중치 재정규화 후 가중합 → 0~100 (시장별 차등 가중)
            weights = _weights_for(r.get('market', 'US'))
            num = den = 0.0
            for axis, w in weights.items():
                ap = axis_pct[axis]
                if ap is not None:
                    num += w * ap; den += w
            base = num / den if den > 0 else 0.0
            # 결측 패널티: 5요소 중 부족분만큼 감점(×완성도/5). 한 축(예: 저평가 99)만으로
            # 상위에 오르는 것 차단 — 데이터 충실한 종목이 우선되도록(권위 확보).
            r['composite_score'] = round(base * (r['data_completeness'] / 5.0), 2)

        # ── 2차 패스: 섹터 내 백분위 ──────────────────────────────────
        # 2026-11-04 수용. 시장 내 백분위만 주면 "에너지가 강한 해라서 높은 건지,
        # 그 에너지 회사가 잘해서 높은 건지"를 가를 수 없다. 두 수를 나란히 둔다.
        # 같은 섹터 종목이 3개 미만이면 의미가 없으므로 아예 만들지 않는다(None).
        by_sector: dict = {}
        for r in group:
            by_sector.setdefault(r.get('sector', '') or '기타', []).append(r)
        for srows in by_sector.values():
            vals = [r['composite_score'] for r in srows]
            for r in srows:
                r['pct_sector'] = (None if len(srows) < 3
                                   else _pct_rank(vals, r['composite_score'], True))

        # ── 2차 패스: 위험 플래그 ────────────────────────────────────
        for r in group:
            r['risk_flags'] = ','.join(_risk_flags(r))
    return rows


# 위험 플래그 — **점수에 섞지 않는다.**
# 2026-11-04 제3자 검증 3곳이 "리스크 축을 점수에 넣어라"고 했지만, ChatGPT 의
# 단서가 맞다: 기회 점수와 위험을 한 숫자로 합치면 둘 다 안 보인다.
# 그래서 별도 플래그로만 띄운다. 그리고 **무엇을 못 재는지도 같이 적는다** —
# 유동성·회계품질·지배구조는 수집하는 데이터가 아예 없다. 없는 것을 있는 척하지 않는다.
RISK_FLAG_KO = {
    'leverage':  '고부채',
    'loss':      '적자',
    'thin_data': '데이터 부족',
    'stretched': '52주 고점 근접',
    'no_peg':    'PEG 없음',
    'few_analysts': '애널리스트 소수',
}
RISK_UNMEASURED = ('유동성(거래대금·호가 스프레드)', '회계 품질', '지배구조', '소송·규제 이벤트')


def _risk_flags(r: dict) -> list:
    # 가진 데이터로만 판정. 기준은 전부 여기 한 곳에만 쓴다(화면은 이 값을 받아 쓴다).
    out = []
    dte = r.get('debt_to_equity')
    if dte is not None and dte >= 200:          # 부채비율 200% = 자기자본의 2배
        out.append('leverage')
    pm = r.get('profit_margin')
    if pm is not None and pm < 0:
        out.append('loss')
    if (r.get('data_completeness') or 0) < 5:
        out.append('thin_data')
    n52 = r.get('near_52w_high')
    if n52 is not None and n52 >= 0.98:         # 고점의 98% 이상
        out.append('stretched')
    if r.get('peg') is None:
        out.append('no_peg')
    na = r.get('num_analysts')
    if na is not None and na < 5:
        out.append('few_analysts')
    return out


def _discovery_universe() -> list:
    """US_SECTOR_TOP + KR_SECTOR_TOP 병합·dedup. 반환 [{ticker, name, market, sector}]."""
    seen: set = set()
    out: list = []
    for market, table in (('US', US_SECTOR_TOP), ('KR', KR_SECTOR_TOP)):
        for sector, stocks in table.items():
            for tkr, name in stocks:
                key = str(tkr).upper()
                if key in seen:
                    continue
                seen.add(key)
                out.append({'ticker': key, 'name': name,
                            'market': market, 'sector': sector})
    return out


def _ttm_yoy(vals: list):
    """분기값 리스트(시간순, 최신이 끝) → TTM YoY 성장률 % 또는 None.
    최근 4분기 합 vs 직전 4분기 합. 직전 합이 음수/0이면 왜곡 → None."""
    xs = [v for v in vals if v is not None]
    if len(xs) < 8:
        return None
    recent = sum(xs[-4:]); prior = sum(xs[-8:-4])
    if prior <= 0:
        return None
    return round((recent - prior) / prior * 100, 2)


def _eps_yoy_from_trend(trend: dict):
    """_financials_trend의 eps(과거 실적) → 최신 분기 vs 4분기 전 YoY %.
    적자(음수) 기준연도는 성장률 왜곡 → None."""
    eps = [e['actual'] for e in trend.get('eps', [])
           if not e.get('is_future') and e.get('actual') is not None]
    if len(eps) < 5:
        return None
    latest, prior = eps[-1], eps[-5]
    if prior is None or prior <= 0:
        return None
    return round((latest - prior) / prior * 100, 2)


def _est_revision(ticker: str):
    """US 애널리스트 추정치 상향 — (90일 +1y EPS 변화%, breadth -1~1) 또는 (None, None).
    forecast-revision drift = 가장 검증된 단기 알파(Huang 2022·PEAD). yfinance eps_trend/eps_revisions."""
    def _work():
        import yfinance as yf
        tk = yf.Ticker(ticker.upper())
        mag = brd = None
        try:
            tr = tk.eps_trend
            if tr is not None and '+1y' in tr.index:
                cur, ago = tr.loc['+1y', 'current'], tr.loc['+1y', '90daysAgo']
                if cur and ago and float(ago) != 0 and not _nan(cur) and not _nan(ago):
                    mag = round((float(cur) - float(ago)) / abs(float(ago)) * 100, 2)
        except Exception:
            pass
        try:
            rv = tk.eps_revisions
            if rv is not None and '+1y' in rv.index:
                up = rv.loc['+1y', 'upLast30days']; dn = rv.loc['+1y', 'downLast30days']
                up = float(up) if up and not _nan(up) else 0.0
                dn = float(dn) if dn and not _nan(dn) else 0.0
                if up + dn > 0:
                    brd = round((up - dn) / (up + dn), 3)
        except Exception:
            pass
        return mag, brd
    try:
        with _cf.ThreadPoolExecutor(max_workers=1) as ex:
            return ex.submit(_work).result(timeout=8)
    except Exception:
        return None, None


def _discovery_raw_metrics(ticker: str, market: str) -> dict:
    """1종목 raw 지표 수집. 실패·미제공 축은 None(가짜값 금지). 종목당 격리(예외 흡수)."""
    m: dict = {
        'peg': None, 'trailing_pe': None, 'forward_pe': None, 'eps_growth': None,
        'rev_growth': None, 'roe': None, 'debt_to_equity': None,
        'near_52w_high': None, 'analyst_upside': None,
        'est_rev_mag': None, 'est_rev_breadth': None,
        'current_price': None, 'target_price': None, 'profit_margin': None,
        'exchange': '', 'quote_type': '',
    }
    try:
        f = _stock_fundamentals(ticker) or {}
        m['trailing_pe'] = f.get('trailing_pe')
        m['forward_pe'] = f.get('forward_pe')   # US: yfinance forwardPE / KR: Naver 추정PER
        m['roe'] = f.get('roe')
        try:
            trend = _financials_trend(ticker) or {}
        except Exception:
            trend = {}
        raw_eps_g = _eps_yoy_from_trend(trend)
        # 성장률 winsorize(+50% 상한): 적자→흑자·코로나백신 소멸 같은 기저효과로 YoY가 수백%
        # 튀어 성장 순위를 지배하는 것을 차단. 음수는 그대로(게이트가 거름).
        m['eps_growth'] = (min(raw_eps_g, 50.0) if (raw_eps_g is not None and raw_eps_g > 0) else raw_eps_g)
        # rev_growth: yfinance info의 revenueGrowth가 US/KR 모두 안정적 → 1차.
        # 분기 합산 YoY(_ttm_yoy)는 yfinance가 4~5분기만 줘 대개 None → fallback.
        raw_rev_g = _ttm_yoy([r.get('value') for r in trend.get('revenue', [])])
        m['rev_growth'] = (min(raw_rev_g, 50.0) if (raw_rev_g is not None and raw_rev_g > 0) else raw_rev_g)

        if market == 'US':
            rg = f.get('revenue_growth')
            if rg is not None:
                m['rev_growth'] = min(rg, 50.0) if rg > 0 else rg
            up = f.get('peg_ratio')   # Yahoo PEG(5년 성장 기반) — 비현실치(≤0.1)는 데이터오류로 드롭
            m['peg'] = up if (up is not None and up > 0.1) else None
            m['debt_to_equity'] = f.get('debt_to_equity')
            m['profit_margin'] = f.get('profit_margin')
            full = _stock_full(ticker) or {}
            cur = full.get('current_price'); hi = full.get('week_52_high')
            m['current_price'] = cur
            m['exchange'] = full.get('exchange', '') or ''
            m['quote_type'] = full.get('quote_type', '') or ''
            if cur and hi and hi > 0:
                m['near_52w_high'] = round(cur / hi, 4)
            tgt = full.get('target_mean'); na = full.get('num_analysts') or 0
            m['num_analysts'] = int(na) or None
            if cur and tgt and na >= 3:
                m['target_price'] = round(float(tgt), 2)
                m['analyst_upside'] = round((tgt - cur) / cur * 100, 2)
            m['est_rev_mag'], m['est_rev_breadth'] = _est_revision(ticker)  # 추정치 상향(3-B)
        else:  # KR — PEG는 Naver PER로 계산, 그 외(부채·마진·목표가)는 yfinance .KS info
            def _f2(v):
                try:
                    x = float(v); return None if _nan(x) else x
                except Exception:
                    return None
            # yfinance .KS/.KQ info 1회 조회: 한국 대형주는 부채·마진·애널리스트 목표가까지 제공
            info_kr, used_sfx = {}, ''
            for sfx in ('.KS', '.KQ'):
                ik = _yf_info_safe(kr_code(ticker) + sfx, timeout=6)
                if ik and (ik.get('regularMarketPrice') or ik.get('revenueGrowth') is not None
                           or ik.get('exchange')):
                    info_kr, used_sfx = ik, sfx; break
            if m['rev_growth'] is None and info_kr.get('revenueGrowth') is not None:
                _rg = round(info_kr['revenueGrowth'] * 100, 2)
                m['rev_growth'] = min(_rg, 50.0) if _rg > 0 else _rg
            m['exchange'] = info_kr.get('exchange') or (
                'KSC' if used_sfx == '.KS' else 'KOE' if used_sfx == '.KQ' else '')
            m['quote_type'] = info_kr.get('quoteType') or 'EQUITY'
            m['debt_to_equity'] = _f2(info_kr.get('debtToEquity'))      # 안정성 축 보강
            pm = _f2(info_kr.get('profitMargins'))
            m['profit_margin'] = round(pm * 100, 2) if pm is not None else None
            cur = _f2(info_kr.get('currentPrice')) or _f2(info_kr.get('regularMarketPrice'))
            tgt = _f2(info_kr.get('targetMeanPrice'))
            na = info_kr.get('numberOfAnalystOpinions') or 0
            if cur and tgt and na >= 3:                                 # 기대(전문가) 축 보강
                m['target_price'] = round(tgt, 2)
                m['analyst_upside'] = round((tgt - cur) / cur * 100, 2)
            # PEG는 지속가능 성장 구간(0<성장≤50%)에서만 계산. raw 성장률이 50% 초과(적자턴어라운드·
            # 코로나기저·시클리컬 고점)면 PEG 드롭 → 가치는 PER·선행PER로만 평가(가짜 초저PEG 방지).
            pe = m['trailing_pe']
            if pe and pe > 0 and raw_eps_g is not None and 0 < raw_eps_g <= 50:
                m['peg'] = round(pe / raw_eps_g, 3)
            # current_price + near_52w_high: KR 차트(_kr_history), 없으면 info 현재가
            try:
                hist = _kr_history(ticker) or []
                bars = hist[-252:]
                highs = [b['high'] for b in bars if b.get('high')]
                last = bars[-1]['close'] if bars and bars[-1].get('close') else None
                m['current_price'] = last or cur
                if highs and last:
                    mx = max(highs)
                    if mx > 0:
                        m['near_52w_high'] = round(last / mx, 4)
            except Exception:
                m['current_price'] = m['current_price'] or cur
    except Exception:
        pass
    return m


# ─── ETF 발굴 (개별종목과 별도 모델: 추세 50% · 저비용 25% · 규모 25%) ──────
# ETF는 PEG·EPS·ROE가 없어(바스켓) GARP 부적합 → 전용 점수. US는 보수율·AUM 제공,
# KR ETF는 yfinance에 보수율·AUM 없어 추세·거래량 위주(정직 N/A).
US_ETFS = {
    'SPY': ('SPDR S&P 500', '미국 대표'), 'QQQ': ('Invesco QQQ', '미국 나스닥100'),
    'VOO': ('Vanguard S&P 500', '미국 대표'), 'VTI': ('Vanguard 전체시장', '미국 전체'),
    'IWM': ('iShares 러셀2000', '미국 중소형'), 'DIA': ('SPDR 다우30', '미국 대표'),
    'XLK': ('Tech Select', '미국 기술'), 'XLF': ('Financial Select', '미국 금융'),
    'XLE': ('Energy Select', '미국 에너지'), 'XLV': ('Health Select', '미국 헬스케어'),
    'SMH': ('VanEck 반도체', '반도체'), 'SCHD': ('Schwab 배당', '미국 배당'),
    'VUG': ('Vanguard 성장', '미국 성장'), 'VTV': ('Vanguard 가치', '미국 가치'),
    'ARKK': ('ARK 이노베이션', '혁신성장'), 'TLT': ('iShares 20년채', '미국 장기채'),
    'GLD': ('SPDR 금', '금'), 'EFA': ('iShares 선진국', '해외 선진국'),
}
KR_ETFS = {
    '069500': ('KODEX 200', '한국 대표'), '102110': ('TIGER 200', '한국 대표'),
    '229200': ('KODEX 코스닥150', '코스닥'), '091160': ('KODEX 반도체', '반도체'),
    '305720': ('KODEX 2차전지산업', '2차전지'), '102780': ('KODEX 삼성그룹', '삼성그룹'),
    '379800': ('KODEX 미국S&P500', '미국주식'), '360750': ('TIGER 미국S&P500', '미국주식'),
    '133690': ('TIGER 미국나스닥100', '미국주식'), '132030': ('KODEX 골드선물', '금'),
    '273130': ('KODEX 종합채권액티브', '한국 채권'),
}

def _discovery_etf_universe() -> list:
    out: list = []
    for tkr, (nm, cat) in US_ETFS.items():
        out.append({'ticker': tkr.upper(), 'name': nm, 'market': 'US', 'sector': cat})
    for code, (nm, cat) in KR_ETFS.items():
        out.append({'ticker': code, 'name': nm, 'market': 'KR', 'sector': cat})
    return out

# ETF 신호 → higher_better
_ETF_SIGNALS = {'near_52w_high': True, 'ret_6m': True, 'expense_ratio': False,
                'aum': True, 'avg_volume': True}
_ETF_GROUPS = {'momentum': (['near_52w_high', 'ret_6m'], 0.50),
               'cost': (['expense_ratio'], 0.25), 'size': (['aum', 'avg_volume'], 0.25)}

def _etf_score(rows: list) -> list:
    """ETF 전용 점수 — 추세·저비용·규모. 시장별 백분위. 순수함수."""
    rows = [dict(r) for r in rows]
    by_market: dict = {}
    for r in rows:
        by_market.setdefault(r.get('market', 'US'), []).append(r)
    for group in by_market.values():
        sig_vals = {s: [r[s] for r in group if r.get(s) is not None] for s in _ETF_SIGNALS}
        for r in group:
            sig_pct = {}
            for s, hb in _ETF_SIGNALS.items():
                v = r.get(s)
                sig_pct[s] = None if v is None else _pct_rank(sig_vals[s], v, hb)
            grp = {}
            for gname, (sigs, _w) in _ETF_GROUPS.items():
                avail = [sig_pct[s] for s in sigs if sig_pct[s] is not None]
                grp[gname] = round(sum(avail) / len(avail), 2) if avail else None
            r['pct_momentum'] = grp['momentum']     # 표시용 (추세)
            r['pct_value'] = grp['cost']            # 표시용 (저비용)
            r['pct_quality'] = grp['size']          # 표시용 (규모)
            r['pct_growth'] = None; r['pct_sentiment'] = None
            r['data_completeness'] = sum(1 for v in grp.values() if v is not None)
            num = den = 0.0
            for gname, (_s, w) in _ETF_GROUPS.items():
                if grp[gname] is not None:
                    num += w * grp[gname]; den += w
            base = num / den if den > 0 else 0.0
            # 결측 패널티: 한국 ETF는 보수율(저비용)이 *구조적으로* 미제공 → 그걸 결측으로 벌하면
            # 한·미 형평성 붕괴(고성과 KR ETF가 부당 강등). KR은 달성가능 축수(추세+규모=2) 기준으로
            # 재정규화, 미국은 3축 기준. 같은 시장 안에서 진짜 결측(예: 추세 누락)만 페널티.
            expected = 2 if r.get('market') == 'KR' else 3
            r['composite_score'] = round(base * min(1.0, r['data_completeness'] / expected), 2)
            ok = r.get('current_price') is not None and grp['momentum'] is not None
            r['gate_pass'] = 1 if ok else 0
            r['gate_fail_reason'] = '' if ok else '데이터 부족'
    return rows

def _discovery_etf_metrics(ticker: str, market: str) -> dict:
    """ETF raw 지표 — 추세(52주·6개월)·보수율·AUM·거래량. 종목당 격리."""
    m: dict = {'near_52w_high': None, 'ret_6m': None, 'expense_ratio': None, 'aum': None,
               'avg_volume': None, 'current_price': None, 'exchange': '', 'quote_type': 'ETF'}
    try:
        info, sym = {}, None
        if market == 'US':
            info = _yf_info_safe(ticker.upper(), timeout=8); sym = ticker.upper()
        else:
            for sfx in ('.KS', '.KQ'):
                ik = _yf_info_safe(kr_code(ticker) + sfx, timeout=6)
                if ik and (ik.get('regularMarketPrice') or ik.get('navPrice')):
                    info, sym = ik, kr_code(ticker) + sfx; break
        cur = info.get('currentPrice') or info.get('regularMarketPrice') or info.get('navPrice')
        hi = info.get('fiftyTwoWeekHigh')
        m['current_price'] = float(cur) if cur and not _nan(cur) else None
        if m['current_price'] and hi and float(hi) > 0:
            m['near_52w_high'] = round(m['current_price'] / float(hi), 4)
        exp = info.get('annualReportExpenseRatio') or info.get('netExpenseRatio')
        m['expense_ratio'] = round(float(exp), 3) if exp and not _nan(exp) else None  # 이미 % 단위
        aum = info.get('totalAssets')
        m['aum'] = float(aum) if aum and not _nan(aum) else None
        vol = info.get('averageVolume') or info.get('averageVolume10days')
        m['avg_volume'] = float(vol) if vol and not _nan(vol) else None
        m['exchange'] = info.get('exchange', '') or ''
        try:
            res = _yf_chart(sym, '6mo', '1d') if sym else None
            if res:
                cl = [c for c in res.get('indicators', {}).get('quote', [{}])[0].get('close', []) if c is not None]
                if len(cl) > 5 and cl[0]:
                    r6 = round((cl[-1] / cl[0] - 1) * 100, 2)
                    # 차트 데이터 오류(분할 미반영 등)로 6mo 수익률이 비현실적이면 버림
                    m['ret_6m'] = r6 if -95 < r6 < 150 else None
        except Exception:
            pass
    except Exception:
        pass
    return m


# ─── 저점 발굴 (AI·바이오 혁신/턴어라운드) — 적자 착시 방어 + 바닥다지기 ──────
# Gemini 비판 보정: ① PSR÷R&D집중도(적자기업 가치) ② 현금런웨이 생존게이트(무모한 소각 배제)
# ③ 바닥다지기(고점이 아닌 저점·120선 돌파 포착). 흑자게이트는 적용 안 함(pre-profit 타깃 보존).
# US 한정(R&D·PSR 데이터). 상폐 종목은 게이트(현재가)가 자동 제외.
INNOVATION_UNIVERSE = {
    'SDGR': ('Schrödinger', 'AI 신약'), 'RXRX': ('Recursion', 'AI 신약'),
    'ABCL': ('AbCellera', 'AI 항체'), 'ABSI': ('Absci', 'AI 신약'),
    'RLAY': ('Relay Tx', 'AI 신약'), 'TEM': ('Tempus AI', 'AI 진단'),
    'CRSP': ('CRISPR Tx', '유전자편집'), 'NTLA': ('Intellia', '유전자편집'),
    'BEAM': ('Beam Tx', '유전자편집'), 'VERV': ('Verve Tx', '유전자편집'),
    'CRBU': ('Caribou', '유전자편집'), 'RCKT': ('Rocket Pharma', '유전자치료'),
    'PACB': ('PacBio', '유전체'), 'TWST': ('Twist Bio', '합성생물학'),
    'DNA': ('Ginkgo Bio', '합성생물학'), 'AI': ('C3.ai', 'AI 플랫폼'),
    'PATH': ('UiPath', 'AI 자동화'), 'SOUN': ('SoundHound', 'AI 음성'),
    'BBAI': ('BigBear.ai', 'AI 분석'), 'RXST': ('RxSight', '디지털 헬스'),
}

def _discovery_innov_universe() -> list:
    return [{'ticker': t, 'name': nm, 'market': 'US', 'sector': cat}
            for t, (nm, cat) in INNOVATION_UNIVERSE.items()]

def _yf_rnd(ticker: str):
    """income_stmt에서 최근 R&D 비용. 스레드 타임아웃 보호."""
    def _work():
        import yfinance as yf
        st = yf.Ticker(ticker).income_stmt
        if st is None or st.empty:
            return None
        row = next((x for x in st.index if 'research' in str(x).lower()), None)
        if row is None:
            return None
        v = st.loc[row].iloc[0]
        return float(v) if v == v else None   # NaN 거름
    try:
        with _cf.ThreadPoolExecutor(max_workers=1) as ex:
            return ex.submit(_work).result(timeout=8)
    except Exception:
        return None

def _base_building(closes: list, vols: list):
    """바닥다지기 raw(0~100, 높을수록 저점 다지기+초기 돌파). 120선 막 돌파 + 저변동성 + 거래량 유입."""
    import statistics as _st
    c = [x for x in (closes or []) if x]
    if len(c) < 130:
        return None
    ma120 = sum(c[-120:]) / 120
    cur = c[-1]
    if ma120 <= 0:
        return None
    dist = (cur / ma120 - 1) * 100               # 120일선 대비 %
    seg = c[-126:]
    rets = [seg[i] / seg[i - 1] - 1 for i in range(1, len(seg)) if seg[i - 1]]
    vol6m = _st.pstdev(rets) * 100 if len(rets) > 5 else None   # 일간 변동성%
    v = [x for x in (vols or []) if x]
    vsurge = (sum(v[-20:]) / 20) / (sum(v[-120:-20]) / 100) if len(v) >= 120 and sum(v[-120:-20]) else None
    score = 0.0
    if 0 <= dist <= 15: score += 45              # 막 돌파~초입(이상적)
    elif -6 <= dist < 0: score += 28             # 돌파 직전 바닥
    elif 15 < dist <= 30: score += 15            # 다소 진행
    if vol6m is not None: score += max(0.0, min(30.0, 30 - vol6m * 7))  # 저변동성 보상
    if vsurge is not None and vsurge > 1.2: score += 25                  # 거래량 유입
    return round(score, 1)

def _discovery_innov_metrics(ticker: str, market: str) -> dict:
    """저점발굴 raw — PSR·R&D집중도·런웨이·바닥다지기. US 한정. 종목당 격리."""
    m: dict = {'psr': None, 'rnd_intensity': None, 'runway_years': None,
               'pct_momentum': None, 'near_52w_high': None, 'current_price': None,
               'revenue': None, 'exchange': '', 'quote_type': 'INNOV'}
    try:
        info = _yf_info_safe(ticker.upper(), timeout=10)
        cur = info.get('currentPrice') or info.get('regularMarketPrice')
        m['current_price'] = float(cur) if cur and not _nan(cur) else None
        psr = info.get('priceToSalesTrailing12Months')
        rev = info.get('totalRevenue')
        m['revenue'] = float(rev) if rev and not _nan(rev) else None
        # PSR은 매출이 유의미할 때만(무매출 PSR 폭주 방지)
        if psr and not _nan(psr) and m['revenue'] and m['revenue'] >= 10e6:
            m['psr'] = round(float(psr), 2)
        rnd = _yf_rnd(ticker)
        if rnd and m['revenue'] and m['revenue'] > 0:
            m['rnd_intensity'] = round(rnd / m['revenue'], 3)
        # 런웨이: 현금 / 연간 소각. 흑자(FCF≥0)면 충분(99)
        cash = info.get('totalCash'); fcf = info.get('freeCashflow')
        if fcf is not None and not _nan(fcf):
            if fcf >= 0:
                m['runway_years'] = 99.0
            elif cash and not _nan(cash):
                m['runway_years'] = round(cash / abs(fcf), 2)
        hi = info.get('fiftyTwoWeekHigh')
        if m['current_price'] and hi and float(hi) > 0:
            m['near_52w_high'] = round(m['current_price'] / float(hi), 4)
        m['exchange'] = info.get('exchange', '') or ''
        res = _yf_chart(ticker.upper(), '1y', '1d')
        if res:
            q0 = res.get('indicators', {}).get('quote', [{}])[0]
            m['pct_momentum'] = _base_building(q0.get('close', []), q0.get('volume', []))
    except Exception:
        pass
    return m

# 임상 단계 바이오(3상 비용 폭증·유증 희석 위험 큼) → 런웨이 게이트 1.5년. AI SW 등은 1.0년.
_BIO_CLINICAL_CATS = {'AI 신약', 'AI 항체', '유전자편집', '유전자치료', '유전체', '합성생물학'}
# 저점발굴 신호 → higher_better
_INNOV_SIGNALS = {'mod_val': False, 'rnd_intensity': True, 'pct_momentum': True, 'runway_years': True}
_INNOV_W = {'mod_val': 0.30, 'rnd_intensity': 0.20, 'pct_momentum': 0.35, 'runway_years': 0.15}

def _innov_score(rows: list) -> list:
    """저점발굴 점수 — 변형밸류(PSR÷R&D) 30·파이프라인(R&D) 20·바닥다지기 35·생존 15. 순수함수."""
    rows = [dict(r) for r in rows]
    for r in rows:
        # ① R&D집중도 상한 캡을 mod_val 계산 *전에* 적용 — 캡 전 값(예 RXRX 720%)으로 나누면
        #    무모한 현금소각 기업의 변형밸류가 비정상적으로 낮아져(=저평가 오인) 상위 독식.
        #    캡 후 값으로 계산하면 mod_val ≥ PSR/3.0 하한이 보장됨(분모 폭주 방지).
        if r.get('rnd_intensity') is not None:
            r['rnd_intensity'] = min(r['rnd_intensity'], 3.0)
        # 런웨이는 흑자(99) 상한 캡 — 순위 왜곡 방지
        if r.get('runway_years') is not None:
            r['runway_years'] = min(r['runway_years'], 10.0)
        # ② 변형 밸류: PSR ÷ (캡 적용된)R&D집중도. 낮을수록 저평가 + 진짜 파이프라인. 둘 다 있을 때만.
        r['mod_val'] = (round(r['psr'] / r['rnd_intensity'], 2)
                        if r.get('psr') and r.get('rnd_intensity') and r['rnd_intensity'] > 0 else None)
    sig_vals = {s: [r[s] for r in rows if r.get(s) is not None] for s in _INNOV_SIGNALS}
    for r in rows:
        pcts = {}
        for s, hb in _INNOV_SIGNALS.items():
            v = r.get(s)
            pcts[s] = None if v is None else _pct_rank(sig_vals[s], v, hb)
        r['pct_value'] = pcts['mod_val']
        r['pct_growth'] = pcts['rnd_intensity']
        r['pct_momentum'] = pcts['pct_momentum']
        r['pct_quality'] = pcts['runway_years']
        r['pct_sentiment'] = None
        r['data_completeness'] = sum(1 for v in pcts.values() if v is not None)
        num = den = 0.0
        for s, w in _INNOV_W.items():
            if pcts[s] is not None:
                num += w * pcts[s]; den += w
        base = num / den if den > 0 else 0.0
        r['composite_score'] = round(base * (r['data_completeness'] / 4.0), 2)   # 결측 패널티(/4)
        # 생존 게이트: 현재가 + 바닥다지기 데이터 + 런웨이(임상 바이오 1.5년·그 외 1.0년).
        # 임상 바이오는 3상 비용·유상증자(주주가치 희석) 위험이 커 마지노선을 1.5년으로 강화.
        rw = r.get('runway_years')
        min_rw = 1.5 if r.get('sector') in _BIO_CLINICAL_CATS else 1.0
        ok = (r.get('current_price') is not None and r.get('pct_momentum') is not None
              and rw is not None and rw >= min_rw)
        r['gate_pass'] = 1 if ok else 0
        r['gate_fail_reason'] = '' if ok else ('현금소진 위험' if (rw is not None and rw < min_rw) else '데이터 부족')
    return rows


def _check_satellite_ceiling(holdings: list, threshold: float = 0.05) -> dict:
    """[로드맵 #6 골격] 저점발굴(고위험 '위성') 자산이 총자산의 threshold(기본 5%)를 넘으면 경고.

    holdings: [{'ticker', 'value_krw'}] — value_krw는 통화 환산 완료된 평가액.
    INNOVATION_UNIVERSE(저점발굴 큐레이션)에 속한 티커를 위성 자산으로 식별.
    순수 함수 — 한도 초과 시 시스템 로그 경고만 남김(강제 차단/UI 연동은 #6 본구현에서).
    반환: {over, satellite_value, total_value, ratio, threshold, satellite_tickers}."""
    satellite = {t.upper() for t in INNOVATION_UNIVERSE}
    total = sat = 0.0
    hits: list = []
    for h in holdings or []:
        try:
            v = float(h.get('value_krw') or 0)
        except (TypeError, ValueError):
            v = 0.0
        if v <= 0:
            continue
        total += v
        if str(h.get('ticker', '')).upper() in satellite:
            sat += v
            hits.append(str(h.get('ticker', '')).upper())
    ratio = (sat / total) if total > 0 else 0.0
    over = ratio > threshold
    if over:
        import logging
        logging.warning(
            "satellite_ceiling exceeded: %.1f%% in bottom-discovery high-risk (%s) > %.0f%% cap",
            ratio * 100, ",".join(sorted(hits)), threshold * 100)
    return {'over': over, 'satellite_value': round(sat, 2), 'total_value': round(total, 2),
            'ratio': round(ratio, 4), 'threshold': threshold, 'satellite_tickers': sorted(hits)}


def safe_i_local(v):
    try: return int(v) if v and not _nan(v) else None
    except: return None

# AI 기반 신약개발 플랫폼(TechBio) — peer 큐레이션.
# Yahoo 추천은 'AI' 키워드로 데이터센터(APLD)·로봇(SERV) 등 이종 섹터를 섞으므로,
# 이 universe 종목은 동일 'AI 신약개발 플랫폼'끼리만 비교군을 구성한다.
# 우선순위 순서(저명한 AI 신약개발 플랫폼 먼저) — peer 선정 시 앞에서부터 채운다.
_AIDRUG_PEERS = ['RXRX', 'SDGR', 'EXAI', 'ABCL', 'RLAY', 'ABSI', 'CGEM', 'GRPH']

def _curated_aidrug_peers(ticker: str):
    """TechBio(AI 신약개발) universe면 큐레이션 peer 티커(자기 제외, 최대 4), 아니면 None.
    'AI' 키워드로 데이터센터(APLD)·로봇(SERV)이 섞이는 것 방지. (순수 함수 — 회귀 테스트로 보호)"""
    t = str(ticker).upper()
    if t in _AIDRUG_PEERS:
        return [p for p in _AIDRUG_PEERS if p != t][:4]
    return None

def _audit_stock_analysis(ticker: str, data: dict) -> list:
    """생성된 종목 분석이 섹터별 비즈니스 로직 규칙을 어겼는지 결정적 휴리스틱으로 점검.
    TechBio(AI 신약개발) 한정 — 위반 메시지 리스트 반환(빈 리스트=통과).
    저장 시 자동 실행되어 '경고'로 반환됨 → 사용자가 아니라 시스템이 출력 품질을 자가 검증."""
    issues = []
    if str(ticker).upper() not in _AIDRUG_PEERS:
        return issues

    def _txt(v):
        return ' '.join(str(x) for x in v) if isinstance(v, list) else str(v or '')

    # item 1 — 공동창업자 이사회 퇴임 + 전문경영인 전담을 '리스크'로 기계 분류 금지
    bear = _txt(data.get('bear'))
    if (('창업자' in bear) and (('퇴임' in bear) or ('이사회' in bear))
            and (('리스크' in bear) or ('불확실' in bear))):
        issues.append("item1 경영진: 창업자 이사회 퇴임을 리스크로 분류함 — "
                      "'연구→상업화·계약 단계 전환'의 중립~긍정 맥락으로 다시 서술 필요")

    # item 2 — 제조식 수주잔고만 있고 마일스톤/기술수출 언급 없음
    backlog = _txt(data.get('backlog'))
    if ((('수주 잔고' in backlog) or ('수주잔고' in backlog))
            and ('마일스톤' not in backlog) and ('기술수출' not in backlog)
            and ('License' not in backlog)):
        issues.append("item2 재무지표: 제조식 수주잔고 위주 — "
                      "잠재 마일스톤·기술수출(License-out) 잠재력으로 서술 필요")
    return issues

@ttl_cache(1800)
def _kr_peers(ticker: str) -> list:
    """한국 종목 동종비교 — Naver 종목 메인의 '동일업종비교' 테이블 스크래핑.
    self(첫 컬럼) 포함 최대 5개. US peers와 동일 dict 키. 실패 시 []."""
    code = kr_code(ticker)
    try:
        r = _session.get(f'https://finance.naver.com/item/main.naver?code={code}',
                         headers={'User-Agent': 'Mozilla/5.0'}, timeout=6)
        if r.status_code != 200:
            return []
        soup = BeautifulSoup(r.text, 'html.parser')
        sec = soup.select_one('.section.trade_compare')
        if not sec:
            return []
        # 종목 컬럼 (코드 + 명) — 중복 제거, 순서 유지, 최대 5
        cols, seen = [], set()
        for a in sec.select('a[href*="code="]'):
            m = re.search(r'code=(\d{6})', a.get('href', ''))
            if not m:
                continue
            cd = m.group(1)
            if cd in seen:
                continue
            seen.add(cd)
            nm = re.sub(r'\*?' + cd + r'$', '', a.get_text(strip=True)).rstrip('*').strip()
            cols.append({'code': cd, 'name': nm})
        cols = cols[:5]
        if not cols:
            return []
        def row_vals(pred):
            for tr in sec.select('table tbody tr'):
                th = tr.find('th')
                if th and pred(th.get_text(' ', strip=True)):
                    return [td.get_text(' ', strip=True) for td in tr.find_all('td')]
            return []
        prices = row_vals(lambda t: t.startswith('현재가'))
        chgs   = row_vals(lambda t: '등락률' in t)
        mcaps  = row_vals(lambda t: t.startswith('시가총액'))
        epss   = row_vals(lambda t: '주당순이익' in t)
        peers = []
        for i, c in enumerate(cols):
            g = lambda arr: arr[i] if i < len(arr) else ''
            price = _parse_kr_num(g(prices))
            eps   = _parse_kr_num(g(epss))
            mcap  = _parse_kr_num(g(mcaps))      # 억 단위
            raw_chg = g(chgs)
            cm = re.search(r'([\d.]+)\s*%', raw_chg)
            chg = float(cm.group(1)) if cm else None
            if chg is not None and ('하락' in raw_chg or '하향' in raw_chg or '-' in raw_chg):
                chg = -abs(chg)
            peers.append({
                'ticker':     c['code'],
                'name':       c['name'],
                'price':      price,
                'change_pct': chg,
                'market_cap': int(mcap * 1e8) if mcap else None,   # 억 → 원
                # 동일업종비교 EPS는 분기/기간 불일치로 PER 계산 시 왜곡 → 미표시
                'pe_ratio':   None,
                'eps':        eps,
                'forward_pe': None,
                'sector':     '',
            })
        return peers
    except Exception:
        return []

@ttl_cache(3600)
def _stock_peers(ticker: str) -> list:
    # KR 종목은 Naver 동일업종비교 스크래핑 (Yahoo peer 데이터 없음)
    if is_kr(ticker):
        return _kr_peers(ticker)
    try:
        t = ticker.upper()
        # TechBio(AI 신약개발)는 큐레이션 — 이종 'AI'(데이터센터·로봇) 배제. 그 외는 Yahoo 추천.
        peer_tickers = _curated_aidrug_peers(t)
        if peer_tickers is None:
            peer_tickers = []
            url = (f'https://query1.finance.yahoo.com/v6/finance/recommendationsbysymbol/'
                   f'{urllib.parse.quote(t)}')
            r = _session.get(url, timeout=8)
            if r.status_code == 200:
                recs = (r.json().get('finance', {}).get('result') or [{}])[0].get('recommendedSymbols', [])
                peer_tickers = [x['symbol'] for x in recs[:4] if x.get('symbol')]
        all_tickers = [t] + peer_tickers

        def _fetch_peer(pt):
            try:
                info = _yf_info_safe(pt, timeout=6)
                return {
                    'ticker':     pt,
                    'name':       info.get('shortName', pt),
                    'price':      _f(info.get('regularMarketPrice') or info.get('currentPrice')),
                    'change_pct': _f(info.get('regularMarketChangePercent')),
                    'market_cap': safe_i_local(info.get('marketCap')),
                    'pe_ratio':   _f(info.get('trailingPE')),
                    'eps':        _f(info.get('trailingEps')),
                    'forward_pe': _f(info.get('forwardPE')),
                    'dividend':   _f(info.get('dividendRate')),
                    'div_yield':  _f(info.get('dividendYield')),
                    'sector':     info.get('sector', ''),
                    'industry':   info.get('industry', ''),
                }
            except Exception:
                return None

        # 5개 동시 병렬 실행 → 순차 합산(40s) → 병렬(7s max)
        peers = []
        with _cf.ThreadPoolExecutor(max_workers=5) as ex:
            futs = {ex.submit(_fetch_peer, pt): pt for pt in all_tickers[:5]}
            for fut in _as_completed_safe(futs, timeout=8):
                try:
                    p = fut.result(timeout=0)
                    if p:
                        peers.append(p)
                except Exception:
                    pass
        return peers
    except Exception:
        return []

# ─── Pydantic ─────────────────────────────────────────────────────────
class Holding(BaseModel):
    ticker: str; name: str; quantity: float; avg_price: float; sector: str = ''
    manual_price: float = 0   # 외부 시세 미조회 종목용 사용자 직접 입력 참고가(0=미설정)
    asset_type: str = ''      # ''(미지정=상장) | LISTED_STOCK | LISTED_ETF | UNLISTED_FUND
    nav: float | None = None      # 비상장 펀드 기준가(1좌당). None=미수신
    nav_date: str | None = None   # 기준가 기준일 'YYYY-MM-DD'
    # 원화로 매수한 달러표시 자산(업비트 BTC 등)의 '입력 원본' 기록 — 계산에는 쓰지 않는다.
    # avg_price(달러)가 여전히 유일한 원가 기준이고, 아래 둘은 재편집·감사용 흔적일 뿐이다.
    # (환율이 변해도 avg_price 가 흔들리지 않게 하려는 의도. krw_avg_price / krw_fx = avg_price)
    krw_avg_price: float = 0   # 사용자가 입력한 원화 평단(0=미사용)
    krw_fx: float = 0          # 그 원화 평단을 나눌 때 쓴 매수시점 환율(0=미사용)

class WatchlistItem(BaseModel):
    ticker: str; name: str; exchange: str = ''; qtype: str = ''

class PortfolioData(BaseModel):
    portfolios: Dict[str, List[dict]]; watchlist: List[dict]

class YoutubeReq(BaseModel):
    video_id: str; title: str; channel: str = ''; api_key: str

# ─── Routes ───────────────────────────────────────────────────────────
_NO_CACHE = {"Cache-Control": "no-cache, no-store, must-revalidate", "Pragma": "no-cache", "Expires": "0"}

@app.get("/", include_in_schema=False)
def root():
    idx = os.path.join(STATIC_DIR, "index.html")
    if os.path.exists(idx):
        return FileResponse(idx, headers=_NO_CACHE)
    return {"status": "ok", "app": "다온 API v2"}

@app.get("/index.html", include_in_schema=False)
def root_index():
    """`/` 와 같은 파일. 2026-10-11: 이 라우트가 없어 **서비스워커 설치가 매번 실패**했다.

    워크박스 프리캐시 목록에는 `index.html` 이 들어 있고, 설치 중 그 URL 들을 전부 받는다.
    하나라도 200이 아니면 install 이 실패하고 워커는 redundant 가 된다 —
    그러면 `reg.active` 가 영영 생기지 않아 푸시 구독을 할 수 없다.
    `/` 만 있고 `/index.html` 이 없으면 사람 눈엔 멀쩡한데 PWA 만 조용히 죽는다.
    """
    return root()


@app.get("/api/reset", include_in_schema=False)
def pwa_reset():
    """앱이 백지일 때 쓰는 **탈출구**. 서비스워커·캐시를 전부 지우고 다시 받는다.

    2026-10-12: 홈 화면 앱이 통째로 뜨지 않는 일이 있었다. 서버·번들·SW 는 전부 정상이었고
    (운영에서 로그인 후 10개 탭 순회까지 무오류 확인), 문제는 **기기에 박힌 옛 서비스워커**였다.
    프리캐시가 404 로 깨지던 기간에 설치가 반복 실패하면서 남은 잔재다.

    왜 하필 `/api/reset` 인가 — 서비스워커의 navigateFallbackDenylist 가
    예나 지금이나 `/^\\/api\\//` 다. 즉 **지금까지 배포된 모든 버전의 SW 가 이 경로만은
    가로채지 않는다.** 앱 안의 '업데이트 확인' 버튼은 앱이 떠야 누를 수 있으므로,
    백지 상태에서는 쓸 수 없다. 탈출구는 앱 밖에 있어야 한다.
    """
    html = """<!doctype html><html lang="ko"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>다온 복구</title><style>
body{font-family:-apple-system,BlinkMacSystemFont,'Apple SD Gothic Neo','Malgun Gothic',sans-serif;
background:#0B1120;color:#E2E8F0;margin:0;display:flex;min-height:100vh;align-items:center;
justify-content:center;padding:24px}
.c{max-width:420px;width:100%}h1{font-size:18px;margin:0 0 8px}
p{font-size:13px;line-height:1.75;color:#94A3B8;margin:0 0 14px}
#log{font-size:12px;line-height:1.9;background:#111827;border:1px solid #1F2937;
border-radius:6px;padding:12px;margin:14px 0;white-space:pre-wrap}
a,button{display:block;width:100%;box-sizing:border-box;text-align:center;text-decoration:none;
padding:13px;border-radius:6px;font-size:14px;font-weight:700;font-family:inherit;
background:#0EA5E9;color:#fff;border:none;cursor:pointer}
</style></head><body><div class="c">
<h1>다온 복구</h1>
<p>앱이 열리지 않을 때 쓰는 화면입니다.<br>기기에 남은 옛 캐시와 서비스워커를 지웁니다.<br>
로그인 정보는 지우지 않습니다.</p>
<div id="log">준비 중…</div>
<a id="go" href="/">다온 열기</a>
</div><script>
var log = document.getElementById('log'), lines = [];
function say(t){ lines.push(t); log.textContent = lines.join('\\n'); }
(async function(){
  try {
    var regs = ('serviceWorker' in navigator) ? await navigator.serviceWorker.getRegistrations() : [];
    say('서비스워커 ' + regs.length + '개 발견');
    for (var i=0;i<regs.length;i++){ await regs[i].unregister(); }
    say(regs.length ? '서비스워커 해제 완료' : '해제할 서비스워커 없음');
  } catch(e){ say('서비스워커 해제 실패: ' + e); }
  try {
    var keys = ('caches' in window) ? await caches.keys() : [];
    say('캐시 ' + keys.length + '개 발견');
    for (var j=0;j<keys.length;j++){ await caches.delete(keys[j]); }
    say(keys.length ? '캐시 삭제 완료' : '삭제할 캐시 없음');
  } catch(e){ say('캐시 삭제 실패: ' + e); }
  say('');
  say('완료 — 아래 버튼으로 다시 여세요.');
  say('홈 화면 앱이라면 앱을 완전히 종료한 뒤 다시 열어주세요.');
})();
</script></body></html>"""
    return _FResponse(content=html, media_type="text/html; charset=utf-8",
                      headers=_NO_CACHE)


@app.get("/apple-touch-icon.png", include_in_schema=False)
@app.get("/apple-touch-icon-precomposed.png", include_in_schema=False)
def apple_touch_icon():
    """iOS 홈 화면 아이콘. 없으면 위와 같은 이유로 프리캐시가 깨진다.
    파일이 없으면 512 아이콘으로 대신한다 — 404 를 내보내지 않는 것이 핵심이다."""
    for name in ("apple-touch-icon.png", "icons/icon-192.png", "icons/icon-512.png"):
        p = os.path.join(STATIC_DIR, name)
        if os.path.exists(p):
            return FileResponse(p, media_type="image/png")
    raise HTTPException(404)


@app.get("/presentation.html", include_in_schema=False)
def serve_presentation():
    f = os.path.join(STATIC_DIR, "presentation.html")
    if os.path.exists(f):
        return FileResponse(f)
    raise HTTPException(404)

# Portfolio
@app.get("/api/portfolio")
def get_portfolio(cu: dict = Depends(get_current_user)):
    return _load_user_data(cu["user_id"])

@app.put("/api/portfolio")
def save_portfolio(data: PortfolioData, cu: dict = Depends(get_current_user)):
    # 일괄 저장 전 현재 상태를 백업 — 엑셀 업로드 등 대규모 변경 시 원복 가능
    try:
        current = _load_user_data(cu["user_id"])
        backup  = {
            'saved_at':   time(),
            'portfolios': current.get('portfolios', {}),
            'watchlist':  current.get('watchlist', []),
        }
        with _db() as conn:
            conn.execute(
                "INSERT OR REPLACE INTO settings(key, value) VALUES(?, ?)",
                (f"backup:{cu['user_id']}", json.dumps(backup, default=str))
            )
    except Exception:
        pass  # 백업 실패해도 저장은 진행
    _save_user_data(cu["user_id"], data.model_dump()); return {"ok": True}

def _user_account_keys(user_id: str) -> set:
    """사용자의 계좌 key 집합 — validation용."""
    with _db() as conn:
        rows = conn.execute("SELECT key FROM accounts WHERE user_id=?", (user_id,)).fetchall()
    return {r['key'] for r in rows}

@app.post("/api/portfolio/{account}/add")
def add_holding(account: str, h: Holding, cu: dict = Depends(require_approved)):
    valid = _user_account_keys(cu['user_id'])
    # 시드 안된 사용자: 기본 4종 시드 후 재확인
    if not valid:
        _seed_default_accounts(cu['user_id'])
        valid = _user_account_keys(cu['user_id'])
    if account not in valid:
        raise HTTPException(400, f"존재하지 않는 계좌입니다: {account}")
    # 'BTC' → 'BTC-USD' 자동 정규화 + 암호화폐면 asset_type/이름 자동 채움
    h.ticker = normalize_crypto(h.ticker)
    if is_crypto(h.ticker):
        h.asset_type = h.asset_type or ASSET_CRYPTO
        if not (h.name or '').strip():
            h.name = crypto_name(h.ticker)
        if not (h.sector or '').strip():
            h.sector = '암호화폐'
    ok, why = validate_ticker(h.ticker, h.asset_type)
    if not ok:
        raise HTTPException(400, why)
    ud = _load_user_data(cu["user_id"])
    holdings = ud['portfolios'].get(account, [])
    for i, x in enumerate(holdings):
        if x['ticker'].upper() == h.ticker.upper():
            holdings[i] = h.model_dump()
            ud['portfolios'][account] = holdings
            _save_user_data(cu["user_id"], ud); return {"ok": True, "action": "updated"}
    holdings.append(h.model_dump())
    ud['portfolios'][account] = holdings
    _save_user_data(cu["user_id"], ud); return {"ok": True, "action": "added"}

@app.delete("/api/portfolio/{account}/{ticker}")
def del_holding(account: str, ticker: str, cu: dict = Depends(get_current_user)):
    ud = _load_user_data(cu["user_id"])
    ud['portfolios'][account] = [x for x in ud['portfolios'].get(account, [])
                                  if x['ticker'].upper() != ticker.upper()]
    _save_user_data(cu["user_id"], ud); return {"ok": True}

@app.post("/api/watchlist/add")
def add_watchlist(item: WatchlistItem, cu: dict = Depends(get_current_user)):
    item.ticker = normalize_crypto(item.ticker)
    if is_crypto(item.ticker) and not (item.name or '').strip():
        item.name = crypto_name(item.ticker)
    ok, why = validate_ticker(item.ticker)
    if not ok:
        raise HTTPException(400, why)
    ud = _load_user_data(cu["user_id"])
    wl = ud.get('watchlist', [])
    if not any(w['ticker'].upper() == item.ticker.upper() for w in wl):
        wl.append(item.model_dump()); ud['watchlist'] = wl
        _save_user_data(cu["user_id"], ud)
    return {"ok": True}

@app.delete("/api/watchlist/{ticker}")
def del_watchlist(ticker: str, cu: dict = Depends(get_current_user)):
    ud = _load_user_data(cu["user_id"])
    ud['watchlist'] = [w for w in ud.get('watchlist', [])
                       if w['ticker'].upper() != ticker.upper()]
    _save_user_data(cu["user_id"], ud); return {"ok": True}

# Settings — API Key (서버에 영구 저장, 모든 기기 공유) — admin 전용
@app.get("/api/settings/apikey")
def get_apikey(cu: dict = Depends(require_admin)):
    key = _stored_api_key()
    return {"has_key": bool(key)}

class ApiKeyReq(BaseModel):
    key: str

@app.put("/api/settings/apikey")
def set_apikey(req: ApiKeyReq, cu: dict = Depends(require_admin)):
    with _db() as conn:
        conn.execute("INSERT OR REPLACE INTO settings(key,value) VALUES('anthropic_key',?)",
                     (req.key.strip(),))
    return {"ok": True}

# API Key 존재 여부만 체크 (모든 사용자 — AI 기능 사용 가능 여부 판단용)
@app.get("/api/settings/apikey/status")
def get_apikey_status(cu: dict = Depends(get_current_user)):
    return {"has_key": bool(_stored_api_key())}

# Market
# ===========================================================================
# 거시 시황 브리핑 — "오늘 시장에서 무엇을 확인할 것인가" (2026-11-05)
# ===========================================================================
# 오너 요청: 지수·환율·금리·원자재·코인이 매일 움직이는데, 투자자로서 취할 것과
# 내 종목에 비춘 것을 매일 한 자리에서 보고 싶다.
#
# 설계에서 가른 두 가지:
#
# (1) **거시 해설은 공용, 내 종목 연결은 개인.** 거시는 모든 사용자에게 같은 글이라
#     하루 2번 한 번만 만들어 나눠 쓴다(macro_brief). 내 종목에 비추는 부분만
#     사용자별로 만든다(macro_brief_user). 전자를 사용자 수만큼 만들면 같은 글에
#     같은 돈을 N 번 낸다.
#
# (2) **연결은 규칙이 먼저, AI 는 나중.** "금리가 올랐다 -> 내 성장주 비중이 n%"는
#     계산이지 추론이 아니다. 계산할 수 있는 것을 AI 에게 시키면 **틀릴 수 있는
#     형태로 바꾸는 것**이다. 그래서 숫자는 서버가 세고, AI 는 그 숫자를 읽고
#     "그래서 무엇을 볼 것인가"만 쓴다.
#
# 못 재는 것을 재는 척하지 않는다. 시세로는 물가·기준금리를 읽을 수 없다.
# 장 전 세션에서만 웹 검색으로 가져오고, 못 찾으면 '확인 필요'로 남긴다.

# 브리핑이 읽는 것 — _market_data 의 12종에 금리 곡선·유가·구리를 더한다.
# (name, ticker, 분류) · 분류는 프런트 묶음과 프롬프트 섹션 양쪽에 쓴다.
#
# 주의: 야후는 미국 2년물을 주지 않는다. 금리 곡선은 13주(^IRX) · 5년(^FVX) ·
# 10년(^TNX) · 30년(^TYX) 넷으로 읽는다. 없는 만기를 있는 척 라벨링하면
# 그 숫자를 보고 장단기 역전을 판단하게 된다.
MACRO_TICKERS = [
    ('S&P500',    '^GSPC',    'index'),
    ('나스닥',     '^IXIC',    'index'),
    ('다우',       '^DJI',     'index'),
    ('러셀2000',   '^RUT',     'index'),
    ('VIX',       '^VIX',     'index'),
    ('코스피',     '^KS11',    'index'),
    ('코스닥',     '^KQ11',    'index'),
    ('미국 13주',  '^IRX',     'rate'),
    ('미국 5년',   '^FVX',     'rate'),
    ('미국 10년',  '^TNX',     'rate'),
    ('미국 30년',  '^TYX',     'rate'),
    ('달러/원',    'KRW=X',    'fx'),
    ('달러지수',   'DX-Y.NYB', 'fx'),
    ('WTI 유가',   'CL=F',     'commodity'),
    ('금',        'GC=F',     'commodity'),
    ('은',        'SI=F',     'commodity'),
    ('구리',      'HG=F',     'commodity'),
    ('비트코인',   'BTC-USD',  'crypto'),
    ('이더리움',   'ETH-USD',  'crypto'),
]

MACRO_GROUP_KO = {
    'index': '지수', 'rate': '금리', 'fx': '환율',
    'commodity': '원자재', 'crypto': '가상자산',
}

# 시세로 읽히지 않는 것 — 브리핑이 **스스로 밝히는** 한계.
MACRO_UNMEASURED = (
    '소비자물가(CPI)·기준금리는 시세가 아니라 발표값이라 장 전 세션에서 웹 검색으로만 확인합니다',
    '실적 발표·가이던스 등 개별 기업 이벤트는 이 브리핑이 보지 않습니다',
    '수급(기관·외국인 매매동향)과 옵션 만기는 포함되지 않습니다',
    '미국 2년물은 시세 제공처에 없어 13주·5년으로 대신 읽습니다',
)


def _macro_snapshot() -> list:
    """MACRO_TICKERS 를 병렬로 한 번에. 실패한 티커는 **빼지 않고 값만 비운다** —
    빠지면 '오늘은 금리가 조용했다'로 읽히지만 실제로는 못 읽은 것이다."""
    def _one(item):
        label, tkr, grp = item
        try:
            res = _yf_chart(tkr, '1mo', '1d')
            if res:
                pr = _chart_to_price(res)
                if pr:
                    return {'label': label, 'ticker': tkr, 'group': grp,
                            'price': pr.get('current_price'),
                            'pct': pr.get('change_pct')}
        except Exception:
            pass
        return {'label': label, 'ticker': tkr, 'group': grp, 'price': None, 'pct': None}

    out = {}
    with _cf.ThreadPoolExecutor(max_workers=10) as ex:
        futs = {ex.submit(_one, it): it for it in MACRO_TICKERS}
        for fut in _as_completed_safe(futs, timeout=20):
            try:
                r = fut.result(timeout=0)
                out[r['ticker']] = r
            except Exception:
                pass
    ordered = []
    for label, tkr, grp in MACRO_TICKERS:
        ordered.append(out.get(tkr) or {'label': label, 'ticker': tkr, 'group': grp,
                                        'price': None, 'pct': None})
    return ordered


def _macro_session_key(now=None) -> str:
    """KST 기준 세션 키.

    pre  = 한국 장 열기 전(00:00~15:00 KST). 미국 장이 막 닫힌 뒤라 '간밤에 무슨 일'.
    post = 한국 장 닫힌 뒤(15:00~24:00 KST). '오늘 한국 장'과 '곧 열릴 미국 장'.
    """
    n = now or datetime.now()
    return "%s:%s" % (n.strftime('%Y-%m-%d'), 'pre' if n.hour < 15 else 'post')


# -- 내 종목에 비추기 — **계산이지 추론이 아니다** -------------------------
# "관련 있다"가 아니라 **몇 종목·비중 몇 %인지** 숫자를 낸다. 숫자가 없으면
# 그 줄은 만들지 않는다 — 근거 없는 연결은 점성술이다.
MACRO_LINK_RULES = [
    {
        'key': 'rate_up',
        'title': '금리가 올랐습니다',
        'ticker': '^TNX',
        'when': lambda pct: pct is not None and pct >= 1.5,
        'why': '할인율이 오르면 먼 미래 이익의 현재가치가 먼저 깎입니다. '
               '성장주·고PER 종목이 민감합니다.',
        'sectors': ('기술', '통신서비스', '소비재'),
        'look': '내 성장주 비중이 감당할 수 있는 크기인지',
    },
    {
        'key': 'rate_down',
        'title': '금리가 내렸습니다',
        'ticker': '^TNX',
        'when': lambda pct: pct is not None and pct <= -1.5,
        'why': '할인율이 내리면 성장주에 유리합니다. 다만 금리 하락이 경기 둔화 '
               '신호일 때는 이익 전망이 같이 내려갑니다.',
        'sectors': ('기술', '통신서비스', '소비재'),
        'look': '금리가 내린 이유가 물가 안정인지 경기 둔화인지',
    },
    {
        'key': 'oil',
        'title': '유가가 크게 움직였습니다',
        'ticker': 'CL=F',
        'when': lambda pct: pct is not None and abs(pct) >= 3.0,
        'why': '에너지 기업의 이익에 직접 들어가고, 나머지 업종에는 비용으로 들어갑니다.',
        'sectors': ('에너지',),
        'look': '에너지 보유가 있다면 이익 방향, 없다면 비용 상승 쪽',
    },
    {
        'key': 'fx',
        'title': '달러/원이 크게 움직였습니다',
        'ticker': 'KRW=X',
        'when': lambda pct: pct is not None and abs(pct) >= 1.0,
        'why': '미국 주식은 주가와 환율 두 가지로 평가액이 바뀝니다. '
               '원화가 약해지면 같은 주가라도 원화 평가액이 올라갑니다.',
        'sectors': None,
        'us_only': True,
        'look': '미국 비중이 환율 변동을 견딜 크기인지',
    },
    {
        'key': 'vix',
        'title': '변동성(VIX)이 튀었습니다',
        'ticker': '^VIX',
        'when': lambda pct: pct is not None and pct >= 10.0,
        'why': '공포가 커지면 종목을 가리지 않고 같이 내려갑니다. 분산이 작동하지 않는 구간입니다.',
        'sectors': None,
        'look': '현금 비중과, 지금 팔면 후회할 종목이 무엇인지',
    },
    {
        'key': 'btc',
        'title': '비트코인이 크게 움직였습니다',
        'ticker': 'BTC-USD',
        'when': lambda pct: pct is not None and abs(pct) >= 5.0,
        'why': '위험선호의 대리 지표로 읽히기도 하지만, 주식과의 관계는 시기마다 바뀝니다. '
               '원인이 아니라 같은 바람을 맞는 풍향계로 보세요.',
        'sectors': None,
        'look': '위험자산 전반의 분위기',
    },
]


def _user_macro_links(user_id: str, snap: list) -> list:
    """거시 움직임 -> **내 보유의 실제 숫자**. AI 를 쓰지 않는다(계산이라서).

    비중의 분모는 '시세가 잡힌 보유 종목의 평가액 합'이다. 응답에 같이 싣는다 —
    분모를 안 적으면 같은 비중을 보고 서로 다른 값을 계산한다(2026-10-27 사고).
    """
    by_ticker = {x['ticker']: x for x in snap}
    with _db() as conn:
        rows = conn.execute(
            "SELECT ticker, name, quantity, avg_price, sector FROM portfolios "
            "WHERE user_id=? AND quantity > 0 ORDER BY ticker", (user_id,)).fetchall()
    if not rows:
        return []

    tickers = sorted({r['ticker'] for r in rows})
    prices  = _cached_prices_only(tickers)
    usdkrw  = _usd_krw() or 1300.0
    vals = {}
    for r in rows:
        cur = (prices.get(r['ticker']) or {}).get('current_price')
        if cur is None:
            continue
        mul = 1.0 if is_kr(r['ticker']) else float(usdkrw)
        vals[r['ticker']] = {
            'value': float(r['quantity']) * float(cur) * mul,
            'name': r['name'] or r['ticker'],
            'sector': r['sector'] or '',
            'is_kr': is_kr(r['ticker']),
        }
    total = sum(v['value'] for v in vals.values())
    if total <= 0:
        return []

    out = []
    for rule in MACRO_LINK_RULES:
        q = by_ticker.get(rule['ticker'])
        if not q or not rule['when'](q.get('pct')):
            continue
        if rule.get('us_only'):
            hit = dict((t, v) for t, v in vals.items() if not v['is_kr'])
            scope = '미국 보유'
        elif rule.get('sectors'):
            hit = dict((t, v) for t, v in vals.items()
                       if any(sc in (v['sector'] or '') for sc in rule['sectors']))
            scope = ' · '.join(rule['sectors'])
        else:
            hit = dict(vals)
            scope = '보유 전체'
        if not hit:
            continue
        w = sum(v['value'] for v in hit.values()) / total * 100.0
        names = [v['name'] for v in sorted(hit.values(), key=lambda x: -x['value'])][:4]
        out.append({
            'key':    rule['key'],
            'title':  rule['title'],
            'metric': "%s %+.2f%%" % (q['label'], q['pct']),
            'why':    rule['why'],
            'scope':  scope,
            'count':  len(hit),
            'weight': round(w, 1),
            'names':  names,
            'look':   rule['look'],
        })
    return out


def _macro_link_basis(user_id: str) -> dict:
    """비중의 분모를 밝힌다 — 적지 않으면 같은 비중에서 서로 다른 값이 나온다."""
    with _db() as conn:
        n = conn.execute("SELECT COUNT(*) c FROM portfolios WHERE user_id=? AND quantity>0",
                         (user_id,)).fetchone()['c']
    return {
        'weight_basis': '시세가 조회된 보유 종목의 평가액 합 (예수금 제외)',
        'holdings_counted': int(n),
        'fx_basis': 'USD/KRW 1시간 캐시 환율로 원화 환산',
    }


# 2026-11-05 오너: "오늘의 시황은 그냥 숫자 등락에 대한 나열 밖에 없네?
#   투자에 있어 빅테크나 채권 비트코인 등 주의 사항이나 조언을 해주는 내용이 있어야지."
#
# 맞는 지적이고, 원인은 **내 프롬프트**다. 1차 규칙 1번이 "모든 문장에 숫자가
# 들어가야 한다"였다. 숫자를 넣는 가장 쉬운 방법은 시세를 옮겨 적는 것이고,
# 모델은 그렇게 했다. 규칙이 시킨 대로 한 것이다.
#
# 고친 방향: 숫자는 **근거의 자리**로 내리고, 문장의 결론은 "그래서 무엇을
# 주의할 것인가"로 올린다. 그리고 자산군(빅테크·채권·가상자산·원자재·한국)별로
# 칸을 따로 만든다 — 칸이 없으면 모델은 지수 이야기만 하고 끝낸다.
MACRO_BRIEF_RULES = (
    "[절대 규칙]\n"
    "1. 🟥 **시세를 옮겨 적지 마세요.** 숫자는 이미 화면에 표로 나옵니다.\n"
    "   '나스닥이 1.8% 내렸습니다'는 데이터지 해설이 아닙니다.\n"
    "   모든 문장의 결론은 **'그래서 무엇을 주의/확인할 것인가'** 여야 합니다.\n"
    "   숫자는 그 판단의 **근거로만** 한 번 인용하세요.\n"
    "2. 사라/팔라고 단정하지 마세요. 무엇을 **확인해 보실 수 있는지**로 쓰세요.\n"
    "3. 모르는 것은 '확인 필요'라고 쓰세요. 추정값을 사실처럼 쓰지 마세요.\n"
    "4. 인과를 단정하지 마세요. 같은 날 같이 움직인 것은 상관이지 원인이 아닙니다.\n"
    "   ('금리 때문에 떨어졌다' X / '금리가 +2.1% 오른 날 성장주가 밀렸습니다' O)\n"
    "5. 한국어로만. 각 문장은 한 가지만 말하고 2줄을 넘기지 마세요.\n"
    "6. 특정 종목의 매수·매도를 권하지 마세요. 이 글은 시장 해설이지 추천이 아닙니다.\n"
    "7. 🟥 **조건을 붙이세요.** 좋은 주의사항은 '무엇이 어긋나면 생각을 바꿔야 하는가'를\n"
    "   말합니다. ('변동성에 유의하세요' X / '10년물이 4.5%를 넘으면 성장주 밸류에이션\n"
    "   논리가 다시 시험대에 오릅니다' O)\n"
    "8. 오늘 조용한 자산군은 **조용하다고 쓰세요.** 억지로 이야기를 만들지 마세요.\n"
)

MACRO_BRIEF_SCHEMA = (
    '{\n'
    '  "headline": "오늘 시장이 투자자에게 묻는 것 한 문장. 시세 나열 금지. 40자 내외.",\n'
    '  "movers": [\n'
    '    {"what": "무엇이 움직였나 (지표명)", "number": "수치 (예: +1.8%, 4.21%)",\n'
    '     "meaning": "그 움직임이 **무엇을 바꾸는지** 1~2문장. 수치 재인용 금지. 인과 단정 금지."}\n'
    '  ],\n'
    '  "views": [\n'
    '    {"asset": "자산군 이름. 다음 다섯 중에서만: 빅테크·성장주 / 채권·금리 /\n'
    '              가상자산 / 원자재·에너지 / 한국 증시",\n'
    '     "stance": "지금 이 자산군이 처한 상태 1문장. 오늘 조용했으면 조용했다고 쓸 것.",\n'
    '     "caution": "🟥 주의할 것 1문장. **무엇이 어긋나면 생각을 바꿔야 하는지**를\n'
    '                조건으로 쓸 것. 숫자 기준선이 있으면 함께."}\n'
    '  ],\n'
    '  "actions": ["투자자로서 오늘 확인해 볼 것. 2~3개. 각 1문장. 포괄적으로."],\n'
    '  "watch": "앞으로 48시간 안에 나올 일정·발표 중 가장 중요한 것 1문장.",\n'
    '  "facts": {"cpi": "최근 발표된 미국 CPI 전년대비 (모르면 확인 필요)",\n'
    '            "policy_rate": "현재 미국 기준금리 목표범위 (모르면 확인 필요)",\n'
    '            "next_event": "다음 FOMC 또는 주요 지표 발표일 (모르면 확인 필요)"}\n'
    '}'
)
# 🟥 스키마 문자열은 **{ 로 시작해 } 로 끝난다.** 뒤에 지시문을 붙이면 모델이
#    그 줄까지 JSON 의 일부로 보려다 모양을 깨뜨린다. 분량 지시는 본문에 따로 둔다.
#    (2026-11-05: 붙였다가 test_brief_schema_is_valid_json_shape 가 잡았다)
MACRO_BRIEF_SHAPE = (
    'views 는 다섯 자산군을 **모두** 채우세요. movers 는 2~3개면 충분합니다.'
)


def _macro_quote_lines(snap: list) -> str:
    """시세 묶음을 프롬프트용 텍스트로. 못 읽은 것은 '조회 실패'로 **남긴다**."""
    out = []
    for grp in ('index', 'rate', 'fx', 'commodity', 'crypto'):
        items = [x for x in snap if x['group'] == grp]
        if not items:
            continue
        out.append("[%s]" % MACRO_GROUP_KO[grp])
        for x in items:
            if x['pct'] is None or x['price'] is None:
                out.append("- %s: 조회 실패" % x['label'])
            else:
                out.append("- %s: %s (%+.2f%%)" % (
                    x['label'], _fmt_num(x['price']), x['pct']))
    return "\n".join(out)


def _gen_macro_brief(session: str, snap: list) -> dict:
    """거시 브리핑 1건. 공용이라 하루 2번만 만든다.

    장 전(pre) 세션만 웹 검색을 쓴다 — CPI·기준금리는 시세에 없어서 검색 말고는
    길이 없다. 장 후(post) 는 같은 발표값을 또 찾을 이유가 없으니 시세만 읽는다.
    검색 1회에도 돈이 들기 때문에, 필요한 세션에만 켠다.
    """
    api_key = _stored_api_key()
    if not api_key:
        return {'ok': False, 'reason': 'no_api_key'}

    is_pre = session.endswith(':pre')
    when_ko = ('한국 장이 열리기 전 아침입니다. 간밤의 미국 장이 막 끝났습니다.'
               if is_pre else
               '한국 장이 끝난 오후입니다. 곧 미국 장이 열립니다.')
    prompt = (
        "당신은 개인 투자자 한 사람에게 매일 시황을 전하는 애널리스트입니다.\n"
        "그 사람은 시세표를 **이미 보고 있습니다**. 당신에게 기대하는 것은 숫자가 아니라\n"
        "'그래서 오늘 무엇을 주의해야 하는가'입니다.\n"
        + when_ko + "\n\n"
        "[오늘의 시세]\n" + _macro_quote_lines(snap) + "\n\n"
        + ("[검색으로 확인할 것]\n"
           "- 가장 최근 발표된 미국 소비자물가(CPI) 전년동월대비\n"
           "- 현재 미국 연방기금금리 목표범위\n"
           "- 다음 FOMC 또는 주요 지표 발표 일정\n"
           "검색으로 확인되지 않으면 '확인 필요'라고 쓰세요.\n\n"
           if is_pre else
           "[주의] 이 세션은 웹 검색을 쓰지 않습니다. facts 의 세 항목은 모두 "
           "'확인 필요'로 두세요. 모르는 것을 지어내지 마세요.\n\n")
        + MACRO_BRIEF_RULES + "\n"
        + MACRO_BRIEF_SHAPE + "\n"
        "JSON 으로만 답하세요. 스키마:\n" + MACRO_BRIEF_SCHEMA
    )

    try:
        # views 5칸이 늘면서 출력이 길어졌다. 상한에 걸려 잘리면 JSON 이 깨지고
        # **브리핑 전체가 사라진다**(부분 복구가 안 된다). 넉넉히 준다.
        search_errs: list = []
        if is_pre:
            text, _src = _call_claude_with_search(
                api_key, MODEL_ANALYSIS, prompt, max_tokens=4500, max_searches=3,
                job='macro_brief',
                timeout=240, errors_out=search_errs)
        else:
            text = _call_claude(api_key, MODEL_ANALYSIS, prompt, 4000, 150, job='macro_brief')
        data = _parse_claude_json(text)
    except Exception as e:
        return {'ok': False, 'reason': 'api_error', 'error': str(e)[:200]}
    if not isinstance(data, dict) or not data.get('headline'):
        return {'ok': False, 'reason': 'parse_failed'}

    data['ok'] = True
    data['session'] = session
    # 🟥 '검색을 **요청**했다'와 '검색이 **됐다**'는 다른 사실이다.
    #   예전에는 is_pre 만 보고 화면에 "웹 검색 1회 포함"이라고 적었다. 검색이
    #   실패한 날에도 그렇게 적혔고, 사실 확인이 된 것처럼 보였다.
    data['searched'] = bool(is_pre) and not search_errs
    data['search_error'] = (search_errs[0] if search_errs else None)
    data['quotes'] = snap
    data['unmeasured'] = list(MACRO_UNMEASURED)
    data['model'] = MODEL_ANALYSIS
    return data


def _save_macro_brief(session: str, payload: dict) -> None:
    with _db() as conn:
        conn.execute(
            "INSERT OR REPLACE INTO macro_brief(session_key, created_at, payload_json) "
            "VALUES(?,?,?)", (session, time(), json.dumps(payload, ensure_ascii=False)))
        # 90일보다 오래된 것은 지운다 — 지난 시황은 다시 읽히지 않는다.
        conn.execute("DELETE FROM macro_brief WHERE created_at < ?", (time() - 90 * 86400,))


def _load_macro_brief(session: str | None = None) -> dict | None:
    """세션을 지정하면 그것만, 아니면 **가장 최근 것**.

    최근 것으로 떨어지는 길을 남기는 이유: cron 이 한 번 실패해도 화면이 비면
    안 된다. 대신 언제 만든 것인지 같이 내보내 오래된 글을 오늘 글로 읽지
    않게 한다.
    """
    with _db() as conn:
        if session:
            row = conn.execute(
                "SELECT session_key, created_at, payload_json FROM macro_brief "
                "WHERE session_key=?", (session,)).fetchone()
            if row:
                d = json.loads(row['payload_json'])
                d['created_at'] = row['created_at']
                return d
        row = conn.execute(
            "SELECT session_key, created_at, payload_json FROM macro_brief "
            "ORDER BY created_at DESC LIMIT 1").fetchone()
    if not row:
        return None
    d = json.loads(row['payload_json'])
    d['created_at'] = row['created_at']
    return d


@app.get("/api/market/brief")
def get_market_brief(cu: dict = Depends(require_approved)):
    """시장 탭 맨 위에 서는 '오늘의 시황'.

    **AI 를 여기서 부르지 않는다.** 이 엔드포인트는 읽기만 한다 — 탭을 열 때마다
    모델을 부르면 열어 본 횟수만큼 돈이 나간다. 생성은 cron(하루 2번)이 한다.

    내 종목 연결(links)만 **요청 시점에 계산**한다. 저장하면 가격이 굳는다.
    """
    uid = cu['user_id']
    want = _macro_session_key()
    brief = _load_macro_brief(want)
    fresh = bool(brief and brief.get('session') == want)

    snap = brief.get('quotes') if brief else None
    if not snap:
        snap = _macro_snapshot()

    links = []
    try:
        links = _user_macro_links(uid, snap)
    except Exception:
        pass

    note = None
    if brief:
        with _db() as conn:
            row = conn.execute(
                "SELECT payload_json FROM macro_brief_user WHERE user_id=? AND session_key=?",
                (uid, brief.get('session') or want)).fetchone()
        if row:
            try:
                note = json.loads(row['payload_json']).get('note')
            except Exception:
                note = None

    return {
        'ok':      bool(brief),
        'brief':   brief,
        'session': want,
        'fresh':   fresh,
        'links':   links,
        'basis':   _macro_link_basis(uid),
        'note':    note,
        'unmeasured': list(MACRO_UNMEASURED),
    }


def _gen_user_macro_note(uid: str, brief: dict, links: list) -> str | None:
    """거시 브리핑을 **내 보유에 비춘 한 줄**.

    숫자는 이미 서버가 셌다(links). AI 가 하는 일은 그 숫자를 읽고 우선순위를
    말하는 것뿐이다. 그래서 가벼운 모델로 충분하고, 틀릴 여지도 작다.
    """
    if not links:
        return None
    api_key = _stored_api_key()
    if not api_key:
        return None
    lines = []
    for l in links:
        lines.append("- %s (%s): %s %d종 · 내 보유의 %.1f%% (%s)" % (
            l['title'], l['metric'], l['scope'], l['count'], l['weight'],
            ', '.join(l['names'])))
    prompt = (
        "오늘 시장 요약: " + str(brief.get('headline') or '') + "\n\n"
        "이 사람의 보유에 비친 것 (숫자는 이미 계산되어 있습니다. 바꾸지 마세요):\n"
        + "\n".join(lines) + "\n\n"
        "위 중에서 **가장 먼저 볼 것 하나**만 골라 2문장으로 쓰세요.\n"
        "규칙: 주어진 숫자를 그대로 인용할 것 · 새 숫자를 만들지 말 것 · "
        "사라/팔라 금지, '확인해 보실 수 있습니다' 형태 · 한국어.\n"
        'JSON 으로만: {"note": "본문"}'
    )
    try:
        text = _call_claude(api_key, MODEL_LIGHT, prompt, 500, 45, job='macro_brief_note')
        data = _parse_claude_json(text)
        note = (data or {}).get('note')
        return note if isinstance(note, str) and note.strip() else None
    except Exception:
        return None


# 시황 생성은 **길다** — 웹 검색 3회 + Sonnet 4,500토큰이라 40~120초가 보통이다.
# 그런데 프런트 axios 기본 타임아웃은 20초다(api.js). 2026-11-05 오너 화면:
#   "실패: timeout of 20000ms exceeded"
# 🟥 그런데 **서버는 끝까지 만들어 저장했다.** 즉 성공한 작업을 실패로 보여 줬고,
#    오너는 당연히 '다시 만들기'를 눌렀다 — 누를 때마다 돈이 또 나간다.
#    조용한 실패보다 나쁜 것이 **성공을 실패로 보여 주는 것**이다.
#
# 그래서 전략 리포트와 같은 모양으로 바꾼다(_strategy_jobs 패턴):
#   POST 는 스레드를 띄우고 **즉시** 반환 → 프런트가 /api/market/brief 를 폴링.
# 같은 세션 작업이 이미 돌고 있으면 새로 띄우지 않는다 — 연타 재과금 차단.
_macro_jobs = {}                 # session_key -> 'running' | {'error': msg}
_macro_jobs_lock = Lock()


def _run_macro_brief_job(session: str, uid: str, is_demo: bool):
    """백그라운드 생성. 예외는 전부 삼켜 잡 상태로만 남긴다 —
    스레드에서 터진 예외는 아무도 보지 못한다."""
    try:
        snap  = _macro_snapshot()
        brief = _gen_macro_brief(session, snap)
        if not brief.get('ok'):
            with _macro_jobs_lock:
                _macro_jobs[session] = {'error': (brief.get('reason') or 'failed')}
            _log_event('__admin__', 'admin_macro_brief_failed',
                       {'session': session, 'reason': brief.get('reason')})
            return
        _save_macro_brief(session, brief)

        if not is_demo:
            try:
                links = _user_macro_links(uid, snap)
                note  = _gen_user_macro_note(uid, brief, links)
                if note:
                    with _db() as conn:
                        conn.execute(
                            "INSERT OR REPLACE INTO macro_brief_user"
                            "(user_id, session_key, created_at, payload_json) VALUES(?,?,?,?)",
                            (uid, session, time(),
                             json.dumps({'note': note}, ensure_ascii=False)))
            except Exception:
                pass
        _log_event(uid, 'admin_macro_brief', {'session': session})
        with _macro_jobs_lock:
            _macro_jobs.pop(session, None)
    except Exception as e:
        with _macro_jobs_lock:
            _macro_jobs[session] = {'error': str(e)[:140] or '생성 실패'}


@app.post("/api/admin/macro_brief/run")
def admin_run_macro_brief(force: bool = False, cu: dict = Depends(require_admin)):
    """관리자가 지금 바로 시황을 만든다. **즉시 반환**하고 뒤에서 만든다.

    왜 필요한가: 생성은 cron 이 하는데, cron 은 하루 2번뿐이다. 기능을 새로
    올린 날이나 cron 이 실패한 날에는 **기다리는 것 말고 할 수 있는 일이 없었다.**
    그리고 cron 을 손으로 부르려면 cron_secret 이 있어야 하는데, 그 값을
    꺼내 쓰는 과정 자체가 유출 경로다(2026-10 화면 캡처로 노출된 전례).

    돈이 두 번 나가지 않게 하는 장치가 **셋** 있다:
      1) 같은 세션 글이 이미 있으면 안 만든다 (force 로만 해제)
      2) 같은 세션 작업이 **이미 돌고 있으면** 새로 띄우지 않는다 (연타 방어)
      3) force 는 화면에서 '다시 만들기'로만 눌리고, 비용을 툴팁에 적는다
    """
    session = _macro_session_key()

    with _macro_jobs_lock:
        if _macro_jobs.get(session) == 'running':
            return {'ok': True, 'session': session, 'status': 'running',
                    'note': '이미 만드는 중입니다'}

    with _db() as conn:
        exists = conn.execute(
            "SELECT 1 FROM macro_brief WHERE session_key=?", (session,)).fetchone()
    if exists and not force:
        return {'ok': True, 'session': session, 'skipped': 'already_exists'}

    with _macro_jobs_lock:
        _macro_jobs[session] = 'running'
    # 이 파일은 상단에서 Lock 만 import 한다(`from threading import Lock`).
    # 다른 비동기 지점(전략·발굴 스캔)도 같은 방식으로 지역 import 한다.
    import threading
    threading.Thread(target=_run_macro_brief_job,
                     args=(session, cu['user_id'], _is_demo(cu)), daemon=True).start()
    return {'ok': True, 'session': session, 'status': 'running'}


@app.get("/api/admin/macro_brief/status")
def admin_macro_brief_status(cu: dict = Depends(require_admin)):
    """생성 상태. running | error | idle.

    결과 자체는 /api/market/brief 가 준다 — 상태와 내용을 두 곳에서 주면
    둘이 어긋난다. 여기서는 **'아직 도는가'** 만 답한다.
    """
    session = _macro_session_key()
    with _macro_jobs_lock:
        job = _macro_jobs.get(session)
    if job == 'running':
        return {'status': 'running', 'session': session}
    if isinstance(job, dict) and job.get('error'):
        with _macro_jobs_lock:
            _macro_jobs.pop(session, None)       # 한 번 읽으면 비운다
        return {'status': 'error', 'session': session, 'error': job['error']}
    return {'status': 'idle', 'session': session}


class MacroBriefReq(BaseModel):
    cron_secret: str = ''
    session: str = ''        # 비우면 지금 시각 기준
    max_users: int = 20


@app.post("/api/cron/macro_brief")
def cron_macro_brief(req: MacroBriefReq):
    """하루 2번(장 전·장 후) 거시 브리핑을 만든다.

    같은 세션을 두 번 요청하면 다시 만들지 않는다 — cron 이 중복 실행돼도
    돈이 두 번 나가지 않게 한다.
    """
    secret = ''
    with _db() as conn:
        row = conn.execute("SELECT value FROM settings WHERE key='cron_secret'").fetchone()
        if row:
            secret = row['value']
    if not secret or req.cron_secret != secret:
        raise HTTPException(403, "invalid cron secret")
    skip = _skip_if_manual('macro_brief')
    if skip:
        return skip

    session = req.session or _macro_session_key()
    with _db() as conn:
        exists = conn.execute(
            "SELECT 1 FROM macro_brief WHERE session_key=?", (session,)).fetchone()
    if exists:
        return {'ok': True, 'session': session, 'skipped': 'already_exists'}

    snap  = _macro_snapshot()
    brief = _gen_macro_brief(session, snap)
    if not brief.get('ok'):
        _log_event('__cron__', 'cron_macro_brief_failed',
                   {'session': session, 'reason': brief.get('reason')})
        return {'ok': False, 'session': session, 'reason': brief.get('reason')}
    _save_macro_brief(session, brief)

    # 사용자별 한 줄 — ai_enabled 승인 사용자만, 데모 제외.
    with _db() as conn:
        users = [r['user_id'] for r in conn.execute(
            "SELECT user_id FROM users WHERE ai_enabled=1 AND status='approved'").fetchall()]
    cap = max(1, min(int(req.max_users or 20), 200))
    notes = 0
    for uid in users[:cap]:
        if _is_demo({'user_id': uid}):
            continue
        try:
            links = _user_macro_links(uid, snap)
            note  = _gen_user_macro_note(uid, brief, links)
            if not note:
                continue
            with _db() as conn:
                conn.execute(
                    "INSERT OR REPLACE INTO macro_brief_user"
                    "(user_id, session_key, created_at, payload_json) VALUES(?,?,?,?)",
                    (uid, session, time(), json.dumps({'note': note}, ensure_ascii=False)))
            notes += 1
        except Exception:
            continue

    _log_event('__cron__', 'cron_macro_brief',
               {'session': session, 'searched': brief.get('searched'), 'notes': notes})
    return {'ok': True, 'session': session, 'notes': notes,
            'searched': brief.get('searched')}


@app.get("/api/market")
def get_market(): return _market_data()

@app.get("/api/usdkrw")
def get_usdkrw(): return {"rate": _usd_krw()}

# Stock
@app.get("/api/stock/{ticker}")
def get_stock(ticker: str):
    if is_kr(ticker):
        # _kr_price 와 _kr_history 를 병렬 실행 → 전체 대기 시간 최소화
        with _cf.ThreadPoolExecutor(max_workers=2) as ex:
            price_fut = ex.submit(_kr_price, ticker)
            hist_fut  = ex.submit(_kr_history, ticker)
            try:
                d = price_fut.result(timeout=10)
            except Exception:
                d = None
            try:
                hist = hist_fut.result(timeout=15)
            except Exception:
                hist = None

        # 가격 + 히스토리 모두 실패 → 펀드/일부 ETF로 추정 (Naver·yfinance 모두 미제공)
        if not d and not hist:
            raise HTTPException(404, detail={
                'error_code': 'unsupported_kr_fund',
                'ticker': ticker,
                'message': '한국 펀드/일부 ETF는 외부 시세 소스(Naver Finance · yfinance)에서 조회되지 않습니다.',
                'hint': '보유 종목 등록은 가능하지만 실시간 시세·차트는 표시되지 않습니다. 자산 추이/비중 계산은 평균단가로 추정됩니다.',
                'sources_tried': ['naver_finance', 'yfinance.KS', 'yfinance.KQ'],
            })
        # 가격만 실패 (히스토리 있음) — 거래정지/공시 휴장 등
        if not d:
            raise HTTPException(404, detail={
                'error_code': 'kr_price_unavailable',
                'ticker': ticker,
                'message': '현재가 조회만 실패했습니다. 거래정지/공시 휴장 또는 일시적 데이터 소스 오류일 수 있습니다.',
            })

        # 52주 고가·저가·총 거래량 등을 hist에서 계산
        extra = {}
        if hist:
            try:
                highs   = [r.get('high')   for r in hist[-252:] if r.get('high')   is not None]
                lows    = [r.get('low')    for r in hist[-252:] if r.get('low')    is not None]
                volumes = [r.get('volume') for r in hist[-5:]   if r.get('volume') is not None]
                if highs: extra['week_52_high'] = max(highs)
                if lows:  extra['week_52_low']  = min(lows)
                if volumes: extra['volume']     = int(volumes[-1])
            except Exception:
                pass
        # 네이버에서 종목명 시도 (best-effort)
        short_name = ticker
        try:
            code = kr_code(ticker)
            r = _session.get(f'https://finance.naver.com/item/main.naver?code={code}',
                             headers={'User-Agent': 'Mozilla/5.0'}, timeout=4)
            if r.status_code == 200:
                soup = BeautifulSoup(r.text, 'html.parser')
                el = soup.select_one('.wrap_company h2 a')
                if el and el.get_text(strip=True):
                    short_name = el.get_text(strip=True)
        except Exception:
            pass

        # stale fallback 사용 시 사용자에게 명시
        is_stale = bool(d.get('_stale'))
        stale_min = int(d.get('_stale_age_sec', 0) // 60) if is_stale else 0
        data_status = 'stale' if is_stale else 'ok'
        data_message = (
            f"한국 시세 1·2차 소스가 일시 응답하지 않아 약 {stale_min}분 전 가격을 표시합니다. "
            f"자동 재시도 중입니다."
            if is_stale else None
        )
        return {
            **d, **extra,
            'ticker': ticker, 'hist': hist or [],
            'short_name': short_name,
            '_data_status':  data_status,
            '_data_message': data_message,
            '_data_source':  d.get('_source'),
        }

    d = _stock_full(ticker.upper())
    if not d:
        raise HTTPException(404, detail={
            'error_code': 'delisted_or_invalid',
            'ticker': ticker.upper(),
            'message': '잘못된 티커이거나 상장폐지 종목일 수 있습니다.',
            'hint': '티커 철자를 확인하시거나, 검색에서 종목을 다시 선택해주세요.',
        })
    # 정규장 밖이면 확장시간 체결을 함께 준다 — 화면에서 '어제 종가'를 지금 값으로
    # 오해하지 않도록(2026-08-28 NVDA +8.7% 오해 사례)
    d = _attach_ext(ticker.upper(), dict(d)) or d
    # ETF 면 구성종목 Top10 을 함께 준다. 개별 종목이면 None 이라 필드가 안 붙는다.
    etf = _etf_top_holdings(ticker.upper())
    if etf:
        d = {**d, 'etf_holdings': etf}
    # 지표를 어떤 식으로 뽑았는지 같이 보낸다 — 화면이 "RSI 14" 를 손으로 적지 않는다
    return {**d, '_data_status': 'ok', '_data_message': None,
            'indicator_basis': dict(INDICATOR_BASIS)}

@app.get("/api/stock/{ticker}/price")
def get_price(ticker: str):
    if is_kr(ticker):
        d = _kr_price(ticker)
    else:
        d = _price_fast(ticker.upper())
    if not d: raise HTTPException(404, "Not found")
    return d

@app.get("/api/prices")
def get_prices(tickers: str):
    lst = [t.strip() for t in tickers.split(',') if t.strip()]
    return _batch_prices(lst)


# 📌 목록용 미니 추세선은 **여기 따로 만들지 않는다.**
#   2026-12-03 에 `/api/sparks` 를 새로 만들었다가 지웠다 — 붙이기 전에 운영에서
#   재 보니 바로 위 `/api/prices` 가 **이미** spark 를 함께 돌려주고 있었다
#   (KR 23포인트 · US 21포인트). 없는 줄 알고 만든 중복이었다.
#   같은 데이터를 주는 길이 둘이면 다음 사람은 "뭐가 맞지"부터 묻게 된다.


@app.post("/api/admin/audit_tickers")
def audit_tickers(cu: dict = Depends(require_admin)):
    """보유·관심 전 종목을 검증기에 통과시켜 잘못된 코드를 리포트(읽기 전용).

    447180·470000 처럼 조용히 죽어 있던 코드가 더 있는지 확인하는 용도.
    """
    with _db() as conn:
        rows = conn.execute(
            "SELECT user_id, ticker, name, COALESCE(asset_type,'') at, 'portfolio' src "
            "FROM portfolios WHERE quantity > 0 "
            "UNION ALL "
            "SELECT user_id, ticker, name, '' at, 'watchlist' src FROM watchlist"
        ).fetchall()
    def _norm(s):
        return re.sub(r'[\s()\[\]&·\-_/]', '', str(s or '')).upper()

    bad, exempt, mismatch, ok_n = [], [], [], 0
    seen = set()
    for r in rows:
        key = (r['ticker'], r['at'])
        if key in seen:
            continue
        seen.add(key)
        passed, why = validate_ticker(r['ticker'], r['at'])
        rec = {'ticker': r['ticker'], 'name': r['name'], 'source': r['src'],
               'asset_type': r['at'], 'reason': why}
        if not passed:
            bad.append(rec)
        elif '면제' in why:
            exempt.append(rec)
        else:
            ok_n += 1
            # 코드가 실재해도 '다른 종목'일 수 있다 — 이게 더 잡기 어렵다.
            # (예: 448300 은 실재하지만 사용자가 의도한 ACE 엔비디아채권혼합이 아니라
            #  TIGER 미국나스닥100(H) 였고, 몇 달간 틀린 평가액이 표시됐다)
            if is_kr(r['ticker']) and r['name']:
                info = lookup_kr_master(r['ticker'])
                if info and _norm(info['name']) != _norm(r['name']):
                    mismatch.append({**rec, 'master_name': info['name']})
        sleep(0.05)          # 마스터 API 예의상 간격
    return {'checked': len(seen), 'ok': ok_n,
            'invalid': bad, 'exempt': exempt, 'name_mismatch': mismatch}


def _require_local_caller(request: Request):
    """서버 자신이 부른 요청만 통과시킨다 (cron 전용 엔드포인트 보호).

    2026-08-27 점검에서 나온 것: `/api/cron/warm_prices` 는 인증이 없고 한 번
    호출에 13.6초가 걸린다. 개인정보는 안 나가지만, 아무나 반복 호출하면 1GB
    서버의 CPU·메모리를 그대로 먹는다(비용·가용성 문제). cron 은 서버 안에서
    127.0.0.1 로 부르므로 바깥에서 오는 요청만 막으면 된다.

    ⚠ 리버스 프록시가 앞에 있으면 client.host 는 모두 127.0.0.1 로 보인다.
      그래서 '프록시가 붙이는 헤더가 하나라도 있으면 외부' 로 함께 판정한다.
      서버 안의 curl 은 이 헤더들을 붙이지 않는다.
    """
    fwd_headers = ('x-forwarded-for', 'cf-connecting-ip', 'x-real-ip')
    if any(h in request.headers for h in fwd_headers):
        raise HTTPException(status_code=403, detail='내부 호출 전용')
    host = (request.client.host if request.client else '') or ''
    if host not in ('127.0.0.1', '::1', 'localhost'):
        raise HTTPException(status_code=403, detail='내부 호출 전용')


@app.get("/api/cron/warm_prices")
def cron_warm_prices(request: Request):
    """모든 사용자의 보유·관심 종목 시세를 미리 조회해 프로세스 캐시를 데워둔다.

    왜 필요한가: 시세 캐시는 프로세스 메모리에 있고 KR fresh TTL 이 5분이다.
    사용자가 앱을 열 때가 마침 캐시 만료 직후면 배치 조회를 처음부터 다 하느라
    수 초를 기다린다(실측 콜드 15초 / 워밍 0.01초). 5분 간격 cron 이 미리
    채워두면 사용자는 항상 워밍 상태만 만난다.

    UNLISTED_FUND 는 거래소 시세가 없으므로 대상에서 제외한다.
    호출자는 서버 자신으로 제한한다(_require_local_caller) — 개인정보는 안 나가지만
    한 번에 13초씩 걸려서 바깥에 열어두면 그 자체가 자원 소모 통로다.

    ⚠️ 반드시 '천천히' 돌아야 한다. 처음엔 일반 배치(20 워커)로 한 번에 긁었는데,
    2코어 VM 에서 Naver 스크래핑 + BeautifulSoup 파싱(CPU 바운드)이 GIL 을 잡아
    워밍 16초 동안 /api/market 이 0.003초 → 4.1초로 밀렸다(실측).
    사용자 체감을 위해 도는 작업이 사용자를 느리게 만들면 본말전도다.
    → 작은 청크 + 낮은 동시성 + 청크 사이 양보로 바꿨다. 총 소요는 길어지지만
      5분 주기 안에 끝나기만 하면 되고, 그 사이 사용자 요청은 영향받지 않는다.
    """
    _require_local_caller(request)
    t0 = time()
    with _db() as conn:
        rows = conn.execute(
            "SELECT DISTINCT ticker FROM portfolios "
            "WHERE quantity > 0 AND COALESCE(asset_type,'') <> ? "
            "UNION "
            "SELECT DISTINCT ticker FROM watchlist", (ASSET_UNLISTED_FUND,)
        ).fetchall()
    tickers = [r['ticker'] for r in rows if r['ticker']]
    if not tickers:
        return {'warmed': 0}

    CHUNK, WORKERS, YIELD_SEC = 6, 3, 0.35
    got: dict = {}
    for i in range(0, len(tickers), CHUNK):
        got.update(_batch_prices(tickers[i:i + CHUNK],
                                 max_workers=WORKERS, timeout=20))
        sleep(YIELD_SEC)          # 다른 요청에 CPU 양보
    return {'requested': len(tickers), 'warmed': len(got),
            'missing': sorted(set(tickers) - set(got)),
            'elapsed_sec': round(time() - t0, 2)}

@app.get("/api/stock/{ticker}/earnings")
def get_earnings(ticker: str):
    try:
        import yfinance as yf
        def _fetch():
            s = yf.Ticker(ticker.upper())
            try:   return s.quarterly_income_stmt
            except AttributeError: return s.quarterly_financials
        with _cf.ThreadPoolExecutor(max_workers=1) as ex:
            qi = ex.submit(_fetch).result(timeout=10)
        try:   qi = qi
        except: qi = None
        hist_rev = hist_ni = hist_eps = hist_guidance_eps = None
        if qi is not None and not qi.empty:
            for row in qi.index:
                rs = str(row).lower().replace(' ','').replace('_','')
                if 'totalrevenue' in rs:
                    hist_rev = [{'date': str(k)[:10], 'value': float(v)}
                                for k, v in qi.loc[row].dropna().sort_index().items()]
                elif 'netincome' in rs and 'minority' not in rs:
                    hist_ni = [{'date': str(k)[:10], 'value': float(v)}
                               for k, v in qi.loc[row].dropna().sort_index().items()]
        return {'hist_rev': hist_rev, 'hist_ni': hist_ni,
                'hist_eps': hist_eps, 'hist_guidance_eps': hist_guidance_eps,
                'fwd_rev': None, 'fwd_eps': None}
    except Exception:
        return {'hist_rev': None, 'hist_ni': None, 'hist_eps': None,
                'hist_guidance_eps': None, 'fwd_rev': None, 'fwd_eps': None}

@ttl_cache(3600)  # 1시간 캐시
def _financials_trend(ticker: str) -> dict:
    """2년간 분기별 매출·영업이익 + EPS(실적·추정치) 트렌드 데이터"""
    import yfinance as yf
    import pandas as pd

    def _fmt_q(ts):
        try:
            t = pd.Timestamp(ts)
            return f"{str(t.year)[2:]}Q{t.quarter}"
        except Exception:
            return str(ts)[:10]

    def _to_float(v):
        try:
            if v is None or pd.isna(v): return None
            return float(v)
        except Exception:
            return None

    def _work():
        # KR 티커: .KS/.KQ 서픽스 자동 시도
        upper = ticker.upper()
        if is_kr(upper):
            code = kr_code(upper)
            s = None
            for sfx in ['.KS', '.KQ']:
                try:
                    cand = yf.Ticker(f"{code}{sfx}")
                    qi_test = None
                    try:   qi_test = cand.quarterly_income_stmt
                    except: qi_test = cand.quarterly_financials
                    if qi_test is not None and not qi_test.empty:
                        s = cand
                        break
                except Exception:
                    continue
            if s is None:
                return {'revenue': [], 'operating_income': [], 'eps': []}
        else:
            s = yf.Ticker(upper)

        result = {'revenue': [], 'operating_income': [], 'eps': []}

        # 분기별 매출·영업이익 (최근 8분기)
        try:
            qi = s.quarterly_income_stmt
        except AttributeError:
            qi = s.quarterly_financials
        if qi is not None and not qi.empty:
            rev_row = next((i for i in qi.index
                            if 'totalrevenue' in str(i).lower().replace(' ','').replace('_','')), None)
            op_row  = next((i for i in qi.index
                            if 'operatingincome' in str(i).lower().replace(' ','').replace('_','')), None)
            cols = sorted([c for c in qi.columns])[-8:]
            for c in cols:
                period = _fmt_q(c)
                date_s = str(c)[:10]
                rev = _to_float(qi.loc[rev_row, c]) if rev_row is not None else None
                op  = _to_float(qi.loc[op_row, c])  if op_row  is not None else None
                result['revenue'].append({'period': period, 'date': date_s, 'value': rev})
                result['operating_income'].append({'period': period, 'date': date_s, 'value': op})

        # EPS: 과거 실적 + 미래 예상 (earnings_dates)
        try:
            ed = s.earnings_dates
        except Exception:
            ed = None
        if ed is not None and not ed.empty:
            try:
                tz = ed.index.tz
                now = pd.Timestamp.now(tz=tz) if tz else pd.Timestamp.now()
                ed_sorted = ed.sort_index()
                past   = ed_sorted[ed_sorted.index <  now].tail(6)
                future = ed_sorted[ed_sorted.index >= now].head(2)
                combined = pd.concat([past, future])
                for idx, row in combined.iterrows():
                    est = None
                    act = None
                    for k in row.index:
                        kl = str(k).lower().replace(' ','')
                        if 'reported' in kl and 'eps' in kl:
                            act = _to_float(row[k])
                        elif 'epsestimate' in kl or (kl == 'estimate'):
                            est = _to_float(row[k])
                    result['eps'].append({
                        'period':    _fmt_q(idx),
                        'date':      str(idx)[:10],
                        'estimate':  est,
                        'actual':    act,
                        'is_future': bool(idx >= now),
                    })
            except Exception:
                pass

        return result

    try:
        with _cf.ThreadPoolExecutor(max_workers=1) as ex:
            return ex.submit(_work).result(timeout=15)
    except Exception:
        return {'revenue': [], 'operating_income': [], 'eps': []}

@app.get("/api/stock/{ticker}/financials-trend")
def get_financials_trend(ticker: str):
    return _financials_trend(ticker.upper())

@app.get("/api/stock/{ticker}/news")
def get_news(ticker: str): return _stock_news(ticker.upper())

# Search
@app.get("/api/search")
def search(q: str = ''):
    if not q: return []
    return _search(q)

# Trends
@app.get("/api/most-active/us")
def most_active_us(): return _most_active_us()

@app.get("/api/most-active/kr")
def most_active_kr(): return _most_active_kr()

@app.get("/api/sector/us")
def sector_us(): return _sector_us()

@app.get("/api/sector/kr")
def sector_kr(): return _sector_kr()

@ttl_cache(3600)
def _sector_stocks_us(sector: str) -> list:
    stocks = US_SECTOR_TOP.get(sector, [])
    if not stocks:
        return []
    def _fetch(tkr_name):
        tkr, name = tkr_name
        try:
            res = _yf_chart(tkr, '5d', '1d')
            if res:
                p = _chart_to_price(res)
                if p:
                    return {'ticker': tkr, 'name': name,
                            'price': round(p['current_price'], 2),
                            'change_pct': round(p['change_pct'], 2), 'market_cap': 0,
                            'spark': p.get('spark', [])}
        except Exception:
            pass
        return {'ticker': tkr, 'name': name, 'price': 0, 'change_pct': 0, 'market_cap': 0, 'spark': []}
    result_map = {}
    with _cf.ThreadPoolExecutor(max_workers=10) as ex:
        futs = {ex.submit(_fetch, tn): tn[0] for tn in stocks}
        for fut in _as_completed_safe(futs, timeout=15):
            try:
                r = fut.result(timeout=0)
                result_map[r['ticker']] = r
            except Exception:
                pass
    # preserve original order
    return [result_map.get(tkr, {'ticker': tkr, 'name': name, 'price': 0, 'change_pct': 0, 'market_cap': 0})
            for tkr, name in stocks]

def _sector_stocks_kr(sector: str) -> list:
    stocks = KR_SECTOR_TOP.get(sector, [])[:10]
    if not stocks:
        return []
    def _fetch(tkr_name):
        tkr, name = tkr_name
        try:
            p = _kr_price(tkr)
            sp = _kr_spark(tkr) or []
            return {'ticker': tkr, 'name': name,
                    'price': p.get('current_price', 0) if p else 0,
                    'change_pct': round(p.get('change_pct', 0), 2) if p else 0,
                    'market_cap': 0, 'spark': sp}
        except Exception:
            return {'ticker': tkr, 'name': name, 'price': 0, 'change_pct': 0, 'market_cap': 0, 'spark': []}
    result_map = {}
    with _cf.ThreadPoolExecutor(max_workers=10) as ex:
        futs = {ex.submit(_fetch, tn): tn[0] for tn in stocks}
        for fut in _as_completed_safe(futs, timeout=20):
            try:
                r = fut.result(timeout=0)
                result_map[r['ticker']] = r
            except Exception:
                pass
    return [result_map.get(tkr, {'ticker': tkr, 'name': name, 'price': 0, 'change_pct': 0, 'market_cap': 0})
            for tkr, name in stocks]

@app.get("/api/sector/stocks/us/{sector}")
def sector_stocks_us(sector: str): return _sector_stocks_us(sector)

@app.get("/api/sector/stocks/kr/{sector}")
def sector_stocks_kr(sector: str): return _sector_stocks_kr(sector)

@app.get("/api/heatmap")
def heatmap(): return _sp500_heatmap()

@app.get("/api/trends/news")
def trends_news(): return _tech_news()

class AnalyzeReq(BaseModel):
    api_key: str = ''
    holdings: list = []
    prices: dict = {}

@app.post("/api/portfolio/analyze")
def analyze(req: AnalyzeReq, cu: dict = Depends(require_ai_enabled)):
    api_key = req.api_key or _stored_api_key()
    if not api_key:
        raise HTTPException(400, "Anthropic API key required")
    # usedforsecurity=False — 캐시 키 지문일 뿐 인증/서명이 아니다 (bandit B324)
    _fp = hashlib.md5(json.dumps(sorted(h.get('ticker','') for h in req.holdings)).encode(),
                      usedforsecurity=False).hexdigest()
    # 캐시 키에 user_id 포함 — 다른 사용자가 동일 구성으로 우연히 결과 공유 방지
    cache_key = f"portfolio_analyze:{cu['user_id']}:{_fp}"
    cached = _get_ai_cache(cache_key)
    if cached is not None:
        return cached
    _log_event(cu['user_id'], 'ai_call', {'kind': 'portfolio_analyze'})
    _bump_ai_call(cu['user_id'])
    lines = []
    total_krw = 0
    usd_krw = 1380
    for h in req.holdings:
        tkr   = h.get('ticker','')
        acc   = h.get('account','')
        qty   = h.get('quantity', 0)
        avg   = h.get('avg_price', 0)
        name  = h.get('name', tkr)
        sector= h.get('sector','?')
        is_us = not is_kr(tkr)
        cur   = req.prices.get(tkr, {}).get('current_price') or (h.get('manual_price') or 0) or avg
        mul   = usd_krw if is_us else 1
        val   = qty * cur * mul
        cost  = qty * avg * mul
        pnl   = (cur - avg) / avg * 100 if avg else 0
        total_krw += val
        lines.append(
            f"  {tkr}({name}) | 계좌:{acc} | 섹터:{sector} | {qty}주 | "
            f"현재가:{'$' if is_us else '₩'}{cur:,.0f} | "
            f"평가액:₩{val:,.0f} | 수익률:{pnl:+.1f}%"
        )
    holdings_txt = "\n".join(lines)
    total_txt = f"₩{total_krw:,.0f}"
    prompt = (
        "당신은 월스트리트 및 한국 주식시장 TOP 애널리스트입니다. "
        "아래 포트폴리오를 분석하고 한국어로 날카로운 통찰을 제공해주세요.\n\n"
        f"=== 포트폴리오 (총 평가액 {total_txt}) ===\n{holdings_txt}\n\n"
        "다음 5가지 항목을 각각 2-3문장으로 분석해주세요:\n"
        "1. diagnosis: 섹터 집중도·분산도 현황 진단\n"
        "2. risks: 현재 포트폴리오의 주요 리스크 요인\n"
        "3. rebalance: 구체적인 비중 조정 추천 (확대/축소 종목)\n"
        "4. positioning: 현재 글로벌 매크로 환경 대비 포지셔닝 평가\n"
        "5. outlook: 단기(1-3개월) 및 중기(6-12개월) 방향 제시\n\n"
        # ── 상투어 붕괴 방지(Karpathy §A2 model collapse) ──
        "[작성 규칙]\n"
        "- 이 포트폴리오의 *실제 종목·비중·섹터*를 근거로 구체적으로 쓰세요. 어떤 포트폴리오에도 들어맞을 일반론 금지.\n"
        "- 각 항목은 반드시 위 보유 종목의 티커를 최소 1개 이상 직접 언급하세요.\n"
        "- 상투어 금지: '견고한/주목할 만한/장기적으로/신중한 접근/전반적으로/균형 잡힌' 류의 채워넣기 표현.\n"
        "- 숫자는 위에 주어진 값만 사용하고 새 수치를 지어내지 마세요.\n\n"
        'JSON만 응답: {"diagnosis":"...","risks":"...","rebalance":"...","positioning":"...","outlook":"..."}'
    )
    try:
        text = _call_claude(api_key, MODEL_LIGHT, prompt, 1800, 80, job='portfolio_analyze')
        try:
            res = _parse_claude_json(text)
        except Exception:
            res = {"diagnosis": text, "risks":"", "rebalance":"", "positioning":"", "outlook":""}
        # 결정론 slop 가드 — 응답은 막지 않고 품질 지표만 축적(§A2/§B3)
        _slop = _insight_slop_hits(res)
        if _slop["total"]:
            _log_event(cu['user_id'], 'ai_quality',
                       {'kind': 'portfolio_analyze', 'slop_total': _slop["total"],
                        'slop_unique': _slop["unique"]})
        _set_ai_cache(cache_key, res)
        return res
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(500, str(e))

@app.get("/api/stock/{ticker}/fundamentals")
def get_fundamentals(ticker: str):
    return _stock_fundamentals(ticker.upper())

@app.get("/api/stock/{ticker}/peers")
def get_peers(ticker: str):
    return _stock_peers(ticker.upper())

class StockAnalyzeReq(BaseModel):
    api_key: str = ''
    name: str = ''             # 보유 종목 이름 (프론트가 알고 있다면 전달 — 환각 방지)
    force_refresh: bool = False  # True면 캐시 무시하고 새로 분석


@app.get("/api/stock/{ticker}/analyze/cached")
def get_cached_analysis(ticker: str, name: str = '', cu: dict = Depends(require_approved)):
    """Tier 0 — 캐시된 분석이 있으면 반환, 없으면 cached=False. 분석 자동 트리거 안 함.
    승인된 전 유저에게 무료·무제한 개방 (비용 0)."""
    # 티커 기준 조회 (이름 무시 + TTL 무시) — 한 번 분석한 종목은 날짜와 함께 기존 결과를 기본 표시
    cached, ts = _get_stock_cache_by_ticker(ticker)
    if cached is None:
        return {"cached": False}
    return {
        "cached": True,
        "data": cached,
        "computed_at": ts,   # epoch seconds
    }

def _build_stock_analysis_prompt(ticker: str, name_hint: str):
    """종목 심층분석 프롬프트 조립 — 컨텍스트(가격/펀더멘털/뉴스) 수집 + daon JSON 스키마 지침.
    analyze_stock 엔드포인트와 구독-생성 배치가 '동일 프롬프트'를 공유하도록 추출한 단일 소스.
    반환: (prompt, company_name). 종목 없음/이름 조회 실패 시 HTTPException(404/503) 그대로 raise."""
    # ── 1) 컨텍스트 데이터 수집 (가격/펀더멘털/뉴스/애널리스트) ──────────
    if is_kr(ticker):
        p = _kr_price(ticker)
        cur = p.get('current_price', 0) if p else 0
        chg = p.get('change_pct', 0) if p else 0

        kr_name = name_hint
        if not kr_name:
            try:
                code = kr_code(ticker)
                r = _session.get(f'https://finance.naver.com/item/main.naver?code={code}',
                                 headers={'User-Agent': 'Mozilla/5.0'}, timeout=4)
                if r.status_code == 200:
                    soup = BeautifulSoup(r.text, 'html.parser')
                    el = soup.select_one('.wrap_company h2 a')
                    if el and el.get_text(strip=True):
                        kr_name = el.get_text(strip=True)
            except Exception:
                pass
        if not kr_name:
            raise HTTPException(503,
                f"종목명을 조회할 수 없습니다 ({ticker}). 환각 방지를 위해 분석을 중단합니다.")

        etf_brands = ['TIGER', 'ACE', 'KODEX', 'RISE', 'KBSTAR', 'HANARO', 'ARIRANG',
                      'PLUS', '히어로즈', '파워', 'KOSEF', 'SOL', '미래에셋', 'KOACT', 'TIMEFOLIO']
        up = kr_name.upper()
        is_etf = any(b.upper() in up for b in etf_brands) or 'ETF' in up
        asset_class = 'ETF' if is_etf else '주식'
        company_name = kr_name
        ticker_str   = f"{ticker} (KRX)"
        price_str    = f"₩{cur:,.0f} ({chg:+.2f}%)"
        fundamentals_str = ""
        target_str   = ""
        extra_guidance = (
            f"\n[중요 — 환각 방지 지침]\n"
            f"- '종목명: {kr_name}' 만이 정확한 식별 정보입니다.\n"
            f"- 종목코드 '{ticker}'는 KRX 식별자입니다. 숫자를 보고 다른 회사로 오인하지 마세요.\n"
            f"- {('ETF는 추종 지수/테마, 보수율, 분배 정책 관점에서 분석하세요.' if is_etf else '회사의 사업 모델·산업 동향·실적 관점에서 분석하세요.')}\n"
            f"- 회사명이 익숙하지 않다면 web_search로 정확히 확인 후 분석하세요.\n"
        )
    else:
        d = _stock_full(ticker.upper())
        if not d:
            raise HTTPException(404, "Not found")
        fnd = _stock_fundamentals(ticker.upper())
        cur = d.get('current_price', 0)
        chg = d.get('change_pct', 0)
        company_name = d.get('short_name', ticker.upper())
        ticker_str   = f"{ticker.upper()} (US)"
        price_str    = f"${cur:.2f} ({chg:+.2f}%)"
        fundamentals_str = (
            f"P/E: {fnd.get('trailing_pe') or 'N/A'} | Forward P/E: {fnd.get('forward_pe') or 'N/A'} | "
            f"PEG: {fnd.get('peg_ratio') or 'N/A'}\n"
            f"시가총액: ${(fnd.get('market_cap') or 0)/1e9:.1f}B | "
            f"섹터: {d.get('sector','N/A')}\n"
            f"이익률: {fnd.get('profit_margin') or 'N/A'}% | ROE: {fnd.get('roe') or 'N/A'}% | "
            f"FCF: ${(fnd.get('free_cash_flow') or 0)/1e9:.2f}B\n"
            f"매출(TTM): ${(fnd.get('revenue') or 0)/1e9:.2f}B | EPS: {fnd.get('diluted_eps') or 'N/A'}"
        )
        tm = d.get('target_mean')
        tlow = d.get('target_low')
        thigh = d.get('target_high')
        rec_yh = d.get('recommendation', '')
        n_an = d.get('num_analysts', 0)
        if tm:
            target_str = (
                f"애널리스트 컨센서스 (Yahoo Finance/Refinitiv 기준):\n"
                f"  목표가 평균: ${tm:.2f} | 범위: ${tlow:.2f}~${thigh:.2f} | "
                f"추천: {rec_yh} ({n_an}명 참여)"
            )
        else:
            target_str = ""
        extra_guidance = ""

    # 최근 뉴스 (최대 5개)
    news_lines: list[str] = []
    try:
        news_data = _stock_news(ticker.upper())
        for n in (news_data.get('news') or [])[:5]:
            line = f"- {n.get('title','')} ({n.get('publisher','')}{', ' + n['date'] if n.get('date') else ''})"
            news_lines.append(line)
    except Exception:
        pass
    news_block = "\n".join(news_lines) if news_lines else "(최근 뉴스 데이터 없음)"

    # ── 2) 프롬프트 작성 ─────────────────────────────────────────
    from datetime import date as _date
    today = _date.today().isoformat()

    # 종목별 가변 데이터(가격/펀더멘털/뉴스/공시) — 너무 크면 API가 거절하므로
    # 상위(최신) 내용만 남기고 50,000자 내외로 자른다. 고정 지침은 별도로 뒤에 붙여 보존.
    context_block = _truncate_head(
        f"오늘 날짜: {today}\n"
        f"분석 대상: {company_name}\n"
        f"티커: {ticker_str}\n"
        f"현재가: {price_str}\n"
        + (f"{fundamentals_str}\n" if fundamentals_str else "")
        + (f"{target_str}\n" if target_str else "")
        + extra_guidance
        + f"\n[수집된 최근 뉴스 헤드라인 (참고용)]\n{news_block}\n",
        MAX_STOCK_PAYLOAD_CHARS,
    )

    prompt = (
        context_block
        + (
            "\n[작업 절차]\n"
            "STEP 0 (섹터 판별 후 분기): 먼저 종목의 섹터·비즈니스 모델을 판별하라.\n"
            "  ▶ TechBio/바이오 플랫폼(AI 기반 신약 발굴 등 임상단계 신약개발사 — 예: RXRX, SDGR, EXAI)인 경우 아래를 반드시 반영:\n"
            "     (a) 경영진 변경 해석: 공동창업자의 이사회 퇴임 + 전문경영인(신약개발·상업화 전문가)의 경영 전담을 "
            "'단순 경영진 불확실성 리스크'로 기계적 분류하지 말 것. '연구 단계 → 상업화·파트너십/계약 단계로의 전환'이라는 중립~긍정 맥락으로 해석하라.\n"
            "     (b) 재무지표: 제조업식 '수주 잔고/백로그' 조사를 강제하지 말 것. 대신 '잠재 마일스톤(Potential Milestones) 총액'과 "
            "'기술수출(License-out) 계약 잠재력'(파트너십당 개발·규제 마일스톤 잠재 규모, 선급금·로열티 구조)을 우선 추적하라.\n"
            "     (c) 동종업계(Peer): 'AI' 키워드만으로 데이터센터(APLD)·로봇(SERV) 등 이종 섹터를 비교군에 넣지 말 것. "
            "SDGR·EXAI 등 'AI 기반 신약개발 플랫폼' 기업으로만 비교하라.\n"
            "  ▶ 그 외 섹터(제조·반도체·SW·소비재 등)는 STEP 1 표준 절차를 그대로 따른다.\n"
            "STEP 1: web_search로 다음을 충분히 조사하세요 (총 4회 이내, 실적·호재·애널리스트·전략 위주):\n"
            "  ① 회사 최근 사업 진행, 신사업 진출, 미래 전략 (최근 3-6개월)\n"
            "  ② CEO/경영진의 최근 발언, 인터뷰, IR/투자자 컨퍼런스\n"
            "  ③ 가장 최근 분기 실적: 매출·영업이익·EPS (컨센서스 대비)·가이던스\n"
            "  ④ 단기 호재 (1-3M): 신제품·규제승인·수주·파트너십 — 반드시 정량 수치\n"
            "  ⑤ 중기 호재 (3-12M): 신사업 매출 기여·시장 확장·캐파 증설 — 정량\n"
            "  ⑥ (제조·SW형) 수주 잔고/백로그·RPO·Deferred Revenue / (TechBio형) 잠재 마일스톤 총액·기술수출(License-out) 잠재력 — 섹터에 맞는 지표만\n"
            "  ⑦ 최근 1-2개월 애널리스트 보고서 (기관·목표가·의견 변경)\n"
            "  ⑧ 무료 다운로드 가능한 보고서/IR 페이지 URL\n\n"
            "STEP 2: 모든 조사가 끝나면, 다음 JSON을 한국어로 작성하여 단일 메시지로 응답하세요.\n"
            "[중요] 응답 메시지에는 절대로 사전 설명·검색 노트·영어 narration을 넣지 마세요.\n"
            "메시지의 처음과 끝은 '{' 와 '}' 여야 합니다. 내부 모든 텍스트는 한국어.\n\n"
            "[JSON 스키마 — 정확히 이 키들만 사용]\n"
            "{\n"
            '  "recommendation": "매수" | "중립" | "매도",\n'
            '  "priceTarget": null 또는 숫자 (USD 또는 KRW 단위, 표시 통화에 맞게),\n'
            '  "summary": "한국어 3-4문장. 투자 논거의 핵심을 서술형으로.",\n'
            '  "company_overview": "한국어 5-7줄 상세 서술. 사업 구조·최근 동향·신사업·미래 전략을 인과관계와 핵심 수치로 설명. 단어 나열 금지, 완결된 문장으로.",\n'
            '  "earnings_ir": "한국어 5-7줄 상세. 최근 분기 매출/영업이익/EPS를 컨센서스·전년동기 대비 수치로, 가이던스와 CEO 발언의 함의까지 서술.",\n'
            '  "catalysts_short": ["단기 호재 3개 — 각 항목을 1-2문장으로 근거·정량 수치·시점과 함께 서술 (단어 나열 금지)"],\n'
            '  "catalysts_medium": ["중기 호재 3개 — 각 항목을 1-2문장으로 근거·정량 수치와 함께 서술"],\n'
            '  "backlog": "한국어 2-3줄. (제조·SW형) 수주 잔고/백로그/RPO 현황·추이. (TechBio/바이오 플랫폼) 대신 잠재 마일스톤 총액·기술수출(License-out) 계약 잠재력을 서술. 해당 없으면 빈 문자열",\n'
            '  "analyst_views": "한국어 4-5줄 상세. 최근 애널리스트 보고서를 기관명·목표가·의견 변동과 그 논거까지 서술.",\n'
            '  "bull": ["강세 논거 3개 — 각 항목을 1-2문장으로 근거와 함께 서술 (단어 조각 금지)"],\n'
            '  "bear": ["리스크 3개 — 각 항목을 1-2문장으로 근거·발생 가능성과 함께 서술"],\n'
            '  "verdict": "한국어 2-3문장 최종 의견 — 매수/중립/매도 판단의 핵심 근거와 조건."\n'
            "}\n"
            "[규칙]\n"
            "- 【분량·깊이 필수】 company_overview·earnings_ir·analyst_views·backlog 각 필드는 **최소 4문장 이상** 상세 서술. "
            "catalysts/bull/bear의 각 항목도 **완결된 1-2문장(근거+구체 수치)**. "
            "'Azure 고성장', 'Copilot 채택 확대' 같은 **키워드·단어 나열식 짧은 답변은 거부됨** — 반드시 '왜·얼마나·언제'를 문장으로 풀어쓸 것.\n"
            "- 모든 string 값은 한국어로 작성. 회사명·티커·통화기호·전문용어 약어는 영어 그대로 OK.\n"
            "- 확인되지 않은 항목은 정확히 \"확인 필요\" 라고만 적고, 추측 절대 금지.\n"
            "- 모든 수치는 출처·시점을 함께 명시 (예: 'Q1 FY26 매출 $200.3M (YoY +63.5%, 2026-05-08 발표)').\n"
            "- 본문 외 어떤 prefix·suffix·주석·markdown도 금지.\n"
        )
    )
    return prompt, company_name


def _generate_stock_analysis(ticker: str, name_hint: str, api_key: str) -> dict:
    """종목 분석 1건을 실제로 생성하고 캐시에 기록한다. (비용 발생 지점)

    사용자 요청(analyze_stock)과 일 1회 배치 갱신(cron_refresh_holdings_analysis)이
    **같은 경로**를 쓰도록 뽑아낸 것이다. 배치가 자체 프롬프트·자체 파싱을 갖게 되면
    두 결과가 조용히 달라지고, 프롬프트를 고칠 때 한쪽만 고치게 된다.
    쿼터 차감·감사 로그는 호출자 책임 — 여기서는 하지 않는다.
    """
    # ── 1~2) 컨텍스트 수집 + 프롬프트 조립 (배치와 공유하는 단일 소스) ──
    prompt, company_name = _build_stock_analysis_prompt(ticker, name_hint)

    # ── 3) Claude Sonnet 4.6 + web_search 호출 ────────────────────
    text, citations = _call_claude_with_search(
        job='stock_analysis',
        api_key=api_key,
        model=MODEL_ANALYSIS,
        prompt=prompt,
        max_tokens=10000,   # 상한 여유 (8000 → 10000). 생성한 만큼만 과금된다
        max_searches=4,
        timeout=180,
    )
    try:
        res = _parse_claude_json(text)
    except Exception:
        # JSON 파싱 실패 — 영어 사고 과정이 raw text로 들어가는 것 방지.
        # 캐시하지 않고 명시적 에러 반환 → 사용자가 재시도 가능.
        raise HTTPException(
            502,
            "AI 분석 결과를 정상 형식으로 받지 못했습니다. 다시 시도해주세요.",
        )

    # 필수 필드 기본값 보강
    for key in ("recommendation", "summary", "company_overview", "earnings_ir",
                "backlog", "analyst_views", "verdict"):
        if not isinstance(res.get(key), str):
            res[key] = ""
    for key in ("catalysts_short", "catalysts_medium", "bull", "bear"):
        if not isinstance(res.get(key), list):
            res[key] = []

    # 출처 (web_search 결과 + 인용)
    res["sources"] = citations[:12]
    _set_ai_cache(f"stock_v2:{ticker.upper()}:{(name_hint or '').strip()}", res)
    return res


@app.post("/api/stock/{ticker}/analyze")
def analyze_stock(ticker: str, req: StockAnalyzeReq, cu: dict = Depends(require_approved)):
    api_key = req.api_key or _stored_api_key()
    if not api_key:
        raise HTTPException(400, "API key required")
    if _is_demo(cu):
        req.force_refresh = False  # 데모: 공유 캐시 재사용, 재분석 강제 차단
    # 종목명을 캐시 키에 포함 — 다른 사용자가 잘못된 이름으로 캐시 오염시켰을 때 방어
    name_hint = (req.name or '').strip()
    # v2: 새 분석 스키마 — 종목 분석은 공개 데이터 + AI 결과이므로 사용자 간 캐시 공유 (비용 최적화)
    cache_key = f"stock_v2:{ticker.upper()}:{name_hint}"
    if not req.force_refresh:
        # 티커 기준(이름·TTL 무시) — 기존 분석이 있으면 그대로 반환. 갱신은 force_refresh로 사용자가 결정.
        cached, ts = _get_stock_cache_by_ticker(ticker)
        if cached is not None:
            out = dict(cached)
            out["_cached"] = True
            out["_computed_at"] = ts
            return out
    # ── 여기부터는 캐시 미스 = 실제 생성 비용(Sonnet+web_search) 발생 지점 ──
    # Tier 1(일반 승인 유저): 월 무료 쿼터 초과 시 차단. Tier 2(admin/ai_enabled)·데모는 통과.
    # (캐시 열람은 위에서 이미 반환됐으므로 이 검사는 신규 생성에만 걸린다.)
    if _stock_analyze_tier(cu) == 'quota':
        used = _monthly_fresh_analyze_count(cu['user_id'])
        if used >= STOCK_ANALYZE_FREE_QUOTA:
            raise HTTPException(
                429,
                f"이번 달 무료 AI 종목 분석 한도({STOCK_ANALYZE_FREE_QUOTA}건)를 모두 사용했습니다. "
                f"이미 분석된 종목은 계속 열람할 수 있으며, 무제한 이용은 관리자에게 요청해주세요.")
    # 데모: 미캐시 티커는 라이브 생성 — 24h 롤링 한도 초과 시 차단(비용 상한)
    if _is_demo(cu) and not _demo_ai_budget_ok():
        raise HTTPException(429,
            "데모 체험용 AI 분석 일일 한도에 도달했습니다 — 이미 분석된 종목은 계속 열람 가능합니다. "
            "회원가입 후 모든 종목을 무제한 분석해보세요.")
    _log_event(cu['user_id'], 'ai_call', {'kind': 'stock_analyze', 'ticker': ticker.upper()})
    _bump_ai_call(cu['user_id'])

    try:
        res = _generate_stock_analysis(ticker, name_hint, api_key)
        # 응답 메타데이터
        res = dict(res)
        res["_cached"] = False
        res["_computed_at"] = time()
        return res
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(500, str(e))

# YouTube
@app.post("/api/youtube/analyze")
def youtube_analyze(req: YoutubeReq, cu: dict = Depends(require_ai_enabled)):
    api_key = req.api_key or _stored_api_key()
    if not api_key: raise HTTPException(400, "API key required")
    _log_event(cu['user_id'], 'ai_call', {'kind': 'youtube_analyze'})
    _bump_ai_call(cu['user_id'])
    prompt = (f"YouTube 영상을 분석해주세요.\n제목: {req.title}\n채널: {req.channel}\n\n"
              f"1. 핵심 요약 (3줄)\n2. 언급된 투자 종목/섹터\n3. 투자 시사점\n4. 관련 추천 종목 (티커 포함, 최대 5개)\n\n"
              f'JSON: {{"summary":"...","tickers":[{{"ticker":"AAPL","name":"Apple","reason":"..."}}],"insight":"..."}}')
    try:
        content = _call_claude(api_key, MODEL_LIGHT, prompt, 1024, 60, job='youtube')
        try:
            return _parse_claude_json(content)
        except Exception:
            return {"summary": content, "tickers": [], "insight": ""}
    except HTTPException: raise
    except Exception as e: raise HTTPException(500, str(e))

# ─── Portfolio Metrics (MDD · Sharpe · Return) ───────────────────────────────
class MetricsHolding(BaseModel):
    ticker: str
    avg_price: float
    quantity: float
    account: Optional[str] = None

class MetricsReq(BaseModel):
    holdings: list[MetricsHolding]
    scope: str = 'ALL'           # 계좌 필터 구분 (ALL / US / KR_RETIRE / KR_PERSONAL / KR_ISA)
    force_refresh: bool = False  # True면 캐시 무시하고 재계산

def _calc_metrics(ticker: str, avg_price: float) -> dict:
    """1년 일별 종가 히스토리로 MDD·Sharpe·수익률 계산"""
    import yfinance as yf
    import numpy as np

    hist = None
    if is_kr(ticker):
        code = re.sub(r'^A', '', ticker)
        # 1차: v8 chart API 직접 호출 — yfinance보다 KR ETF 커버리지 넓음
        for sfx in ['.KS', '.KQ']:
            try:
                res = _yf_chart(f"{code}{sfx}", '1y', '1d')
                if res:
                    q0 = res.get('indicators', {}).get('quote', [{}])[0]
                    closes = [c for c in (q0.get('close') or []) if c is not None]
                    if len(closes) > 20:
                        hist = pd.Series([float(c) for c in closes])
                        break
            except Exception:
                pass
        # 2차: yfinance fallback (신규 상장 ETF 대비)
        if hist is None:
            for sfx in ['.KS', '.KQ']:
                try:
                    h = _yf_history_safe(f"{code}{sfx}", period='1y', timeout=10)
                    if h is not None and not h.empty and len(h) > 20:
                        hist = h['Close'].astype(float)
                        break
                except Exception:
                    pass
        # 3차: 데이터 짧아도 시도 (최근 상장 채권 ETF)
        if hist is None:
            for sfx in ['.KS', '.KQ']:
                try:
                    res = _yf_chart(f"{code}{sfx}", '6mo', '1d')
                    if res:
                        q0 = res.get('indicators', {}).get('quote', [{}])[0]
                        closes = [c for c in (q0.get('close') or []) if c is not None]
                        if len(closes) >= 5:
                            hist = pd.Series([float(c) for c in closes])
                            break
                except Exception:
                    pass
    else:
        try:
            h = _yf_history_safe(ticker, period='1y', timeout=12)
            if h is not None and not h.empty and len(h) > 20:
                hist = h['Close'].astype(float)
        except Exception:
            pass

    if hist is None or len(hist) < 5:
        return {'mdd': None, 'sharpe': None, 'return_pct': None, 'data_points': 0}

    closes = hist.values
    current_price = float(closes[-1])

    # 수익률 (평균단가 기준)
    return_pct = (current_price - avg_price) / avg_price * 100 if avg_price > 0 else 0.0

    # MDD (1년 구간 내 최고점 대비 최대 낙폭)
    peak = closes[0]
    max_dd = 0.0
    for p in closes:
        if p > peak:
            peak = p
        dd = (peak - p) / peak if peak > 0 else 0
        if dd > max_dd:
            max_dd = dd

    # Sharpe (일간 수익률 기준, 연율화, 무위험수익률 4%)
    daily_ret = np.diff(closes) / closes[:-1]
    ann_ret   = float(np.mean(daily_ret)) * 252
    ann_std   = float(np.std(daily_ret, ddof=1)) * (252 ** 0.5)
    risk_free = 0.04
    sharpe = (ann_ret - risk_free) / ann_std if ann_std > 0 else 0.0

    return {
        'mdd':        round(max_dd * 100, 2),      # %
        'sharpe':     round(sharpe, 2),
        'return_pct': round(return_pct, 2),
        'data_points': len(closes),
    }

def _metrics_fingerprint(holdings: list) -> str:
    """보유 종목 구성 (ticker, avg_price, quantity, account) 기반 지문."""
    items = sorted([
        (h.ticker, round(float(h.avg_price), 4), round(float(h.quantity), 4), h.account or '')
        for h in holdings
    ])
    # usedforsecurity=False — 캐시 키 지문일 뿐 인증/서명이 아니다 (bandit B324)
    return hashlib.md5(json.dumps(items).encode(), usedforsecurity=False).hexdigest()

# 전략 리포트 프롬프트 버전. 지침·어조를 바꾸면 반드시 올린다.
# 지문(fingerprint)에 섞어 넣으므로, 올리면 다음 조회 때 새 지침으로 다시 생성된다.
# (올리지 않으면 보유 종목이 그대로인 한 예전 어조의 캐시가 계속 나온다)
STRATEGY_PROMPT_VERSION = 'v3-lenses'

def _strategy_fingerprint(holdings: list, prices: dict, years, inflow) -> str:
    """AI 전략 리포트 캐시 지문. 평가액을 결정하는 모든 입력(수량·평단·현재가)을 포함해야
    stale 리포트(옛 총액·비중·수익률) 반환을 막는다. 종목 목록만 해시하면 수량/시세 변경이
    무시돼 상단 실시간 표와 불일치한다 (정합성 오류의 근본 원인)."""
    prices = prices or {}
    def sig(h):
        tkr = h.get('ticker', '')
        cur = (prices.get(tkr, {}) or {}).get('current_price') \
            or (h.get('manual_price') or 0) or h.get('avg_price', 0)
        return [tkr, round(float(h.get('quantity', 0) or 0), 4),
                round(float(h.get('avg_price', 0) or 0), 4), round(float(cur or 0), 2)]
    # usedforsecurity=False — 캐시 키 지문일 뿐 인증/서명이 아니다 (bandit B324)
    return hashlib.md5(
        json.dumps([sorted(sig(h) for h in holdings), years, inflow,
                    STRATEGY_PROMPT_VERSION]).encode(),
        usedforsecurity=False).hexdigest()

@app.get("/api/portfolio/metrics/cached")
def portfolio_metrics_cached(scope: str = 'ALL', cu: dict = Depends(get_current_user)):
    """저장된 성과 분석 결과 조회 (없으면 {cached: false})"""
    with _db() as conn:
        row = conn.execute(
            "SELECT result_json, computed_at, fingerprint FROM metrics_cache WHERE user_id=? AND scope=?",
            (cu['user_id'], scope)
        ).fetchone()
    if not row:
        return {'cached': False}
    try:
        result = json.loads(row['result_json'])
    except Exception:
        return {'cached': False}
    return {
        'cached':      True,
        'computed_at': row['computed_at'],
        'fingerprint': row['fingerprint'],
        **result,
    }

@app.post("/api/portfolio/metrics")
def portfolio_metrics(req: MetricsReq, cu: dict = Depends(get_current_user)):
    fp = _metrics_fingerprint(req.holdings)

    # 캐시 조회 — force_refresh가 아니고 fingerprint 일치 시 그대로 반환
    if not req.force_refresh:
        with _db() as conn:
            row = conn.execute(
                "SELECT result_json, computed_at, fingerprint FROM metrics_cache WHERE user_id=? AND scope=?",
                (cu['user_id'], req.scope)
            ).fetchone()
        if row and row['fingerprint'] == fp:
            try:
                cached = json.loads(row['result_json'])
                return {**cached, 'cached': True, 'computed_at': row['computed_at'], 'fingerprint': fp}
            except Exception:
                pass

    def _fetch_metric(h):
        m = _calc_metrics(h.ticker, h.avg_price)
        return {'ticker': h.ticker, 'account': h.account, **m}
    results = []
    with _cf.ThreadPoolExecutor(max_workers=min(len(req.holdings) or 1, 20)) as ex:
        futs = {ex.submit(_fetch_metric, h): h for h in req.holdings}
        for fut in _as_completed_safe(futs, timeout=30):
            try:
                results.append(fut.result(timeout=0))
            except Exception:
                h = futs[fut]
                results.append({'ticker': h.ticker, 'account': h.account,
                                'return_pct': None, 'mdd': None, 'sharpe': None})

    # 포트폴리오 가중 종합 지표 (계산 가능한 종목만)
    valid = [r for r in results if r['return_pct'] is not None]
    portfolio_summary = {}
    if valid:
        # 동일가중 평균 (실제 금액 가중은 current_price 필요 → 단순 평균으로 제공)
        portfolio_summary = {
            'avg_return':  round(sum(r['return_pct'] for r in valid) / len(valid), 2),
            'avg_mdd':     round(sum(r['mdd'] for r in valid) / len(valid), 2),
            'avg_sharpe':  round(sum(r['sharpe'] for r in valid) / len(valid), 2),
            'best_ticker': max(valid, key=lambda r: r['return_pct'])['ticker'],
            'worst_ticker':min(valid, key=lambda r: r['return_pct'])['ticker'],
            'highest_risk':max(valid, key=lambda r: r['mdd'])['ticker'],
            'best_sharpe': max(valid, key=lambda r: r['sharpe'])['ticker'],
            'valid_count': len(valid),
        }

    payload = {'metrics': results, 'summary': portfolio_summary}
    now_ts = time()

    # DB 저장 (user_id, scope) 단위로 덮어쓰기
    try:
        with _db() as conn:
            conn.execute(
                "INSERT OR REPLACE INTO metrics_cache(user_id, scope, fingerprint, result_json, computed_at) "
                "VALUES(?, ?, ?, ?, ?)",
                (cu['user_id'], req.scope, fp, json.dumps(payload), now_ts)
            )
    except Exception:
        pass

    return {**payload, 'cached': False, 'computed_at': now_ts, 'fingerprint': fp}


# ─── 다온 AI 전략 리포트 (metrics + Claude Sonnet 통합) ───────────────────────
class StrategyReq(BaseModel):
    holdings: list = []
    prices:   dict = {}
    # 2026-10-27: 이 필드가 **없어서** 프런트가 보낸 실시간 환율이 Pydantic 단계에서
    # 조용히 버려졌다. 아래 전략 계산은 1380 상수를 썼고, 같은 리포트의 1~4번 항목
    # (health·alerts·dividends 모델에는 이 필드가 있다)과 미국 자산이 3%대로 어긋났다.
    # 외부 LLM 교차검증은 이것을 'AI 환각'으로 지목했지만, LLM 은 주어진 값을
    # 그대로 썼을 뿐이다. 에러도 경고도 없이 값만 틀어지는 종류의 고장이다.
    usd_krw:  float | None = None
    scope:    str  = 'ALL'        # 어떤 계좌 필터로 분석했는지 (캐시 저장용)
    force_refresh: bool = False   # True면 캐시 무시하고 새로 분석
    years_to_retirement: int | None = None   # 은퇴까지 남은 햇수 (Life Timeline)
    monthly_inflow:      float | None = None  # 매월 추가 투입 가능액 (KRW)


# 지표를 어떤 조건으로 뽑았는지. 리포트에 **같이** 실어야 한다 —
# 2026-10-27 외부 검증: "평균 샤프 0.19가 비효율적이라는데, 계산 기간·무위험수익률·
# 벤치마크가 없으면 판단 불가". 조건은 코드에 있었지만 리포트에 없었다.
# 값만 주고 조건을 숨기면, 읽는 쪽은 검증할 수 없고 그래서 믿거나 버리거나 둘뿐이다.
METRICS_BASIS = {
    'period':         '1년',
    'interval':       '일봉',
    'risk_free_rate': 0.04,
    'annualization':  252,
    'return_basis':   '평균단가 대비 (시장 벤치마크 대비가 아님)',
    'mdd_basis':      '최근 1년 구간 내 최고점 대비 최대 낙폭',
    'benchmark':      None,     # 없다. 없는 것을 있다고 적지 않는다.
}


def _concentration(values: list) -> dict:
    """집중도 — 비중 목록만으로 계산되는 결정론적 지표.

    HHI = Σwᵢ². 유효 종목 수 = 1/HHI — "실질적으로 몇 종목에 분산돼 있나"다.
    20종목을 들고 있어도 하나가 25%면 유효 종목 수는 10 아래로 떨어진다.
    '종목 수'만으로 분산을 말할 수 없다는 것을 한 숫자로 보여준다.
    """
    tot = sum(v for v in values if v > 0)
    if tot <= 0:
        return {'hhi': None, 'effective_n': None, 'top1_pct': None, 'top5_pct': None}
    ws = sorted((v / tot for v in values if v > 0), reverse=True)
    hhi = sum(w * w for w in ws)
    return {
        'hhi':         round(hhi, 4),
        'effective_n': round(1 / hhi, 1) if hhi > 0 else None,
        'top1_pct':    round(ws[0] * 100, 1),
        'top5_pct':    round(sum(ws[:5]) * 100, 1),
    }


def _currency_exposure(enriched: list) -> dict:
    """실질 환노출 — **계좌가 아니라 기초자산** 기준.

    계좌로 세면 틀린다: 퇴직연금의 TIGER 미국나스닥100 은 원화로 사지만
    환율이 그대로 반영된다. 2026-10-27 외부 검증 2곳이 공통으로 지적했다.

    판정은 `sectors.currency_of()` 정본이 한다. 모르는 국내 ETF 는 KRW 로 세므로
    **과소 계상될 수 있다** — 그래서 아래 note 로 그 한계를 함께 내보낸다.
    없는 환노출을 지어내는 것보다 모른다고 말하는 편이 낫다.
    """
    tot = sum(e['value_krw'] for e in enriched) or 0
    if tot <= 0:
        return {'usd_pct': None, 'krw_pct': None}
    usd = sum(e['value_krw'] for e in enriched
              if currency_of(e['ticker'], e['is_us']) == 'USD')
    # 원화 상장인데 달러 자산인 것 — 계좌 기준으로 세면 통째로 빠지는 부분
    hidden = sum(e['value_krw'] for e in enriched
                 if (not e['is_us']) and currency_of(e['ticker'], False) == 'USD')
    return {
        'usd_pct':        round(usd / tot * 100, 1),
        'krw_pct':        round((tot - usd) / tot * 100, 1),
        'hidden_usd_pct': round(hidden / tot * 100, 1),
        'note': ('계좌가 아니라 기초자산 기준. 국내 상장 해외 ETF 가 USD 쪽에 포함된다. '
                 '정본에 등록되지 않은 국내 ETF 는 KRW 로 세므로 USD 가 과소 계상될 수 있다.'),
    }


def _effective_usd_krw(req_rate) -> float:
    """전략 계산에 쓸 환율 — 화면의 표와 같은 값이어야 한다.

    순서: 프런트가 보낸 실시간 환율 → 서버 조회 → 상수.
    상수를 맨 앞에 두면(예전 코드) 같은 리포트 안에서 1번 표와 5번 수치가 갈린다.
    상수가 **마지막**에 있는 것이 핵심이다 — 폴백이지 기본값이 아니다.
    """
    try:
        r = float(req_rate or 0)
        if r > 0:
            return r
    except (TypeError, ValueError):
        pass
    try:
        r = float(_usd_krw() or 0)
        if r > 0:
            return r
    except Exception:
        pass
    return 1380.0

@app.get("/api/portfolio/strategy/cached")
def portfolio_strategy_cached(scope: str = 'ALL', cu: dict = Depends(get_current_user)):
    """저장된 AI 전략 리포트 조회 (없으면 {cached: false})."""
    with _db() as conn:
        row = conn.execute(
            "SELECT result_json, computed_at, fingerprint FROM strategy_cache "
            "WHERE user_id=? AND scope=?",
            (cu['user_id'], scope)
        ).fetchone()
    if not row:
        return {'cached': False}
    try:
        result = json.loads(row['result_json'])
    except Exception:
        return {'cached': False}
    return {
        'cached':      True,
        'computed_at': row['computed_at'],
        'fingerprint': row['fingerprint'],
        'data':        result,
    }

def _discovery_candidates_by_horizon(limit: int = 6) -> dict:
    """저점발굴(discovery_scores)을 투자 지평선별로 매칭 (시계열 해석 엔진 연동).
    저점발굴은 고위험 투기 영역 → 가드레일로 막는 대신 '지평선 가중치'로 성격을 바꾼다.
      · 단기(1~3년): 생존력(런웨이>3년)+바닥다지기(pct_momentum>80) 통과 종목만 — 가격 안정성.
      · 중기(5~10년): R&D 집중도(rnd_intensity) 최상위 — AI·바이오 상업화 알파(≈5년 타임라인).
      · 장기(11~15년·은퇴 임박): 노출을 0%로 수렴(Decay) — 자본손실 위험 동결(룰 강제)."""
    out = {'short': [], 'mid': [],
           'long_rule': '은퇴 임박(장기) 구간: 고위험 혁신주 목표 비중 0%로 수렴(decay).'}
    try:
        with _db() as conn:
            short_rows = conn.execute(
                "SELECT ticker, name, composite_score, runway_years, pct_momentum "
                "FROM discovery_scores WHERE market='US' AND gate_pass=1 "
                "AND runway_years > 3 AND pct_momentum > 80 "
                "ORDER BY composite_score DESC LIMIT ?", (limit,)).fetchall()
            mid_rows = conn.execute(
                "SELECT ticker, name, composite_score, rnd_intensity "
                "FROM discovery_scores WHERE market='US' AND gate_pass=1 "
                "AND rnd_intensity IS NOT NULL "
                "ORDER BY rnd_intensity DESC LIMIT ?", (limit,)).fetchall()
        out['short'] = [{'ticker': r['ticker'], 'name': r['name'],
                         'runway_years': r['runway_years'], 'base_building': r['pct_momentum'],
                         'score': round(r['composite_score'] or 0, 1)} for r in short_rows]
        out['mid'] = [{'ticker': r['ticker'], 'name': r['name'],
                       'rnd_intensity': r['rnd_intensity'],
                       'score': round(r['composite_score'] or 0, 1)} for r in mid_rows]
    except Exception:
        pass
    return out


# ── AI 전략 비동기 생성 (Cloudflare 100s 한도 우회) ──
# 동기 대기 시 Sonnet 호출(최대 150s)+metrics가 100초를 넘겨 524가 발생.
# POST는 백그라운드 스레드를 띄우고 즉시 반환 → 프론트가 /strategy/poll로 결과를 폴링.
_strategy_jobs = {}              # cache_key -> 'running' | {'error': msg}
_strategy_jobs_lock = Lock()

def _notify_strategy_done(user_id: str, scope: str, result, error: str | None = None):
    """전략 리포트 생성이 끝났음을 알린다 (2026-11-03 오너 요청).

    왜 필요한가: 이 작업은 **1~3분** 걸린다. 그 사이 사용자는 다른 탭으로 가거나
    앱을 닫는다 — 돌아와서 화면을 열기 전에는 끝난 줄 모른다.
    (서버는 백그라운드로 계속 만들고, 프런트의 strategyJob 이 폴링해 결과를 받지만,
     **앱이 닫혀 있으면 받을 곳이 없다.** 그래서 알림이 필요하다.)

    인앱 알림 + Web Push 둘 다. 전체를 격리한다 — 알림이 실패해도 리포트는 남는다.
    """
    try:
        label = '전체 계좌' if (scope or 'ALL') == 'ALL' else scope
        if error:
            msg = f"[분석] {label} 전략 리포트 실패 — {error}"
            title = '다온 AI 분석 실패'
        else:
            # 첫 문장을 미리 보여 준다 — 열지 않고도 무슨 얘긴지 안다.
            head = ''
            # headline.risk 가 있으면 그것부터 — 이 한 줄이 '가장 큰 리스크'라고
            # 명시적으로 생성된 문장이다. 총평 첫 문장보다 알림에 적합하다.
            hl = (result or {}).get('headline')
            if isinstance(hl, dict) and isinstance(hl.get('risk'), str) and hl['risk'].strip():
                head = _first_sentence(hl['risk'].strip())
            if not head:
                for k in ('expert_review', 'risk_diagnosis', 'diagnosis'):
                    v = (result or {}).get(k)
                    if isinstance(v, str) and v.strip():
                        head = _first_sentence(v.strip())
                        break
            cut = ' (뒷부분 잘림)' if (result or {}).get('_truncated') else ''
            msg = f"[분석] {label} 전략 리포트가 준비됐습니다{cut}."
            if head:
                msg += f"\n{head}"
            title = '다온 AI 분석 완료'
        now = time()
        with _db() as conn:
            conn.execute(
                "INSERT INTO notifications (user_id, ticker, name, kind, message, created_at) "
                "VALUES (?,?,?,?,?,?)",
                (user_id, '', 'AI 전략 분석', 'strategy', msg[:900], now))
        # 같은 tag — 여러 번 돌려도 알림이 쌓이지 않고 마지막 것으로 교체된다
        _send_push(user_id, title, msg.split('\n')[0][:110], '/', tag='strategy-done')
    except Exception:
        pass


def _run_strategy_job(cache_key, user_id, scope, fp, prompt, api_key, summary_meta, verified_facts,
                      discovery_horizon=None):
    try:
        # 모델 상수는 MODEL_ANALYSIS 한 곳에서만 정한다(파일 상단 주석 참조).
        # max_tokens 9000 → 16000 (2026-11-01). 상한일 뿐 생성한 만큼만 과금된다.
        # 9000 에서 실제로 잘렸다 — 리포트가 한국어라 토큰을 많이 먹는다.
        text, meta = _call_claude(api_key, MODEL_DEEP, prompt, 16000, 240, job='strategy',
                                  return_meta=True, effort='high')
        try:
            result = _parse_claude_json(text)
        except ValueError as e:
            # 파싱이 끝내 실패했을 때, **왜 실패했는지**를 사람이 읽을 수 있게 한다.
            # 'JSON 파싱 실패' 만으로는 다음 행동을 고를 수 없다(🟥 규약 6번).
            if meta.get('stop_reason') == 'max_tokens':
                raise ValueError(
                    "AI 답이 길이 상한에서 잘려 리포트를 만들지 못했습니다. "
                    "계좌를 하나만 골라 분석하면 짧아집니다.") from e
            raise
        if meta.get('stop_reason') == 'max_tokens':
            # 되살렸더라도 잘린 것은 잘린 것이다 — 완성된 답처럼 보여주지 않는다.
            result['_truncated'] = True
        result['_metrics_summary'] = summary_meta
        result['verified_facts'] = verified_facts
        # 어느 모델이 쓴 리포트인지 같이 남긴다. 내보내기 문서가 모델명을 손으로
        # 적어 두었다가 **틀린 채 굳었고**(claude-sonnet-5 를 'Claude Haiku' 로),
        # 외부 검증이 그 라벨을 근거로 잘못된 진단을 내놓았다(2026-10-27).
        result['model'] = MODEL_DEEP
        if discovery_horizon:
            result['discovery_horizon'] = discovery_horizon
        # 실제 토큰 사용량을 기록한다. Opus 5.5 는 사고 토큰이 출력으로 과금되므로
        # "2배" 라는 추정이 맞는지는 **돌려 봐야** 안다(🟥 숫자는 재서 말한다).
        try:
            u = (meta or {}).get('usage') or {}
            result['_usage'] = {
                'model': MODEL_DEEP,
                'input': u.get('input_tokens'),
                'output': u.get('output_tokens'),
                'cache_read': u.get('cache_read_input_tokens'),
                # 2026-11-03 단가(1M 토큰). 바뀌면 여기만 고친다.
                'est_usd': round(
                    (u.get('input_tokens') or 0) / 1e6 * 4.0
                    + (u.get('output_tokens') or 0) / 1e6 * 20.0, 4),
            }
        except Exception:
            pass
        _set_ai_cache(cache_key, result)
        try:
            with _db() as conn:
                conn.execute(
                    "INSERT OR REPLACE INTO strategy_cache(user_id, scope, fingerprint, result_json, computed_at) "
                    "VALUES (?,?,?,?,?)",
                    (user_id, scope, fp, json.dumps(result, ensure_ascii=False), time()))
        except Exception:
            pass
        with _strategy_jobs_lock:
            _strategy_jobs.pop(cache_key, None)
        _notify_strategy_done(user_id, scope, result)
    except Exception as e:
        # str(e) 만 쓰면 KeyError 가 'text' 처럼 한 단어로 화면에 뜬다(2026-10-11).
        # 사람이 읽고 조치할 수 있게 예외 종류를 같이 남긴다.
        detail = getattr(e, 'detail', None) or str(e)
        if not detail or len(detail) < 24:
            detail = f"{type(e).__name__}: {detail}" if detail else type(e).__name__
        with _strategy_jobs_lock:
            _strategy_jobs[cache_key] = {'error': (detail[:140] or 'AI 분석 실패')}
        # 실패도 알린다 — 1~3분을 기다리는 기능이라, 조용히 끝나면 사용자는
        # 언제까지 기다려야 하는지 알 수 없다.
        _notify_strategy_done(user_id, scope, None,
                              error=(detail[:140] or 'AI 분석 실패'))

@app.get("/api/portfolio/strategy/poll")
def portfolio_strategy_poll(fp: str, scope: str = 'ALL', cu: dict = Depends(get_current_user)):
    """비동기 전략 생성 상태 폴링. status: done(+data) | running | error(+error) | unknown."""
    cache_key = f"strategy:{cu['user_id']}:{fp}"
    cached = _get_ai_cache(cache_key)
    if cached is None:
        with _db() as conn:
            row = conn.execute(
                "SELECT result_json FROM strategy_cache WHERE user_id=? AND scope=? AND fingerprint=?",
                (cu['user_id'], scope, fp)).fetchone()
        if row:
            try: cached = json.loads(row['result_json'])
            except Exception: cached = None
    if cached is not None:
        return {'status': 'done', 'data': cached}
    with _strategy_jobs_lock:
        job = _strategy_jobs.get(cache_key)
    if job == 'running':
        return {'status': 'running'}
    if isinstance(job, dict) and job.get('error'):
        return {'status': 'error', 'error': job['error']}
    return {'status': 'unknown'}

@app.post("/api/portfolio/strategy")
def portfolio_strategy(req: StrategyReq, cu: dict = Depends(require_ai_enabled)):
    api_key = _stored_api_key()
    if not api_key:
        raise HTTPException(400, "AI 비서가 잠시 자리를 비웠습니다 — 관리 탭에서 Anthropic API Key를 먼저 입력해주세요")
    # 데모: force_refresh 무시 → '업데이트' 반복 클릭해도 캐시 재사용(재과금 차단)
    if _is_demo(cu):
        req.force_refresh = False
    _log_event(cu['user_id'], 'ai_call', {'kind': 'portfolio_strategy', 'scope': req.scope})
    _bump_ai_call(cu['user_id'])
    _fp = _strategy_fingerprint(req.holdings, req.prices,
                                req.years_to_retirement, req.monthly_inflow)
    _cache_key = f"strategy:{cu['user_id']}:{_fp}"
    # 1) force_refresh면 캐시 무시
    if not req.force_refresh:
        # 1-a) 메모리 캐시 (최근 24시간)
        cached = _get_ai_cache(_cache_key)
        if cached is not None:
            return cached
        # 1-b) SQLite 캐시 (사용자가 마지막에 본 결과 — 지속성)
        with _db() as conn:
            row = conn.execute(
                "SELECT result_json, fingerprint FROM strategy_cache "
                "WHERE user_id=? AND scope=?",
                (cu['user_id'], req.scope)
            ).fetchone()
        if row and row['fingerprint'] == _fp:
            try:
                return json.loads(row['result_json'])
            except Exception:
                pass

    # 데모: 캐시 미스에서만 라이브 생성 — 24h 롤링 한도 초과 시 차단(비용 상한)
    if _is_demo(cu) and not _demo_ai_budget_ok():
        raise HTTPException(429,
            "데모 체험용 AI 분석 일일 한도에 도달했습니다 — 잠시 후 다시 시도하거나, "
            "회원가입 후 본인 포트폴리오로 무제한 이용해보세요.")

    usd_krw = _effective_usd_krw(req.usd_krw)
    enriched = []
    total_krw = 0.0

    # metrics를 모든 종목 병렬로 계산 (최대 20 workers, 30s timeout)
    def _fetch_strategy_metric(h):
        tkr    = h.get('ticker', '')
        avg    = float(h.get('avg_price', 0))
        is_us  = not is_kr(tkr)
        # 권위 수치(Phase 1): 프론트가 시세를 못 넘겨도 백엔드가 직접 실시간 시세를 조회한다.
        # 앱 보유 표와 동일 소스(_price_fast/_kr_price) → verified_facts가 표와 일치(평단가 폴백으로
        # NVDA 23%→5%로 deflate되던 정합성 균열 차단). metrics와 같은 병렬 작업이라 추가 직렬 지연 없음.
        live = None
        try:
            p = (_price_fast(tkr) if is_us else _kr_price(tkr)) or {}
            live = p.get('current_price')
        except Exception:
            live = None
        return tkr, _calc_metrics(tkr, avg), live

    metrics_map, price_map = {}, {}
    holdings_list = req.holdings
    with _cf.ThreadPoolExecutor(max_workers=min(len(holdings_list) or 1, 20)) as ex:
        futs = {ex.submit(_fetch_strategy_metric, h): h for h in holdings_list}
        for fut in _as_completed_safe(futs, timeout=30):
            try:
                tkr, m, live = fut.result(timeout=0)
                metrics_map[tkr] = m
                if live:
                    price_map[tkr] = live
            except Exception:
                pass

    for h in holdings_list:
        tkr    = h.get('ticker', '')
        qty    = float(h.get('quantity', 0))
        avg    = float(h.get('avg_price', 0))
        name   = h.get('name', tkr)
        sector = h.get('sector', '기타')
        acct   = h.get('account', '')
        is_us  = not is_kr(tkr)
        # 우선순위: 프론트 실시간가 → 백엔드 실시간가(price_map) → 수동 기준가 → 평단가
        cur    = float(req.prices.get(tkr, {}).get('current_price')
                       or price_map.get(tkr) or (h.get('manual_price') or 0) or avg)
        mul    = usd_krw if is_us else 1.0
        val    = qty * cur * mul
        pnl    = (cur - avg) / avg * 100 if avg > 0 else 0.0
        total_krw += val

        m = metrics_map.get(tkr, {'mdd': None, 'sharpe': None, 'return_pct': None})
        enriched.append({
            'ticker': tkr, 'name': name, 'sector': sector, 'account': acct,
            'quantity': qty, 'avg_price': avg, 'current_price': cur,
            'value_krw': round(val), 'pnl_pct': round(pnl, 1),
            'mdd': m['mdd'], 'sharpe': m['sharpe'], 'return_pct': m['return_pct'],
            'is_us': is_us,
        })

    # 프롬프트용 데이터 정제
    enriched.sort(key=lambda x: x['value_krw'], reverse=True)

    holding_lines = []
    for e in enriched:
        mdd_s    = f"MDD:{e['mdd']:.1f}%" if e['mdd'] is not None else "MDD:—"
        sharpe_s = f"샤프:{e['sharpe']:.2f}" if e['sharpe'] is not None else "샤프:—"
        holding_lines.append(
            f"  [{e['ticker']}] {e['name']} | 계좌:{e['account']} | 섹터:{e['sector']} | "
            f"비중:{e['value_krw']/total_krw*100:.1f}% | 수익률:{e['pnl_pct']:+.1f}% | "
            f"{mdd_s} | {sharpe_s}"
        )

    sector_map: dict = {}
    for e in enriched:
        sector_map[e['sector']] = sector_map.get(e['sector'], 0) + e['value_krw']
    sector_lines = [f"  {k}: {v/total_krw*100:.1f}%" for k, v in
                    sorted(sector_map.items(), key=lambda x: -x[1])]

    valid_m  = [e for e in enriched if e['return_pct'] is not None]
    avg_ret  = sum(e['return_pct'] for e in valid_m) / len(valid_m) if valid_m else 0
    avg_mdd  = sum(e['mdd'] for e in valid_m) / len(valid_m) if valid_m else 0
    avg_sh   = sum(e['sharpe'] for e in valid_m) / len(valid_m) if valid_m else 0

    # ── 검증된 핵심 수치(verified_facts): 백엔드가 산출한 권위 수치 ──
    #    프론트가 이 값을 그대로 표시 → AI 본문 텍스트 드리프트와 무관하게 항상 정확.
    def _e_weight(e):
        return round(e['value_krw'] / total_krw * 100, 1) if total_krw else 0.0
    vf_holdings = [{
        'ticker': e['ticker'], 'name': e['name'], 'account': e['account'],
        'weight_pct': _e_weight(e), 'return_pct': e['pnl_pct'],
        'value_krw': e['value_krw'], 'is_us': e['is_us'],
    } for e in enriched]
    vf_sectors = [{'sector': k, 'weight_pct': round(v / total_krw * 100, 1) if total_krw else 0.0}
                  for k, v in sorted(sector_map.items(), key=lambda x: -x[1])]
    _ranked = [e for e in enriched if e['pnl_pct'] is not None]

    # ── 절세 스코프(Tax Scope): 계좌 과세권 분리 (명세 3) ──
    #    미국 주식(양도세 연 250만 공제)과 한국 계좌(ISA/연금/일반)는 과세권이 달라
    #    손절-상쇄(Tax-Loss Harvesting)를 한 묶음으로 섞으면 안 된다.
    us_holdings = [e for e in enriched if e['is_us']]
    kr_holdings = [e for e in enriched if not e['is_us']]
    us_total = sum(e['value_krw'] for e in us_holdings)
    kr_total = sum(e['value_krw'] for e in kr_holdings)
    def _grp_lines(grp):
        return '\n'.join(
            f"    [{e['ticker']}] {e['name']} | 계좌:{e['account']} | "
            f"비중:{_e_weight(e):.1f}% | 수익률:{e['pnl_pct']:+.1f}%" for e in grp
        ) or '    (없음)'

    verified_facts = {
        # 무엇으로 계산했는지를 수치와 함께 남긴다. 이게 없으면 나중에 총액이
        # 달라 보일 때 '환율 때문인지 시점 때문인지'를 가릴 수 없다.
        'usd_krw':     round(usd_krw, 2),
        'computed_at': round(time()),
        'total_krw':   round(total_krw),
        # **분모를 글로 적는다.** 2026-10-27 외부 검증: "비중의 분모가 주식 평가액인지
        # 총자산인지 계좌 내 비중인지 명확히 해야 한다 — 이 넷은 모두 다른 지표다."
        # 맞는 말이고, 그동안 어디에도 적혀 있지 않았다. 같은 24%가 세 가지 뜻일 수 있었다.
        'weight_basis':  '주식 평가액 합계 (예수금·현금 제외, KRW 환산)',
        'metrics_basis': METRICS_BASIS,
        'concentration': _concentration([e['value_krw'] for e in enriched]),
        'currency_exposure': _currency_exposure(enriched),
        'holdings':    vf_holdings,
        'sectors':     vf_sectors,
        'top_gainer':  (max(_ranked, key=lambda e: e['pnl_pct'])['ticker'] if _ranked else None),
        'top_loser':   (min(_ranked, key=lambda e: e['pnl_pct'])['ticker'] if _ranked else None),
        'stock_count': len(enriched),
        'tax_scope': {
            'US': {'count': len(us_holdings), 'value_krw': round(us_total)},
            'KR': {'count': len(kr_holdings), 'value_krw': round(kr_total)},
        },
    }

    # Life Timeline 입력 정제
    _accounts = sorted({e['account'] for e in enriched if e.get('account')})
    _acct_str = ', '.join(_accounts) if _accounts else '미지정'
    _yrs = req.years_to_retirement
    _yrs_eff = _yrs if (_yrs and _yrs > 0) else 15
    _yrs_str = f"{_yrs}년" if (_yrs and _yrs > 0) else "미입력(기본 15년 가정)"
    _inflow_str = (f"₩{req.monthly_inflow:,.0f}/월"
                   if (req.monthly_inflow and req.monthly_inflow > 0) else "미입력")

    # 저점발굴 시계열 연동 — 지평선별 후보 풀 + 장기 decay 규칙
    disc = _discovery_candidates_by_horizon()
    def _disc_line(items, extra):
        return ('; '.join(f"{c['ticker']}({c['name']}, {extra(c)})" for c in items) or '해당 없음')
    disc_section = ''
    if disc.get('short') or disc.get('mid'):
        disc_section = f"""

=== 저점발굴 시계열 연동 (고위험 혁신주 — 지평선별 가중치) ===
- 단기(1~3년) 후보 [생존 런웨이>3년 + 바닥다지기>80, 가격 안정성 우선]:
    {_disc_line(disc['short'], lambda c: f"런웨이{c['runway_years']}y·바닥{c['base_building']}")}
- 중기(5~10년) 후보 [R&D 집중도 최상위, AI·바이오 상업화 알파]:
    {_disc_line(disc['mid'], lambda c: f"R&D집중도{c['rnd_intensity']}")}
- 장기(11~15년·은퇴 임박): {disc['long_rule']}
[저점발굴 적용 규칙]
- 단기 Phase: 위 단기 후보 중에서만, 총자산의 소액(권장 ≤5%)으로 분산 노출(위성 비중).
- 중기 Phase: 위 중기 후보에 구조적 알파 추구 비중을 배분(여전히 핵심 아닌 위성).
- 장기/은퇴 임박 Phase: 이런 고위험 투기 혁신주 비중을 0%로 수렴시켜 자본손실 위험을 동결하라.
- 저점발굴 종목은 투기적이므로 절대 핵심(core) 자산으로 다루지 마라."""

    prompt = f"""[역할] 당신은 월스트리트 출신 세계 최고 수준의 자산 배분가(Asset Allocator)이자 글로벌 매크로 분석가입니다. 보유 자산과 은퇴까지 남은 시간(Life Timeline)을 결합해 5년 단위 포괄적 자산배분(주식·채권·금·부동산/리츠·암호화폐·연금) 전략을 도출합니다. 명료하고 냉철한 전문 어조로 한국어로 작성하세요.

[어조 — 위반 시 리포트 무효]
- 출력 JSON 안의 **모든 문장은 정중한 '합니다체' 서술문**으로 쓰세요.
  예: "비중 축소를 권고합니다.", "재검토가 필요합니다.", "노출을 25% 이하로 조정하십시오."
- **반말·해라체·명령조·음슴체를 쓰지 마세요.**
  금지 예: "줄여라", "매도하라", "확인할 것", "비중 과다임", "조정 필요".
- 기관 애널리스트가 고객에게 제출하는 **정식 리포트**의 문체를 유지하세요.
  단정적 판단은 하되 표현은 정중하게 — 냉철함과 존댓말은 양립합니다.
- 아래 지침문 자체가 명령조로 쓰여 있더라도, **산출물의 어조는 위 규칙을 따릅니다.**

=== 입력 데이터 ===
- 총 평가 자산(Total_Capital): ₩{total_krw:,.0f}
- 은퇴까지 남은 시간(Years_To_Retirement): {_yrs_str}
- 운영 계좌(Account_Types): {_acct_str}
- 매월 추가 투입금(Monthly_Inflow): {_inflow_str}
- 종합 지표(1년): 평균 수익률 {avg_ret:+.1f}% | 평균 MDD {avg_mdd:.1f}% | 평균 샤프 {avg_sh:.2f}

=== 보유 종목 ===
{chr(10).join(holding_lines)}

=== 섹터 비중 ===
{chr(10).join(sector_lines)}

=== 절세 스코프 (과세권 분리 — 명세) ===
- 미국 계좌군 (US, 합계 ₩{us_total:,.0f}): 양도소득세 연 250만원 공제, 22% 분리과세
{_grp_lines(us_holdings)}
- 한국 계좌군 (KR_PERSONAL/ISA/연금 등, 합계 ₩{kr_total:,.0f}): 계좌별 비과세·분리과세 한도 상이
{_grp_lines(kr_holdings)}

[절대 규칙 — 수치 정합성 (위반 시 리포트 무효)]
1. 본문에 등장하는 모든 수치(비중%, 평가액, 수익률%)는 위 '입력 데이터'·'보유 종목'·'섹터 비중'에 제시된 값만 **그대로 인용**하라. 제시되지 않은 숫자를 추정·생성하지 마라(환각 금지).
2. 총 평가 자산은 반드시 ₩{total_krw:,.0f}만 사용하라. 다른 총액을 쓰지 마라.
3. 절세(손절-상쇄, Tax-Loss Harvesting) 제안은 **동일 과세권 안에서만** 하라. 미국 주식 손절은 미국 계좌군의 미국 양도세(연 250만원 공제) 범위에서만 매칭하고, 한국 계좌(ISA/연금/일반)와 미국 계좌를 **한 문장의 절세 전략으로 섞지 마라**.
4. 각 서술 문장에서 가장 핵심이 되는 어구 1개를 **별표 두 개**로 감싸 강조하라. 예: 엔비디아 비중이 **과도하게 집중**되어 있습니다. (문장당 최대 1회, 수치 자체는 감싸지 말 것)
{disc_section}

[작성 지침]
- [1] 종합 리스크 진단: 은퇴 잔여 시간 대비 현재 변동성(MDD)·섹터 쏠림이 유효한지, 절세 계좌(DC/ISA 등)의 혜택이 현재 종목 구성에 올바르게 활용되는지 세무/금융 관점으로 진단.
- [2] 5년 단위 자산배분: {_yrs_eff}년을 5년 단위 Phase로 나눠(예: 15년→3개, 10년→2개) 각 Phase의 자산 비중(%)·계좌별 운용·추가 유입금 투입 방향을 구체적으로 제시.
- [3] 월 배당 시뮬레이션: 전액을 월 배당형으로 대전환할 경우의 계좌별 추천 자산·비중·예상 월 현금흐름 + [월가의 경고](성장 기회비용 상실을 은퇴 타임라인과 비교해 날카롭게).
- [예외] 적자 마이크로캡/초소형 성장주는 5% 미만 또는 종목당 고정금액으로 리스크 격리 지시. 환율은 장기 복리 증식 관점.

다음 JSON만 응답하세요 (다른 텍스트 없이). 문자열 값 안에 큰따옴표(")를 절대 쓰지 말고 작은따옴표(')를 쓰세요.
{{
  "headline": {{
    "risk": "지금 가장 큰 리스크 한 가지 (1문장)",
    "evidence": "그 판단의 근거가 된 수치 (1문장, 입력 데이터의 값만)",
    "choice": "오너가 지금 확인해 볼 선택지 (1문장)"
  }},
  "expert_review": "전문가 총평 — 포트폴리오 전반 진단·강약점 (3-4문장)",
  "lens_views": {{
    "aggressive": {{"premise": "이 관점의 전제 (1문장)", "reading": "같은 수치를 이 관점으로 읽으면 (2-3문장)", "watch": "이 관점에서 지켜볼 것 (1문장)"}},
    "balanced":   {{"premise": "...", "reading": "...", "watch": "..."}},
    "defensive":  {{"premise": "...", "reading": "...", "watch": "..."}}
  }},
  "risk_diagnosis": "[1] 종합 리스크 진단 — 타임라인 대비 변동성·섹터 쏠림 유효성 + 절세계좌(DC/ISA) 활용 진단 (5-7문장)",
  "allocation_phases": [
    {{"name": "단계명(예: 공격적 성장기)", "years": "1~5년차", "allocation": {{"주식": 60, "채권": 15, "금": 10, "리츠": 10, "암호화폐": 5}}, "account_strategy": "계좌별 운용 — 어떤 계좌(ISA/DC 등)에서 어떤 자산을 매집", "inflow_direction": "추가 유입금 최적 투입 방향"}}
  ],
  "dividend_simulation": {{
    "rows": [{{"account": "계좌", "asset": "추천 배당자산(ETF/리츠)", "weight": 30, "monthly_cashflow": "₩예상 월현금흐름"}}],
    "total_monthly": "₩총 예상 월 현금흐름",
    "warning": "[월가의 경고] 성장 기회비용(Capital Gain 상실)을 은퇴 타임라인과 비교한 날카로운 경고 (2-3문장)"
  }},
  "risk_factors": [{{"title": "리스크 제목", "detail": "구체적 설명 (1-2문장)"}}],
  "rebalancing": "구체적 리밸런싱 제안 — 확대/축소할 종목·섹터 명시 (3문장 이내, 합니다체)",
  "actions": [{{"priority": "HIGH", "action": "즉시 실행할 조치 (1문장, 합니다체 — 예: '엔비디아 비중을 20% 이하로 축소하실 것을 권고합니다.')"}}, {{"priority": "MED", "action": "중기 조치 (1문장, 합니다체)"}}, {{"priority": "LOW", "action": "장기 조치 (1문장, 합니다체)"}}],
  "macro_view": "글로벌 매크로 환경과 이 포트폴리오 포지셔닝 평가 (2문장)",
  "edge_notes": "마이크로캡 격리·환율 등 예외 처리 코멘트 (해당 없으면 빈 문자열)"
}}

[절대 규칙 — 핵심 3줄 (headline)]
2026-11-04 제3자 검증 3곳이 **따로따로** 같은 말을 했다: 리포트가 길어서
"결론이 무엇인지 / 근거가 무엇인지 / 지금 뭘 볼지"를 찾으려면 전부 훑어야 한다.
headline 은 그 세 질문에만 답하는 **맨 위 3줄**이다. 요약이 아니다.
1. risk 는 **한 가지만** 쓴다. 둘을 '그리고'로 잇지 마라 — 그 순간 1순위가 사라진다.
2. evidence 에는 **반드시 숫자가 들어가야 한다.** 위 입력 데이터에 있는 값만 쓴다.
   숫자 없는 evidence 는 근거가 아니라 다른 말로 쓴 결론이다.
3. choice 는 **판정이 아니라 선택지**다. "~하십시오"가 아니라
   "~를 확인해 보실 수 있습니다" / "~인지 먼저 보셔야 합니다" 로 쓴다.
   고르는 것은 사용자다(lens_views 와 같은 원칙).
4. 세 줄은 아래 본문과 **모순되면 안 된다.** headline 은 본문에서 뽑는 것이지
   따로 생각해 내는 것이 아니다.
5. 각 줄은 1문장. 별표 강조(**)는 risk 에만 1회 허용한다.

[절대 규칙 — 3렌즈 해석 (lens_views)]
**같은 수치를 세 가지 투자 관점으로 각각 읽어라.** 권고가 아니라 해석이다.
- aggressive(위험 감당형): 5년 내 손실을 감당할 수 있고 인출 계획이 없는 사람의 관점
- balanced(균형형): 10년 지평, 일부 보호를 원하는 사람의 관점
- defensive(안전형): 인출이 가까워 변동성 자체가 비용인 사람의 관점

1. **세 렌즈는 반드시 서로 다른 결론에 도달해야 한다.** 셋이 같은 말을 하면 렌즈를
   나눈 의미가 없다. 같은 집중도·같은 샤프를 두고 한쪽은 "핵심 베팅", 다른 쪽은
   "인출 위험"으로 읽히는 것이 정상이다.
2. 각 렌즈는 **premise(전제)를 먼저 밝혀라.** 결론만 쓰면 그것이 또 하나의 숨은
   전제가 된다.
3. **어느 렌즈가 옳다고 말하지 마라.** 고르는 것은 사용자다. "~하실 것을 권고합니다"는
   lens_views 안에서 쓰지 마라 — 거기서는 "이 관점에서는 ~로 읽힙니다"로 쓴다.
4. 집중(한 종목·한 섹터 비중이 큰 것)을 **자동으로 결함으로 취급하지 마라.**
   분산은 하나의 투자 철학이지 보편 법칙이 아니다. aggressive 렌즈에서 집중은
   **확신의 표현**일 수 있고, 그때의 질문은 "비중이 높다"가 아니라
   "그 확신의 근거가 아직 유효한가"다.
5. 단기 지표(1년 샤프·1년 MDD)를 장기 관점에 그대로 들이대지 마라. aggressive
   렌즈에서 1년 샤프는 노이즈에 가깝다 — 그 사실을 reading 에 밝혀라.

[규칙] allocation_phases 는 {_yrs_eff}년을 5년 단위로 나눈 개수만큼 생성하고, 각 Phase allocation 자산 비중의 합은 반드시 100이어야 한다."""

    # 동기 대기는 Cloudflare 100s 한도에 걸려 524 → 백그라운드 생성 후 즉시 반환.
    summary_meta = {
        'avg_return': round(avg_ret, 1),
        'avg_mdd':    round(avg_mdd, 1),
        'avg_sharpe': round(avg_sh, 2),
        'total_krw':  round(total_krw),
        'stock_count': len(enriched),
    }
    import threading
    with _strategy_jobs_lock:
        running = (_strategy_jobs.get(_cache_key) == 'running')
        if not running:
            _strategy_jobs[_cache_key] = 'running'
    if not running:
        threading.Thread(
            target=_run_strategy_job,
            args=(_cache_key, cu['user_id'], req.scope, _fp, prompt, api_key, summary_meta, verified_facts, disc),
            daemon=True).start()
    # 프론트는 fingerprint로 /strategy/poll을 폴링해 결과를 받는다.
    return {'generating': True, 'fingerprint': _fp, 'scope': req.scope}


# ─── ETF 비교 도구 ────────────────────────────────────────────────────────

def _etf_info_us(ticker: str) -> dict:
    """미국 ETF 정보 — yfinance Ticker.info 기반."""
    import yfinance as yf
    out = {
        'ticker': ticker.upper(), 'market': 'US', 'name': ticker.upper(),
        'current_price': None, 'change_pct': None,
        'aum_usd': None, 'avg_volume': None, 'expense_ratio': None,
        'category': None, 'sector_focus': None,
        'top_holdings': [], 'ytd_return': None, 'three_year_return': None,
    }
    try:
        t = yf.Ticker(ticker.upper())
        info = t.info or {}
        out['name']        = info.get('longName') or info.get('shortName') or ticker.upper()
        out['current_price'] = info.get('regularMarketPrice') or info.get('previousClose')
        prev = info.get('regularMarketPreviousClose') or info.get('previousClose')
        if out['current_price'] and prev:
            out['change_pct'] = round((out['current_price'] - prev) / prev * 100, 2)
        out['aum_usd']      = info.get('totalAssets')
        out['avg_volume']   = info.get('averageVolume') or info.get('averageVolume10days')
        # yfinance는 ETF에 따라 ER을 0.0094(decimal=0.94%) 또는 0.94(percent=0.94%)로 반환.
        # ETF 보수율은 0.05% 미만이 거의 없으므로, 값 > 0.05면 percent 단위로 보고 정규화.
        er_raw = info.get('annualReportExpenseRatio') or info.get('netExpenseRatio')
        if er_raw is not None:
            er_norm = float(er_raw) / 100.0 if float(er_raw) > 0.05 else float(er_raw)
            out['expense_ratio'] = er_norm
        out['category']     = info.get('category')
        out['sector_focus'] = US_ETF_SECTOR.get(ticker.upper()) or info.get('category', '')
        out['ytd_return']   = info.get('ytdReturn')
        out['three_year_return'] = info.get('threeYearAverageReturn')
    except Exception:
        pass
    # top holdings — funds_data 시도 (yfinance 신규 API)
    try:
        t = yf.Ticker(ticker.upper())
        fd = t.funds_data
        if fd is not None:
            try:
                holdings = fd.top_holdings
                if holdings is not None and len(holdings) > 0:
                    rows = holdings.head(10).reset_index()
                    out['top_holdings'] = [
                        {
                            'symbol': str(r.get('Symbol') or r.iloc[0] if hasattr(r, 'iloc') else ''),
                            'name':   str(r.get('Name') or ''),
                            'weight': float(r.get('Holding Percent') or 0)
                        }
                        for _, r in rows.iterrows()
                    ]
            except Exception:
                pass
    except Exception:
        pass
    return out


def _etf_info_kr(ticker: str) -> dict:
    """한국 ETF 정보 — Naver Finance ETF 페이지 스크래핑."""
    code = kr_code(ticker)
    out = {
        'ticker': ticker, 'market': 'KR', 'name': '',
        'current_price': None, 'change_pct': None,
        'aum_krw': None, 'avg_volume': None, 'expense_ratio': None,
        'category': None, 'sector_focus': KR_ETF_SECTOR.get(ticker) or KR_ETF_SECTOR.get(code) or '',
        'top_holdings': [], 'ytd_return': None,
    }
    try:
        # 현재가/변동률
        p = _kr_price(ticker)
        if p:
            out['current_price'] = p.get('current_price')
            out['change_pct']    = p.get('change_pct')
        # 종목명 + AUM + 거래량 (Naver ETF 페이지)
        url = f'https://finance.naver.com/item/main.naver?code={code}'
        r = _session.get(url, headers={'User-Agent': 'Mozilla/5.0'}, timeout=6)
        if r.status_code == 200:
            soup = BeautifulSoup(r.text, 'html.parser')
            name_el = soup.select_one('.wrap_company h2 a')
            if name_el:
                out['name'] = name_el.get_text(strip=True)
            # Naver 종목 페이지의 #_market_sum (시총) / 일별 거래량 정확 매칭
            for tr in soup.select('table.no_info tr'):
                for td in tr.find_all('td'):
                    # 시가총액
                    if td.find(id='_market_sum'):
                        try:
                            txt = td.find(id='_market_sum').get_text(' ', strip=True)
                            # "12조 3,456" 또는 "1,234" (억 단위)
                            jo_match = re.search(r'([\d,]+)\s*조', txt)
                            ok_match = re.search(r'([\d,]+)\s*$', txt)
                            jo  = int(jo_match.group(1).replace(',', '')) if jo_match else 0
                            ok  = int(ok_match.group(1).replace(',', '')) if ok_match else 0
                            aum = jo * 10_000_000_000_000 + ok * 100_000_000
                            if aum > 0:
                                out['aum_krw'] = aum
                        except Exception:
                            pass
                    # 거래량 (정확한 라벨 매칭)
                    label = td.get_text(' ', strip=True)
                    if label.startswith('거래량') and not label.startswith('거래대금'):
                        em = td.find('em')
                        if em:
                            try:
                                v = int(em.get_text(strip=True).replace(',', ''))
                                # 1억 주 이상은 비현실적 (한국 ETF 일일 거래량 상한)
                                if 0 < v < 100_000_000:
                                    out['avg_volume'] = v
                            except Exception:
                                pass
        # 보수율 — Naver ETF 별도 페이지
        try:
            r2 = _session.get(f'https://finance.naver.com/item/coinfo.naver?code={code}',
                              headers={'User-Agent': 'Mozilla/5.0'}, timeout=5)
            if r2.status_code == 200:
                m = re.search(r'(\d+\.\d{2,4})\s*%?\s*</td>', r2.text)
                # 보수율은 보통 0.05~1% 범위
                if m:
                    val = float(m.group(1))
                    if 0 < val < 5:
                        out['expense_ratio'] = round(val / 100, 5)
        except Exception:
            pass
    except Exception:
        pass
    # yfinance fallback — KR ETF도 .KS/.KQ 접미사로 일부 메타데이터 제공
    if out['aum_krw'] is None or out['avg_volume'] is None or out['expense_ratio'] is None:
        try:
            import yfinance as yf
            for sfx in ('.KS', '.KQ'):
                try:
                    t = yf.Ticker(f"{code}{sfx}")
                    info = t.info or {}
                    if not info or not info.get('regularMarketPrice'):
                        continue
                    if out['aum_krw'] is None and info.get('totalAssets'):
                        out['aum_krw'] = int(info['totalAssets'])
                    if out['avg_volume'] is None:
                        v = info.get('averageVolume') or info.get('averageVolume10days')
                        if v and 0 < int(v) < 100_000_000:
                            out['avg_volume'] = int(v)
                    if out['expense_ratio'] is None:
                        er_raw = info.get('annualReportExpenseRatio') or info.get('netExpenseRatio')
                        if er_raw is not None:
                            er = float(er_raw) / 100.0 if float(er_raw) > 0.05 else float(er_raw)
                            out['expense_ratio'] = er
                    if not out['name'] or out['name'] == ticker:
                        out['name'] = info.get('longName') or info.get('shortName') or out['name']
                    if not out['category']:
                        out['category'] = info.get('category')
                    break
                except Exception:
                    continue
        except Exception:
            pass
    if not out['name']:
        out['name'] = ticker
    return out


def _etf_info(ticker: str) -> dict:
    return _etf_info_kr(ticker) if is_kr(ticker) else _etf_info_us(ticker)


@app.get("/api/etf/info")
def etf_info(ticker: str = ''):
    if not ticker:
        raise HTTPException(400, "ticker required")
    return _etf_info(ticker.strip())


@app.get("/api/notes/{ticker}")
def get_note(ticker: str, cu: dict = Depends(require_approved)):
    """단일 종목의 메모 조회 — 없으면 빈 객체."""
    with _db() as conn:
        row = conn.execute(
            "SELECT note, stop_loss, target, updated_at FROM holding_notes WHERE user_id=? AND ticker=?",
            (cu['user_id'], ticker.upper())
        ).fetchone()
    if not row:
        return {'ticker': ticker.upper(), 'note': '', 'stop_loss': None, 'target': None, 'updated_at': 0}
    return {'ticker': ticker.upper(), **dict(row)}

# ─── 종목별 메모/투자노트 (P0-3) ─────────────────────────────────────
class NoteUpsertReq(BaseModel):
    note:      str = ''
    stop_loss: float | None = None
    target:    float | None = None

class NoteAppendReq(BaseModel):
    text:     str
    question: str = ''
    source:   str = '다온에게 물어봄'

# 노트 상한. 채팅 답변을 덧붙이면 2000자로는 두어 번이면 찬다.
# 상한이 append 와 upsert 에서 다르면, 저장해 둔 답변이 나중에 노트를 손볼 때
# 조용히 잘려 나간다 — 한 곳에서만 정한다.
NOTE_MAX_CHARS   = 12000
NOTE_APPEND_MAX  = 1800   # 한 번에 덧붙일 수 있는 길이

@app.get("/api/notes")
def list_notes(cu: dict = Depends(require_approved)):
    """현재 사용자의 모든 메모 일괄 조회 (HoldingsTab에 메모 표시용)."""
    with _db() as conn:
        rows = conn.execute(
            "SELECT ticker, note, stop_loss, target, updated_at FROM holding_notes WHERE user_id=?",
            (cu['user_id'],)
        ).fetchall()
    return {'notes': {r['ticker']: dict(r) for r in rows}}

@app.put("/api/notes/{ticker}")
def upsert_note(ticker: str, req: NoteUpsertReq, cu: dict = Depends(require_approved)):
    """메모/손절가/목표가 upsert. 모두 빈값이면 행 삭제."""
    tkr = ticker.upper()
    note = (req.note or '').strip()[:NOTE_MAX_CHARS]
    if not note and req.stop_loss is None and req.target is None:
        # 전부 비어있으면 삭제
        with _db() as conn:
            conn.execute("DELETE FROM holding_notes WHERE user_id=? AND ticker=?",
                         (cu['user_id'], tkr))
        return {'ok': True, 'deleted': True}
    with _db() as conn:
        conn.execute(
            "INSERT OR REPLACE INTO holding_notes(user_id, ticker, note, stop_loss, target, updated_at) "
            "VALUES (?,?,?,?,?,?)",
            (cu['user_id'], tkr, note, req.stop_loss, req.target, time())
        )
    return {'ok': True, 'ticker': tkr}

@app.post("/api/notes/{ticker}/append")
def append_note(ticker: str, req: NoteAppendReq, cu: dict = Depends(require_approved)):
    """채팅 답변을 그 종목의 투자 노트에 날짜와 함께 덧붙인다.

    물어본 그 자리에서 남길 수 있어야 남는다. 창을 닫고 노트 탭으로 건너가
    붙여 넣어야 한다면 아무도 안 한다.

    포트폴리오 전체 질문은 종목이 없으므로 '_PORTFOLIO' 한 칸에 모은다.
    데모 계정은 저장하지 않는다 — 공용 계정이라 다음 방문자에게 보인다.
    """
    if _is_demo(cu):
        raise HTTPException(403, "데모 계정에서는 노트를 저장하지 않습니다.")

    text = (req.text or '').strip()
    if not text:
        raise HTTPException(400, "저장할 내용이 없습니다.")
    if len(text) > NOTE_APPEND_MAX:
        text = text[:NOTE_APPEND_MAX].rstrip() + ' …(이하 생략)'

    tkr = ticker.upper()
    from zoneinfo import ZoneInfo
    stamp = datetime.fromtimestamp(time(), ZoneInfo('Asia/Seoul')).strftime('%Y-%m-%d %H:%M')
    head = f"[{stamp} · {(req.source or '').strip()[:40]}]"
    q = (req.question or '').strip()[:200]
    block = f"{head}\n" + (f"문: {q}\n" if q else '') + text

    with _db() as conn:
        row = conn.execute(
            "SELECT note, stop_loss, target FROM holding_notes WHERE user_id=? AND ticker=?",
            (cu['user_id'], tkr)
        ).fetchone()
        prev = (row['note'] if row else '') or ''
        merged = (prev.rstrip() + "\n\n" + block) if prev.strip() else block
        # 넘치면 조용히 앞을 버리지 않는다 — 무엇이 사라졌는지 모르는 게 더 나쁘다.
        if len(merged) > NOTE_MAX_CHARS:
            raise HTTPException(
                413, f"노트가 가득 찼습니다({len(prev)}자). 오래된 내용을 정리한 뒤 다시 저장해 주세요.")
        conn.execute(
            "INSERT OR REPLACE INTO holding_notes(user_id, ticker, note, stop_loss, target, updated_at) "
            "VALUES (?,?,?,?,?,?)",
            (cu['user_id'], tkr, merged,
             row['stop_loss'] if row else None, row['target'] if row else None, time())
        )
    return {'ok': True, 'ticker': tkr, 'length': len(merged)}

# ─── 거래내역 (P0-4) ──────────────────────────────────────────────────
class TransactionReq(BaseModel):
    account:   str
    ticker:    str
    name:      str = ''
    side:      str             # 'BUY' | 'SELL'
    quantity:  float
    price:     float
    fee:       float = 0
    tax:       float = 0
    traded_at: float | None = None   # epoch seconds; None이면 now
    memo:      str = ''

def _compute_holding_summary(rows: list) -> dict:
    """FIFO 매칭으로 현재 보유 수량·평균단가·실현손익 계산."""
    lots = []  # [{qty, price, fee}]  매수 lot 큐
    realized = 0.0
    total_fee = 0.0
    for r in rows:
        side = (r.get('side') or '').upper()
        qty = float(r.get('quantity') or 0)
        pr  = float(r.get('price') or 0)
        fee = float(r.get('fee') or 0)
        tax = float(r.get('tax') or 0)
        total_fee += fee + tax
        if side == 'BUY':
            lots.append({'qty': qty, 'price': pr, 'fee_per_share': fee / qty if qty else 0})
        else:  # SELL
            remain = qty
            sell_fees = (fee + tax)
            while remain > 0 and lots:
                lot = lots[0]
                take = min(remain, lot['qty'])
                # 실현손익 = (매도가 - 매수가) × take - 비례 fee
                realized += (pr - lot['price']) * take - lot['fee_per_share'] * take
                lot['qty'] -= take
                remain -= take
                if lot['qty'] <= 1e-9:
                    lots.pop(0)
            # 매도 수수료·세금은 실현손익에서 차감
            realized -= sell_fees
    cur_qty = sum(l['qty'] for l in lots)
    avg_cost = sum(l['qty'] * l['price'] for l in lots) / cur_qty if cur_qty > 0 else 0
    return {
        'current_quantity': round(cur_qty, 6),
        'avg_cost':         round(avg_cost, 4),
        'realized_pnl':     round(realized, 2),
        'total_fee':        round(total_fee, 2),
    }

def _sync_holding_from_tx(user_id: int, account: str, ticker: str, name: str = ''):
    """해당 계좌·종목의 거래내역을 FIFO로 재계산 → 보유(portfolios)에 반영.
    전량 매도(수량 0)면 보유에서 제거. 거래기록이 보유·비중·차트 등 전 탭에 연동되게 함."""
    ticker = str(ticker).upper()
    with _db() as conn:
        rows = conn.execute(
            "SELECT side, quantity, price, fee, tax FROM transactions "
            "WHERE user_id=? AND account=? AND UPPER(ticker)=? "
            "ORDER BY traded_at ASC, id ASC",
            (user_id, account, ticker)
        ).fetchall()
    s = _compute_holding_summary([dict(r) for r in rows])
    qty = s['current_quantity']
    ud = _load_user_data(user_id)
    holdings = ud['portfolios'].get(account, [])
    idx = next((i for i, x in enumerate(holdings)
                if str(x.get('ticker', '')).upper() == ticker), None)
    if qty <= 1e-9:
        if idx is not None:
            holdings.pop(idx)
            ud['portfolios'][account] = holdings
            _save_user_data(user_id, ud)
        return
    if idx is not None:
        holdings[idx]['quantity']  = qty
        holdings[idx]['avg_price'] = s['avg_cost']
        if name and not str(holdings[idx].get('name') or '').strip():
            holdings[idx]['name'] = name
    else:
        holdings.append({'ticker': ticker, 'name': name or ticker,
                         'quantity': qty, 'avg_price': s['avg_cost'], 'sector': ''})
    ud['portfolios'][account] = holdings
    _save_user_data(user_id, ud)

@app.get("/api/transactions")
def list_transactions(ticker: str = '', limit: int = 200, cu: dict = Depends(require_approved)):
    """거래내역 조회. ticker 지정 시 해당 종목만."""
    limit = min(max(limit, 1), 1000)
    with _db() as conn:
        if ticker:
            rows = conn.execute(
                "SELECT * FROM transactions WHERE user_id=? AND ticker=? "
                "ORDER BY traded_at DESC, id DESC LIMIT ?",
                (cu['user_id'], ticker.upper(), limit)
            ).fetchall()
        else:
            rows = conn.execute(
                "SELECT * FROM transactions WHERE user_id=? "
                "ORDER BY traded_at DESC, id DESC LIMIT ?",
                (cu['user_id'], limit)
            ).fetchall()
    txs = [dict(r) for r in rows]
    # ticker 지정 시 요약 함께 제공 (시간순 정렬로 계산)
    summary = None
    if ticker and txs:
        chrono = sorted(txs, key=lambda x: (x['traded_at'], x['id']))
        summary = _compute_holding_summary(chrono)
    return {'transactions': txs, 'summary': summary}

@app.post("/api/transactions")
def add_transaction(req: TransactionReq, cu: dict = Depends(require_approved)):
    """거래내역 신규 추가."""
    side = (req.side or '').upper()
    if side not in ('BUY', 'SELL'):
        raise HTTPException(400, "side는 BUY 또는 SELL이어야 합니다")
    if req.quantity <= 0 or req.price <= 0:
        raise HTTPException(400, "수량/가격은 0보다 커야 합니다")
    valid = _user_account_keys(cu['user_id'])
    if not valid:
        _seed_default_accounts(cu['user_id'])
        valid = _user_account_keys(cu['user_id'])
    if req.account not in valid:
        raise HTTPException(400, f"존재하지 않는 계좌입니다: {req.account}")
    traded = req.traded_at or time()
    with _db() as conn:
        cur = conn.execute(
            "INSERT INTO transactions(user_id, account, ticker, name, side, quantity, price, "
            "fee, tax, traded_at, memo, created_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
            (cu['user_id'], req.account, req.ticker.upper(), req.name,
             side, req.quantity, req.price, req.fee, req.tax, traded, req.memo, time())
        )
        new_id = cur.lastrowid
    # 거래 → 보유 동기화 (보유·비중·차트 전 탭 연동)
    try:
        _sync_holding_from_tx(cu['user_id'], req.account, req.ticker, req.name)
    except Exception:
        pass
    return {'ok': True, 'id': new_id}

@app.delete("/api/transactions/{tx_id}")
def delete_transaction(tx_id: int, cu: dict = Depends(require_approved)):
    with _db() as conn:
        row = conn.execute(
            "SELECT account, ticker, name FROM transactions WHERE id=? AND user_id=?",
            (tx_id, cu['user_id'])
        ).fetchone()
        cur = conn.execute(
            "DELETE FROM transactions WHERE id=? AND user_id=?",
            (tx_id, cu['user_id'])
        )
    if cur.rowcount == 0:
        raise HTTPException(404, "거래내역을 찾을 수 없습니다")
    # 삭제 후 보유 재동기화
    if row:
        try:
            _sync_holding_from_tx(cu['user_id'], row['account'], row['ticker'], row['name'] or '')
        except Exception:
            pass
    return {'ok': True}

# ─── 백테스트 (P1-2) ──────────────────────────────────────────────────
class BacktestReq(BaseModel):
    holdings: list           # [{ticker, quantity, account?}, ...]  — 가상 보유
    months:   int = 12       # 1, 3, 6, 12, 24, 60
    rebalance: str = 'none'  # 'none' (보유 유지) — 향후 'monthly' 등 확장 가능

@app.post("/api/backtest")
def backtest(req: BacktestReq, cu: dict = Depends(require_approved)):
    """현재 보유 종목 구성으로 과거 N개월 시뮬레이션. 일별 포트폴리오 가치 곡선 반환."""
    months = max(1, min(req.months, 120))
    if not req.holdings:
        raise HTTPException(400, "보유 종목이 비어있습니다")

    # 종목별 일별 종가 시계열 fetch (병렬)
    import yfinance as yf
    import pandas as _pd
    import numpy as _np

    period_map = {1:'1mo', 3:'3mo', 6:'6mo', 12:'1y', 24:'2y', 36:'5y', 60:'5y', 120:'10y'}
    period = period_map.get(months, '2y' if months > 24 else '1y')

    def _fetch(h):
        tkr = h.get('ticker', '')
        qty = float(h.get('quantity', 0))
        if qty <= 0: return None
        # KR 종목은 .KS/.KQ 시도
        if is_kr(tkr):
            code = re.sub(r'^A', '', tkr)
            for sfx in ('.KS', '.KQ'):
                try:
                    res = _yf_chart(f"{code}{sfx}", period, '1d')
                    if res:
                        q0 = res.get('indicators', {}).get('quote', [{}])[0]
                        ts = res.get('timestamp', [])
                        closes = q0.get('close') or []
                        pts = [(t, c) for t, c in zip(ts, closes) if c is not None]
                        if len(pts) > 5:
                            return {'ticker': tkr, 'quantity': qty, 'series': pts, 'is_us': False}
                except Exception:
                    pass
            return None
        # US
        try:
            res = _yf_chart(tkr.upper(), period, '1d')
            if res:
                q0 = res.get('indicators', {}).get('quote', [{}])[0]
                ts = res.get('timestamp', [])
                closes = q0.get('close') or []
                pts = [(t, c) for t, c in zip(ts, closes) if c is not None]
                if len(pts) > 5:
                    return {'ticker': tkr, 'quantity': qty, 'series': pts, 'is_us': True}
        except Exception:
            pass
        return None

    series_list = []
    with _cf.ThreadPoolExecutor(max_workers=min(len(req.holdings), 20)) as ex:
        futs = {ex.submit(_fetch, h): h for h in req.holdings}
        for fut in _as_completed_safe(futs, timeout=30):
            try:
                r = fut.result(timeout=0)
                if r: series_list.append(r)
            except Exception:
                pass
    if not series_list:
        raise HTTPException(404, "백테스트용 가격 데이터를 수집할 수 없습니다")

    usd_krw = 1380.0  # 단순 고정환율
    # 공통 timestamp 그리드 만들기 — 모든 series 합집합
    all_ts = sorted({t for s in series_list for t, _ in s['series']})
    if len(all_ts) < 5:
        raise HTTPException(500, "유효 가격 포인트가 부족합니다")

    # 각 종목별 forward-fill 한 dict (ts→price)
    def _ffill(pts, grid):
        d = dict(pts)
        out, last = [], None
        for t in grid:
            if t in d: last = d[t]
            out.append(last)
        return out

    pf_values = []  # 일별 KRW 평가액
    for ts in all_ts:
        v = 0.0
        for s in series_list:
            d = dict(s['series'])
            # 가장 가까운 과거 ts의 close 사용
            past = [c for t, c in s['series'] if t <= ts]
            if past:
                price = past[-1]
                mul = usd_krw if s['is_us'] else 1.0
                v += s['quantity'] * price * mul
        pf_values.append({'ts': ts, 'value': round(v)})

    # 시작/현재 비교
    start = pf_values[0]['value'] if pf_values else 0
    end   = pf_values[-1]['value'] if pf_values else 0
    return_pct = ((end - start) / start * 100) if start > 0 else 0
    # 최대 낙폭 (MDD)
    peak = 0
    mdd  = 0
    for p in pf_values:
        if p['value'] > peak: peak = p['value']
        if peak > 0:
            dd = (peak - p['value']) / peak * 100
            if dd > mdd: mdd = dd
    # 일별 수익률 시계열로 변동성 계산
    vals = [p['value'] for p in pf_values if p['value'] > 0]
    returns = []
    for i in range(1, len(vals)):
        if vals[i-1] > 0:
            returns.append((vals[i] - vals[i-1]) / vals[i-1])
    vol = (_np.std(returns) * (252 ** 0.5) * 100) if returns else 0
    # 샤프 (무위험률 4% 가정)
    avg_r = (_np.mean(returns) * 252) if returns else 0
    sharpe = (avg_r - 0.04) / (vol / 100) if vol > 0 else 0

    return {
        'series':       pf_values,
        'start_value':  start,
        'end_value':    end,
        'return_pct':   round(return_pct, 2),
        'mdd_pct':      round(mdd, 2),
        'volatility':   round(vol, 2),
        'sharpe':       round(sharpe, 2),
        'months':       months,
        'data_points':  len(pf_values),
        'tickers_used': [s['ticker'] for s in series_list],
    }


# ─── Net Worth 일별 스냅샷 (A1) ───────────────────────────────────────
# 매일 1회 자동 저장. /api/portfolio 호출 시 lazy 캡처 (별도 cron 불필요).
# 같은 날 다시 호출돼도 INSERT OR REPLACE 로 최신 값으로 갱신.

def _kst_today_str() -> str:
    """KST 기준 오늘 날짜 (YYYY-MM-DD). 서버 timezone 무관."""
    from datetime import timezone, timedelta
    kst = timezone(timedelta(hours=9))
    return datetime.now(kst).strftime('%Y-%m-%d')

def _capture_net_worth_snapshot(user_id: str, portfolio_dict: dict, prices: dict,
                                usd_krw: float = 1380.0, cash_krw=None):
    """현재 portfolio dict + prices로 KRW 평가액 계산 후 SQLite 저장.
    portfolio_dict: {account_key: [holding, ...], ...}
    prices: {ticker: {current_price: ...}}
    같은 날짜는 덮어쓰기 — 하루 중 마지막 호출이 그 날의 값.
    """
    if not portfolio_dict:
        return
    today = _kst_today_str()
    breakdown = {}
    total = 0.0
    cost = 0.0          # 매입원가 합계 — 예수금 변동을 매매와 가르는 단서
    holdings_count = 0
    for acc, items in portfolio_dict.items():
        acc_val = 0.0
        for h in items or []:
            ticker = h.get('ticker', '')
            if not ticker:
                continue
            qty = float(h.get('quantity') or 0)
            avg = float(h.get('avg_price') or 0)
            cur = (prices or {}).get(ticker, {}).get('current_price') or (h.get('manual_price') or 0) or avg
            is_us = not is_kr(ticker)
            mul = usd_krw if is_us else 1.0
            v = qty * float(cur) * mul
            acc_val += v
            total += v
            cost += qty * avg * mul       # 시세와 무관 — 사고 팔 때만 변한다
            holdings_count += 1
        if acc_val > 0:
            breakdown[acc] = round(acc_val)
    try:
        with _db() as conn:
            conn.execute(
                "INSERT OR REPLACE INTO net_worth_snapshots "
                "(user_id, snapshot_date, total_krw, holdings_count, breakdown, usd_krw, "
                " created_at, cash_krw, cost_krw) "
                "VALUES (?,?,?,?,?,?,?,?,?)",
                (user_id, today, round(total), holdings_count,
                 json.dumps(breakdown, ensure_ascii=False), usd_krw, time(),
                 None if cash_krw is None else round(float(cash_krw)),
                 round(cost) if cost > 0 else None)
            )
    except Exception:
        pass

class SnapshotCaptureReq(BaseModel):
    portfolios: dict = {}      # {account_key: [{ticker, quantity, avg_price}, ...], ...}
    prices:     dict = {}      # {ticker: {current_price: ...}, ...}
    usd_krw:    float = 1380.0
    # 예수금(KRW 환산). 보내지 않으면 NULL 로 남는다 = '그날은 몰랐다'.
    cash_krw:   float | None = None

@app.post("/api/snapshots/capture")
def capture_snapshot(req: SnapshotCaptureReq, cu: dict = Depends(require_approved)):
    """현재 portfolio + prices로 오늘자 Net Worth 스냅샷 저장.
    같은 날 여러 번 호출돼도 INSERT OR REPLACE로 마지막 값 유지.
    프론트엔드가 portfolio+prices가 모두 로드된 후 1회 호출 (세션당 1회 제한 권장)."""
    _capture_net_worth_snapshot(cu['user_id'], req.portfolios, req.prices, req.usd_krw,
                                getattr(req, 'cash_krw', None))
    with _db() as conn:
        row = conn.execute(
            "SELECT snapshot_date, total_krw FROM net_worth_snapshots "
            "WHERE user_id=? AND snapshot_date=?",
            (cu['user_id'], _kst_today_str())
        ).fetchone()
    return {'ok': True, 'snapshot': dict(row) if row else None}

@app.get("/api/snapshots/networth")
def get_networth_snapshots(days: int = 365, cu: dict = Depends(require_approved)):
    """Net Worth 일별 스냅샷 조회. 기본 1년치.
    days=0이면 전체."""
    if days < 0: days = 365
    days = min(days, 3650)
    with _db() as conn:
        if days == 0:
            rows = conn.execute(
                "SELECT snapshot_date, total_krw, holdings_count, breakdown, usd_krw, cash_krw "
                "FROM net_worth_snapshots WHERE user_id=? ORDER BY snapshot_date",
                (cu['user_id'],)
            ).fetchall()
        else:
            from datetime import timedelta as _td
            from datetime import timezone as _tz
            kst = _tz(_td(hours=9))
            since = (datetime.now(kst) - _td(days=days)).strftime('%Y-%m-%d')
            rows = conn.execute(
                "SELECT snapshot_date, total_krw, holdings_count, breakdown, usd_krw, cash_krw "
                "FROM net_worth_snapshots WHERE user_id=? AND snapshot_date >= ? "
                "ORDER BY snapshot_date",
                (cu['user_id'], since)
            ).fetchall()
    snapshots = []
    for r in rows:
        try:
            breakdown = json.loads(r['breakdown'])
        except Exception:
            breakdown = {}
        snapshots.append({
            'date':           r['snapshot_date'],
            'total_krw':      r['total_krw'],
            'holdings_count': r['holdings_count'],
            'breakdown':      breakdown,
            'usd_krw':        r['usd_krw'],
            # None = 그날 현금을 기록하지 않았다(2026-09-14 이전). 0 과 구분한다.
            'cash_krw':       r['cash_krw'] if 'cash_krw' in r.keys() else None,
        })
    # 시작/끝/변동률 요약
    if len(snapshots) >= 2:
        start_v = snapshots[0]['total_krw']
        end_v   = snapshots[-1]['total_krw']
        change  = end_v - start_v
        change_pct = (change / start_v * 100) if start_v > 0 else 0
        # 최고/최저
        max_v = max(s['total_krw'] for s in snapshots)
        min_v = min(s['total_krw'] for s in snapshots)
        summary = {
            'start_value': start_v, 'end_value': end_v,
            'change':      change,  'change_pct': round(change_pct, 2),
            'max_value':   max_v,   'min_value':  min_v,
            'point_count': len(snapshots),
            'first_date':  snapshots[0]['date'],
            'last_date':   snapshots[-1]['date'],
        }
    else:
        summary = {'point_count': len(snapshots)}

    # 기록 시작(첫 스냅샷) 대비 — **선택한 기간과 무관하다**.
    # 위 change_pct 는 요청한 days 구간의 변동이라, 1M 을 보는 중에는
    # "3개월 전부터 얼마나 왔나"를 알 수 없었다. 둘은 다른 숫자이므로
    # 이름을 나누고 기준일을 함께 보낸다(🟥 숫자 규약 1·2번).
    #
    # ⚠ 이것은 **수익률이 아니라 평가액 변동**이다. 입금해서 더 산 것도 올라간다.
    #    그래서 응답에 basis 로 그 사실을 적어 화면이 그대로 쓰게 한다.
    with _db() as conn:
        first = conn.execute(
            "SELECT snapshot_date, total_krw FROM net_worth_snapshots "
            "WHERE user_id=? ORDER BY snapshot_date ASC LIMIT 1",
            (cu['user_id'],)).fetchone()
    if first and snapshots and (first['total_krw'] or 0) > 0:
        base = float(first['total_krw'])
        now_v = float(snapshots[-1]['total_krw'])
        summary['inception'] = {
            'date':       first['snapshot_date'],
            'value':      first['total_krw'],
            'change':     round(now_v - base),
            'change_pct': round((now_v - base) / base * 100, 2),
            'basis':      ('기록 시작일부터 지금까지의 **주식 평가액** 변동이다. '
                           '수익률이 아니다 — 입금해서 더 산 것도 이 숫자를 올린다'),
        }
    return {'snapshots': snapshots, 'summary': summary}


# ─── Portfolio Health Score (B1) ──────────────────────────────────────
# 100점 만점 종합 점수 — 4개 하위 지표 가중 평균.
# AI 호출 없음, 보유 종목 + 가격 + 1년 일봉만으로 계산.

class HealthScoreReq(BaseModel):
    holdings: list = []                # [{ticker, quantity, avg_price, account, sector}, ...]
    prices:   dict = {}
    usd_krw:  float = 1380.0

@app.post("/api/portfolio/health")
def portfolio_health(req: HealthScoreReq, cu: dict = Depends(require_approved)):
    """4개 하위 지표 → 0~100 종합 점수.
    1) 분산도 (종목 수 + Herfindahl 지수)
    2) 섹터 집중도 (단일 섹터 최대 비중)
    3) 변동성 (평균 1년 일별 표준편차)
    4) 손실 회복력 (평균 MDD)
    """
    if not req.holdings:
        raise HTTPException(400, "보유 종목이 없습니다")

    # 1) 가치·비중 계산
    enriched = []
    total = 0.0
    sector_map = {}
    for h in req.holdings:
        tkr = h.get('ticker', '')
        qty = float(h.get('quantity') or 0)
        avg = float(h.get('avg_price') or 0)
        sec = h.get('sector') or '기타'
        is_us = not is_kr(tkr)
        cur = (req.prices or {}).get(tkr, {}).get('current_price') or avg
        mul = req.usd_krw if is_us else 1.0
        val = qty * float(cur) * mul
        if val > 0:
            enriched.append({'ticker': tkr, 'val': val, 'sector': sec, 'avg_price': avg})
            total += val
            sector_map[sec] = sector_map.get(sec, 0) + val

    if total <= 0:
        raise HTTPException(400, "평가액이 0입니다")

    # ─── 1. 분산도 (Diversification Score) ───
    # 종목 수: 1종 0점, 5종 60점, 10종 80점, 20종+ 100점 (대수적)
    n = len(enriched)
    if n <= 1:    n_score = 0
    elif n <= 3:  n_score = 25 + (n - 1) * 15
    elif n <= 10: n_score = 55 + (n - 3) * 5
    elif n <= 20: n_score = 90 + (n - 10) * 1
    else:         n_score = 100

    # Herfindahl 지수: 종목 비중 제곱의 합 (0~1, 낮을수록 분산)
    hhi = sum((e['val'] / total) ** 2 for e in enriched)
    # hhi=1 (1종 집중) → 0점, hhi=0.05 (20종 균등) → 100점
    hhi_score = max(0, min(100, (1 - hhi) / (1 - 0.05) * 100))

    diversification = round(n_score * 0.5 + hhi_score * 0.5)

    # ─── 2. 섹터 집중도 (낮을수록 좋음) ───
    max_sector_pct = max((v / total * 100 for v in sector_map.values()), default=100)
    # 단일 섹터 80%+ → 0점, 40% → 50점, 20% → 100점
    if max_sector_pct >= 80:    sector_score = 0
    elif max_sector_pct >= 60:  sector_score = (80 - max_sector_pct) / 20 * 25
    elif max_sector_pct >= 40:  sector_score = 25 + (60 - max_sector_pct) / 20 * 25
    elif max_sector_pct >= 20:  sector_score = 50 + (40 - max_sector_pct) / 20 * 50
    else:                       sector_score = 100
    sector_score = round(sector_score)

    # ─── 3. 변동성 & 4. MDD ───
    # 종목별 metrics 병렬 계산 (이미 있는 _calc_metrics 재사용)
    metrics_map = {}
    def _fetch_m(e):
        try:
            return e['ticker'], _calc_metrics(e['ticker'], e['avg_price'])
        except Exception:
            return e['ticker'], None
    with _cf.ThreadPoolExecutor(max_workers=min(len(enriched), 20)) as ex:
        futs = [ex.submit(_fetch_m, e) for e in enriched]
        try:
            for fut in _as_completed_safe(futs, timeout=30):
                try:
                    t, m = fut.result(timeout=0)
                    if m: metrics_map[t] = m
                except Exception:
                    pass
        except Exception:
            # as_completed 자체 타임아웃 등 외부 API 지연/단절 — 부분 결과로 진행(셧다운 금지)
            pass

    # 변동성: 평균 MDD ~ -1로 normalize (값이 클수록 변동 큼)
    valid_mdds = [m['mdd'] for m in metrics_map.values() if m.get('mdd') is not None]
    avg_mdd = sum(valid_mdds) / len(valid_mdds) if valid_mdds else 0
    # mdd 0% → 100점, 50%+ → 0점
    mdd_score = round(max(0, min(100, 100 - avg_mdd * 2)))

    # 손실 회복력: 평균 샤프 (1 이상 100점, 0 → 50점, -1 이하 0점)
    valid_sharpes = [m['sharpe'] for m in metrics_map.values() if m.get('sharpe') is not None]
    avg_sharpe = sum(valid_sharpes) / len(valid_sharpes) if valid_sharpes else 0
    sharpe_score = round(max(0, min(100, (avg_sharpe + 1) / 2 * 100)))

    # ─── 종합 점수 (가중) ───
    # 외부 지표(MDD·샤프)가 전부 실패하면(외부 금융 API 단절) 셧다운하지 않고,
    # 결정론 지표(분산·섹터 집중)만으로 점수를 추정한다 (명세 2 — 로컬 fallback).
    metrics_ok = bool(valid_mdds or valid_sharpes)
    sub_scores = {
        '분산도':      diversification,
        '섹터 집중도': sector_score,
    }
    if metrics_ok:
        sub_scores['변동성 관리']  = mdd_score
        sub_scores['위험조정 수익'] = sharpe_score
        overall = round(
            diversification * 0.30
          + sector_score    * 0.25
          + mdd_score       * 0.25
          + sharpe_score    * 0.20
        )
    else:
        # 섹터 쏠림·분산 패널티 중심 추정 (시장 지표 대체)
        overall = round(diversification * 0.5 + sector_score * 0.5)

    # 등급 (S/A/B/C/D)
    grade = ('S', '#16A34A') if overall >= 85 \
       else ('A', '#22C55E') if overall >= 70 \
       else ('B', '#F59E0B') if overall >= 55 \
       else ('C', '#F97316') if overall >= 40 \
       else ('D', '#DC2626')

    # 코멘트 (가장 낮은 점수 항목 기준)
    weakest = min(sub_scores.items(), key=lambda x: x[1])
    comment = {
        '분산도':       f"{n}종목 보유 — 더 다양화하면 위험이 줄어듭니다",
        '섹터 집중도':  f"단일 섹터 비중 {max_sector_pct:.0f}% — 분산 권장",
        '변동성 관리':  f"평균 MDD -{avg_mdd:.1f}% — 변동성 큰 종목 비중 조정 검토",
        '위험조정 수익': f"평균 샤프 {avg_sharpe:.2f} — 위험 대비 수익률 개선 필요",
    }[weakest[0]] if weakest[1] < 60 else "전반적으로 균형 잡힌 포트폴리오입니다"

    return {
        'overall':       overall,
        'grade':         grade[0],
        'grade_color':   grade[1],
        'sub_scores':    sub_scores,
        'estimated':     not metrics_ok,   # True면 외부 시장지표 일시 불가 → 분산·집중 기반 추정
        'estimate_note': (None if metrics_ok else
                          "외부 시장지표(MDD·샤프) 일시 조회 불가 — 분산·섹터 집중도 기반 추정치"),
        'stats': {
            'holdings_count':  n,
            'max_sector_pct':  round(max_sector_pct, 1),
            'avg_mdd':         (round(avg_mdd, 2) if metrics_ok else None),
            'avg_sharpe':      (round(avg_sharpe, 2) if metrics_ok else None),
            'hhi':             round(hhi, 4),
        },
        'weakest':       weakest[0],
        'comment':       comment,
    }


# ─── 룰 기반 리밸런싱 경고 (B3) ────────────────────────────────────────
# AI 호출 없이 룰만으로 위험·집중·이탈을 자동 감지.

class AlertsReq(BaseModel):
    holdings:        list = []
    prices:          dict = {}
    usd_krw:         float = 1380.0
    target_max_ticker_pct: float = 30.0   # 단일 종목 최대 %
    target_max_sector_pct: float = 50.0   # 단일 섹터 최대 %
    target_max_loss_pct:   float = -20.0  # 단일 종목 손실 임계 (예: -20%)


# 손실 경고 등급 임계값 — 단위는 **%p**(포트폴리오 전체 대비 손실 기여).
# 1.0%p = 전체 자산의 1% 를 이 종목 하나가 깎아먹었다는 뜻이다.
# 손실률이 아니라 영향도로 등급을 매기는 이유는 아래 2-3) 주석에 있다.
LOSS_IMPACT_CRITICAL = 1.0
LOSS_IMPACT_HIGH     = 0.3


def _compute_rebalance_alerts(holdings: list, prices: dict, usd_krw: float,
                              max_ticker: float, max_sector: float, max_loss: float) -> list:
    """룰 기반 경고 리스트 반환. AI 호출 없음."""
    alerts = []
    if not holdings:
        return alerts

    # 1) 가치 계산
    enriched = []
    total = 0.0
    sector_map = {}
    for h in holdings:
        tkr = h.get('ticker', '')
        qty = float(h.get('quantity') or 0)
        avg = float(h.get('avg_price') or 0)
        sec = h.get('sector') or '기타'
        if qty <= 0:
            continue
        is_us = not is_kr(tkr)
        cur = (prices or {}).get(tkr, {}).get('current_price') or avg
        mul = usd_krw if is_us else 1.0
        val = qty * float(cur) * mul
        cost = qty * avg * mul
        pnl_pct = ((float(cur) - avg) / avg * 100) if avg > 0 else 0
        enriched.append({
            'ticker': tkr, 'name': h.get('name') or tkr, 'sector': sec,
            'val': val, 'cost': cost, 'pnl_pct': pnl_pct,
            'avg_price': avg, 'current_price': float(cur),
        })
        total += val
        sector_map[sec] = sector_map.get(sec, 0) + val

    if total <= 0:
        return alerts

    # 2-1) 단일 종목 과집중
    for e in enriched:
        pct = e['val'] / total * 100
        if pct > max_ticker:
            severity = 'critical' if pct > max_ticker * 1.5 else 'high'
            alerts.append({
                'rule':     'ticker_concentration',
                'severity': severity,
                'title':    f"{e['name']} 비중 {pct:.1f}% — 과집중",
                'detail':   f"단일 종목 권장 한도 {max_ticker:.0f}%를 초과합니다. "
                           f"일부 정리 또는 다른 종목 확대를 검토하세요.",
                'ticker':   e['ticker'],
                'value':    round(pct, 1),
                'threshold': max_ticker,
            })

    # 2-2) 단일 섹터 과집중
    for sec, v in sector_map.items():
        pct = v / total * 100
        if pct > max_sector:
            severity = 'critical' if pct > max_sector * 1.4 else 'high'
            alerts.append({
                'rule':     'sector_concentration',
                'severity': severity,
                'title':    f"섹터 「{sec}」 {pct:.1f}% — 분산 필요",
                'detail':   f"단일 섹터 권장 한도 {max_sector:.0f}%를 초과합니다. "
                           f"다른 섹터로 분산 투자를 권장합니다.",
                'sector':   sec,
                'value':    round(pct, 1),
                'threshold': max_sector,
            })

    # 2-3) 큰 손실 종목 (-X% 이하)
    #
    # 2026-10-27: 예전에는 **손실률만** 보고 등급을 매겼다. 그래서 비중 0.1% 종목의
    # -64% 가 비중 24% 종목의 -20% 와 같은 critical 이 됐다(외부 검증 2곳이 공통 지적).
    # 포트폴리오에 주는 타격이 700배 차이인데 같은 등급이면, 등급이 정보를 잃는다.
    #
    # 영향도(%p) = 비중% × 손실률% / 100 — "이 종목 때문에 전체가 몇 %p 깎였나".
    # 다만 **목록에서 빼지는 않는다.** 비중이 작아도 -69% 는 판단이 틀렸다는 신호이고,
    # 숨기면 같은 실수를 반복한다. 등급만 낮추고 영향도를 함께 적는다.
    for e in enriched:
        if e['pnl_pct'] <= max_loss:
            pct    = e['val'] / total * 100
            impact = pct * abs(e['pnl_pct']) / 100
            if impact >= LOSS_IMPACT_CRITICAL:
                severity = 'critical'
            elif impact >= LOSS_IMPACT_HIGH:
                severity = 'high'
            else:
                severity = 'low' if impact < LOSS_IMPACT_HIGH / 3 else 'med'
            alerts.append({
                'rule':     'large_loss',
                'severity': severity,
                'title':    f"{e['name']} {e['pnl_pct']:.1f}% — 큰 손실",
                # 손실률과 영향도를 **나눠서** 보여준다. 둘은 다른 이야기다.
                # 그리고 행동을 지시하지 않는다 — 손실이 크다는 것과 그 기업의
                # 투자 가치가 낮다는 것은 서로 다른 사실이다(2026-10-27 외부 검증).
                'detail':   (f"평균단가 대비 {abs(e['pnl_pct']):.1f}% 손실 · "
                             f"비중 {pct:.1f}% · 포트폴리오 영향도 {impact:.2f}%p. "
                             f"손실률이 크다는 것과 그 기업의 투자 가치가 낮다는 것은 "
                             f"다른 문제입니다 — 영향도와 함께 보세요."),
                'ticker':   e['ticker'],
                'value':    round(e['pnl_pct'], 1),
                'weight_pct': round(pct, 1),
                'impact_pp':  round(impact, 2),
                'threshold': max_loss,
            })

    # 2-4) 중복 익스포저 — 동일 섹터 ETF + 개별 종목 모두 보유
    sector_etfs = {
        'AI & 빅테크': ['QQQ', 'QQQM', 'XLK'],
        'AI':         ['QQQ', 'QQQM', 'XLK', 'SOXX', 'SMH'],
        '반도체':      ['SOXX', 'SMH'],
        '헬스케어':    ['XLV'],
        '금융':       ['XLF'],
        '에너지':     ['XLE'],
        '소비재':     ['XLY', 'XLP'],
    }
    by_sector = {}
    for e in enriched:
        by_sector.setdefault(e['sector'], []).append(e)
    for sec, lst in by_sector.items():
        if sec not in sector_etfs: continue
        etfs_in = [e['ticker'] for e in lst if e['ticker'] in sector_etfs[sec]]
        non_etf_holds = [e for e in lst if e['ticker'] not in sector_etfs[sec]]
        if etfs_in and len(non_etf_holds) >= 2:
            overlaps = sorted(
                [{'ticker': e['ticker'], 'name': e['name'],
                  'value': round(e['val'] / total * 100, 1)} for e in non_etf_holds],
                key=lambda x: -x['value'])
            alerts.append({
                'rule':     'overlap_exposure',
                'severity': 'med',
                'title':    f"섹터 「{sec}」 중복 노출",
                'detail':   f"{', '.join(etfs_in)} ETF 와 개별 종목 {len(non_etf_holds)}개 동시 보유. "
                           f"이미 ETF에 포함된 종목이라면 비중 중복 가능 — 점검 권장.",
                'sector':   sec,
                'etfs':     etfs_in,
                'overlaps': overlaps,   # [{ticker,name,value(비중%)}] — 프론트 표시용
            })

    # 2-5) 종목 수 1-2개만 보유 (극단적 미분산)
    if len(enriched) <= 2:
        alerts.append({
            'rule':     'too_few_holdings',
            'severity': 'high',
            'title':    f"보유 종목 {len(enriched)}개 — 극단적 미분산",
            'detail':   "분산 효과를 위해 최소 5종목 이상 보유를 권장합니다.",
            'value':    len(enriched),
            'threshold': 5,
        })

    # 2-6) 저점발굴(고위험 '위성') 자산 5% 한도 초과 (로드맵 #6)
    sat = _check_satellite_ceiling(
        [{'ticker': e['ticker'], 'value_krw': e['val']} for e in enriched])
    if sat['over']:
        pct = sat['ratio'] * 100
        cap = sat['threshold'] * 100
        alerts.append({
            'rule':     'satellite_ceiling',
            'severity': 'high',
            'title':    f"고위험 위성(저점발굴) 비중 {pct:.1f}% — {cap:.0f}% 한도 초과",
            'detail':   f"적자 단계 AI·바이오 혁신주(저점발굴)는 변동성이 매우 커 전체 자산의 "
                       f"{cap:.0f}% 이내 소액 분산이 원칙입니다. 현재 "
                       f"{', '.join(sat['satellite_tickers'])} 합산 {pct:.1f}% — 비중 축소를 검토하세요.",
            'value':    round(pct, 1),
            'threshold': round(cap),
            'tickers':  sat['satellite_tickers'],
        })

    # severity 정렬
    sev_order = {'critical': 0, 'high': 1, 'med': 2, 'low': 3}
    alerts.sort(key=lambda a: (sev_order.get(a['severity'], 9),
                                -(a.get('value') or 0)))
    return alerts


@app.post("/api/portfolio/alerts")
def portfolio_alerts(req: AlertsReq, cu: dict = Depends(require_approved)):
    """현재 보유 구성을 룰 엔진으로 검사. AI 호출 없음."""
    alerts = _compute_rebalance_alerts(
        req.holdings, req.prices, req.usd_krw,
        req.target_max_ticker_pct, req.target_max_sector_pct, req.target_max_loss_pct
    )
    summary = {
        'total':     len(alerts),
        'critical':  sum(1 for a in alerts if a['severity'] == 'critical'),
        'high':      sum(1 for a in alerts if a['severity'] == 'high'),
        'med':       sum(1 for a in alerts if a['severity'] == 'med'),
    }
    return {'alerts': alerts, 'summary': summary,
            'thresholds': {
                'ticker_max': req.target_max_ticker_pct,
                'sector_max': req.target_max_sector_pct,
                'loss_max':   req.target_max_loss_pct,
            }}


# ─── 종목별 P/L 일별 스냅샷 (E안-A2) ──────────────────────────────────
class PnLSnapshotReq(BaseModel):
    portfolios: dict = {}
    prices:     dict = {}
    usd_krw:    float = 1380.0

def _capture_pnl_snapshot(user_id: str, portfolios: dict, prices: dict, usd_krw: float = 1380.0):
    """종목별 P/L을 일별로 저장. 같은 날 INSERT OR REPLACE."""
    if not portfolios: return
    today = _kst_today_str()
    rows = []
    for acc, items in portfolios.items():
        for h in items or []:
            tkr = h.get('ticker', '')
            if not tkr: continue
            qty = float(h.get('quantity') or 0)
            avg = float(h.get('avg_price') or 0)
            cur_raw = (prices or {}).get(tkr, {}).get('current_price') or avg
            cur = float(cur_raw)
            is_us = not is_kr(tkr)
            mul = usd_krw if is_us else 1.0
            value = qty * cur * mul
            cost  = qty * avg * mul
            pnl   = value - cost
            pnl_pct = ((cur - avg) / avg * 100) if avg > 0 else 0
            rows.append((user_id, today, tkr, qty, avg, cur,
                         round(value), round(pnl), round(pnl_pct, 4), time()))
    if not rows: return
    try:
        with _db() as conn:
            conn.executemany(
                "INSERT OR REPLACE INTO holding_pnl_snapshots "
                "(user_id, snapshot_date, ticker, quantity, avg_price, current_price, "
                " value_krw, pnl_krw, pnl_pct, created_at) VALUES (?,?,?,?,?,?,?,?,?,?)",
                rows
            )
    except Exception:
        pass

@app.post("/api/snapshots/pnl/capture")
def capture_pnl_snapshot(req: PnLSnapshotReq, cu: dict = Depends(require_approved)):
    _capture_pnl_snapshot(cu['user_id'], req.portfolios, req.prices, req.usd_krw)
    return {'ok': True}

@app.get("/api/snapshots/pnl/{ticker}")
def get_pnl_history(ticker: str, days: int = 365, cu: dict = Depends(require_approved)):
    """특정 종목의 P/L 추이 (일별)."""
    days = max(1, min(days, 3650))
    from datetime import timedelta as _td, timezone as _tz
    kst = _tz(_td(hours=9))
    since = (datetime.now(kst) - _td(days=days)).strftime('%Y-%m-%d')
    with _db() as conn:
        rows = conn.execute(
            "SELECT snapshot_date, quantity, avg_price, current_price, "
            "value_krw, pnl_krw, pnl_pct "
            "FROM holding_pnl_snapshots WHERE user_id=? AND ticker=? AND snapshot_date >= ? "
            "ORDER BY snapshot_date",
            (cu['user_id'], ticker.upper(), since)
        ).fetchall()
    return {'ticker': ticker.upper(), 'history': [dict(r) for r in rows]}

# ─── 관심종목 그룹 (C안-C1) ───────────────────────────────────────────
class WatchlistGroupReq(BaseModel):
    ticker:     str
    group_name: str = '기본'

@app.put("/api/watchlist/{ticker}/group")
def update_watchlist_group(ticker: str, req: WatchlistGroupReq,
                            cu: dict = Depends(require_approved)):
    """관심종목의 그룹 이름 변경."""
    group = (req.group_name or '기본').strip()[:30]
    with _db() as conn:
        cur = conn.execute(
            "UPDATE watchlist SET group_name=? WHERE user_id=? AND ticker=?",
            (group, cu['user_id'], ticker.upper())
        )
    if cur.rowcount == 0:
        raise HTTPException(404, "관심 종목이 없습니다")
    return {'ok': True}

@app.get("/api/watchlist/groups")
def list_watchlist_groups(cu: dict = Depends(require_approved)):
    """사용자의 관심종목 그룹 목록 + 각 그룹당 종목 수."""
    with _db() as conn:
        rows = conn.execute(
            "SELECT group_name, COUNT(*) AS cnt FROM watchlist "
            "WHERE user_id=? GROUP BY group_name ORDER BY group_name",
            (cu['user_id'],)
        ).fetchall()
    return {'groups': [{'name': r['group_name'], 'count': r['cnt']} for r in rows]}

# ─── 종목 간 상관관계 매트릭스 (B안-B2) ──────────────────────────────
class CorrelationReq(BaseModel):
    holdings: list = []
    period:   str = '1y'   # '3mo' | '6mo' | '1y' | '2y'

@app.post("/api/portfolio/correlation")
def portfolio_correlation(req: CorrelationReq, cu: dict = Depends(require_approved)):
    """보유 종목 간 1년 일별 종가 기준 Pearson 상관계수 매트릭스."""
    import numpy as _np
    if not req.holdings:
        raise HTTPException(400, "보유 종목이 없습니다")
    period = req.period if req.period in ('3mo','6mo','1y','2y') else '1y'

    # 종목별 일별 종가 fetch (병렬)
    def _fetch(h):
        tkr = h.get('ticker', '')
        if not tkr: return None
        if is_kr(tkr):
            code = re.sub(r'^A', '', tkr)
            for sfx in ('.KS', '.KQ'):
                try:
                    res = _yf_chart(f"{code}{sfx}", period, '1d')
                    if res:
                        q0 = (res.get('indicators', {}).get('quote', [{}]) or [{}])[0]
                        ts = res.get('timestamp', [])
                        closes = q0.get('close') or []
                        pts = {t: c for t, c in zip(ts, closes) if c is not None}
                        if len(pts) >= 20: return (tkr, pts)
                except Exception: pass
            return None
        try:
            res = _yf_chart(tkr.upper(), period, '1d')
            if res:
                q0 = (res.get('indicators', {}).get('quote', [{}]) or [{}])[0]
                ts = res.get('timestamp', [])
                closes = q0.get('close') or []
                pts = {t: c for t, c in zip(ts, closes) if c is not None}
                if len(pts) >= 20: return (tkr, pts)
        except Exception: pass
        return None

    series = {}
    with _cf.ThreadPoolExecutor(max_workers=min(len(req.holdings), 20)) as ex:
        futs = [ex.submit(_fetch, h) for h in req.holdings]
        for fut in _as_completed_safe(futs, timeout=30):
            try:
                r = fut.result(timeout=0)
                if r: series[r[0]] = r[1]
            except Exception: pass

    if len(series) < 2:
        raise HTTPException(404, "상관관계 계산을 위해 가격 데이터가 부족합니다 (2종목 이상 필요)")

    # KR/US 혼합 시 공통 timestamp가 거의 0이므로, 합집합 + forward-fill 사용
    all_ts = sorted(set().union(*[set(s.keys()) for s in series.values()]))
    if len(all_ts) < 20:
        raise HTTPException(404, f"거래일이 부족합니다 ({len(all_ts)}일)")

    tickers = list(series.keys())
    # 각 종목 forward-fill 가격 시계열 (없는 날짜는 직전 가격 유지)
    ffilled = {}
    for t in tickers:
        d = series[t]
        out, last = [], None
        for ts in all_ts:
            if ts in d:
                last = d[ts]
            out.append(last)
        ffilled[t] = out

    # 모든 종목이 첫 가격을 갖기 시작한 시점부터 사용 (앞쪽 None 제거)
    first_valid = max(
        next((i for i, v in enumerate(ffilled[t]) if v is not None), len(all_ts))
        for t in tickers
    )
    if len(all_ts) - first_valid < 20:
        raise HTTPException(404, f"공통 거래일이 부족합니다 ({len(all_ts) - first_valid}일)")

    # 각 종목 일별 수익률 (first_valid 이후만)
    returns = {}
    for t in tickers:
        prices = ffilled[t][first_valid:]
        rets = []
        for i in range(1, len(prices)):
            if prices[i-1] and prices[i-1] > 0:
                rets.append((prices[i] - prices[i-1]) / prices[i-1])
            else:
                rets.append(0)
        returns[t] = rets
    common_ts = all_ts[first_valid:]

    # numpy 상관계수
    matrix = _np.corrcoef([returns[t] for t in tickers])
    corr_rows = []
    for i, ta in enumerate(tickers):
        row = []
        for j, tb in enumerate(tickers):
            v = float(matrix[i][j])
            if _np.isnan(v): v = 0
            row.append(round(v, 3))
        corr_rows.append({'ticker': ta, 'values': row})

    # 평균 상관계수 (자기 자신 1.0 제외)
    n = len(tickers)
    off_diag_sum = sum(matrix[i][j] for i in range(n) for j in range(n) if i != j)
    avg_corr = off_diag_sum / (n * (n - 1)) if n > 1 else 0

    return {
        'tickers':    tickers,
        'matrix':     corr_rows,
        'data_points': len(common_ts),
        'period':     period,
        'avg_correlation': round(float(avg_corr), 3),
        'interpretation':
            '높은 분산 효과' if avg_corr < 0.3 else
            '보통 분산' if avg_corr < 0.6 else
            '낮은 분산 (대부분 같이 움직임)',
    }

# ─── 실적 캘린더 (B안-B4) ────────────────────────────────────────────
# 참고 유니버스 — S&P500 상위 ~50 + Nasdaq100 상위 ~50 (시총 상위 근사, 중복 제거)
# 실적 캘린더 유니버스 — 시총 상위: 나스닥 30 + S&P500 30 + KOSPI 30 (2026 기준 큐레이션)
_NASDAQ_TOP30 = [
    'AAPL','MSFT','NVDA','AMZN','GOOGL','META','AVGO','TSLA','COST','NFLX',
    'ADBE','AMD','PEP','CSCO','TMUS','INTC','QCOM','INTU','TXN','AMGN',
    'ISRG','AMAT','BKNG','HON','VRTX','ADP','MU','LRCX','REGN','PANW',
]
_SP500_TOP30 = [
    'AAPL','MSFT','NVDA','AMZN','GOOGL','META','BRK-B','LLY','AVGO','TSLA',
    'JPM','WMT','V','UNH','XOM','MA','JNJ','PG','HD','COST',
    'ORCL','ABBV','MRK','CVX','AMD','KO','PEP','BAC','NFLX','ADBE',
]
_KOSPI_TOP30 = [
    '005930','000660','373220','207940','005380','000270','068270','105560',
    '035420','012330','028260','005490','055550','035720','051910','006400',
    '086790','000810','015760','033780','096770','003670','017670','316140',
    '011200','259960','010130','009150','011070','032830',
]
# 캘린더 과밀 완화 — 각 지수 상위 20만 반영 (아이콘 너무 작아지는 문제)
_EARNINGS_REF_TICKERS = sorted(set(_NASDAQ_TOP30[:20] + _SP500_TOP30[:20] + _KOSPI_TOP30[:20]))
# KOSPI 상위 20 코드 → 한글명 (캘린더 툴팁용 — 사용자 보유 외 유니버스 종목명)
_KOSPI_NAMES = {
    '005930': '삼성전자', '000660': 'SK하이닉스', '373220': 'LG에너지솔루션',
    '207940': '삼성바이오로직스', '005380': '현대차', '000270': '기아',
    '068270': '셀트리온', '105560': 'KB금융', '035420': 'NAVER', '012330': '현대모비스',
    '028260': '삼성물산', '005490': 'POSCO홀딩스', '055550': '신한지주', '035720': '카카오',
    '051910': 'LG화학', '006400': '삼성SDI', '086790': '하나금융지주', '000810': '삼성화재',
    '015760': '한국전력', '033780': 'KT&G',
}
_earnings_cache: Dict[str, tuple] = {}   # ticker -> (fetched_ts, [events])
_EARNINGS_TTL = 43200  # 12h — 실적일은 자주 안 바뀜

class EarningsReq(BaseModel):
    tickers: list = []
    days_ahead: int = 90


def _fetch_earnings_all(tkr: str) -> list:
    """티커 1개의 실적 발표일 전부. **조회 창으로 거르지 않는다.**

    캐시 키는 티커 하나뿐인데 예전에는 창(win_lo~cutoff)으로 거른 결과를 담았다.
    같은 종목을 다른 창으로 물으면 앞서 캐시된(좁은) 결과가 그대로 나온다.
    창 필터는 호출부가 한다 — 그래야 엔드포인트와 cron 이 같은 캐시를 나눠 쓸 수 있다.
    """
    import yfinance as yf
    tkr = str(tkr).upper()
    kr_flag = is_kr(tkr)
    nowt = time()
    c = _earnings_cache.get(tkr)
    if c and nowt - c[0] < _EARNINGS_TTL:
        return c[1]
    out = []
    try:
        ed = None
        if kr_flag:
            # KR: .KS(KOSPI) → .KQ(KOSDAQ) 순으로 시도 (있는 종목만)
            code = tkr.lstrip('A')
            for _sfx in ('.KS', '.KQ'):
                try:
                    _cand = yf.Ticker(code + _sfx).earnings_dates
                    if _cand is not None and not _cand.empty:
                        ed = _cand; break
                except Exception:
                    continue
        else:
            ed = yf.Ticker(tkr).earnings_dates   # DataFrame, index=date
        if ed is not None and not ed.empty:
            for ts_idx in ed.index:
                try:
                    ts = ts_idx.to_pydatetime().replace(tzinfo=None)
                except Exception:
                    continue
                row = ed.loc[ts_idx]
                nm = _KOSPI_NAMES.get(tkr.lstrip('A')) if kr_flag else tkr
                out.append({
                    'ticker': tkr,
                    'name':   nm,            # KR은 한글명(유니버스), US는 티커
                    'date':   ts.strftime('%Y-%m-%d'),
                    'eps_estimate': float(row.get('EPS Estimate')) if row.get('EPS Estimate') == row.get('EPS Estimate') else None,
                    'eps_actual':   float(row.get('Reported EPS')) if row.get('Reported EPS') == row.get('Reported EPS') else None,
                })
    except Exception:
        pass
    _earnings_cache[tkr] = (nowt, out)
    _trim_ts_dict(_earnings_cache, 1000)
    return out

@app.post("/api/earnings/calendar")
def earnings_calendar(req: EarningsReq, cu: dict = Depends(require_approved)):
    """**보유·관심 종목**의 실적 발표일 조회.

    2026-10-30 까지는 참고 유니버스(S&P500·Nasdaq100 상위)를 늘 섞었는데,
    내 종목이 남의 일정에 묻혔다. 캘린더는 '내가 챙길 날짜'를 보는 곳이다.
    보유·관심이 하나도 없을 때만 참고 유니버스를 쓴다(빈 화면 방지)."""
    import yfinance as yf
    from datetime import timedelta as _td
    days_ahead = max(1, min(req.days_ahead, 365))
    cutoff = datetime.now() + _td(days=days_ahead)

    now = datetime.now()
    win_lo = now - _td(days=45)   # 이번 달 '과거' 발표일도 표시 (예: 지난주 NVDA 발표)

    def _fetch(tkr):
        # 창 필터는 여기서 — 캐시(_fetch_earnings_all)는 티커 단위로 전부 들고 있다.
        return [e for e in _fetch_earnings_all(tkr)
                if win_lo <= datetime.strptime(e['date'], '%Y-%m-%d') <= cutoff]

    # 2026-10-30 오너 요청: **보유·관심 종목만** 보여준다.
    # 참고 유니버스(S&P500·Nasdaq100 상위 ~100종)를 섞으니 내 종목이 남의 일정에
    # 묻혔다. 캘린더는 "내가 챙길 날짜"를 보는 곳이지 시장 전체 일정표가 아니다.
    #
    # 다만 보유·관심이 **하나도 없는** 사용자(가입 직후)에게 빈 화면을 주지 않기
    # 위해, 그때만 참고 유니버스를 쓴다. 볼 것이 생기면 자동으로 사라진다.
    held = {str(t).upper() for t in req.tickers}
    all_tickers = sorted(held) if held else sorted(set(_EARNINGS_REF_TICKERS))

    events = []
    # with 블록 금지(느린 스레드 대기 → 먹통) → 수동 executor + 비대기 shutdown.
    ex = _cf.ThreadPoolExecutor(max_workers=min(len(all_tickers), 24))
    try:
        futs = [ex.submit(_fetch, t) for t in all_tickers]
        for fut in _as_completed_safe(futs, timeout=22):
            try:
                r = fut.result(timeout=0)
                if r: events.extend(r)
            except Exception: pass
    except Exception:
        pass  # TimeoutError 등 — 모인 결과만 (캐시 워밍 후 다음 호출은 빠름)
    finally:
        ex.shutdown(wait=False, cancel_futures=True)
    for e in events:
        e['held'] = e['ticker'] in held
    events.sort(key=lambda x: x['date'])
    # 무엇을 기준으로 모았는지 함께 보낸다(화면이 기준을 따로 적지 않도록).
    return {'events': events, 'tickers_checked': len(all_tickers),
            'scope': 'held' if held else 'reference'}

# ─── 배당금 이력 & 캘린더 ─────────────────────────────────────────
# '지난 N개월 수령'의 N. 요청의 months_back(이력 길이)과 **섞이면 안 된다** —
# 2026-10-30 에 섞여서 4년치가 '지난 12개월'로 표시됐다.
TTM_WINDOW_DAYS = 365


class DividendsReq(BaseModel):
    holdings: list = []          # [{ticker, quantity, name, account}]
    months_back: int = 12
    usd_krw:    float = 1380.0

_dividends_cache: dict = {}      # cache_key -> (epoch, data)
_DIVIDENDS_TTL = 12 * 3600       # 12h — 배당은 자주 안 바뀜

def _fetch_dividends_single(tkr: str, months_back: int):
    cache_key = f"{tkr}:{months_back}"
    now = time()
    if cache_key in _dividends_cache:
        ts, data = _dividends_cache[cache_key]
        if now - ts < _DIVIDENDS_TTL:
            return data
    try:
        import yfinance as yf
        from datetime import timedelta as _td
        kr_flag = is_kr(tkr)
        t = None
        if kr_flag:
            code = re.sub(r'^A', '', tkr)
            for sfx in ('.KS', '.KQ'):
                try:
                    cand = yf.Ticker(f"{code}{sfx}")
                    d = cand.dividends
                    if d is not None and len(d) > 0:
                        t = cand
                        break
                except Exception: continue
            if t is None:
                t = yf.Ticker(f"{code}.KS")
        else:
            t = yf.Ticker(tkr.upper())

        divs = None
        try: divs = t.dividends
        except Exception: divs = None

        info = {}
        try: info = t.info or {}
        except Exception: info = {}

        past = []
        if divs is not None and len(divs) > 0:
            cutoff = datetime.now() - _td(days=months_back * 31)
            for ts_idx, amount in divs.items():
                try:
                    dt = ts_idx.to_pydatetime().replace(tzinfo=None)
                except Exception: continue
                if dt >= cutoff:
                    past.append({
                        'date': dt.strftime('%Y-%m-%d'),
                        'per_share': float(amount),
                    })
            past.sort(key=lambda x: x['date'])

        # 연간 예상 배당률 — info → 없으면 최근 12개월 합으로 추정
        annual_rate = float(info.get('dividendRate') or 0)
        if not annual_rate and past:
            ytd_cutoff = (datetime.now() - _td(days=365)).strftime('%Y-%m-%d')
            annual_rate = sum(p['per_share'] for p in past if p['date'] >= ytd_cutoff)

        # dividendYield 정규화 (yfinance는 fraction or percentage 혼재)
        dy_raw = float(info.get('dividendYield') or 0)
        div_yield = dy_raw if dy_raw > 1 else dy_raw * 100

        ex_date = None
        try:
            cal = t.calendar
            if isinstance(cal, dict):
                ex = cal.get('Ex-Dividend Date')
                if ex: ex_date = str(ex)[:10]
        except Exception: pass

        data = {
            'ticker': tkr, 'past': past,
            'annual_rate_per_share': round(annual_rate, 4),
            'dividend_yield_pct':    round(div_yield, 2),
            'ex_date': ex_date,
            'is_kr':   kr_flag,
        }
        _dividends_cache[cache_key] = (now, data)
        _trim_ts_dict(_dividends_cache, 1000)
        return data
    except Exception:
        return None


def _upcoming_dividend(d: dict, annual_est: float, today: str):
    """'예정' 배당 한 건. 오늘 이후 배당락일만 예정이다.

    yfinance calendar 의 'Ex-Dividend Date' 는 **다음이 아니라 가장 최근** 배당락일인
    경우가 많다(2026-09-16 실측: 삼성전자 06-29·AAPL 08-10 · O 만 09-30). 거르지 않으면
    지난 날짜가 '예정' 목록에 뜨고, 분기 막대에서 이미 받은 배당과 같은 분기에
    '예상'으로 한 번 더 더해진다.
    1회 금액은 최근 1년 실제 지급 횟수로 나눈다 — 연 1회 배당 종목을 4로 나누면 1/4 로 보인다.
    """
    ex = d.get('ex_date')
    if not ex or ex < today:
        return None
    from datetime import timedelta as _td
    year_ago = (datetime.strptime(today, '%Y-%m-%d') - _td(days=365)).strftime('%Y-%m-%d')
    n = sum(1 for p in d.get('past') or [] if p['date'] >= year_ago)
    per_payment = annual_est / (n or 4) if annual_est else 0
    return {'ex_date': ex, 'est_total_krw': round(per_payment, 0)}


@app.post("/api/portfolio/dividends")
def portfolio_dividends(req: DividendsReq, cu: dict = Depends(require_approved)):
    """보유 종목 배당 이력 + 연간 예상 배당 + 다가오는 ex-date."""
    if not req.holdings:
        return {'events': [], 'upcoming': [], 'annual_estimate_krw': 0,
                'ttm_received_krw': 0, 'by_ticker': {}, 'tickers_checked': 0}

    by_ticker, events, upcoming = {}, [], []
    annual_total = 0.0
    ttm_total    = 0.0

    valid = [h for h in req.holdings if h.get('ticker') and float(h.get('quantity') or 0) > 0]
    if not valid:
        return {'events': [], 'upcoming': [], 'annual_estimate_krw': 0,
                'ttm_received_krw': 0, 'by_ticker': {}, 'tickers_checked': 0}

    # '지난 12개월'은 **12개월이어야 한다.** 요청한 이력 기간(months_back)과는
    # 별개다 — 이력은 차트용으로 길게 받고, 합계는 1년으로 자른다.
    #
    # 2026-10-30 재발방지: 기간을 **응답에 실어 보낸다**(ttm_window_days).
    # 이 사고의 본질은 "요청 파라미터가 계산 기간을 바꾸는데 결과 필드 이름은
    # 고정(ttm)"이었다. 화면이 기간을 **따로 적으면** 반드시 어긋난다 —
    # 실제로 설명문에는 '최근 24개월'이라 적혀 있었고 계산은 48개월이었다.
    # 숫자를 주는 쪽이 그 숫자의 기간도 같이 말해야 한다.
    from datetime import timedelta as _td_ttm
    _ttm_cutoff = (datetime.now() - _td_ttm(days=TTM_WINDOW_DAYS)).strftime('%Y-%m-%d')

    with _cf.ThreadPoolExecutor(max_workers=min(len(valid), 15)) as ex:
        futs = {ex.submit(_fetch_dividends_single, h['ticker'], req.months_back): h
                for h in valid}
        for fut in _as_completed_safe(futs, timeout=35):
            h = futs[fut]
            try: d = fut.result(timeout=0)
            except Exception: d = None
            if not d: continue

            tkr = h['ticker']
            qty = float(h.get('quantity') or 0)
            mul = 1.0 if d['is_kr'] else req.usd_krw
            name = h.get('name') or tkr

            annual_est   = d['annual_rate_per_share'] * qty * mul
            # 2026-10-30: 여기가 `sum(... for p in d['past'])` 였다 — **받은 이력을
            # 통째로 합산**하고 있었다. 프런트는 분기 히스토그램을 그리려고
            # months_back=48(4년)을 보내므로, 화면의 '지난 12개월 수령'에는
            # 실제로 **4년치 합계**가 찍혔다(오너 실측: 예상 339만 vs 851만).
            # 변수 이름이 ttm(Trailing Twelve Months)인데 48개월을 담고 있었다 —
            # 이름이 거짓말을 하면 아무도 의심하지 않는다.
            ttm_per_sh   = sum(p['per_share'] for p in d['past']
                               if p['date'] >= _ttm_cutoff)
            ttm_received = ttm_per_sh * qty * mul

            by_ticker[tkr] = {
                'name':                 name,
                'annual_estimate_krw':  round(annual_est, 0),
                'ttm_received_krw':     round(ttm_received, 0),
                'dividend_yield_pct':   d['dividend_yield_pct'],
                'per_share_annual':     d['annual_rate_per_share'],
                'past_count':           len(d['past']),
                'ex_date':              d['ex_date'],
                'is_kr':                d['is_kr'],
            }
            for p in d['past']:
                events.append({
                    'ticker': tkr, 'name': name,
                    'date': p['date'], 'per_share': p['per_share'],
                    'total_krw': round(p['per_share'] * qty * mul, 0),
                })
            up = _upcoming_dividend(d, annual_est, _kst_today_str())
            if up:
                upcoming.append({'ticker': tkr, 'name': name, **up})

            annual_total += annual_est
            ttm_total    += ttm_received

    events.sort(key=lambda x: x['date'], reverse=True)
    upcoming.sort(key=lambda x: x['ex_date'])

    return {
        'events':              events[:400],    # 분기 히스토그램(다년) 집계용 — 넉넉히
        'upcoming':            upcoming[:20],
        'annual_estimate_krw': round(annual_total, 0),
        'ttm_received_krw':    round(ttm_total, 0),
        # 숫자와 **그 숫자의 기간**을 같이 보낸다. 화면이 기간을 따로 적으면 어긋난다.
        'ttm_window_days':     TTM_WINDOW_DAYS,
        'history_months':      req.months_back,
        'by_ticker':           by_ticker,
        'tickers_checked':     len(valid),
    }


# ─── 가격 알림 (Price Alerts) ──────────────────────────────────────
class AlertUpsertReq(BaseModel):
    ticker:      str
    name:        str = ''
    target_high: float | None = None
    target_low:  float | None = None
    enabled:     bool = True

@app.get("/api/alerts")
def list_alerts(cu: dict = Depends(require_approved)):
    """사용자 가격 알림 목록."""
    with _db() as conn:
        rows = conn.execute(
            "SELECT id, ticker, name, target_high, target_low, enabled, "
            "       triggered_at, created_at "
            "FROM price_alerts WHERE user_id=? ORDER BY ticker ASC",
            (cu['user_id'],)
        ).fetchall()
    return {'alerts': [dict(r) for r in rows]}

@app.post("/api/alerts")
def upsert_alert(req: AlertUpsertReq, cu: dict = Depends(require_approved)):
    """티커별 알림 한 건 추가 or 갱신 (1 user × 1 ticker)."""
    if not req.ticker:
        raise HTTPException(400, "ticker required")
    if req.target_high is None and req.target_low is None:
        raise HTTPException(400, "target_high 또는 target_low 중 하나는 필요")
    now = time()
    with _db() as conn:
        existing = conn.execute(
            "SELECT id FROM price_alerts WHERE user_id=? AND ticker=?",
            (cu['user_id'], req.ticker)
        ).fetchone()
        if existing:
            conn.execute(
                "UPDATE price_alerts SET name=?, target_high=?, target_low=?, "
                "       enabled=?, triggered_at=NULL "
                "WHERE id=?",
                (req.name or req.ticker, req.target_high, req.target_low,
                 1 if req.enabled else 0, existing['id'])
            )
            return {'ok': True, 'id': existing['id'], 'updated': True}
        cur = conn.execute(
            "INSERT INTO price_alerts (user_id, ticker, name, target_high, "
            "                          target_low, enabled, created_at) "
            "VALUES (?,?,?,?,?,?,?)",
            (cu['user_id'], req.ticker, req.name or req.ticker,
             req.target_high, req.target_low,
             1 if req.enabled else 0, now)
        )
        return {'ok': True, 'id': cur.lastrowid, 'created': True}

@app.delete("/api/alerts/{alert_id}")
def delete_alert(alert_id: int, cu: dict = Depends(require_approved)):
    with _db() as conn:
        conn.execute("DELETE FROM price_alerts WHERE id=? AND user_id=?",
                     (alert_id, cu['user_id']))
    return {'ok': True}


# ─── 급등락 알림 (일간 변동률 ±N%) ──────────────────────────────────
# 목표가/손절가와 달리 종목별 등록이 필요 없다. 보유·관심 전체를 cron이 훑어
# |일간 변동률| >= 임계인 종목을 알린다. "자기 전 / 눈 뜨자마자" 확인 흐름 대응.
MOVE_ALERT_DEFAULTS = {'enabled': True, 'threshold_pct': 5.0, 'scope': 'both'}
MOVE_SCAN_INTERVAL  = 900          # 15분 — 5분 cron 중 3회에 1회만 전체 스캔(시세 호출 비용)
MOVE_SCAN_MAX_TICKERS = 200        # 폭주 방지 상한

def _decide_move_alert(change_pct, threshold: float, state: dict | None) -> str | None:
    """급등락 발화 판정 — 순수함수(pytest 대상).

    - |변동률| < 임계 → None. 호출부가 상태 행을 지워 '재무장'한다.
    - 상태 없음 → 발화.
    - 방향 전환(급등↔급락) → 발화.
    - 같은 방향 → 임계만큼 더 벌어졌을 때만 재발화(-5% 알림 후 -10%에서 한 번 더).
    날짜 경계가 아니라 '변동률 되돌림'을 기준으로 하므로, 장 마감 후 같은 값이
    유지되는 미국장에서 자정마다 중복 발화하지 않는다.
    """
    if change_pct is None or threshold <= 0:
        return None
    try:
        pct = float(change_pct)
    except (TypeError, ValueError):
        return None
    if abs(pct) < threshold:
        return None
    kind = 'surge' if pct > 0 else 'plunge'
    if not state:
        return kind
    if state.get('last_kind') != kind:
        return kind
    if abs(pct) >= abs(float(state.get('last_pct') or 0)) + threshold:
        return kind
    return None

def _move_prefs_row(conn, user_id: str) -> dict:
    """행이 없으면 기본값(켜짐·5%·보유+관심)을 반환 — 무설정으로도 동작."""
    row = conn.execute(
        "SELECT enabled, threshold_pct, scope FROM move_alert_prefs WHERE user_id=?",
        (user_id,)
    ).fetchone()
    if not row:
        return dict(MOVE_ALERT_DEFAULTS)
    return {'enabled': bool(row['enabled']),
            'threshold_pct': float(row['threshold_pct']),
            'scope': row['scope'] or 'both'}

class MovePrefsReq(BaseModel):
    enabled:       bool  = True
    threshold_pct: float = 5.0
    scope:         str   = 'both'

@app.get("/api/alerts/move")
def get_move_prefs(cu: dict = Depends(require_approved)):
    with _db() as conn:
        return {'prefs': _move_prefs_row(conn, cu['user_id']),
                'defaults': dict(MOVE_ALERT_DEFAULTS)}

@app.post("/api/alerts/move")
def set_move_prefs(req: MovePrefsReq, cu: dict = Depends(require_approved)):
    if req.scope not in ('both', 'holdings', 'watchlist'):
        raise HTTPException(400, "scope는 both|holdings|watchlist")
    if not (1.0 <= req.threshold_pct <= 50.0):
        raise HTTPException(400, "임계는 1~50% 사이")
    with _db() as conn:
        conn.execute(
            "INSERT OR REPLACE INTO move_alert_prefs "
            "(user_id, enabled, threshold_pct, scope, updated_at) VALUES (?,?,?,?,?)",
            (cu['user_id'], 1 if req.enabled else 0,
             float(req.threshold_pct), req.scope, time())
        )
        # 임계·범위가 바뀌면 이전 발화 상태는 의미가 없다 → 재무장
        conn.execute("DELETE FROM move_alert_state WHERE user_id=?", (cu['user_id'],))
    return {'ok': True}

# ─── 지수 알림 (상단 마켓바 지수의 일간 변동률) ──────────────────────
# 보유·관심 종목이 아무 일 없어도 시장 전체가 움직인 날은 알아야 한다.
# 임계는 지수별이다 — 종목과 같은 ±5% 를 쓰면 VIX 는 거의 매일 울리고
# USD/KRW 는 영원히 조용하다. 하나의 숫자는 둘 중 하나를 반드시 속인다.
#
# threshold = '평범한 날의 2~3배' 수준으로 잡은 값(일간 변동률 절대값, %)
# unit      = 알림 문구의 값 표기법 (_fmt_index_value)
# on        = 기본 켜짐 여부. 끈 것은 중복(Dow·Russell)이거나 보조 지표.
INDEX_ALERT_RULES = {
    '^GSPC':   {'threshold': 1.5,  'unit': 'pt',    'on': True},
    '^DJI':    {'threshold': 1.5,  'unit': 'pt',    'on': False},
    '^IXIC':   {'threshold': 2.0,  'unit': 'pt',    'on': True},
    '^VIX':    {'threshold': 10.0, 'unit': 'pt2',   'on': True},
    '^RUT':    {'threshold': 2.0,  'unit': 'pt',    'on': False},
    '^KS11':   {'threshold': 2.0,  'unit': 'pt',    'on': True},
    'BTC-USD': {'threshold': 5.0,  'unit': 'usd',   'on': True},
    'ETH-USD': {'threshold': 6.0,  'unit': 'usd',   'on': False},
    'GC=F':    {'threshold': 2.0,  'unit': 'usd',   'on': False},
    'SI=F':    {'threshold': 3.0,  'unit': 'usd',   'on': False},
    'KRW=X':   {'threshold': 1.0,  'unit': 'krw',   'on': True},
    '^TNX':    {'threshold': 4.0,  'unit': 'yield', 'on': False},
}
# 이름은 MARKET_TICKERS 가 정본이다 — 여기 다시 적으면 어긋나도 아무도 모른다.
INDEX_NAMES = {tkr: name for name, tkr in MARKET_TICKERS}
INDEX_SCAN_INTERVAL = 900          # 15분 — 급등락 스캔과 같은 주기, 게이트는 별도
INDEX_THRESHOLD_MIN = 0.2          # USD/KRW 는 1% 가 큰 날이므로 하한을 낮게
INDEX_THRESHOLD_MAX = 50.0


def _fmt_index_value(ticker: str, value) -> str:
    """지수 현재값 표기 — 지수마다 단위가 다르다(포인트·원·달러·수익률%).

    프런트 MarketBar.fmtPrice 와 같은 규칙. 알림 문구는 서버가 만들어 DB에
    저장하므로 여기서도 포맷이 필요하다.
    """
    try:
        v = float(value)
    except (TypeError, ValueError):
        return '—'
    unit = (INDEX_ALERT_RULES.get(ticker) or {}).get('unit', 'pt')
    if unit == 'krw':
        return f"₩{v:,.0f}"
    if unit == 'usd':
        return f"${v:,.0f}" if abs(v) >= 1000 else f"${v:,.2f}"
    if unit == 'yield':
        return f"{v:.2f}% (수익률)"     # 변동률 %와 값 %를 구별해 준다
    if unit == 'pt2':
        return f"{v:,.2f}"
    return f"{v:,.0f}" if abs(v) >= 1000 else f"{v:,.2f}"


def _index_rules_for(conn, user_id: str) -> dict:
    """지수별 유효 규칙 — 내장 기본값에 사용자 override 를 덮는다.

    반환: {ticker: {'name','enabled','threshold_pct','default_*','customized'}}
    MARKET_TICKERS 순서를 유지한다(화면 순서 = 마켓바 순서).
    """
    overrides = {}
    for r in conn.execute(
        "SELECT ticker, enabled, threshold_pct FROM index_alert_rules "
        "WHERE user_id=?", (user_id,)
    ).fetchall():
        overrides[r['ticker']] = r
    out = {}
    for name, tkr in MARKET_TICKERS:
        rule = INDEX_ALERT_RULES.get(tkr)
        if not rule:
            continue
        ov = overrides.get(tkr)
        out[tkr] = {
            'ticker': tkr, 'name': name,
            'enabled': bool(ov['enabled']) if ov else rule['on'],
            'threshold_pct': float(ov['threshold_pct']) if ov else rule['threshold'],
            'default_enabled': rule['on'],
            'default_threshold_pct': rule['threshold'],
            'customized': ov is not None,
        }
    return out


def _index_master_enabled(conn, user_id: str) -> bool:
    """마스터 스위치 — 행이 없으면 켜짐(무설정으로도 동작)."""
    row = conn.execute(
        "SELECT enabled FROM index_alert_prefs WHERE user_id=?", (user_id,)
    ).fetchone()
    return True if not row else bool(row['enabled'])


class IndexRuleReq(BaseModel):
    ticker:        str
    enabled:       bool  = True
    threshold_pct: float = 0.0

class IndexPrefsReq(BaseModel):
    enabled: bool | None        = None     # None = 마스터 스위치는 그대로
    items:   list[IndexRuleReq] = []
    reset:   bool               = False    # True = override 전부 삭제(내장 기본값으로)

@app.get("/api/alerts/index")
def get_index_prefs(cu: dict = Depends(require_approved)):
    with _db() as conn:
        return {
            'enabled': _index_master_enabled(conn, cu['user_id']),
            'items': list(_index_rules_for(conn, cu['user_id']).values()),
            'scan_interval_sec': INDEX_SCAN_INTERVAL,
            'threshold_range': [INDEX_THRESHOLD_MIN, INDEX_THRESHOLD_MAX],
        }

@app.post("/api/alerts/index")
def set_index_prefs(req: IndexPrefsReq, cu: dict = Depends(require_approved)):
    uid = cu['user_id']
    for it in req.items:
        if it.ticker not in INDEX_ALERT_RULES:
            raise HTTPException(400, f"알 수 없는 지수: {it.ticker}")
        if not (INDEX_THRESHOLD_MIN <= float(it.threshold_pct) <= INDEX_THRESHOLD_MAX):
            raise HTTPException(
                400, f"임계는 {INDEX_THRESHOLD_MIN}~{INDEX_THRESHOLD_MAX}% 사이")
    now = time()
    with _db() as conn:
        if req.enabled is not None:
            conn.execute(
                "INSERT OR REPLACE INTO index_alert_prefs "
                "(user_id, enabled, updated_at) VALUES (?,?,?)",
                (uid, 1 if req.enabled else 0, now))
        if req.reset:
            conn.execute("DELETE FROM index_alert_rules WHERE user_id=?", (uid,))
            conn.execute("DELETE FROM index_alert_state WHERE user_id=?", (uid,))
        for it in req.items:
            conn.execute(
                "INSERT OR REPLACE INTO index_alert_rules "
                "(user_id, ticker, enabled, threshold_pct, updated_at) "
                "VALUES (?,?,?,?,?)",
                (uid, it.ticker, 1 if it.enabled else 0,
                 float(it.threshold_pct), now))
            # 임계가 바뀌면 이전 발화 상태는 의미가 없다 → 그 지수만 재무장
            conn.execute(
                "DELETE FROM index_alert_state WHERE user_id=? AND ticker=?",
                (uid, it.ticker))
    with _db() as conn:
        return {'ok': True,
                'enabled': _index_master_enabled(conn, uid),
                'items': list(_index_rules_for(conn, uid).values())}


@app.get("/api/notifications")
def list_notifications(unread_only: bool = False,
                       limit: int = 50,
                       cu: dict = Depends(require_approved)):
    """알림 목록 (최신순). unread_only=true면 미확인만."""
    with _db() as conn:
        q = ("SELECT id, ticker, name, kind, target_price, current_price, "
             "       message, change_pct, created_at, read_at "
             "FROM notifications WHERE user_id=?")
        params = [cu['user_id']]
        if unread_only:
            q += " AND read_at IS NULL"
        q += " ORDER BY created_at DESC LIMIT ?"
        params.append(max(1, min(limit, 200)))
        rows = conn.execute(q, params).fetchall()
        unread_count = conn.execute(
            "SELECT COUNT(*) AS n FROM notifications "
            "WHERE user_id=? AND read_at IS NULL", (cu['user_id'],)
        ).fetchone()['n']
    return {'notifications': [dict(r) for r in rows],
            'unread_count': unread_count}

@app.post("/api/notifications/{notif_id}/read")
def mark_notification_read(notif_id: int, cu: dict = Depends(require_approved)):
    with _db() as conn:
        conn.execute(
            "UPDATE notifications SET read_at=? "
            "WHERE id=? AND user_id=? AND read_at IS NULL",
            (time(), notif_id, cu['user_id'])
        )
    return {'ok': True}

@app.post("/api/notifications/read_all")
def mark_all_notifications_read(cu: dict = Depends(require_approved)):
    now = time()
    with _db() as conn:
        cur = conn.execute(
            "UPDATE notifications SET read_at=? "
            "WHERE user_id=? AND read_at IS NULL", (now, cu['user_id'])
        )
        cnt = cur.rowcount
    return {'ok': True, 'marked': cnt}


# ─── 신규 종목 발굴 스캔 cron + 조회 endpoint ──────────────────────────
class DiscoverScanReq(BaseModel):
    cron_secret: str = ''   # TriggerReq와 동일 형태지만, 정의 순서 의존 회피 위해 별도 선언

# 동시 스캔 방지 + **상태 노출**.
# 🟥 2026-11-07: 오너가 [지금 갱신]을 눌렀는데 화면이 "7~10분 후 반영"이라고만
#   하고 그 뒤로 아무 말이 없었다. 스캔은 7~10분이 걸리는데, 그동안
#   "도는 중"과 "죽었음"을 **가릴 방법이 전혀 없었다** — 이 플래그가 프로세스
#   메모리에만 있고 어디로도 안 나갔기 때문이다.
#   기다리는 사람에게 필요한 것은 "시작했다"가 아니라 "지금 몇 분째인가"다.
_discover_scan_busy = {'v': False, 'started_at': 0.0,
                       'finished_at': 0.0, 'last_error': ''}

# 정상 소요 7~11분. 데드라인은 그 두 배 — 넘기면 '느린 것'이 아니라 '멈춘 것'이다.
DISCOVER_SCAN_DEADLINE_S = 20 * 60
DISCOVER_SCAN_STALL_MIN  = 25


def _scan_busy_min() -> float | None:
    """지금 **정상적으로** 돌고 있으면 경과 분, 아니면 None.

    🟥 2026-12-02 사고: 예전에는 `_discover_scan_busy['v']` 만 봤다.
      스캔 스레드가 멈추면 이 값이 **영원히 True** 로 남아, [지금 갱신] 과 cron 이
      둘 다 "이미 갱신 중입니다" 만 반복했다. 오너가 11-29 에 누른 뒤 3일 동안
      그 상태였고 데이터는 28.7일 전 그대로였다.

      더 나쁜 것은 — `scan_status` 는 25분이 넘으면 **stalled 라고 이미 판정하고
      있었다.** 판정만 하고 아무도 그 판정으로 행동하지 않았다.
      감지기를 만들어 두고 문에 연결하지 않으면 감지기가 아니다.
      → 여기서 판정과 조치를 한 곳에 둔다. 두 입구가 모두 이 함수를 쓴다.
    """
    st = _discover_scan_busy
    if not st.get('v'):
        return None
    el = (time() - float(st.get('started_at') or time())) / 60.0
    if el > DISCOVER_SCAN_STALL_MIN:
        st['v'] = False
        st['finished_at'] = time()
        st['last_error'] = f'{round(el)}분째 응답이 없어 중단된 것으로 처리했습니다'
        _log_event('__cron__', 'discover_scan_stale_cleared',
                   {'elapsed_min': round(el, 1)})
        return None
    return el


def _scan_collect(fn, items: list, deadline: float, stage: str) -> list:
    """items 를 동시성 2로 긁되 **데드라인을 넘기면 포기하고 간 만큼 돌려준다.**

    🟥 2026-12-02 사고의 핵심: 예전에는
        `with _cf.ThreadPoolExecutor(max_workers=2) as ex: ex.map(fn, items)`
      였다. 개별 네트워크 호출에는 **전부 타임아웃이 걸려 있었는데도** 스캔이
      3일 동안 끝나지 않았다. 이유는 `with` 블록의 종료가 `shutdown(wait=True)`
      이기 때문이다 — 안쪽 타임아웃은 *결과를 포기할 뿐 스레드를 죽이지 못한다.*
      멈춘 워커가 하나라도 있으면 `with` 가 영원히 안 빠져나온다.

      그 스레드가 1GB VM 의 메모리를 붙들었고, 페이지 캐시가 말라
      **정적 파일이 콜드일 때 안 읽혔다** — 앱이 통째로 안 떴다.
      (밖에서 본 증상: Content-Length 는 맞는데 본문이 45초에 151KB 에서 끊김.
       끊기는 파일이 매번 바뀌었다 = 파일 손상이 아니라 자원 고갈)

    → 전체 데드라인을 두고, 넘기면 `wait=False` 로 손을 턴다.
      "느리게라도 끝나겠지"는 틀렸다. 안 끝나는 경로가 실재한다.
    """
    out: list = []
    done = 0
    ex = _cf.ThreadPoolExecutor(max_workers=2)
    try:
        futs = [ex.submit(fn, it) for it in items]
        for fut in _cf.as_completed(futs, timeout=max(1.0, deadline - time())):
            try:
                out.append(fut.result())
            except Exception:
                pass            # 종목당 격리 — 한 종목이 전체를 멈추지 않는다
            done += 1
            if done % 50 == 0:
                _log_event('__cron__', 'discover_scan_progress',
                           {'stage': stage, 'done': done, 'total': len(items)})
    except (_cf.TimeoutError, TimeoutError):
        # 포기도 기록으로 남긴다. 조용히 적게 돌아오면 '데이터 부족'으로 오진한다.
        _log_event('__cron__', 'discover_scan_deadline',
                   {'stage': stage, 'done': done, 'total': len(items)})
    finally:
        # wait=False 가 이 수정의 전부다 — 멈춘 워커를 기다리지 않는다.
        ex.shutdown(wait=False, cancel_futures=True)
    return out

def _store_discovery_rows(conn, rows: list, now: float):
    """스코어된 행(개별종목·ETF 공용)을 discovery_scores + history에 저장."""
    snap_date = strftime('%Y-%m-%d', gmtime(now + 9 * 3600))
    for r in rows:
        conn.execute(
            "INSERT OR REPLACE INTO discovery_scores ("
            "ticker, market, name, sector, peg, rel_per, eps_growth, rev_growth, "
            "roe, debt_to_equity, near_52w_high, analyst_upside, pct_value, pct_growth, "
            "pct_quality, pct_momentum, pct_sentiment, composite_score, gate_pass, "
            "gate_fail_reason, data_completeness, num_analysts, pct_sector, risk_flags, computed_at, "
            "current_price, target_price, trailing_pe, forward_pe, profit_margin, "
            "exchange, quote_type, expense_ratio, aum, ret_6m, "
            "psr, rnd_intensity, runway_years) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (r['ticker'], r['market'], r.get('name', ''), r.get('sector', ''),
             r.get('peg'), r.get('rel_per'), r.get('eps_growth'), r.get('rev_growth'),
             r.get('roe'), r.get('debt_to_equity'), r.get('near_52w_high'),
             r.get('analyst_upside'), r.get('pct_value'), r.get('pct_growth'),
             r.get('pct_quality'), r.get('pct_momentum'), r.get('pct_sentiment'),
             r.get('composite_score', 0), r.get('gate_pass', 0),
             r.get('gate_fail_reason', ''), r.get('data_completeness', 0),
             r.get('num_analysts'), r.get('pct_sector'), r.get('risk_flags', ''), now,
             r.get('current_price'), r.get('target_price'), r.get('trailing_pe'),
             r.get('forward_pe'), r.get('profit_margin'),
             r.get('exchange', ''), r.get('quote_type', ''),
             r.get('expense_ratio'), r.get('aum'), r.get('ret_6m'),
             r.get('psr'), r.get('rnd_intensity'), r.get('runway_years')))
        conn.execute(
            "INSERT OR REPLACE INTO discovery_history "
            "(snapshot_date, ticker, market, sector, composite_score, gate_pass, price) "
            "VALUES (?,?,?,?,?,?,?)",
            (snap_date, r['ticker'], r['market'], r.get('sector', ''),
             r.get('composite_score', 0), r.get('gate_pass', 0), r.get('current_price')))


def _do_discover_scan() -> dict:
    """개별종목(GARP) + ETF(전용 모델) 스캔 → discovery_scores 저장. (cron·관리자 공용)
    Oracle 1GB RAM(MemoryMax 850M) — 동시성 2 제한(4는 OOM-kill 확인). 종목당 예외 흡수.

    🟥 2026-11-07: 이 함수는 **아무 기록도 남기지 않았다.** 스캔이 3일 넘게
    멈췄는데 "돌다가 실패했는가" 와 "아예 안 돌았는가" 를 가릴 방법이 없었다.
    남는 흔적은 `discovery_scores.computed_at` 하나뿐이고, 그것은 **성공했을
    때만** 갱신된다 — 실패는 흔적을 남기지 않는 구조였다.
    시작·성공·실패를 모두 이벤트로 남긴다. 다음에 멈추면 어디서 멈췄는지 보인다.
    """
    _discover_scan_busy['v'] = True
    _discover_scan_busy['started_at'] = time()
    _discover_scan_busy['last_error'] = ''
    _log_event('__cron__', 'discover_scan_start', {})
    try:
        t0 = time()
        # 1) 개별종목 (GARP)
        universe = _discovery_universe()
        rows: list = []
        def _fetch(item):
            m = _discovery_raw_metrics(item['ticker'], item['market'])
            m.update({'ticker': item['ticker'], 'name': item['name'],
                      'market': item['market'], 'sector': item['sector']})
            return m
        # 🟥 2026-11-07: 이 스캔은 **전부 끝나야만** 저장한다(아래 _store_discovery_rows).
        #   중간에 죽으면 **아무것도 남지 않는다** — 3일 넘게 멈췄는데 어디까지
        #   갔는지조차 알 수 없었던 이유가 이것이다.
        #   저장 구조를 바꾸는 것은 고아행 삭제(computed_at 기준)와 얽혀 위험하므로,
        #   먼저 **진척을 기록**한다. 다음에 죽으면 몇 종목째인지 바로 보인다.
        #   실측(2026-11-07): 유니버스 212 + ETF 29 + 혁신 20 = 261종,
        #   종목당 4~9초, 동시성 2 → **11분 이상**. cron 타임아웃 15분과 가깝다.
        deadline = t0 + DISCOVER_SCAN_DEADLINE_S
        rows = _scan_collect(_fetch, universe, deadline, 'stocks')
        _log_event('__cron__', 'discover_scan_progress',
                   {'stage': 'stocks_done', 'done': len(rows),
                    'total': len(universe),
                    'elapsed_s': round(time() - t0, 1)})
        scored = _garp_score(rows)

        # 🟥 2026-11-29: **여기서 바로 저장한다.**
        #   전에는 3단계(개별종목·ETF·저점발굴)를 전부 끝낸 뒤 한 번에 저장했다.
        #   개별종목 212종이 전체 소요의 80%를 차지하는데, 그 뒤 어디서든 죽으면
        #   **그 11분이 통째로 버려졌다.** 발굴 스캔이 25일 멈춰 있었는데 데이터가
        #   전혀 안 바뀐 이유가 이 구조다 — 중간까지 간 흔적조차 남지 않는다.
        #   단계마다 저장하면, 죽어도 간 만큼은 남는다.
        #
        #   now 는 **한 번만** 찍어 세 단계가 같은 시각을 쓰게 한다. 단계마다 새로
        #   찍으면 뒤 단계가 앞 단계를 '고아'로 만들어 지워 버린다(아래 DELETE).
        now = time()
        with _db() as conn:
            _store_discovery_rows(conn, scored, now)
        _log_event('__cron__', 'discover_scan_progress',
                   {'stage': 'stocks_saved', 'done': len(scored),
                    'elapsed_s': round(time() - t0, 1)})

        # 2) ETF (추세·저비용·규모 전용 모델)
        etf_uni = _discovery_etf_universe()
        etf_rows: list = []
        def _fetch_etf(item):
            m = _discovery_etf_metrics(item['ticker'], item['market'])
            m.update({'ticker': item['ticker'], 'name': item['name'],
                      'market': item['market'], 'sector': item['sector']})
            return m
        etf_rows = _scan_collect(_fetch_etf, etf_uni, deadline, 'etf')
        _log_event('__cron__', 'discover_scan_progress',
                   {'stage': 'etf_done', 'done': len(etf_rows),
                    'elapsed_s': round(time() - t0, 1)})
        etf_scored = _etf_score(etf_rows)
        with _db() as conn:
            _store_discovery_rows(conn, etf_scored, now)

        # 3) 저점 발굴 (AI·바이오 혁신/턴어라운드 전용 모델)
        innov_uni = _discovery_innov_universe()
        innov_rows: list = []
        def _fetch_innov(item):
            m = _discovery_innov_metrics(item['ticker'], item['market'])
            m.update({'ticker': item['ticker'], 'name': item['name'],
                      'market': item['market'], 'sector': item['sector']})
            return m
        innov_rows = _scan_collect(_fetch_innov, innov_uni, deadline, 'innov')
        innov_scored = _innov_score(innov_rows)

        with _db() as conn:
            _store_discovery_rows(conn, innov_scored, now)
            # 고아 행 제거: 이번 스캔에서 갱신 안 된(universe에서 빠진/상폐된) 티커 삭제.
            # 안 하면 제거된 티커(예: PXD)가 옛 gate_pass=1로 영구 잔존해 추천에 노출됨.
            #
            # 🟥 이 삭제는 **세 단계가 전부 끝난 뒤에만** 돈다. 중간에 죽어 여기 못 오면
            #   옛 ETF·저점발굴 행이 남는데, 그게 맞다 — 낡은 데이터가 남는 것이
            #   멀쩡한 데이터가 지워지는 것보다 낫다(화면은 스캔 시각을 함께 띄운다).
            conn.execute("DELETE FROM discovery_scores WHERE computed_at < ?", (now - 1,))

        out = {'scanned': len(universe) + len(etf_uni) + len(innov_uni),
               'stocks': len(scored), 'etfs': len(etf_scored), 'innov': len(innov_scored),
               'gate_passed': sum(1 for r in scored + etf_scored + innov_scored if r.get('gate_pass')),
               'elapsed_s': round(time() - t0, 1)}
        # 🟥 축별 결측률도 같이 남긴다. 한 시장의 한 축이 100% 비면 그건
        #   '데이터 부족'이 아니라 '수집 고장'이다(2026-11-05 KR 가치 축 사고).
        #   스캔이 성공했다는 기록만으로는 그 고장을 못 본다.
        miss = {}
        for mk in ('US', 'KR'):
            grp = [r for r in scored if r.get('market') == mk]
            if not grp:
                continue
            for ax in ('value', 'growth', 'quality', 'momentum', 'sentiment'):
                n_miss = sum(1 for r in grp if r.get('pct_' + ax) is None)
                if n_miss == len(grp):
                    miss[f'{mk}/{ax}'] = f'{n_miss}/{len(grp)}'
        if miss:
            out['axis_all_missing'] = miss
        _log_event('__cron__', 'discover_scan_done', out)
        return out
    except Exception as e:
        # 예외를 삼키지 않는다 — 다만 **기록은 남기고** 다시 올린다.
        # 남기지 않으면 cron 로그에만 남고, 로그를 읽을 수 없는 날에는 사라진다.
        _discover_scan_busy['last_error'] = str(e)[:200]
        _log_event('__cron__', 'discover_scan_failed', {'error': str(e)[:200]})
        raise
    finally:
        _discover_scan_busy['v'] = False
        _discover_scan_busy['finished_at'] = time()


@app.post("/api/cron/discover_scan")
def cron_discover_scan(req: DiscoverScanReq):
    """일배치(공용). cron_secret 검증(check_alerts와 동일). 결과는 사용자 무관 공용 캐시."""
    secret = ''
    with _db() as conn:
        row = conn.execute(
            "SELECT value FROM settings WHERE key='cron_secret'").fetchone()
        if row: secret = row['value']
    if not secret:
        secret = secrets.token_hex(24)
        with _db() as conn:
            conn.execute("INSERT OR REPLACE INTO settings (key, value) VALUES (?,?)",
                         ('cron_secret', secret))
        return {'error': 'cron_secret 초기화. 다시 호출 필요.', 'set': True}
    if req.cron_secret != secret:
        raise HTTPException(403, "invalid cron secret")

    # 🟥 2026-11-29: 동기 실행을 버린다.
    #   이 스캔은 261종(개별 212 + ETF 29 + 혁신 20)을 동시성 2로 긁어 **11분 이상**
    #   걸린다. cron 스크립트의 curl 타임아웃은 15분 — 여유가 거의 없고, 유니버스가
    #   조금만 늘면 넘친다. curl 이 끊긴 뒤 서버가 계속 도는지 여부는 보장되지 않는다.
    #   수동 갱신(/api/discover/rescan)은 이미 스레드로 돌린다. cron 만 동기로 남아
    #   있을 이유가 없다 — 같은 모양으로 맞춘다.
    #
    #   중복 방지는 _discover_scan_busy 가 한다. cron 과 수동 갱신이 겹쳐도
    #   두 번 돌지 않는다.
    el = _scan_busy_min()
    if el is not None:
        return {'status': 'already_running', 'elapsed_min': round(el, 1)}
    import threading
    threading.Thread(target=_do_discover_scan, daemon=True).start()
    return {'status': 'started'}


@app.get("/api/discover/scan_status")
def discover_scan_status(cu: dict = Depends(require_approved)):
    """스캔이 **지금 돌고 있는가, 몇 분째인가.**

    왜 따로 두나: `/api/discover` 의 `computed_at` 은 **성공했을 때만** 움직인다.
    그래서 그 값만 보면 '도는 중'과 '죽었음'이 똑같아 보인다 — 둘 다 옛 시각이다.
    기다리는 사람에게 필요한 것은 "시작했다"가 아니라 "지금 몇 분째인가"다.

    상태:
      running    — 돌고 있다 (elapsed_min 함께)
      failed     — 마지막 실행이 예외로 끝났거나, 25분이 넘도록 응답이 없어
                   **중단 처리**됐다 (last_error). 정상 소요는 7~11분이다.
      idle       — 돌고 있지 않다

    2026-12-02 이전에는 'stalled' 를 따로 돌려줬다. 그건 말만 하고 아무것도
    바꾸지 않는 상태여서 지웠다 — 이제 25분을 넘기면 `_scan_busy_min()` 이
    실제로 잠금을 풀고 'failed' 로 넘긴다. 다시 누를 수 있다는 뜻이다.
    """
    # 🟥 _scan_busy_min() 을 쓴다 — 판정과 조치를 같은 곳에서 한다.
    #   예전에는 여기서만 'stalled' 라고 **말하고** 아무 일도 하지 않았다.
    #   그 사이 두 입구는 계속 "이미 갱신 중입니다" 를 돌려줬다(2026-12-02 사고).
    now = time()
    el = _scan_busy_min()
    if el is not None:
        return {'status': 'running', 'elapsed_min': round(el, 1)}
    st = _discover_scan_busy
    if st.get('last_error'):
        return {'status': 'failed', 'error': st['last_error'],
                'finished_min_ago': round((now - float(st.get('finished_at') or now)) / 60.0, 1)}
    return {'status': 'idle',
            'finished_min_ago': (round((now - float(st['finished_at'])) / 60.0, 1)
                                 if st.get('finished_at') else None)}


@app.post("/api/discover/rescan")
def discover_rescan(cu: dict = Depends(require_approved)):
    """관리자 수동 갱신 — 백그라운드 스레드로 스캔(UI 안 막힘). 즉시 상태 반환."""
    if not cu.get('is_admin'):
        raise HTTPException(403, "관리자만 갱신할 수 있습니다.")
    el = _scan_busy_min()
    if el is not None:
        return {'status': 'already_running', 'elapsed_min': round(el, 1)}
    import threading
    threading.Thread(target=_do_discover_scan, daemon=True).start()
    return {'status': 'started'}


TRACK_BASIS = {
    'what': '과거 스냅샷에서 점수 구간별로, 그 뒤 현재까지의 가격 변화율 평균',
    'price_basis': '스냅샷 당일 종가 → 가장 최근 스캔의 현재가. 배당·환율 미반영',
    'limits': [
        '생존편향 — 지금 발굴 대상에서 빠진 종목은 계산에 안 들어간다',
        '시점 정합성 없음 — 당시 재무 발표일 기준으로 점수를 재구성한 것이 아니다',
        '표본이 작다 — 구간당 종목 수를 함께 보고, 적으면 읽지 마라',
        '이것은 백테스트가 아니라 추적이다. 전략의 성과가 아니라 점수의 사후 동행 여부만 본다',
    ],
}

# 점수 구간 — 상위 몇 %가 아니라 **점수 절대 구간**으로 가른다.
# 상위 %로 가르면 스냅샷마다 경계가 달라져 구간끼리 비교가 안 된다.
TRACK_BUCKETS = ((70, 101, '70점 이상'), (60, 70, '60~70'), (50, 60, '50~60'), (0, 50, '50 미만'))


@app.get("/api/discover/track")
def get_discover_track(days: int = 90):
    """발굴 점수가 그 뒤 수익률과 같이 움직였나 — **추적**(백테스트 아님).

    2026-11-04 제3자 검증 3곳이 공통으로 "점수가 유효한지 검증할 장치가 없다"고 했다.
    맞는 지적이다. 다만 제대로 된 백테스트는 **시점 정합 데이터**(당시 발표된 재무만
    쓰기)가 있어야 하는데 우리는 그걸 갖고 있지 않다. 가진 것은 `discovery_history`
    일별 스냅샷뿐이다. 그래서 할 수 있는 것만 한다 — 그리고 **할 수 없는 것을
    할 수 있는 척하지 않는다**(limits 를 응답에 같이 싣는 이유).
    """
    days = max(7, min(int(days or 90), 730))
    cutoff = strftime('%Y-%m-%d', gmtime(time() - days * 86400 + 9 * 3600))
    with _db() as conn:
        # 기준일: cutoff 이전의 가장 최근 스냅샷 중 **가격이 있는** 날
        row = conn.execute(
            "SELECT snapshot_date FROM discovery_history "
            "WHERE price IS NOT NULL AND snapshot_date <= ? "
            "ORDER BY snapshot_date DESC LIMIT 1", (cutoff,)).fetchone()
        if not row:
            first = conn.execute(
                "SELECT MIN(snapshot_date) d FROM discovery_history WHERE price IS NOT NULL"
            ).fetchone()
            return {'ok': False, 'reason': 'not_enough_history',
                    'tracking_since': (first['d'] if first else None),
                    'basis': TRACK_BASIS,
                    'note': '가격이 함께 저장된 스냅샷이 아직 그만큼 쌓이지 않았습니다.'}
        base_date = row['snapshot_date']
        hist = conn.execute(
            "SELECT ticker, market, composite_score, price FROM discovery_history "
            "WHERE snapshot_date = ? AND price IS NOT NULL AND price > 0", (base_date,)).fetchall()
        cur = {r['ticker']: r['current_price'] for r in conn.execute(
            "SELECT ticker, current_price FROM discovery_scores "
            "WHERE current_price IS NOT NULL AND current_price > 0").fetchall()}

    buckets = []
    all_rets = []
    for lo, hi, label in TRACK_BUCKETS:
        rets = []
        for h in hist:
            sc = h['composite_score'] or 0
            if not (lo <= sc < hi):
                continue
            c = cur.get(h['ticker'])
            if not c:
                continue                      # 지금 발굴 대상이 아님 → 뺀다(생존편향, limits 에 명시)
            rets.append((c - h['price']) / h['price'] * 100)
        all_rets += rets
        buckets.append({
            'label': label, 'n': len(rets),
            'avg_return': (round(sum(rets) / len(rets), 2) if rets else None),
            'median_return': (round(_median(rets), 2) if rets else None),
        })
    return {
        'ok': True, 'base_date': base_date, 'days': days,
        'universe_n': len(all_rets),
        'universe_avg': (round(sum(all_rets) / len(all_rets), 2) if all_rets else None),
        'buckets': buckets,
        'basis': TRACK_BASIS,
    }


@app.get("/api/discover")
def get_discover(market: str = 'ALL', min_score: float = 0, sort: str = 'score',
                 limit: int = 50, offset: int = 0, include_failed: bool = False,
                 qtype: str = 'stock'):
    """발굴 랭킹 조회 — discovery_scores read only. 무인증 공용 데이터(데모·비로그인 열람).
    qtype: 'stock'(개별종목, 기본) | 'etf' | 'innov'(저점발굴) | 'all'. gate_pass=1 우선, composite desc 기본."""
    where = ["composite_score >= ?"]
    params: list = [min_score]
    if market in ('US', 'KR'):
        where.append("market = ?"); params.append(market)
    if qtype == 'etf':
        where.append("quote_type = 'ETF'")
    elif qtype == 'innov':
        where.append("quote_type = 'INNOV'")
    elif qtype == 'stock':
        where.append("quote_type NOT IN ('ETF','INNOV')")
    if not include_failed:
        where.append("gate_pass = 1")
    order = {'score': 'composite_score DESC',
             'completeness': 'data_completeness DESC, composite_score DESC',
             'roe': 'roe DESC'}.get(sort, 'composite_score DESC')
    sql = ("SELECT * FROM discovery_scores WHERE " + " AND ".join(where) +
           f" ORDER BY gate_pass DESC, {order} LIMIT ? OFFSET ?")
    params += [max(1, min(limit, 200)), max(0, offset)]
    with _db() as conn:
        rows = [dict(r) for r in conn.execute(sql, params).fetchall()]
        cnt_row = conn.execute(
            "SELECT COUNT(*) c, MAX(computed_at) mx FROM discovery_scores "
            "WHERE " + " AND ".join(where), params[:len(params) - 2]).fetchone()
        # 캐시된 AI 심층 분석의 '추천(매수/보유/매도)'을 행에 합류 — 점수와 AI 판단을
        # 한눈에 화해시키기 위함(정량 점수는 그대로 보존; AI는 별개 신호로 병기).
        uniq = sorted({r['ticker'].upper() for r in rows})
        ai_map: dict = {}
        if uniq:
            ph = " OR ".join(["cache_key LIKE ?"] * len(uniq))
            for ar in conn.execute(
                    "SELECT cache_key, value_json, computed_at FROM ai_cache WHERE " + ph,
                    [f"stock_v2:{t}:%" for t in uniq]).fetchall():
                parts = ar['cache_key'].split(':')
                if len(parts) < 2:
                    continue
                tk = parts[1].upper()
                prev = ai_map.get(tk)
                if prev is None or ar['computed_at'] > prev[1]:
                    try:
                        reco = (json.loads(ar['value_json']) or {}).get('recommendation')
                    except Exception:
                        reco = None
                    ai_map[tk] = (reco, ar['computed_at'])
        for r in rows:
            info = ai_map.get(r['ticker'].upper())
            r['ai_reco'] = info[0] if info else None
            r['ai_at'] = info[1] if info else None
    return {'items': rows, 'total': cnt_row['c'] if cnt_row else 0,
            'computed_at': cnt_row['mx'] if cnt_row else None}


# ─── Web Push (V2) — VAPID + 구독 + 발송 ───────────────────────────
# 인앱 알림(V1, notifications 테이블)에 더해 브라우저가 닫혀 있어도 도달하는 푸시.
# VAPID 키는 최초 호출 시 1회 생성해 settings에 저장(cron_secret 패턴과 동일).
PUSH_VAPID_SUB = 'mailto:rising.yu@gmail.com'   # VAPID claims sub (연락처)

def _vapid_private_for_webpush(priv_pem: str) -> str:
    """PEM 개인키 → **raw base64url(32바이트)**.

    2026-10-28, 실측으로 확정한 것:
    pywebpush 는 `vapid_private_key` 가 문자열이면 `py_vapid.Vapid.from_string()` 에
    넘긴다. 그런데 from_string 은 PEM 을 **DER 로 착각해 base64 디코딩**을 시도하고
    `ValueError: Could not deserialize key data ... ASN.1 parsing error` 로 죽는다.

        from_string(PEM)            → FAIL
        from_string(raw b64url 32B) → OK      ← 이것을 쓴다
        from_string(DER b64url)     → OK
        from_pem(PEM)               → OK      (pywebpush 가 부르지 않는 경로)

    **키 자체는 멀쩡하다.** 넘기는 형식만 틀렸다. 그래서 키를 다시 만들 필요도,
    기기가 재구독할 필요도 없다 — 공개키가 그대로이므로 기존 구독이 그대로 유효하다.
    DB 에는 PEM 을 그대로 둔다(다른 코드가 읽을 수 있으므로). 변환은 보낼 때만 한다.
    """
    import base64
    from cryptography.hazmat.primitives import serialization
    pk = serialization.load_pem_private_key(priv_pem.encode(), password=None)
    raw = pk.private_numbers().private_value.to_bytes(32, 'big')
    return base64.urlsafe_b64encode(raw).rstrip(b'=').decode()


def _vapid_usable(priv: str) -> bool:
    """이 개인키를 **실제로 로드해 본다.**

    2026-10-28: 저장된 키가 있다는 것과 그 키를 쓸 수 있다는 것은 다른 사실이었다.
    운영에서 발송이 전부 `ValueError: Could not deserialize key data` 로 죽고 있었는데,
    `_get_vapid()` 는 값이 있다는 이유로 그대로 돌려주고 있었다. 그래서 알림은
    조용히 한 건도 가지 않았다 — 구독도 멀쩡하고 권한도 멀쩡한 채로.

    있는지 묻지 말고 되는지 돌려 볼 것. 검증은 실행으로 한다.
    """
    if not priv or not priv.strip():
        return False
    try:
        from cryptography.hazmat.primitives import serialization
        serialization.load_pem_private_key(priv.encode(), password=None)
        return True
    except Exception:
        return False


def _get_vapid() -> tuple[str, str]:
    """(private_pem, public_app_server_key_b64url) 반환. 없거나 **못 쓰면** 재생성."""
    with _db() as conn:
        rows = {r['key']: r['value'] for r in conn.execute(
            "SELECT key, value FROM settings WHERE key IN ('vapid_private','vapid_public')"
        ).fetchall()}
    priv, pub = rows.get('vapid_private'), rows.get('vapid_public')
    if priv and pub and _vapid_usable(priv):
        return priv, pub
    if priv or pub:
        # 값은 있는데 못 쓴다 → 새로 만든다. 그러면 **기존 구독은 전부 무효**가 된다
        # (다른 공개키로 맺어진 구독이라 서버가 보낼 수 없다). 남겨 두면 클라이언트가
        # "서버에 등록돼 있다"고 믿어 재구독하지 않으므로, 여기서 같이 지운다.
        # 지우면 자가 치유(syncSubscription)가 다음 실행에서 새 키로 다시 구독한다.
        try:
            with _db() as conn:
                conn.execute("DELETE FROM push_subscriptions")
        except Exception:
            pass
    # 최초 1회 생성 (cryptography는 pywebpush 의존성으로 항상 존재)
    import base64
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.hazmat.primitives import serialization
    pk = ec.generate_private_key(ec.SECP256R1())
    priv = pk.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption()).decode()
    raw_pub = pk.public_key().public_bytes(
        serialization.Encoding.X962,
        serialization.PublicFormat.UncompressedPoint)
    pub = base64.urlsafe_b64encode(raw_pub).rstrip(b'=').decode()
    with _db() as conn:
        conn.execute("INSERT OR REPLACE INTO settings (key, value) VALUES (?,?)",
                     ('vapid_private', priv))
        conn.execute("INSERT OR REPLACE INTO settings (key, value) VALUES (?,?)",
                     ('vapid_public', pub))
    return priv, pub

def _send_push(user_id: str, title: str, body: str, url: str = '/',
               tag: str = '', errors: list = None) -> int:
    """user_id의 모든 구독에 푸시 발송. 만료 구독(404/410)은 정리. 발송 성공 수 반환.
    실패해도 호출부(알림 INSERT 등)에 영향 없도록 전부 격리.

    payload.badge = 미확인 알림 수 → SW가 navigator.setAppBadge()로 앱 아이콘에 표시.
    payload.tag  = 알림 그룹 키. 종목별로 다르게 주어야 여러 건이 겹치지 않고 쌓인다
                   (같은 tag면 OS가 이전 알림을 '교체' → 안드로이드 런처 뱃지가 1에서 안 늘어남).
    """
    # 2026-10-28: 이 함수는 실패 사유를 **전부 버리고** 0 만 돌려주고 있었다.
    # 그래서 "서버에 2대가 등록돼 있는데 발송 0건"이라는 상태가 생겼을 때,
    # 라이브러리가 없는 건지 VAPID 가 틀린 건지 푸시 서비스가 거절한 건지
    # **구분할 방법이 없었다.** errors 리스트를 받으면 거기에 사유를 적는다.
    # 호출부 대부분은 errors 를 넘기지 않으므로 동작은 그대로다.
    def _err(msg):
        if errors is not None:
            errors.append(str(msg)[:200])

    try:
        from pywebpush import webpush, WebPushException
    except Exception as e:
        _err(f'pywebpush 임포트 실패 — {type(e).__name__}: {e}')
        return 0
    try:
        priv, _ = _get_vapid()
        # PEM 을 그대로 넘기면 py_vapid 가 DER 로 착각해 깨진다(위 함수 주석 참조).
        priv = _vapid_private_for_webpush(priv)
    except Exception as e:
        _err(f'VAPID 키를 읽지 못했습니다 — {type(e).__name__}: {e}')
        return 0
    with _db() as conn:
        subs = conn.execute(
            "SELECT endpoint, p256dh, auth FROM push_subscriptions WHERE user_id=?",
            (user_id,)
        ).fetchall()
        if not subs:
            _err('이 사용자 앞으로 등록된 구독이 없습니다')
            return 0
        badge = conn.execute(
            "SELECT COUNT(*) AS n FROM notifications "
            "WHERE user_id=? AND read_at IS NULL", (user_id,)
        ).fetchone()['n']
    payload = json.dumps({'title': title, 'body': body, 'url': url,
                          'badge': int(badge), 'tag': tag or 'daon-push'})
    sent, dead = 0, []
    for s in subs:
        try:
            webpush(
                subscription_info={
                    'endpoint': s['endpoint'],
                    'keys': {'p256dh': s['p256dh'], 'auth': s['auth']},
                },
                data=payload,
                vapid_private_key=priv,
                vapid_claims={'sub': PUSH_VAPID_SUB},  # 매 호출 새 dict (라이브러리가 변형)
                timeout=10,
            )
            sent += 1
        except WebPushException as e:
            code = getattr(getattr(e, 'response', None), 'status_code', None)
            if code in (404, 410):       # 만료/해지된 구독
                dead.append(s['endpoint'])
                _err(f'{code} 만료된 구독 — 삭제함 ({s["endpoint"][:40]}…)')
            else:
                # 401/403 은 VAPID 키·claims 문제, 413 은 payload 초과.
                # 여기서 조용히 넘어가면 '멀쩡한데 안 온다'가 된다.
                _err(f'WebPush {code or "?"} — {str(e)[:120]}')
        except Exception as e:
            _err(f'전송 예외 — {type(e).__name__}: {str(e)[:120]}')
    if dead:
        with _db() as conn:
            conn.executemany("DELETE FROM push_subscriptions WHERE endpoint=?",
                             [(e,) for e in dead])
    return sent

@app.get("/api/push/public_key")
def push_public_key(cu: dict = Depends(require_approved)):
    _, pub = _get_vapid()
    return {'key': pub}

class PushSubReq(BaseModel):
    endpoint: str
    keys: Dict[str, str] = {}

@app.post("/api/push/subscribe")
def push_subscribe(req: PushSubReq, cu: dict = Depends(require_approved)):
    p256dh, auth = req.keys.get('p256dh'), req.keys.get('auth')
    if not req.endpoint or not p256dh or not auth:
        raise HTTPException(400, "invalid subscription")
    with _db() as conn:
        conn.execute(
            "INSERT OR REPLACE INTO push_subscriptions "
            "(endpoint, user_id, p256dh, auth, created_at) VALUES (?,?,?,?,?)",
            (req.endpoint, cu['user_id'], p256dh, auth, time())
        )
    return {'ok': True}

class PushUnsubReq(BaseModel):
    endpoint: str

@app.get("/api/push/status")
def push_status(cu: dict = Depends(require_approved)):
    """이 사용자 앞으로 **서버에 등록된** 기기 수.

    왜 필요한가 (2026-10-28): 브라우저에 구독 객체가 있다는 것과 서버가 보낼 주소를
    가지고 있다는 것은 **다른 사실**이다. 그런데 진단 화면은 앞의 것만 보고
    '구독: 있음'이라 적고 있었다. 실제로 오너 폰이 그 상태였다 —
    브라우저는 구독 있음, 서버는 0대, 알림 100건이 앱 안에만 쌓였다.

    서버가 구독을 지우는 경로가 있다: 푸시 서비스가 404/410 을 주면 죽은 구독으로
    보고 삭제한다(_push_send). 그때 **브라우저 쪽 구독은 그대로 남는다.**
    클라이언트가 자기 구독만 보고 '켜짐'이라 믿으면 재등록을 하지 않으므로,
    이 어긋남은 **스스로 낫지 않는다.**
    """
    with _db() as conn:
        n = conn.execute("SELECT COUNT(*) c FROM push_subscriptions WHERE user_id=?",
                         (cu['user_id'],)).fetchone()['c']
    return {'devices': n}


@app.post("/api/push/unsubscribe")
def push_unsubscribe(req: PushUnsubReq, cu: dict = Depends(require_approved)):
    with _db() as conn:
        conn.execute("DELETE FROM push_subscriptions WHERE endpoint=? AND user_id=?",
                     (req.endpoint, cu['user_id']))
    return {'ok': True}

@app.post("/api/push/test")
def push_test(cu: dict = Depends(require_approved)):
    """본인에게 테스트 푸시 1건 — 구독/발송 동작 검증용.

    2026-10-28: `sent` 만 돌려주던 때는 "서버 등록 2대 / 발송 0건"이라는 상태를
    설명할 수 없었다. 원인이 라이브러리인지 VAPID 인지 푸시 서비스 거절인지
    화면에서 구분이 안 됐다. 이제 실패 사유를 그대로 실어 보낸다 —
    테스트는 **왜 안 되는지 말해 주는 것**이 본래 일이다.
    """
    errs = []
    sent = _send_push(cu['user_id'], '다온 알림 테스트',
                      '푸시 알림이 정상 동작합니다. 🎉', '/', errors=errs)
    with _db() as conn:
        n = conn.execute("SELECT COUNT(*) c FROM push_subscriptions WHERE user_id=?",
                         (cu['user_id'],)).fetchone()['c']
    return {'ok': True, 'sent': sent, 'devices': n, 'errors': errs}


# ─── 목표 기반 포트폴리오 (Goal-Based Investing) ───────────────────
# MVP: 결정론 모델(Kasten 2013 — 동일 입력이면 몬테카를로와 고도 상관).
# 위험=변동성이 아니라 '목표 시점 미달 가능성'. ⚠️ 추정치·투자자문 아님(프론트 고지).
def _norm_cdf(x: float) -> float:
    return 0.5 * (1.0 + math.erf(x / math.sqrt(2.0)))

def _current_net_worth_krw(uid: str) -> float:
    """현재 총 자산(KRW). 최신 Net Worth 스냅샷 우선(자산추이와 일치), 없으면 라이브 계산."""
    with _db() as conn:
        row = conn.execute(
            "SELECT total_krw FROM net_worth_snapshots WHERE user_id=? "
            "ORDER BY snapshot_date DESC LIMIT 1", (uid,)
        ).fetchone()
    if row and row['total_krw']:
        return float(row['total_krw'])
    with _db() as conn:
        rows = conn.execute(
            "SELECT ticker, avg_price, quantity FROM portfolios WHERE user_id=?", (uid,)
        ).fetchall()
    usd_krw, total = 1380.0, 0.0
    for h in rows:
        qty = float(h['quantity'] or 0); avg = float(h['avg_price'] or 0)
        if qty <= 0:
            continue
        is_us = not is_kr(h['ticker'])
        p = (_price_fast(h['ticker']) if is_us else _kr_price(h['ticker'])) or {}
        cur = float(p.get('current_price') or avg)
        total += qty * cur * (usd_krw if is_us else 1.0)
    return total

def _months_until(date_str: str) -> int:
    try:
        parts = [int(x) for x in str(date_str).split('-')[:2]]
        now = datetime.now()
        return max(1, (parts[0] - now.year) * 12 + (parts[1] - now.month))
    except Exception:
        return 1

# 80% 신뢰구간(10~90 백분위)의 한쪽 z-점수. Φ(1.2816)=0.90.
_Z_80 = 1.2816

def _required_cagr(current_value: float, monthly: float, months: int, target: float):
    """목표(target)에 도달하기 위해 필요한 연복리수익률(CAGR)을 역산.
    적립식 미래가치 FV(현재가·월납입·기간·r)=target 을 만족하는 연수익률 r을 이분법으로 푼다.
    (FV는 r에 대해 단조증가 → 이분법 안정). 현재가+적립만으로 이미 목표 초과면 음수, 1년 +100%로도
    불가하면 None. 사용자 입력만으로 계산되는 순수 함수(멀티테넌트 — 개인값 하드코딩 없음)."""
    if months <= 0 or target <= 0:
        return None
    def fv(annual):
        rm = (1.0 + annual) ** (1.0 / 12.0) - 1.0
        if abs(rm) < 1e-12:
            return current_value + monthly * months
        return current_value * (1.0 + rm) ** months + monthly * (((1.0 + rm) ** months - 1.0) / rm)
    lo, hi = -0.90, 1.00            # -90% ~ +100%/yr 탐색 범위
    if fv(hi) < target:
        return None                 # 연 100%로도 도달 불가
    if fv(lo) >= target:
        return lo
    for _ in range(80):
        mid = (lo + hi) / 2.0
        if fv(mid) < target:
            lo = mid
        else:
            hi = mid
    return round((lo + hi) / 2.0, 4)

def _project_goal(current_value: float, monthly: float, months: int,
                  annual_return: float, annual_vol: float, target: float) -> dict:
    """목표 달성 궤적·밴드·달성확률 추정 (결정론 + 로그정규 종가 분포).

    ── 산정 모델 (업계·학술 표준) ─────────────────────────────────────────
    1) 중앙값 경로 (Median path): 월 복리 적립식 미래가치 공식.
         FV(t) = PV·(1+r)^t + PMT·[((1+r)^t − 1) / r],  r = (1+annual_return)^(1/12) − 1
       → 결정론적 기대 경로. 적립식 미래가치(annuity FV) 표준식.
    2) 불확실성 밴드 (80% 신뢰구간): 자산가치를 기하 브라운 운동(GBM)으로 보면
       종가 V_T는 로그정규분포를 따른다. 분산은 시간에 비례(σ_T = σ·√T)하므로
       horizon이 길수록 밴드가 넓어진다(불확실성의 시간 누적 — GBM의 근본 성질).
         상단(90%) = median · exp(+1.2816·σ·√t),  하단(10%) = median · exp(−1.2816·σ·√t)
       → Betterment·Schwab·Vanguard 등 로보어드바이저 "goal projection"의 10/90 백분위
         밴드와 동일 방식. (best case는 '상위 10% 낙관 시나리오'이지 기대값이 아님)
    3) 달성확률 P(V_T ≥ target): 로그정규 누적분포(CDF).
         P = Φ( (ln(median_T) − ln(target)) / (σ·√T) )
       median_T = target이면 정확히 50%. 중앙값이 목표보다 높을수록 확률↑.
    ── 한계(정직 고지) ───────────────────────────────────────────────────
       단일 로그정규 근사(적립금 시점분산·수익률 자기상관·리밸런싱 미반영)의 결정론 MVP.
       동일 입력이면 결정론 추정이 몬테카를로와 고도로 상관한다는 결과(Kasten & Kasten,
       Journal of Financial Planning, 2013)에 근거해 MVP는 결정론 채택, MC는 후속 단계.
    참고:
      - Geometric Brownian Motion / lognormal terminal value (Hull, Options Futures
        and Other Derivatives; Luenberger, Investment Science).
      - Betterment "How we calculate projections" (10th–90th percentile cone).
      - Kasten, G. & Kasten, M. (2013) deterministic vs. Monte Carlo equivalence.
    """
    months = max(1, int(months))
    r = (1.0 + annual_return) ** (1.0 / 12.0) - 1.0
    sigma = max(0.0, annual_vol)
    path, median_final = [], current_value
    # 긴 horizon이면 다운샘플(차트 점 과다 방지) — 최대 ~120점
    step = max(1, months // 120)
    for t in range(1, months + 1):
        if abs(r) < 1e-12:
            med = current_value + monthly * t
        else:
            med = current_value * (1.0 + r) ** t + monthly * (((1.0 + r) ** t - 1.0) / r)
        median_final = med
        if t % step == 0 or t == months:
            env = math.exp(_Z_80 * sigma * math.sqrt(t / 12.0))   # 80%(10/90 백분위)
            path.append({'month': t, 'median': round(med),
                         'low': round(med / env), 'high': round(med * env)})
    T = months / 12.0
    sigT = sigma * math.sqrt(T) if T > 0 else sigma
    prob = None
    if median_final > 0 and target > 0:
        if sigT > 1e-9:
            prob = _norm_cdf((math.log(median_final) - math.log(target)) / sigT)
        else:
            prob = 1.0 if median_final >= target else 0.0
    status = ('on_track' if median_final >= target
              else 'at_risk' if median_final >= target * 0.9
              else 'off_track')
    # 밴드 폭(배수) — 사용자에게 '낙관/비관이 중앙값의 몇 배인지' 투명 고지용
    band_mult = math.exp(_Z_80 * sigma * math.sqrt(T)) if T > 0 else 1.0
    return {
        'months': months,
        'current_value': round(current_value),
        'median_final': round(median_final),
        'optimistic_final': round(median_final * band_mult),   # 상위 10% 낙관
        'pessimistic_final': round(median_final / band_mult),  # 하위 10% 비관
        'target': round(target),
        'shortfall': round(target - median_final),   # 양수=부족
        'probability': round(prob, 3) if prob is not None else None,
        'required_cagr': _required_cagr(current_value, monthly, months, target),  # 목표 달성 필요 연수익률
        'status': status,
        'path': path,
        'methodology': {
            'model': 'deterministic_median + lognormal_band',
            'confidence': 0.80,            # 10~90 백분위
            'z': _Z_80,
            'annual_return': round(annual_return, 4),
            'annual_vol': round(sigma, 4),
            'band_multiple': round(band_mult, 2),   # 낙관=중앙값×band_multiple
            'horizon_years': round(T, 2),
            'note': ('밴드는 80% 신뢰구간(상위10%~하위10%)이며 자산가치를 로그정규(GBM)로 '
                     '가정합니다. 변동성이 시간에 누적되어 horizon이 길수록 넓어집니다. '
                     '상단은 낙관 시나리오이지 기대값이 아닙니다.'),
            'refs': ['Betterment 10/90 projection', 'GBM lognormal (Hull; Luenberger)',
                     'Kasten & Kasten 2013, J. Financial Planning'],
        },
    }

class GoalReq(BaseModel):
    id: int | None = None
    name: str = '목표'
    target_amount: float
    target_date: str                       # 'YYYY-MM-DD'
    monthly_contribution: float = 0
    expected_return: float = 0.06
    volatility: float = 0.15

class GoalProjectReq(BaseModel):
    target_amount: float
    target_date: str
    monthly_contribution: float = 0
    expected_return: float = 0.06
    volatility: float = 0.15

@app.get("/api/goals")
def list_goals(cu: dict = Depends(require_approved)):
    cur_val = _current_net_worth_krw(cu['user_id'])
    with _db() as conn:
        rows = conn.execute(
            "SELECT id, name, target_amount, target_date, monthly_contribution, "
            "expected_return, volatility, created_at FROM goals WHERE user_id=? "
            "ORDER BY created_at DESC", (cu['user_id'],)
        ).fetchall()
    goals = []
    for r in rows:
        g = dict(r)
        g['projection'] = _project_goal(
            cur_val, g['monthly_contribution'], _months_until(g['target_date']),
            g['expected_return'], g['volatility'], g['target_amount'])
        goals.append(g)
    return {'goals': goals, 'current_value': round(cur_val)}

@app.post("/api/goals")
def upsert_goal(req: GoalReq, cu: dict = Depends(require_approved)):
    if req.target_amount <= 0:
        raise HTTPException(400, "목표 금액이 필요합니다")
    if not req.target_date:
        raise HTTPException(400, "목표 시점이 필요합니다")
    now = time()
    with _db() as conn:
        if req.id:
            conn.execute(
                "UPDATE goals SET name=?, target_amount=?, target_date=?, "
                "monthly_contribution=?, expected_return=?, volatility=? "
                "WHERE id=? AND user_id=?",
                (req.name, req.target_amount, req.target_date, req.monthly_contribution,
                 req.expected_return, req.volatility, req.id, cu['user_id']))
            return {'ok': True, 'id': req.id, 'updated': True}
        cur = conn.execute(
            "INSERT INTO goals (user_id, name, target_amount, target_date, "
            "monthly_contribution, expected_return, volatility, created_at) "
            "VALUES (?,?,?,?,?,?,?,?)",
            (cu['user_id'], req.name, req.target_amount, req.target_date,
             req.monthly_contribution, req.expected_return, req.volatility, now))
        return {'ok': True, 'id': cur.lastrowid, 'created': True}

@app.delete("/api/goals/{goal_id}")
def delete_goal(goal_id: int, cu: dict = Depends(require_approved)):
    with _db() as conn:
        conn.execute("DELETE FROM goals WHERE id=? AND user_id=?",
                     (goal_id, cu['user_id']))
    return {'ok': True}

@app.post("/api/goals/project")
def project_goal_preview(req: GoalProjectReq, cu: dict = Depends(require_approved)):
    """저장 전 실시간 미리보기. 현재 Net Worth는 서버 계산."""
    cur_val = _current_net_worth_krw(cu['user_id'])
    return {'current_value': round(cur_val),
            'projection': _project_goal(
                cur_val, req.monthly_contribution, _months_until(req.target_date),
                req.expected_return, req.volatility, req.target_amount)}


# ─── 알림 트리거 cron (모든 활성 알림 가격 체크) ────────────────────
class TriggerReq(BaseModel):
    cron_secret: str = ''

@app.post("/api/cron/check_alerts")
def cron_check_alerts(req: TriggerReq):
    """서버 cron이 5~10분 간격으로 호출. 모든 user × 활성 alert × 현재가 비교 → 트리거.
    cron_secret은 settings에서 검증."""
    secret = ''
    with _db() as conn:
        row = conn.execute(
            "SELECT value FROM settings WHERE key='cron_secret'"
        ).fetchone()
        if row: secret = row['value']
    if not secret:
        # 최초 호출 시 자동 생성
        secret = secrets.token_hex(24)
        with _db() as conn:
            conn.execute(
                "INSERT OR REPLACE INTO settings (key, value) VALUES (?,?)",
                ('cron_secret', secret)
            )
        return {'error': 'cron_secret 초기화. 다시 호출 필요.', 'set': True}
    if req.cron_secret != secret:
        raise HTTPException(403, "invalid cron secret")

    now = time()
    cutoff = now - 24 * 3600   # 24h 안에 트리거된 건 재발화 안 함
    with _db() as conn:
        rows = conn.execute(
            "SELECT id, user_id, ticker, name, target_high, target_low "
            "FROM price_alerts "
            "WHERE enabled=1 AND (triggered_at IS NULL OR triggered_at < ?)",
            (cutoff,)
        ).fetchall()

    quotes: dict = {}          # ticker -> 시세 dict (목표가 스캔·급등락 스캔 공용)

    if not rows:
        move = _run_move_scan(now, quotes)
        return {'checked': 0, 'triggered': 0, 'move': move,
                'index': _run_index_scan(now)}

    # 티커별 그룹핑하여 가격 일괄 조회
    tickers = sorted({r['ticker'] for r in rows})
    prices: dict = {}
    for tkr in tickers:
        p = _quote_for_alert(tkr, quotes)
        cur = p.get('current_price')
        if cur is not None:
            prices[tkr] = float(cur)

    triggered = 0
    pushed: list = []   # (user_id, ticker, msg) — 커밋 후 Web Push 발송 대상
    with _db() as conn:
        for r in rows:
            cur = prices.get(r['ticker'])
            if cur is None: continue
            hit_kind, target = None, None
            if r['target_high'] is not None and cur >= float(r['target_high']):
                hit_kind, target = 'high', float(r['target_high'])
            elif r['target_low'] is not None and cur <= float(r['target_low']):
                hit_kind, target = 'low', float(r['target_low'])
            if not hit_kind: continue
            msg = (f"{r['name'] or r['ticker']} "
                   + (f"목표가 ${target:.2f} 도달 (현재 ${cur:.2f})"
                      if hit_kind == 'high'
                      else f"손절가 ${target:.2f} 하회 (현재 ${cur:.2f})"))
            conn.execute(
                "INSERT INTO notifications (user_id, ticker, name, kind, "
                "       target_price, current_price, message, created_at) "
                "VALUES (?,?,?,?,?,?,?,?)",
                (r['user_id'], r['ticker'], r['name'], hit_kind,
                 target, cur, msg, now)
            )
            conn.execute(
                "UPDATE price_alerts SET triggered_at=? WHERE id=?",
                (now, r['id'])
            )
            triggered += 1
            pushed.append((r['user_id'], r['ticker'], msg))

    # 인앱 알림 INSERT 후 Web Push 발송 (DB 커밋 이후, 실패해도 격리)
    # tag는 종목별로 분리 — 같은 tag면 OS가 알림을 교체해 뱃지가 안 쌓인다
    for uid, tkr, msg in pushed:
        _send_push(uid, '다온 가격 알림', msg, '/', tag=f'target-{tkr}')

    move = _run_move_scan(now, quotes)
    return {'checked': len(rows), 'triggered': triggered,
            'unique_tickers': len(tickers), 'move': move,
            'index': _run_index_scan(now)}


def _quote_for_alert(ticker: str, cache: dict) -> dict:
    """알림 스캔용 시세 1건 (KR/US 분기 + 호출 내 메모이즈). 실패는 빈 dict."""
    if ticker in cache:
        return cache[ticker]
    q: dict = {}
    try:
        q = (_kr_price(ticker) if is_kr(ticker)
             else _price_fast(ticker)) or {}
    except Exception:
        q = {}
    cache[ticker] = q
    return q


def _run_index_scan(now: float) -> dict:
    """상단 마켓바 지수의 일간 변동률이 지수별 임계를 넘으면 알림.

    시세는 `_market_data()`(TTL 300초) 를 그대로 쓴다 — 대시보드가 이미 5분마다
    받아 두는 값이라 추가 호출 비용이 거의 없다.
    급등락 스캔과 같은 15분 게이트지만 키를 따로 둔다(한쪽이 막아도 다른 쪽은 돈다).
    실패해도 목표가·급등락 알림에 영향 없도록 전체를 격리한다.
    """
    try:
        with _db() as conn:
            row = conn.execute(
                "SELECT value FROM settings WHERE key='index_scan_at'").fetchone()
            last = float(row['value']) if row and row['value'] else 0.0
            if now - last < INDEX_SCAN_INTERVAL:
                return {'skipped': 'throttled'}
            conn.execute(
                "INSERT OR REPLACE INTO settings (key, value) VALUES (?,?)",
                ('index_scan_at', str(now)))

        market = _market_data() or []
        quotes = {m['ticker']: m for m in market if m.get('ticker')}
        if not quotes:
            return {'indices': 0, 'triggered': 0, 'note': 'no market data'}

        triggered, pushed, watched = 0, [], 0
        with _db() as conn:
            users = [r['user_id'] for r in conn.execute(
                "SELECT user_id FROM users WHERE status='approved'").fetchall()]
            for uid in users:
                if not _index_master_enabled(conn, uid):
                    continue
                rules = _index_rules_for(conn, uid)
                states = {r['ticker']: dict(r) for r in conn.execute(
                    "SELECT ticker, last_kind, last_pct FROM index_alert_state "
                    "WHERE user_id=?", (uid,)).fetchall()}
                for tkr, rule in rules.items():
                    if not rule['enabled']:
                        continue
                    q = quotes.get(tkr) or {}
                    pct, cur = q.get('pct'), q.get('price')
                    if pct is None or cur is None:
                        continue
                    watched += 1
                    thr = float(rule['threshold_pct'])
                    kind = _decide_move_alert(pct, thr, states.get(tkr))
                    if kind is None:
                        if abs(float(pct)) < thr and tkr in states:
                            conn.execute(
                                "DELETE FROM index_alert_state "
                                "WHERE user_id=? AND ticker=?", (uid, tkr))
                        continue
                    nm = rule['name']
                    msg = (f"[지수] {nm} {float(pct):+.1f}% "
                           f"{'급등' if kind == 'surge' else '급락'} · "
                           f"현재 {_fmt_index_value(tkr, cur)}")
                    conn.execute(
                        "INSERT INTO notifications (user_id, ticker, name, kind, "
                        "       target_price, current_price, message, change_pct, "
                        "       created_at) VALUES (?,?,?,?,?,?,?,?,?)",
                        (uid, tkr, nm, kind, thr, float(cur), msg, float(pct), now))
                    conn.execute(
                        "INSERT OR REPLACE INTO index_alert_state "
                        "(user_id, ticker, last_kind, last_pct, fired_at) "
                        "VALUES (?,?,?,?,?)", (uid, tkr, kind, float(pct), now))
                    triggered += 1
                    pushed.append((uid, tkr, kind, msg))

        for uid, tkr, kind, msg in pushed:
            _send_push(uid, '다온 지수 급등' if kind == 'surge' else '다온 지수 급락',
                       msg, '/', tag=f'index-{tkr}')

        return {'indices': len(quotes), 'checks': watched, 'triggered': triggered}
    except Exception as e:
        return {'error': str(e)[:200]}


# ─── 중기 자비스 — 국면이 바뀐 날에만 말한다 ──────────────────────────
# 오너 결정(2026-10-31) 두 가지가 이 함수의 모양을 정했다.
#   ① **방향을 단언하지 않고 조건을 말한다** — "하락 우위" 가 아니라
#      "셋 중 둘이 200일선을 회복하면 뒤집힌다". 틀릴 수 있는 형태라 채점이 된다.
#   ② **국면이 바뀐 날에만** 보낸다 — 나침반과 같은 규율.
# 비중이 작은 종목까지 알리면 소음이 된다. 그래서 문턱을 둔다.
MIDTERM_MIN_WEIGHT_PCT = 10.0     # 이 비중 미만 종목의 국면 전환은 알리지 않는다


def _fmt_level(ticker: str, v) -> str:
    """경계 가격 표기. 조건은 수치로 말해야 나중에 채점할 수 있다."""
    try:
        f = float(v)
    except (TypeError, ValueError):
        return '—'
    return f"\u20a9{f:,.0f}" if is_kr(ticker) else f"${f:,.2f}"


def _midterm_message(changed: list, port: dict, flip: dict | None) -> str:
    """알림 문구 — 무엇이 바뀌었나 + 무엇이 바뀌면 또 바뀌나.

    한 덩어리로 뭉치지 않는다(design.md R6): 문장마다 줄바꿈한다.
    """
    lines = []
    for c in changed:
        lines.append(f"{c['name']} {c['prev']} → {c['phase']}")
    side = port.get('phases') or {}
    below = round((side.get('추세 이탈', 0) or 0) + (side.get('하락추세', 0) or 0), 1)
    lines.append(f"보유의 {below}%가 200일선 아래 (파악 {port.get('covered_weight_pct', 0)}%)")
    if flip:
        names = ' · '.join(
            f"{n['name']} {_fmt_level(n['ticker'], n['level'])}" for n in flip['need'])
        verb = '회복하면' if flip['direction'] == 'up' else '이탈하면'
        lines.append(f"생각을 바꿀 조건 — {names} {verb} '{flip['side']}' 과반이 깨진다")
    return '\n'.join(lines)


def _run_midterm_scan(now: float) -> dict:
    """보유 종목의 중기 국면을 훑어 **바뀐 사용자에게만** 알린다.

    일 1회 cron 이 부른다. 전체를 try/except 로 격리한다 — 실패해도 다른 알림에
    영향이 없어야 한다.
    """
    try:
        with _db() as conn:
            users = [r['user_id'] for r in conn.execute(
                "SELECT user_id FROM users WHERE status='approved'").fetchall()]

        notified, scanned, pushed = 0, 0, []
        for uid in users:
            if _is_demo({'user_id': uid}):
                continue
            try:
                data = get_midterm_regime(cu={'user_id': uid})
            except Exception:
                continue
            items = data.get('items') or []
            if not items:
                continue
            scanned += 1
            total = sum(float(i.get('weight') or 0) for i in items) or 0.0
            if total <= 0:
                continue

            with _db() as conn:
                prev = {r['ticker']: r['phase'] for r in conn.execute(
                    "SELECT ticker, phase FROM midterm_state WHERE user_id=?",
                    (uid,)).fetchall()}
                changed = []
                for i in items:
                    ph = (i.get('regime') or {}).get('phase')
                    if not ph:
                        continue
                    was = prev.get(i['ticker'])
                    if was == ph:
                        continue
                    conn.execute(
                        "INSERT OR REPLACE INTO midterm_state "
                        "(user_id, ticker, phase, changed_at) VALUES (?,?,?,?)",
                        (uid, i['ticker'], ph, now))
                    # 첫 관측은 '바뀐 것'이 아니다 — 기준선만 깔고 조용히 넘어간다.
                    if was is None:
                        continue
                    wpct = float(i.get('weight') or 0) / total * 100
                    if wpct < MIDTERM_MIN_WEIGHT_PCT:
                        continue
                    changed.append({'ticker': i['ticker'],
                                    'name': i.get('name') or i['ticker'],
                                    'prev': was, 'phase': ph,
                                    'weight_pct': round(wpct, 1)})

            if not changed:
                continue

            msg = _midterm_message(changed, data.get('portfolio') or {},
                                   flip_requirement(items))
            head = changed[0]
            with _db() as conn:
                conn.execute(
                    "INSERT INTO notifications (user_id, ticker, name, kind, "
                    "       current_price, message, created_at) "
                    "VALUES (?,?,?,?,?,?,?)",
                    (uid, head['ticker'], head['name'], 'midterm',
                     (items[0].get('regime') or {}).get('price'), msg, now))
            notified += 1
            pushed.append((uid, msg))

        for uid, msg in pushed:
            _send_push(uid, '다온 중기 국면이 바뀌었습니다',
                       msg.split('\n')[0], '/', tag='midterm')

        return {'users': scanned, 'notified': notified}
    except Exception as e:
        return {'error': str(e)[:200]}


class MidtermScanReq(BaseModel):
    cron_secret: str = ''

@app.post("/api/cron/midterm_scan")
def cron_midterm_scan(req: MidtermScanReq):
    """일 1회 — 중기 국면이 바뀐 사용자에게만 알린다."""
    with _db() as conn:
        row = conn.execute(
            "SELECT value FROM settings WHERE key='cron_secret'").fetchone()
    secret = row['value'] if row else ''
    if not secret or req.cron_secret != secret:
        raise HTTPException(403, "invalid cron secret")
    return _run_midterm_scan(time())


def _run_move_scan(now: float, quotes: dict) -> dict:
    """보유·관심 종목의 일간 변동률이 사용자 임계(기본 ±5%)를 넘으면 알림.

    5분 cron 중 MOVE_SCAN_INTERVAL(15분)마다 1회만 실제 스캔 — 시세 호출 비용 억제.
    실패해도 목표가 알림에 영향 없도록 전체를 격리한다.
    """
    try:
        with _db() as conn:
            row = conn.execute(
                "SELECT value FROM settings WHERE key='move_scan_at'").fetchone()
            last = float(row['value']) if row and row['value'] else 0.0
            if now - last < MOVE_SCAN_INTERVAL:
                return {'skipped': 'throttled'}
            conn.execute(
                "INSERT OR REPLACE INTO settings (key, value) VALUES (?,?)",
                ('move_scan_at', str(now)))

        # 1) 사용자별 감시 대상 수집 (보유 quantity>0 + 관심)
        with _db() as conn:
            users = [r['user_id'] for r in conn.execute(
                "SELECT user_id FROM users WHERE status='approved'").fetchall()]
            watch: dict = {}          # user_id -> {ticker: (name, origin)}
            for uid in users:
                prefs = _move_prefs_row(conn, uid)
                if not prefs['enabled']:
                    continue
                # KR 종목은 A접두 유무가 달라도 같은 종목이므로 정규화 키로 합친다.
                # (실제 사용자 데이터에 '381170'과 'A381170'이 함께 있어, 합치지 않으면
                #  같은 종목 알림이 2건 발송되고 시세도 2번 조회된다.)
                items: dict = {}          # 정규화키 -> (대표티커, 이름, 출처)
                if prefs['scope'] in ('both', 'holdings'):
                    for r in conn.execute(
                        "SELECT ticker, name FROM portfolios "
                        "WHERE user_id=? AND quantity>0", (uid,)).fetchall():
                        items[kr_code(r['ticker'])] = (
                            r['ticker'], r['name'] or r['ticker'], '보유')
                if prefs['scope'] in ('both', 'watchlist'):
                    for r in conn.execute(
                        "SELECT ticker, name FROM watchlist WHERE user_id=?",
                        (uid,)).fetchall():
                        items.setdefault(kr_code(r['ticker']), (
                            r['ticker'], r['name'] or r['ticker'], '관심'))
                if items:
                    watch[uid] = {'prefs': prefs, 'items': items}

        if not watch:
            return {'users': 0, 'triggered': 0}

        # 2) 티커 합집합 1회 조회 (목표가 스캔에서 이미 받은 건 재사용)
        universe = sorted({v[0] for w in watch.values() for v in w['items'].values()})
        truncated = 0
        if len(universe) > MOVE_SCAN_MAX_TICKERS:
            truncated = len(universe) - MOVE_SCAN_MAX_TICKERS
            universe = universe[:MOVE_SCAN_MAX_TICKERS]
        for tkr in universe:
            _quote_for_alert(tkr, quotes)

        # 3) 판정 + 알림 INSERT
        triggered, pushed = 0, []
        with _db() as conn:
            for uid, w in watch.items():
                thr = w['prefs']['threshold_pct']
                states = {r['ticker']: dict(r) for r in conn.execute(
                    "SELECT ticker, last_kind, last_pct FROM move_alert_state "
                    "WHERE user_id=?", (uid,)).fetchall()}
                # key=정규화 티커(상태·중복 판정용), tkr=대표 티커(시세·표시용)
                for key, (tkr, nm, origin) in w['items'].items():
                    q = quotes.get(tkr) or {}
                    pct, cur = q.get('change_pct'), q.get('current_price')
                    if pct is None or cur is None:
                        continue
                    kind = _decide_move_alert(pct, thr, states.get(key))
                    if kind is None:
                        if abs(float(pct)) < thr and key in states:
                            conn.execute(
                                "DELETE FROM move_alert_state "
                                "WHERE user_id=? AND ticker=?", (uid, key))
                        continue
                    kr_flag = is_kr(tkr)
                    price_s = (f"₩{int(round(float(cur))):,}" if kr_flag
                               else f"${float(cur):,.2f}")
                    msg = (f"[{origin}] {nm} {float(pct):+.1f}% "
                           f"{'급등' if kind == 'surge' else '급락'} · 현재 {price_s}")
                    conn.execute(
                        "INSERT INTO notifications (user_id, ticker, name, kind, "
                        "       target_price, current_price, message, change_pct, "
                        "       created_at) VALUES (?,?,?,?,?,?,?,?,?)",
                        (uid, tkr, nm, kind, thr, float(cur), msg, float(pct), now))
                    conn.execute(
                        "INSERT OR REPLACE INTO move_alert_state "
                        "(user_id, ticker, last_kind, last_pct, fired_at) "
                        "VALUES (?,?,?,?,?)", (uid, key, kind, float(pct), now))
                    triggered += 1
                    pushed.append((uid, tkr, kind, msg))

        for uid, tkr, kind, msg in pushed:
            _send_push(uid, '다온 급등 알림' if kind == 'surge' else '다온 급락 알림',
                       msg, '/', tag=f'move-{tkr}')

        out = {'users': len(watch), 'tickers': len(universe), 'triggered': triggered}
        if truncated:
            out['truncated'] = truncated   # 상한 초과로 스캔에서 제외된 티커 수
        return out
    except Exception as e:
        return {'error': str(e)[:200]}


# ─── 실적발표 전날 알림 (cron, 하루 1회) ───────────────────────────
# 왜 '전날'인가 — 발표 당일 아침에 알려주면 이미 시간외로 움직인 뒤인 경우가 많고,
# 일주일 전에 알려주면 잊는다. 하루 전이 "확인하고 결정할 수 있는" 유일한 창이다.
# 왜 보유·관심만인가 — 알림이 늘수록 쓸모가 준다. 전 종목을 알리면 끄게 된다.
EARNINGS_SCAN_MAX_USERS   = 50     # 서버 cron 상한 — 사용자가 늘면 이 줄이 비용을 정한다
EARNINGS_SCAN_MAX_TICKERS = 200


def _earnings_due_date(events: list, today: str) -> str | None:
    """events 중 '내일' 발표가 있으면 그 날짜를 돌려준다. 없으면 None.

    today 는 KST 'YYYY-MM-DD'. 순수 함수라 테스트가 날짜를 고정할 수 있다.
    yfinance 는 과거 발표일도 함께 주므로 미래만 본다.
    """
    from datetime import timedelta as _td
    try:
        tomorrow = (datetime.strptime(today, '%Y-%m-%d') + _td(days=1)).strftime('%Y-%m-%d')
    except Exception:
        return None
    for e in events or []:
        if str(e.get('date') or '')[:10] == tomorrow:
            return tomorrow
    return None


def _run_earnings_scan(now: float) -> dict:
    """보유·관심 종목 중 내일 실적을 발표하는 것이 있으면 알림 + 푸시. 하루 1회.

    중복 방지는 earnings_alert_state(user_id, ticker, earn_date) — 같은 발표일로
    두 번 보내지 않는다. 실패해도 다른 cron 에 영향이 없도록 전체를 격리한다.
    """
    try:
        today = _kst_today_str()
        with _db() as conn:
            row = conn.execute(
                "SELECT value FROM settings WHERE key='earnings_scan_day'").fetchone()
            if row and row['value'] == today:
                return {'skipped': 'already_ran_today'}
            conn.execute(
                "INSERT OR REPLACE INTO settings (key, value) VALUES (?,?)",
                ('earnings_scan_day', today))

            # 푸시 구독이 있는 승인 사용자만 — 받을 수 없는 사람 몫까지 조회하지 않는다.
            users = [r['user_id'] for r in conn.execute(
                "SELECT DISTINCT u.user_id FROM users u "
                "JOIN push_subscriptions p ON p.user_id = u.user_id "
                "WHERE u.status='approved' LIMIT ?",
                (EARNINGS_SCAN_MAX_USERS,)).fetchall()]
            watch: dict = {}         # user_id -> {대표티커: 이름}
            for uid in users:
                items: dict = {}
                for r in conn.execute(
                    "SELECT ticker, name FROM portfolios "
                    "WHERE user_id=? AND quantity>0", (uid,)).fetchall():
                    items[r['ticker']] = r['name'] or r['ticker']
                for r in conn.execute(
                    "SELECT ticker, name FROM watchlist WHERE user_id=?",
                    (uid,)).fetchall():
                    items.setdefault(r['ticker'], r['name'] or r['ticker'])
                if items:
                    watch[uid] = items

        if not watch:
            return {'users': 0, 'sent': 0}

        universe = sorted({t for items in watch.values() for t in items})
        truncated = max(0, len(universe) - EARNINGS_SCAN_MAX_TICKERS)
        universe = universe[:EARNINGS_SCAN_MAX_TICKERS]

        due: dict = {}               # ticker -> 발표일
        ex = _cf.ThreadPoolExecutor(max_workers=min(len(universe), 16))
        try:
            futs = {ex.submit(_fetch_earnings_all, t): t for t in universe}
            for fut in _as_completed_safe(futs, timeout=60):
                t = futs[fut]
                try:
                    d = _earnings_due_date(fut.result(timeout=0), today)
                except Exception:
                    d = None
                if d:
                    due[t] = d
        except Exception:
            pass
        finally:
            ex.shutdown(wait=False, cancel_futures=True)

        if not due:
            return {'users': len(watch), 'tickers': len(universe), 'sent': 0}

        pushed = []
        with _db() as conn:
            for uid, items in watch.items():
                for tkr, nm in items.items():
                    d = due.get(tkr)
                    if not d:
                        continue
                    already = conn.execute(
                        "SELECT 1 FROM earnings_alert_state "
                        "WHERE user_id=? AND ticker=? AND earn_date=?",
                        (uid, tkr, d)).fetchone()
                    if already:
                        continue
                    msg = f"{nm} 실적 발표가 내일({d[5:]})입니다"
                    conn.execute(
                        "INSERT INTO notifications (user_id, ticker, name, kind, "
                        "       message, created_at) VALUES (?,?,?,?,?,?)",
                        (uid, tkr, nm, 'earnings', msg, now))
                    conn.execute(
                        "INSERT OR REPLACE INTO earnings_alert_state "
                        "(user_id, ticker, earn_date, fired_at) VALUES (?,?,?,?)",
                        (uid, tkr, d, now))
                    pushed.append((uid, tkr, msg))

        for uid, tkr, msg in pushed:
            _send_push(uid, '다온 실적 알림', msg, '/', tag=f'earnings-{tkr}')

        out = {'users': len(watch), 'tickers': len(universe), 'sent': len(pushed)}
        if truncated:
            out['truncated'] = truncated
        return out
    except Exception as e:
        return {'error': str(e)[:200]}


@app.post("/api/cron/earnings_alerts")
def cron_earnings_alerts(req: TriggerReq):
    """서버 cron 이 하루 1회 호출(KST 08:00 권장). cron_secret 은 settings 에서 검증."""
    secret = ''
    with _db() as conn:
        row = conn.execute(
            "SELECT value FROM settings WHERE key='cron_secret'").fetchone()
        if row: secret = row['value']
    if not secret or req.cron_secret != secret:
        raise HTTPException(403, "invalid cron secret")
    return _run_earnings_scan(time())


# ─── AI 주간 리밸런싱 리포트 (cron, 주 1회) ────────────────────────
PROSE_SYSTEM = (
    "You are a financial analyst AI writing in KOREAN. "
    "Respond with PLAIN TEXT bullet lines only. "
    "Do NOT use JSON. Do NOT use markdown code blocks. Do NOT add greetings or preamble."
)


def _prose_from_ai_text(text: str) -> str:
    """알림 문구로 쓸 **사람이 읽는 글**을 만든다.

    2026-11-02 사고: 주간 리밸런싱 알림에 ```json {"portfolio_review": ...}``` 가
    통째로 찍혔다. 원인은 `_call_claude` 의 시스템 프롬프트가 JSON 을 강제한 것인데,
    그것만 고치면 **모델이 다시 JSON 을 뱉는 날** 같은 화면이 또 나온다.
    그래서 여기서 한 번 더 막는다 — JSON 이 와도 글로 바꾼다.

    규칙은 하나: **사용자에게 중괄호를 보여주지 않는다.**
    """
    if not text:
        return ''
    t = text.strip()
    # 코드펜스 제거
    t = re.sub(r'^```[a-zA-Z]*\s*', '', t)
    t = re.sub(r'\s*```$', '', t).strip()
    if not (t.startswith('{') or t.startswith('[')):
        return t

    try:
        data = json.loads(t)
    except Exception:
        try:
            data = _parse_claude_json(t)       # 잘린 JSON 도 여기서 살아난다
        except Exception:
            # 끝내 못 읽으면 중괄호라도 걷어내고 내보낸다
            return re.sub(r'[{}\[\]"]', ' ', t).strip()

    # 두 갈래로 모은다. '제목 + 내용' 쌍이 하나라도 있으면 **그것만** 쓴다 —
    # 안 그러면 analysis_date·total_assets 같은 머리말이 권고보다 위에 붙는다.
    # 알림은 권고를 읽으라고 보내는 것이지 리포트 제목을 읽으라고 보내는 게 아니다.
    rich: list[str] = []
    plain: list[str] = []

    def walk(node):
        if isinstance(node, dict):
            title = node.get('title') or node.get('제목')
            body = node.get('content') or node.get('내용') or node.get('description')
            if title and body:
                rich.append(f"• {title} — {body}")
                return
            for k, v in node.items():
                if str(k).startswith('_'):
                    continue
                walk(v)
        elif isinstance(node, list):
            for v in node:
                walk(v)
        elif isinstance(node, str) and node.strip():
            plain.append(f"• {node.strip()}")

    walk(data)
    return '\n'.join(rich or plain).strip()


def _weekly_rebalance_for_user(uid: str, api_key: str) -> int:
    """ai_enabled 사용자 1인의 포트폴리오를 조립 → Haiku로 리밸런싱 핵심 3가지 →
    notifications(info) INSERT + Web Push. 생성=1, 스킵/실패=0. 전부 격리."""
    with _db() as conn:
        rows = conn.execute(
            "SELECT ticker, name, avg_price, quantity, sector "
            "FROM portfolios WHERE user_id=?", (uid,)
        ).fetchall()
    holdings = [dict(r) for r in rows if float(r['quantity'] or 0) > 0]
    if len(holdings) < 2:
        return 0   # 리밸런싱 의미 최소 2종목
    usd_krw = 1380.0   # 상대 비중 계산용 (전략 엔드포인트와 동일 가정)
    enriched, total = [], 0.0
    for h in holdings:
        tkr = h['ticker']; qty = float(h['quantity']); avg = float(h['avg_price'] or 0)
        is_us = not is_kr(tkr)
        p = (_price_fast(tkr) if is_us else _kr_price(tkr)) or {}
        cur = float(p.get('current_price') or avg)
        val = qty * cur * (usd_krw if is_us else 1.0)
        total += val
        enriched.append({'tkr': tkr, 'name': h['name'] or tkr,
                         'sector': h['sector'] or '기타', 'val': val,
                         'pnl': ((cur - avg) / avg * 100 if avg > 0 else 0.0)})
    if total <= 0:
        return 0
    enriched.sort(key=lambda x: -x['val'])
    lines = [f"  [{e['tkr']}] {e['name']} | 섹터:{e['sector']} | "
             f"비중:{e['val']/total*100:.1f}% | 수익률:{e['pnl']:+.1f}%" for e in enriched]
    sec: dict = {}
    for e in enriched:
        sec[e['sector']] = sec.get(e['sector'], 0) + e['val']
    sec_lines = [f"  {k}: {v/total*100:.1f}%" for k, v in
                 sorted(sec.items(), key=lambda x: -x[1])]
    prompt = (
        "[역할] 당신은 자산배분 전문가입니다. 아래 포트폴리오를 '이번 주 리밸런싱' 관점에서 "
        "검토해 핵심 3가지를 한국어로 간결히 제시하세요. 과도한 집중·부진 종목·분산 보완 위주로, "
        "각 항목 1~2문장 불릿(•)만. 군더더기·인사말 금지.\n\n"
        f"총자산: ₩{total:,.0f}\n=== 보유 ===\n" + "\n".join(lines) +
        "\n=== 섹터 비중 ===\n" + "\n".join(sec_lines)
    )
    try:
        text = _call_claude(api_key, MODEL_LIGHT, prompt, 700, 60, job='weekly_rebalance',
                            system=PROSE_SYSTEM)
    except Exception:
        return 0
    msg = _prose_from_ai_text(text)[:900]
    if not msg:
        return 0
    now = time()
    with _db() as conn:
        conn.execute(
            "INSERT INTO notifications (user_id, ticker, name, kind, message, created_at) "
            "VALUES (?,?,?,?,?,?)",
            (uid, '', '주간 리밸런싱', 'info', msg, now)
        )
    _bump_ai_call(uid)
    _send_push(uid, '다온 주간 리밸런싱',
               msg[:110] + ('…' if len(msg) > 110 else ''), '/', tag='weekly-rebalance')
    return 1

@app.post("/api/cron/weekly_rebalance")
def cron_weekly_rebalance(req: TriggerReq):
    """주 1회 cron 호출. ai_enabled 승인 사용자별 AI 리밸런싱 리포트 생성.
    cron_secret 검증(check_alerts와 동일). 비용 제어: ai_enabled 사용자만."""
    secret = ''
    with _db() as conn:
        row = conn.execute(
            "SELECT value FROM settings WHERE key='cron_secret'"
        ).fetchone()
        if row: secret = row['value']
    if not secret or req.cron_secret != secret:
        raise HTTPException(403, "invalid cron secret")
    skip = _skip_if_manual('weekly_rebalance')
    if skip:
        return skip
    api_key = _stored_api_key()
    if not api_key:
        return {'processed': 0, 'reason': 'no_api_key'}
    with _db() as conn:
        users = conn.execute(
            "SELECT user_id FROM users WHERE ai_enabled=1 AND status='approved'"
        ).fetchall()
    processed = 0
    for u in users:
        try:
            processed += _weekly_rebalance_for_user(u['user_id'], api_key)
        except Exception:
            pass
    return {'processed': processed, 'eligible_users': len(users)}


# ─── 보유 종목 분석 일 1회 갱신 (웹 검색 기반) ──────────────────────
# 왜 필요한가: 종목 분석은 캐시가 TTL 없이 남아 있어(_get_stock_cache_by_ticker),
# 사용자가 직접 '재분석'을 누르지 않으면 몇 달 전 분석을 계속 본다. 보유 종목만큼은
# 매일 최신 뉴스·실적을 반영해 자동으로 갱신한다.
#
# 비용 통제 (서버 2코어/1GB, AI 과금) — 아래 네 겹으로 막는다:
#   ① ai_enabled 승인 사용자의 보유 종목만
#   ② 티커 기준 중복 제거 — 분석 캐시는 사용자별이 아니라 티커별 공유다
#   ③ min_age_hours(기본 20h) 안에 갱신된 티커는 건너뜀 = 사실상 '일 1회'
#   ④ max_tickers(기본 12) 상한. 초과분은 '가장 오래된 분석 먼저' 순서라
#      다음 날 자연히 순번이 돌아온다(라운드로빈)
# 1건당 대략 web_search 4회($10/1,000건 → 약 $0.04) + Sonnet 토큰.
#
# cron 등록은 서버에서 오너가 직접 (docs/deployment.md §4). 기존 작업과 시간 분리:
#   발굴 스캔 22:00 UTC / 리밸런싱 월 09:00 UTC → 본 작업은 19:00 UTC 권장.

# 분석이 실패한 티커를 이 기간 동안 건너뛴다. 사람이 고칠 여지를 주되(2주),
# 영원히 버리지는 않는다 — 데이터 소스가 고쳐지면 다시 시도해야 한다.
ANALYSIS_FAIL_COOLDOWN_DAYS = 14


def _analysis_cooldown_get() -> dict:
    """{ticker: 이 시각까지는 건너뜀}. settings 에 JSON 한 줄로 둔다(스키마 변경 없이)."""
    try:
        with _db() as conn:
            row = conn.execute(
                "SELECT value FROM settings WHERE key='analysis_fail_cooldown'").fetchone()
        return json.loads(row['value']) if row and row['value'] else {}
    except Exception:
        return {}


def _analysis_cooldown_set(ticker: str, days: float):
    try:
        d = _analysis_cooldown_get()
        now_e = time()
        # 만료된 항목은 같이 청소한다 — 안 그러면 이 값이 계속 자란다
        d = {k: v for k, v in d.items() if float(v) > now_e}
        d[str(ticker)] = now_e + days * 86400.0
        with _db() as conn:
            conn.execute(
                "INSERT OR REPLACE INTO settings(key, value) VALUES('analysis_fail_cooldown', ?)",
                (json.dumps(d),))
    except Exception:
        pass


class RefreshHoldingsReq(BaseModel):
    cron_secret:   str   = ''
    max_tickers:   int   = 12     # 1회 실행 상한 (비용/시간)
    min_age_hours: float = 20.0   # 이보다 최근에 갱신된 티커는 건너뜀


def _holdings_tickers_for_refresh(user_ids: list) -> list:
    """갱신 대상 티커 목록 — (ticker, name) 중복 제거. 비상장 펀드는 제외.

    분석 캐시는 티커 단위로 모든 사용자가 공유하므로, 같은 종목을 두 사람이
    보유해도 생성은 1회만 하면 된다.
    """
    seen: dict = {}
    for uid in user_ids:
        try:
            ud = _load_user_data(uid)
        except Exception:
            continue
        for holdings in (ud.get('portfolios') or {}).values():
            for h in (holdings or []):
                t = str(h.get('ticker') or '').strip().upper()
                if not t or is_unlisted(h.get('asset_type')):
                    continue      # 비상장 펀드는 시세도 뉴스도 없다
                if t not in seen:
                    seen[t] = str(h.get('name') or '').strip()
    return [(t, n) for t, n in seen.items()]


_SENT_END = re.compile(r'(?<=[.!?])\s+')


def _first_sentence(text: str, limit: int = 160) -> str:
    """근거 1문장. 숫자 소수점에 걸리지 않도록 문장부호+공백을 경계로 삼는다."""
    t = ' '.join(str(text or '').split())
    if not t:
        return ''
    first = _SENT_END.split(t, 1)[0]
    return first if len(first) <= limit else first[:limit - 1] + '…'


# ── 투자의견 어휘 정규화 (2026-08-27) ─────────────────────────────────────
# 예전에는 Hold 를 '보유' 로 표기했다. 보유하지 않은 종목의 분석에도 '보유' 가
# 찍히니, 사용자는 "사서 들고 있으라는 뜻인가?" 로 읽었다. 증권업계 표준 표기인
# '중립' 으로 바꾼다.
#   ※ '유보' 는 '의견 유보 = 의견을 내지 않음' 이라는 다른 뜻이라 등급명으로는
#     맞지 않는다. 등급은 매수 / 중립 / 매도 세 가지가 맞다.
#
# ⚠ 캐시에 남아 있는 옛 '보유' 를 그대로 비교하면, 재분석 때마다 보유→중립 이
#   '판단 뒤집힘' 으로 잡혀 나침반 신호가 잘못 뜬다. 비교 전에 반드시 통과시킬 것.
_RECO_ALIASES = {'보유': '중립', 'hold': '중립', '홀드': '중립', '유지': '중립'}


def _normalize_reco(v: str) -> str:
    t = str(v or '').strip()
    return _RECO_ALIASES.get(t.lower(), _RECO_ALIASES.get(t, t))


def _record_compass_signal(ticker: str, name: str, prev_reco: str, res: dict) -> bool:
    """추천이 바뀐 순간만 나침반 신호로 남긴다. 남겼으면 True.

    왜 '바뀐 것'만인가: 매일 갱신되는 요약을 전부 띄우면 그게 곧 정보 과부하다.
    보유→매도처럼 **판단이 뒤집힌 순간**만이 사용자의 행동을 바꾼다.
    출처가 없으면 기록하지 않는다 — 근거 없는 제안은 나침반이 아니라 소음이다.
    """
    new_reco = _normalize_reco(res.get('recommendation'))
    # 어휘만 바뀐 것(보유→중립)은 판단이 뒤집힌 게 아니다 — 신호로 남기지 않는다
    if not new_reco or new_reco == _normalize_reco(prev_reco):
        return False
    sources = res.get('sources') or []
    url = ''
    if isinstance(sources, list) and sources and isinstance(sources[0], dict):
        url = str(sources[0].get('url') or '')
    if not url:
        return False
    try:
        with _db() as conn:
            conn.execute(
                "INSERT OR REPLACE INTO compass_signals"
                "(ticker,changed_at,name,prev_reco,new_reco,headline,source_url) "
                "VALUES (?,?,?,?,?,?,?)",
                (ticker.upper(), time(), name or '', prev_reco or '', new_reco,
                 _first_sentence(res.get('summary')), url)
            )
        return True
    except Exception:
        return False


# ─── 화면 사용 로그 (오너 결정 2026-10-31) ───────────────────────────
# "탭 10개를 절반으로 줄이자"는 제안에 오너가 단 조건: **느낌이 아니라 기록으로 정하자.**
# 어느 탭에 오래 머물렀는지는 지금부터 쌓아야 알 수 있다.
#
# 설계에서 일부러 뺀 것
#  - 클릭 좌표·스크롤·입력값을 남기지 않는다. 탭 이름과 머문 시간만 남긴다.
#    탭을 합칠 판단에 그 이상은 필요 없고, 더 모으면 지우기 어려운 것이 쌓인다.
#  - 다른 사용자의 로그는 서로 볼 수 없다(🟥 개인 데이터 격리). 관리자는
#    사용자를 가리지 않은 **합계**만 본다.
USAGE_MIN_DWELL_MS = 2000       # 2초 미만은 '지나간 것'이다 — 세지 않는다
USAGE_MAX_DWELL_MS = 30 * 60 * 1000   # 탭을 켜 두고 자리를 비운 시간은 사용이 아니다
USAGE_KEEP_DAYS    = 180        # 그 이상은 지운다. 탭 구조 판단에 반년이면 충분하다


class UsageEventReq(BaseModel):
    tab:      str = ''
    dwell_ms: int = 0

@app.post("/api/usage/tab")
def log_usage_tab(req: UsageEventReq, cu: dict = Depends(require_approved)):
    """탭을 떠날 때 1건. 조용히 버리는 경우가 많다 — 그래서 늘 ok 를 돌려준다."""
    tab = (req.tab or '').strip()[:32]
    try:
        dwell = int(req.dwell_ms)
    except (TypeError, ValueError):
        return {'ok': True, 'stored': False}
    if not tab or dwell < USAGE_MIN_DWELL_MS:
        return {'ok': True, 'stored': False, 'reason': 'too_short'}
    if dwell > USAGE_MAX_DWELL_MS:
        dwell = USAGE_MAX_DWELL_MS        # 자리 비움은 상한으로 잘라 기록
    now = time()
    with _db() as conn:
        conn.execute(
            "INSERT INTO usage_events (user_id, tab, dwell_ms, at) VALUES (?,?,?,?)",
            (cu['user_id'], tab, dwell, now))
        # 보관 기간을 넘긴 것은 쓸 때 같이 지운다(별도 cron 을 늘리지 않는다)
        conn.execute("DELETE FROM usage_events WHERE at < ?",
                     (now - USAGE_KEEP_DAYS * 86400,))
    return {'ok': True, 'stored': True}


@app.get("/api/usage/tabs")
def get_usage_tabs(days: int = 30, scope: str = 'me',
                   cu: dict = Depends(require_approved)):
    """탭별 체류시간 집계. scope='me'(기본) | 'all'(관리자만, 사용자 구분 없이 합계).

    **분모를 함께 보낸다** — 기록 시작일과 집계 기간을 모르면 "분석 탭 40%"가
    무슨 뜻인지 알 수 없다(🟥 숫자 규약).
    """
    days = max(1, min(int(days or 30), USAGE_KEEP_DAYS))
    since = time() - days * 86400
    if scope == 'all' and not cu.get('is_admin'):
        raise HTTPException(403, "관리자만 전체 집계를 볼 수 있습니다")

    with _db() as conn:
        if scope == 'all':
            rows = conn.execute(
                "SELECT tab, COUNT(*) n, SUM(dwell_ms) ms FROM usage_events "
                "WHERE at>=? GROUP BY tab ORDER BY ms DESC", (since,)).fetchall()
            first = conn.execute(
                "SELECT MIN(at) a FROM usage_events").fetchone()
        else:
            rows = conn.execute(
                "SELECT tab, COUNT(*) n, SUM(dwell_ms) ms FROM usage_events "
                "WHERE user_id=? AND at>=? GROUP BY tab ORDER BY ms DESC",
                (cu['user_id'], since)).fetchall()
            first = conn.execute(
                "SELECT MIN(at) a FROM usage_events WHERE user_id=?",
                (cu['user_id'],)).fetchone()

    total_ms = sum(int(r['ms'] or 0) for r in rows) or 0
    items = [{
        'tab':      r['tab'],
        'visits':   int(r['n']),
        'total_ms': int(r['ms'] or 0),
        'share_pct': round(int(r['ms'] or 0) / total_ms * 100, 1) if total_ms else 0.0,
        'avg_ms':   round(int(r['ms'] or 0) / int(r['n'])) if r['n'] else 0,
    } for r in rows]

    return {
        'items': items, 'scope': scope,
        'basis': {
            'days': days,
            'since': since,
            'first_event_at': (first['a'] if first and first['a'] else None),
            'total_ms': total_ms,
            'min_dwell_ms': USAGE_MIN_DWELL_MS,
            'max_dwell_ms': USAGE_MAX_DWELL_MS,
            'keep_days': USAGE_KEEP_DAYS,
            'note': ('2초 미만 체류는 세지 않고, 30분을 넘는 체류는 30분으로 자른다. '
                     '비중(%)의 분모는 이 기간에 기록된 전체 체류시간이다'),
        },
    }


# ─── 예수금 변동 이력 (오너 결정 2026-10-31) ──────────────────────────
@app.get("/api/cash/ledger")
def get_cash_ledger(days: int = 365, cu: dict = Depends(require_approved)):
    """예수금이 언제 얼마나 바뀌었나 — **사실만** 돌려준다.

    ⚠ 해석은 하지 않는다. 예수금은 세 가지 이유로 변한다:
    입금·출금(외부) / 매수·매도(내부 이동) / 배당·이자(수익).
    그래서 `delta` 를 그대로 '입금'이라 부르지 않는다. 가르려면 같은 기간의
    **매입원가 변화**(`net_worth_snapshots.cost_krw`)가 필요하고, 그 값은
    2026-10-31 부터 쌓기 시작했다. 쌓이기 전 구간은 가를 수 없다 —
    모르는 것을 지어내지 않는다.
    """
    days = max(1, min(int(days or 365), 3650))
    since = time() - days * 86400
    with _db() as conn:
        rows = [dict(r) for r in conn.execute(
            "SELECT account, prev, curr, delta, currency, changed_at "
            "FROM cash_ledger WHERE user_id=? AND changed_at>=? "
            "ORDER BY changed_at DESC LIMIT 500", (cu['user_id'], since)).fetchall()]
        first = conn.execute(
            "SELECT MIN(changed_at) a FROM cash_ledger WHERE user_id=?",
            (cu['user_id'],)).fetchone()
    return {
        'items': rows,
        'basis': {
            'days': days,
            'first_change_at': (first['a'] if first and first['a'] else None),
            'meaning': ('예수금이 바뀐 사실만 기록한 것이다. 입금·매매·배당이 섞여 있어 '
                        'delta 를 입금액으로 읽으면 안 된다'),
        },
    }


# ─── 중기 국면 (요청 #12 의 바닥) ─────────────────────────────────────
# 예측을 말하기 전에 **지금 어디에 서 있는지**부터 있어야 한다. 이 층은 AI 가
# 아니라 산수다 — 계산은 backend/midterm.py 의 순수 함수가 하고(네트워크·DB 없음),
# 여기서는 시세를 모아 넘기고 캐시할 뿐이다.
MIDTERM_MAX_TICKERS = 60       # 폭주 방지. 넘치면 평가액 큰 순으로 자른다.

@ttl_cache(3600)
def _closes_2y(ticker: str) -> list:
    """일봉 종가 2년치. 200일선 + 60일 기울기에 260거래일 이상이 필요하다.

    실패는 빈 리스트다 — 짧은 이력을 긴 창인 척 채우지 않는다. 그 결과
    그 종목의 국면은 None 이 되고, 포트폴리오 집계의 분모에서 빠진다.
    """
    syms = ([f"{kr_code(ticker)}{sfx}" for sfx in ('.KS', '.KQ')]
            if is_kr(ticker) else [ticker.upper()])
    for sym in syms:
        try:
            res = _yf_chart(sym, '2y', '1d')
            if not res:
                continue
            q0 = res.get('indicators', {}).get('quote', [{}])[0]
            cl = [c for c in (q0.get('close') or []) if c is not None]
            if len(cl) >= 30:
                return cl
        except Exception:
            continue
    return []


@app.get("/api/midterm/regime")
def get_midterm_regime(cu: dict = Depends(require_approved)):
    """보유 종목의 중기 국면 + 포트폴리오 한 장.

    국면은 '200일선 위/아래 × 200일선이 오르는 중인가' 네 칸이다. 예측이 아니다 —
    규칙(`phase_rule`)과 계산 조건(`basis`)을 값과 함께 돌려보내므로 화면은 그것을
    그대로 쓴다(🟥 숫자 규약 2번: 기간·분모를 화면에 손으로 적지 않는다).
    """
    with _db() as conn:
        rows = [dict(r) for r in conn.execute(
            "SELECT ticker, name, quantity, avg_price, manual_price "
            "FROM portfolios WHERE user_id=? AND quantity>0", (cu['user_id'],)
        ).fetchall()]
    if not rows:
        return {'items': [], 'portfolio': portfolio_regime([]),
                'basis': dict(MIDTERM_BASIS), 'truncated': 0}

    fx = _usd_krw() or 1380.0

    def _one(r):
        tkr = r['ticker']
        closes = _closes_2y(tkr)
        cur = closes[-1] if closes else float(r.get('manual_price') or 0) \
            or float(r.get('avg_price') or 0)
        val = float(r['quantity'] or 0) * float(cur or 0) * (1.0 if is_kr(tkr) else fx)
        return {'ticker': tkr, 'name': r.get('name') or tkr,
                'weight': round(val), 'regime': midterm_regime(closes)}

    items = []
    with _cf.ThreadPoolExecutor(max_workers=8) as ex:
        futs = {ex.submit(_one, r): r for r in rows}
        for fut in _as_completed_safe(futs, timeout=40):
            try:
                items.append(fut.result(timeout=0))
            except Exception:
                pass

    items.sort(key=lambda x: x['weight'], reverse=True)
    truncated = max(0, len(items) - MIDTERM_MAX_TICKERS)
    if truncated:
        items = items[:MIDTERM_MAX_TICKERS]

    return {'items': items,
            'portfolio': portfolio_regime(items),
            # 화면이 '생각을 바꿀 조건'을 그대로 쓰도록 같이 보낸다 —
            # 알림과 화면이 다른 조건을 말하면 둘 중 하나는 거짓말이 된다.
            'flip': flip_requirement(items),
            'basis': dict(MIDTERM_BASIS),
            'truncated': truncated}


@app.get("/api/compass/signals")
def get_compass_signals(days: float = 3.0, cu: dict = Depends(get_current_user)):
    """최근 나침반 신호. 종목 단위(사용자 무관) — '내 보유와의 교차'는 프론트가 한다.

    프론트가 이미 보유·시세·환율을 쥐고 있으므로, 비중 계산을 서버로 옮기면
    같은 계산이 두 곳에 생긴다. 여기서는 신호만 준다.
    """
    since = time() - max(0.0, float(days)) * 86400.0
    with _db() as conn:
        rows = conn.execute(
            "SELECT ticker,changed_at,name,prev_reco,new_reco,headline,source_url "
            "FROM compass_signals WHERE changed_at>=? ORDER BY changed_at DESC LIMIT 30",
            (since,)
        ).fetchall()
    return {'signals': [dict(r) for r in rows]}


@app.post("/api/cron/refresh_holdings_analysis")
def cron_refresh_holdings_analysis(req: RefreshHoldingsReq):
    """일 1회 cron 호출. 보유 종목 AI 분석을 웹 검색으로 갱신."""
    secret = ''
    with _db() as conn:
        row = conn.execute(
            "SELECT value FROM settings WHERE key='cron_secret'"
        ).fetchone()
        if row: secret = row['value']
    if not secret or req.cron_secret != secret:
        raise HTTPException(403, "invalid cron secret")
    skip = _skip_if_manual('refresh_holdings_analysis')
    if skip:
        return skip
    api_key = _stored_api_key()
    if not api_key:
        return {'refreshed': 0, 'reason': 'no_api_key'}

    with _db() as conn:
        users = conn.execute(
            "SELECT user_id FROM users WHERE ai_enabled=1 AND status='approved'"
        ).fetchall()
    candidates = _holdings_tickers_for_refresh([u['user_id'] for u in users])

    # 마지막 분석 시각을 붙여 '오래된 것 먼저' 정렬 — 상한에 걸려도 순번이 돈다
    now = time()
    cutoff = float(req.min_age_hours) * 3600.0
    aged = []
    for t, name in candidates:
        _, ts = _get_stock_cache_by_ticker(t)
        if now - ts < cutoff:
            continue              # 오늘 이미 갱신됨
        aged.append((ts, t, name))
    aged.sort(key=lambda x: x[0])          # ts 오름차순 = 가장 오래된 분석 먼저

    # 계속 실패하는 티커는 건너뛴다.
    # 실측(2026-08-29): 447770·472170 같은 한국 펀드형 코드는 AI 응답이 매번
    # JSON 형식을 못 맞춰 502 로 떨어진다. 쿨다운이 없으면 주간 갱신이 돌 때마다
    # 같은 종목에 돈을 쓰고, max_tickers 상한을 실패로 다 채워 정상 종목이 밀린다.
    cooldown = _analysis_cooldown_get()
    now_e = time()
    aged = [a for a in aged if cooldown.get(a[1], 0) < now_e]

    targets = aged[:max(0, int(req.max_tickers))]
    refreshed, signals, failed = 0, 0, []
    for _ts, t, name in targets:
        try:
            # 갱신 '전' 추천을 먼저 읽어둔다 — 캐시는 덮어쓰기라 이후엔 알 수 없다
            prev, _ = _get_stock_cache_by_ticker(t)
            prev_reco = str((prev or {}).get('recommendation') or '')
            res = _generate_stock_analysis(t, name, api_key)
            refreshed += 1
            if _record_compass_signal(t, name, prev_reco, res):
                signals += 1
        except Exception as e:
            failed.append({'ticker': t, 'error': str(e)[:200]})
            _analysis_cooldown_set(t, ANALYSIS_FAIL_COOLDOWN_DAYS)

    # 감사 로그 — user_id·kind 모두 사용자 경로와 다르게 둔다.
    # _monthly_fresh_analyze_count 가 user_id + 'stock_analyze' 로 집계하므로,
    # 배치가 실제 사용자의 월 무료 쿼터를 갉아먹으면 안 된다.
    _log_event('__cron__', 'cron_holdings_refresh', {
        'refreshed': refreshed, 'candidates': len(candidates),
        'due': len(aged), 'signals': signals, 'failed_count': len(failed),
    })
    return {
        'refreshed':  refreshed,
        'signals':    signals,
        'candidates': len(candidates),
        'due':        len(aged),
        'skipped_recent': len(candidates) - len(aged),
        'deferred':   max(0, len(aged) - len(targets)),
        'failed':     failed,
    }


# ─── 분석 관리 (구독 생성 파이프라인 지원) ────────────────────────
# 오늘(2026-08-18) 51종목을 구독으로 채우며 확인된 것: 이 작업의 병목은 AI 가 아니라
# '어느 종목이 낡았는지 찾고, 프롬프트를 만들고, 결과를 넣는' 기계적 왕복이었다.
# 그 왕복을 앱과 스크립트가 공유하는 엔드포인트로 만든다.
# 생성 자체(비용 발생 지점)는 여전히 밖에서 한다 — 구독은 서버가 빌려 쓸 수 없다.

@app.get("/api/admin/analysis/gap")
def analysis_gap(cu: dict = Depends(require_admin)):
    """보유 종목의 분석 노후도. 오래된 순으로 반환한다."""
    with _db() as conn:
        rows = conn.execute(
            "SELECT ticker, name, sector, quantity, avg_price FROM portfolios").fetchall()
    held = {}
    for r in rows:
        t = str(r['ticker']).upper()
        if t not in held:
            held[t] = {'ticker': t, 'name': r['name'] or '', 'sector': r['sector'] or '',
                       'cost': 0.0}
        held[t]['cost'] += (r['quantity'] or 0) * (r['avg_price'] or 0)

    now = time()
    out = []
    for t, h in held.items():
        _, ts = _get_stock_cache_by_ticker(t)
        h['age_days'] = None if ts == 0 else round((now - ts) / 86400, 1)
        h['computed_at'] = ts or None
        h['cost'] = round(h['cost'])
        out.append(h)
    # 분석 없는 것 먼저, 그다음 오래된 순
    out.sort(key=lambda x: (x['age_days'] is not None, x['age_days'] or 0), reverse=True)
    return {'holdings': out,
            'missing': sum(1 for x in out if x['age_days'] is None),
            'total': len(out)}


@app.get("/api/admin/analysis/prompt")
def analysis_prompt(ticker: str, name: str = '', cu: dict = Depends(require_admin)):
    """해당 종목의 분석 프롬프트. 운영 엔드포인트와 **같은 소스**를 쓴다.

    프롬프트를 화면에서 복사해 구독(Claude Code/앱)에 붙여넣는 용도.
    복제본을 만들면 프롬프트 개선 시 한쪽만 고치게 되므로 반드시 공유한다.
    """
    t = normalize_crypto(str(ticker or '').strip().upper())
    if not t:
        raise HTTPException(400, "ticker 가 필요합니다")
    prompt, company_name = _build_stock_analysis_prompt(t, str(name or '').strip())
    return {'ticker': t, 'company_name': company_name, 'prompt': prompt,
            'schema_hint': {'required': sorted(REQUIRED_FIELDS)}}


# ─── AI 캐시 외부 import (Claude Code/채팅에서 만든 분석 결과 주입) ────
# 사용 시나리오: API 호출 비용/rate limit 없이 무료 Claude로 분석 →
#                결과 JSON을 본 endpoint로 inject → 종목 탭이 즉시 표시.
# 권한: admin만 사용 가능 (다른 사용자의 분석 캐시까지 영향 주므로).
REQUIRED_FIELDS = {'recommendation', 'summary'}   # 최소 검증 (스키마 호환)

class AiCacheImportItem(BaseModel):
    ticker: str
    name:   str = ''
    data:   dict                       # 다온 stock_v2 스키마 전체 (recommendation, priceTarget, ...)
    source: str = 'manual_import'      # 'manual_import' | 'claude_code' | 'free_chat'

class AiCacheImportReq(BaseModel):
    items: list                        # list of AiCacheImportItem-like dict
    overwrite: bool = True             # False면 기존 캐시 있으면 skip

def _require_admin(cu: dict = Depends(get_current_user)):
    if not cu.get('is_admin'):
        raise HTTPException(403, "admin only")
    return cu

@app.post("/api/admin/ai_cache/import")
def import_ai_cache(req: AiCacheImportReq, cu: dict = Depends(_require_admin)):
    """외부 도구로 만든 종목 분석 결과를 캐시에 일괄 inject.
    body: { items: [{ticker, name, data, source}], overwrite: bool }
    응답: { imported, skipped, failed: [{ticker, error}] }
    """
    imported, skipped, failed, audit_warnings = 0, 0, [], []
    for raw in req.items or []:
        try:
            ticker = str(raw.get('ticker') or '').strip().upper()
            name   = str(raw.get('name') or '').strip()
            data   = raw.get('data') or {}
            source = str(raw.get('source') or 'manual_import')
            if not ticker:
                failed.append({'ticker': '', 'error': 'ticker required'})
                continue
            # 최소 스키마 검증
            missing = REQUIRED_FIELDS - set(data.keys())
            if missing:
                failed.append({'ticker': ticker,
                    'error': f'missing fields: {", ".join(sorted(missing))}'})
                continue
            cache_key = f"stock_v2:{ticker}:{name}"
            if not req.overwrite and _get_ai_cache(cache_key) is not None:
                skipped += 1
                continue
            _set_ai_cache(cache_key, data, source=source)
            imported += 1
            # 출력 품질 자가 감사 — TechBio 비즈니스 로직 위반 시 경고 (저장은 유지)
            w = _audit_stock_analysis(ticker, data)
            if w:
                audit_warnings.append({'ticker': ticker, 'issues': w})
        except Exception as e:
            failed.append({'ticker': str(raw.get('ticker') or '?'),
                          'error': str(e)[:200]})

    _log_event(cu['user_id'], 'ai_cache_import', {
        'imported': imported, 'skipped': skipped, 'failed_count': len(failed),
    })
    return {
        'imported': imported,
        'skipped':  skipped,
        'failed':   failed,
        'total_in_cache': len(_ai_cache),
        'audit_warnings': audit_warnings,   # 비즈니스 로직 위반 자동 점검 결과
    }

@app.get("/api/admin/ai_cache/list")
def list_ai_cache(cu: dict = Depends(_require_admin)):
    """현재 캐시된 분석 목록 (관리용)."""
    try:
        with _db() as conn:
            rows = conn.execute(
                "SELECT cache_key, source, computed_at FROM ai_cache "
                "ORDER BY computed_at DESC LIMIT 500"
            ).fetchall()
        items = [{
            'cache_key':  r['cache_key'],
            'source':     r['source'],
            'computed_at': r['computed_at'],
            'age_hours':  round((time() - float(r['computed_at'])) / 3600, 1),
        } for r in rows]
        return {'items': items, 'count': len(items)}
    except Exception as e:
        return {'items': [], 'count': 0, 'error': str(e)}


if __name__ == "__main__":
    import uvicorn
    port = int(os.environ.get("PORT", 8000))
    uvicorn.run("main:app", host="0.0.0.0", port=port, reload=False)


# ═══════════════════════════════════════════════════════════════════════════
# 다온 채팅 (2026-08-28)
# ═══════════════════════════════════════════════════════════════════════════
# 왜 앱 안에 넣는가: 궁금증이 생기면 결국 외부 챗봇으로 나가는데, 거기서는
#   ① 포트폴리오를 매번 말로 설명해야 하고 ② 대화가 사라져 지식이 안 쌓인다.
#   앱 안에서는 보유·비중·최근 리포트가 이미 프롬프트에 들어 있고, 대화가 종목에
#   붙어 남는다. 모델 성능 차이가 아니라 구조 차이라 외부 챗봇이 따라올 수 없다.
#
# 🟥 설계 원칙 — 이 셋을 어기면 만들 이유가 없어진다
#  1. 숫자는 앱이 계산하고, 모델은 설명·연결만 한다.
#     LLM 은 확률 추정기가 아니다. "확률적으로 하방이 제한적" 같은 문장은 계산이
#     아니라 서술이고, 숫자가 붙어 있어 검증된 것처럼 읽혀서 더 위험하다.
#     진짜 통계(백분위·상관계수·변동성·달성확률)는 이미 앱 안에 있다.
#  2. 컨텍스트는 서버가 조립한다. 프론트는 질문만 보낸다.
#     프론트가 보유 데이터를 실어 보내면 그 자체가 위조·유출 경로가 된다.
#  3. 대화는 user_id 스코프로만 저장한다. 공유 캐시 금지(CLAUDE.md 필수확인 4번).
#
# 비용 설계
#  · 프롬프트 캐싱: 시스템+포트폴리오 스냅샷은 턴마다 한 글자도 안 바뀐다.
#    캐시 읽기는 기본 입력가의 10%($0.20/MTok) — 턴당 비용이 절반으로 떨어진다.
#  · 웹 검색은 기본 끔. 회당 $10/1000 = 13.7원으로 토큰비와 맞먹는다.
#    "구조"를 묻는 질문에는 필요 없고, "사건"을 묻는 질문에만 켠다.
#  · 월 쿼터로 상한을 건다 — 종목분석과 달리 채팅은 자유 입력이라 캐시가
#    자연 상한이 되어주지 않는다.

CHAT_MONTHLY_QUOTA = 200      # 사용자당 월 대화 턴 상한
CHAT_HISTORY_TURNS = 12       # 프롬프트에 싣는 최근 대화 수(과거는 잘라낸다)
CHAT_MAX_QUESTION  = 2000     # 질문 길이 상한(문자)

CHAT_SYSTEM = (
    "당신은 '다온' 포트폴리오 앱 안에서 사용자의 투자 판단을 돕는 애널리스트입니다.\n"
    "\n"
    "[가장 중요한 규칙]\n"
    "숫자는 앱이 이미 계산했습니다. 당신의 역할은 그 숫자를 해석하고 연결하는 것입니다.\n"
    "- 아래 제공된 데이터에 없는 수치를 지어내지 마세요.\n"
    "- 모르면 '데이터에 없습니다'라고 말하세요. 추정이 필요하면 추정임을 밝히세요.\n"
    "- '확률적으로', '통계적으로' 같은 표현은 실제 계산된 값을 인용할 때만 쓰세요.\n"
    "  근거 없이 통계의 외양만 두른 문장은 검증된 것처럼 읽혀서 가장 위험합니다.\n"
    "\n"
    "[어조]\n"
    "- 한국어 합니다체. 결론을 먼저, 근거를 뒤에.\n"
    "- 짧게. 사용자가 묻지 않은 것을 덧붙이지 마세요.\n"
    "- 700자 이내로 맺으세요. 길어질 것 같으면 가장 중요한 것부터 쓰고,\n"
    "  마지막 문장은 반드시 완결해 끝내세요(문장 중간에서 멈추지 마세요).\n"
    "- 확신할 수 없는 것은 확신하는 척하지 마세요.\n"
    "\n"
    "[강조]\n"
    "- 문장에서 핵심이 되는 어구 하나를 **별표 두 개**로 감싸 강조하세요.\n"
    "  예: 반도체 비중이 **단일 산업 43%**로 집중도가 높습니다.\n"
    "- 한 문단에 한두 개만. 전부 강조하면 아무것도 강조되지 않습니다.\n"
    "- 숫자는 따로 표시하지 않아도 앱이 색으로 구분해 보여줍니다.\n"
    "\n"
    "[관점]\n"
    "- 단기 시세보다 구조(사업 모델·해자·자본배분·산업 사이클)를 우선해 설명하세요.\n"
    "  최신 뉴스가 필요한 질문이면 '최신 정보 확인이 필요하다'고 알려주세요.\n"
    "- 투자 권유가 아니라 판단 재료를 제공합니다. 최종 판단은 사용자 몫입니다.\n"
)


def _chat_monthly_count(user_id: str) -> int:
    """이번 달 채팅 턴 수."""
    try:
        with _db() as conn:
            row = conn.execute(
                "SELECT COUNT(*) AS c FROM audit_log "
                "WHERE user_id=? AND event_type='ai_chat' AND ts>=?",
                (user_id, _month_start_epoch())
            ).fetchone()
        return int(row['c']) if row else 0
    except Exception:
        return 0


def _cached_prices_only(tickers) -> dict:
    """이미 캐시에 있는 시세만 긁어온다 — 네트워크 호출 0.

    왜 필요한가: 채팅 컨텍스트를 만들려고 _batch_prices 를 부르니 46종목 계정에서
    **매 질문마다 15~16초**가 걸렸다(폐지된 티커가 야후 .KS/.KQ 를 매번 재시도한다).
    사용자 입장에서는 답이 안 나오는 것과 같다.
    5분 워밍 cron 이 이미 캐시를 채워 두므로, 여기서는 있는 것만 쓰고 없으면 '—' 로 둔다.
    """
    out = {}
    for t in tickers:
        if is_kr(t):
            hit = _kr_price_cache.get(t) or _kr_price_stale.get(t)
            if hit:
                out[t] = hit[1]
            continue
        key = "_price_fast:('%s',):[]" % t
        with _lock:
            if key in _cache:
                out[t] = _cache[key]
    return out


def _chat_portfolio_context(user_id: str) -> str:
    """보유 현황 — **턴마다 바뀌지 않는 부분만**. 이 블록이 프롬프트 캐시의 접두다.

    ⚠ 시세·평가액을 여기 넣으면 안 된다. 값이 1원만 움직여도 접두가 달라져
      캐시가 통째로 무효화된다(캐시는 접두 일치 방식). 시세는 _chat_live_context 로
      분리해 캐시 경계 뒤에 붙인다.
    ⚠ 정렬도 고정한다. 순서가 흔들리면 같은 이유로 캐시가 깨진다.
    """
    with _db() as conn:
        rows = conn.execute(
            "SELECT account, ticker, name, quantity, avg_price, sector "
            "FROM portfolios WHERE user_id=? AND quantity > 0 "
            "ORDER BY account, ticker", (user_id,)
        ).fetchall()
        accs = conn.execute(
            "SELECT key, label, cash, currency FROM accounts WHERE user_id=? ORDER BY key",
            (user_id,)
        ).fetchall()
    if not rows:
        return "보유 종목이 없습니다."

    lines = []
    for r in rows:
        lines.append(
            "- %s(%s) · %s · %s주 · 평단 %s · %s" % (
                r['name'] or r['ticker'], r['ticker'], r['account'],
                _fmt_num(r['quantity']), _fmt_num(r['avg_price']),
                r['sector'] or '기타',
            )
        )
    cash_lines = []
    for a in accs:
        c = float(a['cash'] or 0)
        if c:
            cash_lines.append("- %s: %s %s" % (
                a['label'] or a['key'], _fmt_num(c), a['currency'] or 'KRW'))
    out = "[보유 종목 — 수량·평단은 잘 바뀌지 않는 값]\n" + "\n".join(lines)
    if cash_lines:
        out += "\n\n[계좌별 예수금]\n" + "\n".join(cash_lines)
    return out


def _chat_live_context(user_id: str) -> str:
    """시세·평가액 — **턴마다 바뀌는 부분**. 캐시 경계 뒤에 붙인다.

    가격은 캐시에 있는 것만 쓴다(_cached_prices_only). 46종목 계정에서 매 질문마다
    시세를 새로 긁느라 15~16초가 걸리던 것을 없애기 위해서다.
    """
    with _db() as conn:
        rows = conn.execute(
            "SELECT account, ticker, name, quantity, avg_price "
            "FROM portfolios WHERE user_id=? AND quantity > 0 "
            "ORDER BY account, ticker", (user_id,)
        ).fetchall()
        accs = conn.execute(
            "SELECT cash, currency FROM accounts WHERE user_id=?", (user_id,)
        ).fetchall()
    if not rows:
        return ""
    tickers = sorted({r['ticker'] for r in rows})
    prices  = _cached_prices_only(tickers)
    # 캐시 적중이 너무 낮으면(재시작 직후 등) 짧은 시간만 더 기다려 본다.
    # 상한을 두는 이유: 예전에 무제한으로 긁다가 46종목 계정에서 16.6초가 걸렸고,
    # 사용자에게는 '답이 안 나온다' 로 보였다. 늦게라도 다 채우는 것보다
    # 빨리 답하고 없는 종목은 '모른다'고 말하는 편이 낫다.
    if tickers and len(prices) < len(tickers) * 0.6:
        try:
            prices.update(_batch_prices(tickers, timeout=6) or {})
        except Exception:
            pass
    usdkrw = _usd_krw()

    lines, total, missing = [], 0.0, 0
    for r in rows:
        t = r['ticker']
        cur = (prices.get(t) or {}).get('current_price')
        if cur is None:
            missing += 1
            continue
        mul = 1.0 if is_kr(t) else float(usdkrw or 1)
        val = float(r['quantity']) * float(cur) * mul
        total += val
        pnl = ((float(cur) / float(r['avg_price']) - 1) * 100) if r['avg_price'] else 0.0
        lines.append("- %s: 현재 %s · 평가 ₩%s · 손익 %+.1f%%" % (
            r['name'] or t, _fmt_num(cur), _fmt_num(round(val)), pnl))
    cash_krw = 0.0
    for a in accs:
        c = float(a['cash'] or 0)
        if c:
            cash_krw += c if (a['currency'] or 'KRW') == 'KRW' else c * float(usdkrw or 1)

    head = "[현재 시세 · 평가액] (환율 ₩%s)" % _fmt_num(round(float(usdkrw or 0)))
    if missing:
        head += "\n※ %d개 종목은 시세를 아직 못 받았습니다 — 그 종목의 금액은 언급하지 마세요." % missing
    tail = ("\n주식 평가액 합계: ₩%s\n예수금(원화 환산): ₩%s\n총자산: ₩%s"
            % (_fmt_num(round(total)), _fmt_num(round(cash_krw)),
               _fmt_num(round(total + cash_krw))))
    return head + "\n" + "\n".join(lines) + tail


def _fmt_num(v) -> str:
    try:
        f = float(v)
    except Exception:
        return str(v)
    if f == int(f):
        return "{:,}".format(int(f))
    return "{:,.4f}".format(f).rstrip('0').rstrip('.')


def _chat_focus_context(user_id: str, scope: str) -> str:
    """지금 보고 있는 화면의 맥락. 'stock:TSLA' 면 그 종목 분석, 'strategy' 면 전략 리포트."""
    scope = str(scope or 'general')
    if scope == 'strategy':
        with _db() as conn:
            row = conn.execute(
                "SELECT result_json, computed_at FROM strategy_cache "
                "WHERE user_id=? AND scope='ALL'", (user_id,)
            ).fetchone()
        if not row:
            return ""
        try:
            d = json.loads(row['result_json'])
        except Exception:
            return ""
        parts = []
        for k in ('summary', 'diagnosis', 'risk_summary'):
            if isinstance(d.get(k), str) and d[k].strip():
                parts.append(d[k].strip())
        acts = d.get('actions')
        if isinstance(acts, list) and acts:
            parts.append("추천 액션: " + " / ".join(
                str(a.get('title') or a) for a in acts[:5] if a))
        if not parts:
            return ""
        return ("[사용자가 보고 있는 전략 리포트 요약]\n"
                + _truncate_head("\n".join(parts), 2500))

    if scope.startswith('stock:'):
        tkr = scope.split(':', 1)[1].strip().upper()
        if not tkr:
            return ""
        data, _ts = _get_stock_cache_by_ticker(tkr)
        if not data:
            return ""
        parts = ["[사용자가 보고 있는 종목 분석: %s]" % tkr]
        reco = _normalize_reco(data.get('recommendation'))
        if reco:
            parts.append("투자의견: %s / 목표가: %s" % (reco, data.get('priceTarget') or '—'))
        for k, label in (('summary', '핵심 요약'), ('analyst_views', '컨센서스'),
                         ('verdict', '최종 의견')):
            v = data.get(k)
            if isinstance(v, str) and v.strip():
                parts.append("%s: %s" % (label, v.strip()))
        for k, label in (('bull', '강세 요인'), ('bear', '리스크')):
            v = data.get(k)
            if isinstance(v, list) and v:
                parts.append("%s: %s" % (label, " / ".join(str(x) for x in v[:3])))
        # ETF 라면 '안에 뭐가 들어 있는지'가 답의 핵심이다
        etf = _etf_top_holdings(tkr)
        if etf:
            parts.append("구성종목 Top%d (합계 %.1f%%): %s" % (
                len(etf['holdings']), etf['top_n_weight_pct'],
                ", ".join("%s %.1f%%" % (h['ticker'], h['weight_pct'])
                          for h in etf['holdings'])))
        return _truncate_head("\n".join(parts), 3000)
    return ""


class ChatReq(BaseModel):
    message: str
    scope: str = 'general'
    use_search: bool = False     # 기본 끔 — 회당 $10/1000 이라 토큰비와 맞먹는다


# ─── 투자 원칙 — 쌓인 대화에서 뽑아내 다음 판단에 되먹인다 ──────────────
# 2026-10-11 오너: "지식화 되고 축적되어 내 장기 투자 전략에 맞게끔 진화하면 좋겠다."
#
# 대화는 이미 chat_messages 에 쌓인다. 빠진 것은 **되먹임**이다 —
# 쌓이기만 하고 다음 답변이 그걸 읽지 않으면 비서는 영원히 처음 만난 사람처럼 군다.
#
# 설계에서 중요한 두 가지:
#  1. 원문을 그대로 프롬프트에 붓지 않는다. 대화가 길어질수록 토큰이 선형으로 늘고,
#     옛 잡담이 최근 판단을 밀어낸다. **압축해서 원칙으로** 만들어 둔다.
#  2. AI 가 뽑은 원칙을 사실로 확정하지 않는다. 오너가 고치고 지울 수 있어야 한다 —
#     틀린 원칙이 조용히 모든 답변을 오염시키는 것이 최악이다.
PRINCIPLES_MAX      = 12      # 이보다 많아지면 더는 '원칙'이 아니라 메모다
PRINCIPLES_MIN_TURN = 6       # 이만큼 대화가 쌓여야 뽑을 거리가 생긴다
# 월 1회. 더 자주 묻으면 "또 그 얘기"가 되고, 더 뜸하면 원칙이 현실을 못 따라간다.
PRINCIPLES_DUE_DAYS = 30
# 지난번 정리 이후 이만큼 새 대화가 쌓여야 다시 권한다 — 대화가 없으면 뽑을 것도 없다.
PRINCIPLES_DUE_TURNS = 10


def _ensure_principles_table():
    with _db() as conn:
        conn.execute("""
            CREATE TABLE IF NOT EXISTS investment_principles (
                id         INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id    TEXT NOT NULL,
                text       TEXT NOT NULL,
                source     TEXT NOT NULL DEFAULT 'ai',   -- 'ai' | 'owner'
                evidence   TEXT NOT NULL DEFAULT '',     -- 어떤 대화에서 나왔나
                created_at REAL NOT NULL,
                pinned     INTEGER NOT NULL DEFAULT 0    -- 오너가 고정하면 자동 정리에서 제외
            )""")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_principles_user "
                     "ON investment_principles(user_id, created_at DESC)")


def _principles_text(user_id: str) -> str:
    """프롬프트에 끼울 원칙 블록. 없으면 빈 문자열 — 없는 걸 지어내지 않는다."""
    try:
        with _db() as conn:
            # source='suggested' 는 **아직 오너가 승인하지 않은 제안**이다.
            # 승인 전에 프롬프트로 새어 들어가면, 비서가 지어낸 원칙을 근거로 다음
            # 답을 하고 그 답이 또 다음 제안의 재료가 된다 — 내 오류를 내가 굳힌다.
            rows = conn.execute(
                "SELECT text FROM investment_principles WHERE user_id=? "
                "AND source != 'suggested' "
                "ORDER BY pinned DESC, created_at DESC LIMIT ?",
                (user_id, PRINCIPLES_MAX)).fetchall()
    except Exception:
        return ""
    if not rows:
        return ""
    lines = "\n".join(f"- {r['text']}" for r in rows)
    return ("[이 사용자의 투자 원칙 — 지금까지의 대화에서 정리된 것]\n" + lines +
            "\n위 원칙과 어긋나는 제안을 할 때는 **왜 예외인지** 먼저 밝히세요.")


@app.get("/api/principles")
def list_principles(cu: dict = Depends(require_approved)):
    _ensure_principles_table()
    with _db() as conn:
        rows = conn.execute(
            "SELECT id, text, source, evidence, created_at, pinned FROM investment_principles "
            "WHERE user_id=? ORDER BY pinned DESC, created_at DESC", (cu['user_id'],)).fetchall()
    items   = [dict(r) for r in rows]
    pending = [p for p in items if p['source'] == 'suggested']
    return {'principles': [p for p in items if p['source'] != 'suggested'],
            'pending':    pending,
            'max':        PRINCIPLES_MAX,
            **_principles_due(cu['user_id'])}


def _principles_last_run(user_id: str) -> float:
    with _db() as conn:
        row = conn.execute("SELECT value FROM settings WHERE key=?",
                           (f'principles_distilled:{user_id}',)).fetchone()
    try:
        return float(row['value']) if row else 0.0
    except Exception:
        return 0.0


def _principles_due(user_id: str) -> dict:
    """"원칙을 정리할 때가 됐는가" 판정.

    왜 cron 으로 자동 실행하지 않는가 — distill 은 서버의 **API 지갑**을 쓴다.
    2026-10-18 에 중복 cron 하나가 월 $8 을 쓰고 있던 것을 끈 참이다. 월 1회는
    푼돈이지만, '자동으로 도는 유료 호출'을 다시 늘리는 방향 자체가 틀렸다.
    그래서 서버는 **때가 됐다는 사실만** 알리고, 호출은 오너가 누를 때 한 번 한다.
    누르는 행위가 곧 승인 절차의 시작이기도 하다.

    두 조건을 **모두** 채워야 권한다:
      · 마지막 정리로부터 30일 — 더 자주 묻으면 "또 그 얘기"가 된다
      · 그 이후 새 대화 10턴 — 대화가 없으면 뽑을 것이 없다. 날짜만 보고 권하면
        빈 대화로 호출해 돈만 쓰고 '뽑을 것 없음'을 받는다.
    """
    last = _principles_last_run(user_id)
    with _db() as conn:
        new_turns = conn.execute(
            "SELECT COUNT(*) AS n FROM chat_messages WHERE user_id=? AND created_at > ?",
            (user_id, last)).fetchone()['n']
    aged = (time() - last) >= PRINCIPLES_DUE_DAYS * 86400 if last else True
    return {
        'due':         bool(aged and new_turns >= PRINCIPLES_DUE_TURNS),
        'last_run':    last or None,
        'new_turns':   new_turns,
        'need_turns':  PRINCIPLES_DUE_TURNS,
    }


class PrincipleReq(BaseModel):
    text: str = ''
    pinned: bool = False


@app.post("/api/principles")
def add_principle(req: PrincipleReq, cu: dict = Depends(require_approved)):
    """오너가 직접 적는 원칙. AI 가 뽑은 것보다 우선한다."""
    t = _sanitize_unicode(str(req.text or '')).strip()
    if not (2 <= len(t) <= 300):
        raise HTTPException(400, "원칙은 2~300자로 적어주세요.")
    _ensure_principles_table()
    with _db() as conn:
        conn.execute(
            "INSERT INTO investment_principles(user_id, text, source, evidence, created_at, pinned) "
            "VALUES(?,?,?,?,?,?)",
            (cu['user_id'], t, 'owner', '직접 입력', time(), 1 if req.pinned else 0))
    return {'ok': True}


@app.delete("/api/principles/{pid}")
def delete_principle(pid: int, cu: dict = Depends(require_approved)):
    _ensure_principles_table()
    with _db() as conn:
        conn.execute("DELETE FROM investment_principles WHERE id=? AND user_id=?",
                     (pid, cu['user_id']))
    return {'ok': True}


@app.post("/api/principles/distill")
def distill_principles(cu: dict = Depends(require_approved)):
    """쌓인 대화에서 투자 원칙을 뽑아낸다. **제안일 뿐** — 오너가 지울 수 있다."""
    uid = cu['user_id']
    _ensure_principles_table()
    with _db() as conn:
        turns = conn.execute(
            "SELECT role, content, created_at FROM chat_messages WHERE user_id=? "
            "ORDER BY id DESC LIMIT 60", (uid,)).fetchall()
        have = [r['text'] for r in conn.execute(
            "SELECT text FROM investment_principles WHERE user_id=?", (uid,))]
    if len(turns) < PRINCIPLES_MIN_TURN:
        return {'ok': False, 'reason': 'not_enough',
                'need': PRINCIPLES_MIN_TURN, 'have': len(turns)}

    api_key = _stored_api_key()
    if not api_key:
        return {'ok': False, 'reason': 'no_api_key'}

    convo = "\n".join(
        f"{'나' if r['role'] == 'user' else '비서'}: {str(r['content'])[:600]}"
        for r in reversed(turns))
    prompt = (
        "아래는 한 투자자와 비서의 대화 기록입니다.\n\n" + convo + "\n\n"
        + ("이미 정리된 원칙(중복 금지):\n" + "\n".join(f"- {h}" for h in have) + "\n\n"
           if have else "")
        + "이 사람의 **투자 원칙**을 뽑아내세요. 규칙:\n"
        "1. 대화에서 **실제로 드러난 것만**. 추측해서 지어내지 마세요.\n"
        "2. 일반론 금지('분산투자가 중요하다' 같은 건 누구에게나 해당합니다). "
        "   이 사람만의 기준·선호·금기여야 합니다.\n"
        "3. 한 줄에 하나, 각 60자 이내, 최대 4개. 뽑을 게 없으면 빈 배열.\n"
        "4. 각 원칙마다 근거가 된 대화를 한 조각 인용하세요.\n"
        'JSON 으로만: {"principles":[{"text":"...","evidence":"..."}]}'
    )
    try:
        data = _parse_claude_json(_call_claude(api_key, MODEL_LIGHT, prompt, 1200, 60,
                                       job='principles'))
    except Exception as e:
        return {'ok': False, 'reason': 'ai_failed', 'detail': str(e)[:120]}

    added = []
    with _db() as conn:
        for p in (data.get('principles') or [])[:4]:
            t = str(p.get('text') or '').strip()[:300]
            if not t or t in have:
                continue
            # 'suggested' — 승인 전까지 프롬프트에 들어가지 않는다.
            # 뽑아낸 것을 곧바로 원칙으로 쓰면, 비서가 자기 추측을 근거로 다음 답을
            # 하고 그 답이 또 다음 추출의 재료가 된다. 사람이 한 번 보는 칸을 둔다.
            conn.execute(
                "INSERT INTO investment_principles(user_id, text, source, evidence, created_at) "
                "VALUES(?,?,?,?,?)",
                (uid, t, 'suggested', str(p.get('evidence') or '')[:400], time()))
            added.append(t)
        # 상한을 넘으면 오래된 AI 원칙부터 정리한다(오너가 고정한 것은 남긴다).
        # 미승인 제안은 상한 계산에서 뺀다 — 보기도 전에 밀려 사라지면 안 된다.
        conn.execute(
            "DELETE FROM investment_principles WHERE id IN ("
            "  SELECT id FROM investment_principles WHERE user_id=? AND pinned=0 "
            "  AND source != 'suggested' "
            "  ORDER BY created_at DESC LIMIT -1 OFFSET ?)", (uid, PRINCIPLES_MAX))
        # 때가 됐는지는 이 시각으로 센다. 뽑은 게 0개여도 '물어보긴 했다' —
        # 기록하지 않으면 대화가 없는 달에 매번 다시 권하고 매번 돈을 쓴다.
        conn.execute("INSERT OR REPLACE INTO settings(key, value) VALUES(?, ?)",
                     (f'principles_distilled:{uid}', str(time())))
    return {'ok': True, 'added': added, 'suggested': added, 'turns_read': len(turns)}


@app.post("/api/principles/{pid}/approve")
def approve_principle(pid: int, cu: dict = Depends(require_approved)):
    """제안을 원칙으로 승인한다 — 이때부터 비서의 모든 답변이 이걸 전제로 깐다.

    거절은 따로 두지 않는다. 기존 DELETE /api/principles/{id} 가 곧 거절이다 —
    버튼이 둘이면 '거절'과 '삭제'가 어떻게 다른지 설명해야 한다.
    """
    _ensure_principles_table()
    with _db() as conn:
        cur = conn.execute(
            "UPDATE investment_principles SET source='ai', created_at=? "
            "WHERE id=? AND user_id=? AND source='suggested'",
            (time(), pid, cu['user_id']))
        n = cur.rowcount
    if not n:
        raise HTTPException(404, "승인할 제안이 없습니다")
    return {'ok': True, 'id': pid}


# ─── 능동 브리핑 ────────────────────────────────────────────────────
# 2026-10-11 오너: "우측 하단 '묻기'는 수동이다. 내가 물어야 답하는 게 아니라
# 먼저 조언해 주고 대화를 이어가는 비서였으면 한다."
#
# 능동의 핵심은 모델이 아니라 **계기**다. 말할 거리가 없는데 말을 걸면 잔소리가 된다.
# 그래서 순서를 뒤집는다 — 먼저 신호를 모으고, 신호가 있을 때만 모델을 부른다.
# 신호원은 이미 다 있다: 등락 알림(5% 임계·5분 cron), 보유 종목, 시세 캐시.
BRIEF_MIN_SIGNALS = 1          # 신호가 이보다 적으면 말을 걸지 않는다
BRIEF_LOOKBACK_H  = 20         # 몇 시간 안의 신호를 '오늘 것'으로 볼지
BRIEF_COOLDOWN_H  = 6          # 같은 브리핑을 반복하지 않는 최소 간격


def _brief_signals(user_id: str) -> list:
    """오늘 말할 거리. 없으면 빈 목록 — 그러면 비서는 조용히 있는다."""
    since = time() - BRIEF_LOOKBACK_H * 3600
    out = []
    with _db() as conn:
        rows = conn.execute(
            "SELECT ticker, name, kind, message, change_pct, current_price, created_at "
            "FROM notifications WHERE user_id=? AND created_at>=? "
            "ORDER BY ABS(COALESCE(change_pct,0)) DESC LIMIT 12",
            (user_id, since)).fetchall()
        held = {r['ticker'] for r in conn.execute(
            "SELECT ticker FROM portfolios WHERE user_id=? AND quantity>0", (user_id,))}
    seen = set()
    for r in rows:
        t = r['ticker']
        if t in seen:
            continue
        seen.add(t)
        out.append({
            'ticker': t, 'name': r['name'] or t, 'kind': r['kind'],
            'change_pct': r['change_pct'], 'price': r['current_price'],
            'held': t in held, 'message': r['message'],
        })
    # 보유 종목을 먼저 — 관심 종목보다 내 돈이 걸린 쪽이 먼저다
    out.sort(key=lambda s: (not s['held'], -abs(s.get('change_pct') or 0)))
    return out


@app.get("/api/assistant/briefing")
def assistant_briefing(force: bool = False, cu: dict = Depends(require_approved)):
    """비서가 먼저 건넬 말. 신호가 없으면 `{'speak': False}` 를 돌려준다.

    조용할 자유를 남겨 두는 게 중요하다. 매번 뭔가 말하는 비서는 곧 꺼진다.
    """
    uid = cu['user_id']
    sig = _brief_signals(uid)
    if len(sig) < BRIEF_MIN_SIGNALS and not force:
        return {'speak': False, 'reason': 'no_signal'}

    # 최근에 같은 말을 했으면 다시 하지 않는다
    if not force:
        with _db() as conn:
            row = conn.execute(
                "SELECT created_at FROM chat_messages WHERE user_id=? AND scope='briefing' "
                "AND role='assistant' ORDER BY id DESC LIMIT 1", (uid,)).fetchone()
        if row and (time() - row['created_at']) < BRIEF_COOLDOWN_H * 3600:
            return {'speak': False, 'reason': 'cooldown'}

    api_key = _stored_api_key()
    if not api_key:
        return {'speak': False, 'reason': 'no_api_key'}
    if _chat_monthly_count(uid) >= CHAT_MONTHLY_QUOTA and not cu.get('is_admin'):
        return {'speak': False, 'reason': 'quota'}

    lines = []
    for s in sig[:8]:
        tag = '보유' if s['held'] else '관심'
        pct = f"{s['change_pct']:+.1f}%" if s.get('change_pct') is not None else '—'
        lines.append(f"- [{tag}] {s['name']}({s['ticker']}) {pct} · {s['message']}")

    _brief_principles = _principles_text(uid)
    prompt = (
        _chat_portfolio_context(uid) + "\n\n"
        # 쌓인 원칙을 먼저 읽힌다 — 이것이 '진화하는 비서'의 고리다.
        # 없으면 빈 문자열이라 처음 쓰는 사람에게도 그대로 동작한다.
        + (_brief_principles + "\n\n" if _brief_principles else "")
        + "오늘 포착된 신호:\n" + "\n".join(lines) + "\n\n"
        + _chat_live_context(uid) + "\n\n"
        "위 신호를 바탕으로 **먼저 말을 거는 한 마디**를 쓰세요. 규칙:\n"
        "1. 3~5문장. 인사·사족 없이 바로 본론.\n"
        "2. 신호를 나열하지 말고 **무슨 뜻인지** 말하세요. 숫자는 근거로만.\n"
        "3. 보유 비중이 큰 종목을 먼저. 관심 종목은 뒤.\n"
        "4. 사라/팔라고 단정하지 마세요. 무엇을 **확인해야 하는지**를 말하세요.\n"
        "5. 마지막에 이어서 물어볼 만한 질문 2개를 제안하세요.\n"
        "JSON 으로만 답하세요: "
        '{"brief": "본문", "questions": ["질문1", "질문2"]}'
    )
    try:
        text = _call_claude(api_key, MODEL_LIGHT, prompt, 1200, 60, job='assistant_briefing')
        data = _parse_claude_json(text)
    except HTTPException as e:
        return {'speak': False, 'reason': 'ai_failed', 'detail': str(e.detail)[:120]}
    except Exception as e:
        return {'speak': False, 'reason': 'ai_failed', 'detail': str(e)[:120]}

    brief = str(data.get('brief') or '').strip()
    if not brief:
        return {'speak': False, 'reason': 'empty'}
    qs = [str(q).strip() for q in (data.get('questions') or []) if str(q).strip()][:3]

    # 대화로 이어지도록 비서의 첫 턴으로 저장한다 — 이어 묻는 말이 맥락을 잇는다.
    if not _is_demo(cu):
        with _db() as conn:
            conn.execute(
                "INSERT INTO chat_messages(user_id, scope, role, content, created_at) "
                "VALUES(?,?,?,?,?)", (uid, 'briefing', 'assistant', brief, time()))
    return {'speak': True, 'brief': brief, 'questions': qs,
            'signals': sig[:8], 'as_of': time()}


@app.get("/api/chat/history")
def chat_history(scope: str = 'general', limit: int = 50,
                 cu: dict = Depends(require_approved)):
    """이 사용자의 이 맥락 대화만. 다른 사용자·다른 맥락은 절대 섞이지 않는다.

    🟥 데모는 예외로 '아무것도 저장하지 않는다'.
      데모는 여러 방문자가 같이 쓰는 공용 계정이라, 저장하면 앞사람의 질문이
      다음 사람에게 그대로 보인다 — 2026-08-26 자산 노출과 같은 종류의 사고다.
      대신 브라우저 안에서만 대화가 이어진다(새로고침하면 사라진다).
    """
    if _is_demo(cu):
        return {'messages': [], 'demo': True,
                'quota': {'used': 0, 'limit': CHAT_MONTHLY_QUOTA}}
    lim = max(1, min(200, int(limit)))
    with _db() as conn:
        rows = conn.execute(
            "SELECT role, content, created_at FROM chat_messages "
            "WHERE user_id=? AND scope=? ORDER BY id DESC LIMIT ?",
            (cu['user_id'], str(scope or 'general'), lim)
        ).fetchall()
    msgs = [{'role': r['role'], 'content': r['content'], 'at': r['created_at']}
            for r in reversed(rows)]
    return {'messages': msgs, 'quota': {
        'used': _chat_monthly_count(cu['user_id']), 'limit': CHAT_MONTHLY_QUOTA}}


@app.delete("/api/chat/history")
def chat_history_clear(scope: str = 'general', cu: dict = Depends(require_approved)):
    with _db() as conn:
        conn.execute("DELETE FROM chat_messages WHERE user_id=? AND scope=?",
                     (cu['user_id'], str(scope or 'general')))
    return {'ok': True}


@app.post("/api/chat")
def chat_send(req: ChatReq, cu: dict = Depends(require_approved)):
    """채팅 한 턴 — SSE 스트리밍.

    스트리밍인 이유: 답이 다 나올 때까지 몇십 초 빈 화면을 보여주면 대화가 아니다.
    """
    question = _sanitize_unicode(str(req.message or '')).strip()
    if not question:
        raise HTTPException(400, "질문이 비어 있습니다.")
    if len(question) > CHAT_MAX_QUESTION:
        raise HTTPException(400, "질문이 너무 깁니다(%d자 이내)." % CHAT_MAX_QUESTION)

    used = _chat_monthly_count(cu['user_id'])
    if used >= CHAT_MONTHLY_QUOTA and not cu.get('is_admin'):
        raise HTTPException(429,
            "이번 달 대화 한도(%d회)를 모두 사용했습니다. 다음 달에 초기화됩니다."
            % CHAT_MONTHLY_QUOTA)

    api_key = _stored_api_key()
    if not api_key:
        raise HTTPException(400, "Anthropic API Key가 설정되지 않았습니다.")

    uid   = cu['user_id']
    scope = str(req.scope or 'general')

    # ── 컨텍스트 조립 (서버에서만) ──────────────────────────────────
    #  🟥 캐시 경계가 핵심이다. cache_control 은 '접두 일치' 방식이라 앞부분이
    #     한 글자만 달라져도 뒤가 전부 무효화된다. 그래서 이렇게 가른다:
    #       [캐시되는 블록] 시스템 규칙 + 보유 종목(수량·평단) + 지금 보는 리포트
    #       [캐시 안 되는 블록] 시세·평가액 — 1원만 움직여도 매번 달라진다
    #     시세를 캐시 블록에 넣으면 캐시가 사실상 한 번도 안 걸린다.
    stable = CHAT_SYSTEM + "\n" + _chat_portfolio_context(uid)
    # 투자 원칙도 턴마다 바뀌지 않는다 → 캐시되는 접두에 넣는다.
    # 여기 있어야 모든 답변이 "이 사람은 이런 기준으로 본다"를 전제로 깔고 시작한다.
    _p = _principles_text(uid)
    if _p:
        stable += "\n\n" + _p
    focus  = _chat_focus_context(uid, scope)
    if focus:
        stable += "\n\n" + focus
    live = _chat_live_context(uid)

    with _db() as conn:
        prior = conn.execute(
            "SELECT role, content FROM chat_messages WHERE user_id=? AND scope=? "
            "ORDER BY id DESC LIMIT ?",
            (uid, scope, CHAT_HISTORY_TURNS * 2)
        ).fetchall()
    messages = [{'role': r['role'], 'content': r['content']} for r in reversed(prior)]
    # 시세는 질문 바로 앞에 붙인다 — 캐시 경계 뒤라 매번 새로 계산돼도 캐시를 안 깬다
    messages.append({'role': 'user', 'content':
                     (live + "\n\n" if live else "") + question})

    payload = {
        "model": MODEL_ANALYSIS,
        # 2026-09-03: 2000 이었다가 답이 문장 중간에서 끊겨 나갔다(품질 사고).
        # 한국어는 이 토크나이저에서 글자당 토큰이 커 2000 이면 1,000자 안팎이다.
        # 상한일 뿐 생성한 만큼만 과금되므로 넉넉히 두고, 길이는 프롬프트로 조인다.
        "max_tokens": 4000,
        # cache_control 로 시스템 블록을 캐싱한다. 이 부분이 턴마다 동일해야
        # 캐시 읽기($0.20/MTok)로 떨어진다 — 안 그러면 매번 전액($2/MTok)이다.
        "system": [{"type": "text", "text": stable,
                    "cache_control": {"type": "ephemeral"}}],
        "messages": messages,
        "stream": True,
    }
    if req.use_search:
        payload["tools"] = [{"type": "web_search_20260209", "name": "web_search",
                             "max_uses": 3}]

    def gen():
        answer_parts = []
        # 토큰 사용량을 감사 로그에 남긴다. 특히 cache_read_input_tokens 가 0 이면
        # 캐시가 안 걸린다는 뜻이라 비용이 두 배가 된다 — 조용히 새는 종류의 문제라
        # 숫자를 남겨두지 않으면 알아채지 못한다.
        usage = {}
        # 답이 잘렸는지 반드시 알아야 한다. 2026-09-03 에 max_tokens 로 끊긴 답을
        # '완성된 답'처럼 저장하고 화면에도 그대로 뿌리는 사고가 있었다.
        stop_reason = {'v': ''}
        try:
            with requests.post(
                "https://api.anthropic.com/v1/messages",
                headers={"x-api-key": api_key, "anthropic-version": "2023-06-01",
                         "content-type": "application/json"},
                json=_sanitize_payload(payload), stream=True, timeout=180,
            ) as resp:
                if resp.status_code != 200:
                    body = resp.text[:200]
                    yield "event: error\ndata: %s\n\n" % json.dumps(
                        {"message": _ai_error_message(resp.status_code, body)},
                        ensure_ascii=False)
                    return
                for raw in resp.iter_lines(decode_unicode=True):
                    if not raw or not raw.startswith("data:"):
                        continue
                    chunk = raw[5:].strip()
                    if not chunk or chunk == "[DONE]":
                        continue
                    try:
                        ev = json.loads(chunk)
                    except Exception:
                        continue
                    et = ev.get("type")
                    if et == "message_start":
                        u = (ev.get("message") or {}).get("usage") or {}
                        usage.update({k: u.get(k) for k in (
                            'input_tokens', 'cache_creation_input_tokens',
                            'cache_read_input_tokens') if u.get(k) is not None})
                    elif et == "message_delta":
                        u = ev.get("usage") or {}
                        if u.get('output_tokens') is not None:
                            usage['output_tokens'] = u['output_tokens']
                        sr = (ev.get("delta") or {}).get("stop_reason")
                        if sr:
                            stop_reason['v'] = sr
                    if et == "content_block_delta":
                        d = ev.get("delta") or {}
                        # text_delta 만 흘린다. thinking/tool 델타는 화면에 낼 것이 아니다.
                        if d.get("type") == "text_delta" and d.get("text"):
                            answer_parts.append(d["text"])
                            yield "data: %s\n\n" % json.dumps(
                                {"t": d["text"]}, ensure_ascii=False)
        except Exception as e:
            yield "event: error\ndata: %s\n\n" % json.dumps(
                {"message": "응답 중 오류: %s" % str(e)[:120]}, ensure_ascii=False)
            return

        # 원장에 적는다. 이 호출은 _call_claude 를 타지 않고 직접 스트리밍하므로
        # (SSE 라 블로킹 헬퍼를 못 쓴다) 기록도 여기서 직접 한다.
        # 🟥 개인 정보는 넣지 않는다 — 작업 이름과 토큰 수뿐이다.
        _record_ai_spend('chat', payload.get('model') or MODEL_ANALYSIS, usage)

        answer = "".join(answer_parts).strip()
        # 데모 계정은 공용이므로 대화를 남기지 않는다(위 chat_history 주석 참조).
        if answer and _is_demo(cu):
            yield "event: done\ndata: %s\n\n" % json.dumps(
                {"used": 0, "limit": CHAT_MONTHLY_QUOTA, "demo": True,
                 "truncated": stop_reason['v'] == 'max_tokens',
                 "stop_reason": stop_reason['v']},
                ensure_ascii=False)
            return
        if answer:
            now = time()
            try:
                with _db() as conn:
                    conn.executemany(
                        "INSERT INTO chat_messages(user_id, scope, role, content, created_at) "
                        "VALUES (?,?,?,?,?)",
                        [(uid, scope, 'user', question, now),
                         (uid, scope, 'assistant', answer, now + 0.001)])
                _log_event(uid, 'ai_chat', {'scope': scope,
                                            'search': bool(req.use_search),
                                            'usage': usage})
            except Exception:
                pass
        yield "event: done\ndata: %s\n\n" % json.dumps(
            {"used": _chat_monthly_count(uid), "limit": CHAT_MONTHLY_QUOTA,
             "truncated": stop_reason['v'] == 'max_tokens',
             "stop_reason": stop_reason['v']},
            ensure_ascii=False)

    return StreamingResponse(gen(), media_type="text/event-stream", headers={
        "Cache-Control": "no-cache, no-store",
        # nginx/Cloudflare 가 SSE 를 버퍼링하면 스트리밍이 의미를 잃는다
        "X-Accel-Buffering": "no",
    })


# ═══════════════════════════════════════════════════════════════════════════
# 주 1회 전략 리포트 자동 갱신 (2026-08-29)
# ═══════════════════════════════════════════════════════════════════════════
# 배경: 2026-07 에 비용 때문에 서버 cron 기반 분석 갱신을 걷어냈었다. 이번에
#   오너가 "토큰 여유가 있으니 주 1회 최신으로 갱신해 달라"고 명시적으로 요청해
#   되살린다. 대신 상한을 분명히 둔다 — 예전에 비용이 문제가 됐던 이유가
#   '얼마나 도는지 몰랐던 것' 이기 때문이다.
#
# 비용 상한
#  · ai_enabled + approved 사용자만. 데모는 제외(공용 계정이라 재과금 무의미).
#  · 사용자당 1회. 실패해도 재시도하지 않는다(다음 주에 다시 돈다).
#  · 종목 분석은 기존 refresh_holdings_analysis 가 담당(자체 max_tickers 상한).
#
# ⚠ 프론트가 보내던 holdings/prices 를 여기서는 서버가 만든다. 화면 없이 도는
#   경로라 입력을 스스로 조립해야 한다 — 앱 표와 같은 소스(_batch_prices)를 쓴다.

class RefreshStrategyReq(BaseModel):
    cron_secret: str = ''
    scope:       str = 'ALL'
    # 매일 돌리기 시작하면서(2026-09-14) 상한을 둔다. 사용자가 늘면 이 한 줄이
    # 하루 청구서를 결정한다 — 1명이면 $0.06, 100명이면 $6, 매일이면 그 30배다.
    # 상한에 걸린 사용자는 다음 회차로 넘어간다(오래된 것부터).
    max_users:   int = 20


def _build_strategy_req_for(user_id: str, scope: str = 'ALL'):
    """DB 에서 StrategyReq 를 조립한다. 화면이 보내던 것과 같은 모양이어야 한다."""
    with _db() as conn:
        rows = conn.execute(
            "SELECT account, ticker, name, quantity, avg_price, sector, asset_type "
            "FROM portfolios WHERE user_id=? AND quantity > 0 ORDER BY account, ticker",
            (user_id,)
        ).fetchall()
        goal = conn.execute(
            "SELECT target_date, monthly_contribution FROM goals "
            "WHERE user_id=? ORDER BY id DESC LIMIT 1", (user_id,)
        ).fetchone()
    if not rows:
        return None
    if scope != 'ALL':
        rows = [r for r in rows if r['account'] == scope]
        if not rows:
            return None

    holdings = [{
        'account':    r['account'],
        'ticker':     r['ticker'],
        'name':       r['name'] or r['ticker'],
        'quantity':   float(r['quantity']),
        'avg_price':  float(r['avg_price'] or 0),
        'sector':     r['sector'] or '기타',
        'asset_type': r['asset_type'] or '',
    } for r in rows]

    # ⚠ 프론트가 보내는 모양과 똑같이 {ticker: {current_price: ...}} 여야 한다.
    #   float 로 넣었더니 소비부(req.prices.get(t, {}).get('current_price'))에서
    #   'float' object has no attribute 'get' 로 죽었다 — cron 만 다른 모양을 쓰면
    #   화면 경로와 갈라져서 이런 식으로 조용히 깨진다.
    prices = {}
    for t, p in (_batch_prices(sorted({r['ticker'] for r in rows})) or {}).items():
        if p and p.get('current_price') is not None:
            prices[t] = {'current_price': float(p['current_price'])}

    # 은퇴까지 햇수·월 납입은 목표 카드가 단일 입력처다(프론트 localStorage 아님).
    years, inflow = None, None
    if goal:
        try:
            from datetime import date as _d
            y, m, dd = (int(x) for x in str(goal['target_date']).split('-')[:3])
            days = (_d(y, m, dd) - _d.today()).days
            years = max(0, round(days / 365.25))
        except Exception:
            years = None
        try:
            inflow = float(goal['monthly_contribution'] or 0) or None
        except Exception:
            inflow = None

    return StrategyReq(holdings=holdings, prices=prices, scope=scope,
                       force_refresh=True,
                       years_to_retirement=years, monthly_inflow=inflow)


@app.post("/api/cron/refresh_strategy")
def cron_refresh_strategy(req: RefreshStrategyReq):
    """주 1회 — ai_enabled 승인 사용자의 전략 리포트를 최신 데이터로 다시 만든다."""
    secret = ''
    with _db() as conn:
        row = conn.execute(
            "SELECT value FROM settings WHERE key='cron_secret'").fetchone()
        if row:
            secret = row['value']
    if not secret or req.cron_secret != secret:
        raise HTTPException(403, "invalid cron secret")
    # 🟥 API 비용의 ~90% 가 이 한 줄 아래에서 났다 — 매일 도는 Opus 전략 리포트.
    skip = _skip_if_manual('refresh_strategy')
    if skip:
        return skip
    if not _stored_api_key():
        return {'refreshed': 0, 'reason': 'no_api_key'}

    with _db() as conn:
        users = [r['user_id'] for r in conn.execute(
            "SELECT user_id FROM users WHERE ai_enabled=1 AND status='approved'"
        ).fetchall()]

    cap = max(1, min(int(req.max_users or 20), 200))
    over = max(0, len(users) - cap)
    users = users[:cap]

    done, skipped, failed = 0, [], []
    for uid in users:
        if _is_demo({'user_id': uid}):
            skipped.append(uid[:4] + ':demo')
            continue
        try:
            sreq = _build_strategy_req_for(uid, req.scope)
            if sreq is None:
                skipped.append(uid[:4] + ':no_holdings')
                continue
            # 실제 사용자 요청과 같은 경로를 탄다 — 별도 구현을 두면 둘이 갈라진다
            portfolio_strategy(sreq, {'user_id': uid, 'is_admin': False,
                                      'ai_enabled': 1, 'status': 'approved'})
            done += 1
        except Exception as e:
            failed.append({'user': uid[:4], 'error': str(e)[:160]})

    _log_event('__cron__', 'cron_refresh_strategy',
               {'refreshed': done, 'skipped': len(skipped), 'failed': len(failed),
                'over_cap': over})
    return {'refreshed': done, 'skipped': skipped, 'failed': failed, 'over_cap': over}


# ═══════════════════════════════════════════════════════════════════════════
# 티커 해석 — 등록 폼 자동 채우기 (2026-09-09)
# ═══════════════════════════════════════════════════════════════════════════
# 지인 피드백: "티커를 넣으면 종목명은 자동으로 불러와야 한다고 생각합니다."
# 맞는 지적이다. 사람이 이미 아는 것을 컴퓨터가 다시 묻는 건 폼의 실패다.
#
# 섹터도 같이 돌려준다. 피드백에는 "섹터는 별로 필요 없다"고 했는데,
# 섹터를 지우면 분석 탭의 섹터별 비중·집중도 진단이 통째로 죽는다.
# 필요 없는 것은 '섹터'가 아니라 '섹터를 손으로 타이핑하는 일' 이다.
#   → 데이터는 유지하고, 입력만 없앤다.
#
# 비용: 검색 API 만 쓰고 무거운 info 조회는 하지 않는다. 섹터는 이미 받아 둔
#   종목 분석 캐시에 있으면 거기서 꺼내고, 없으면 빈 값으로 둔다(지어내지 않는다).

@ttl_cache(3600)
def _resolve_ticker(raw: str) -> dict:
    """'AAPL' / '005930' / 'BTC' → {ticker, name, sector, market}."""
    t = normalize_crypto(str(raw or '').strip().upper())
    if not t:
        return {}
    out = {'ticker': t, 'name': '', 'sector': '', 'market': ''}

    # 암호화폐는 이름표가 코드에 이미 들어 있다
    base = t[:-4] if t.endswith('-USD') else t
    if base in CRYPTO_SYMBOLS:
        out['name'] = CRYPTO_SYMBOLS[base]
        out['market'] = 'CRYPTO'
        out['sector'] = '암호화폐'
        return out

    if is_kr(t):
        out['market'] = 'KR'
        code = t[1:] if re.match(r'^A\d[0-9A-Z]{5}$', t) else t
        for r in (_search_kr(code) or []):
            if str(r.get('symbol')) == code:
                out['name'] = r.get('shortname') or ''
                break
        if not out['name']:
            hits = _search_kr(code) or []
            if hits:
                out['name'] = hits[0].get('shortname') or ''
    else:
        out['market'] = 'US'
        for r in (_yf_search(t) or []):
            if str(r.get('symbol', '')).upper() == t:
                out['name'] = r.get('shortname') or ''
                break

    # 섹터는 '이미 있는 것'만 쓴다 — 없으면 비워 둔다(추측하지 않는다)
    try:
        data, _ts = _get_stock_cache_by_ticker(t)
        if data and isinstance(data.get('sector'), str):
            out['sector'] = data['sector'].strip()
    except Exception:
        pass
    if not out['sector']:
        try:
            full = _stock_full(t) or {}
            if isinstance(full.get('sector'), str):
                out['sector'] = full['sector'].strip()
        except Exception:
            pass
    return out


# ── 한글 이름 → 미국 티커 별칭 ────────────────────────────────────────
# 네이버 검색은 국내 상장만 돌려주고(디즈니 → 결과 0건), 야후는 한글 질의를
# 받지 않는다. 한국 개인투자자가 실제로 한글로 부르는 미국 종목은 한정적이라
# 그 범위만 표로 둔다. 표에 없으면 **추측하지 않고 404** 를 준다 —
# 엉뚱한 종목을 대신 넣는 것은 빈칸으로 두는 것보다 나쁘다.
_KR_ALIAS_US = {
    '디즈니': 'DIS', '월트디즈니': 'DIS',
    '애플': 'AAPL', '테슬라': 'TSLA', '엔비디아': 'NVDA',
    '마이크로소프트': 'MSFT', '마소': 'MSFT',
    '구글': 'GOOGL', '알파벳': 'GOOGL',
    '아마존': 'AMZN', '메타': 'META', '페이스북': 'META',
    '넷플릭스': 'NFLX',
    '인텔': 'INTC', '에이엠디': 'AMD',
    '스타벅스': 'SBUX', '코카콜라': 'KO', '펩시': 'PEP',
    '나이키': 'NKE', '맥도날드': 'MCD', '비자': 'V', '마스터카드': 'MA',
    '버크셔': 'BRK-B', '버크셔해서웨이': 'BRK-B',
    '브로드컴': 'AVGO', '퀄컴': 'QCOM', '마이크론': 'MU',
    '팔란티어': 'PLTR', '유니티': 'U', '우버': 'UBER',
    '보잉': 'BA', '록히드마틴': 'LMT',
    '존슨앤존슨': 'JNJ', '화이자': 'PFE', '일라이릴리': 'LLY',
    '애브비': 'ABBV',
    '코스트코': 'COST', '월마트': 'WMT',
    '비트코인': 'BTC-USD', '이더리움': 'ETH-USD',
}


def _resolve_by_name(raw: str) -> dict:
    """'삼성전자' / 'Apple' → {ticker, name, sector, market}.

    사람은 티커를 외우고 있지 않다. '디즈니'는 알아도 DIS 는 모른다.
    이름으로 넣어도 폼이 채워져야 등록이 끝난다.

    ⚠ 확실할 때만 채운다 — 후보가 여럿이면 아무것도 돌려주지 않는다.
      엉뚱한 종목을 대신 넣는 것은 빈칸으로 두는 것보다 나쁘다.
    """
    q = str(raw or '').strip()
    if len(q) < 2:
        return {}

    # 한글로 부르는 미국 종목은 검색 소스가 없다 — 별칭표로 먼저 받는다.
    alias = _KR_ALIAS_US.get(q.replace(' ', ''))
    if alias:
        d = _resolve_ticker(alias)
        if d.get('ticker'):
            return d

    def nm(h): return str(h.get('shortname') or h.get('longname') or '').strip()

    hits: list[dict] = []
    has_hangul = any('가' <= ch <= '힣' for ch in q)
    try:
        if has_hangul:
            hits = _search_kr(q) or []
        else:
            hits = _yf_search(q) or []
            # 한글이 없어도 국내 종목일 수 있다 — 'TIGER 200'·'KODEX 200' 같은 ETF.
            # 야후가 뭐라도 돌려주면 거기서 멈추던 탓에 이런 이름은 늘 404 였다.
            # 국내에 이름이 **정확히** 일치하는 종목이 있을 때만 그걸로 바꾼다 —
            # 후보만 늘리면 '확실할 때만 채운다'는 원칙이 깨진다.
            if not any(nm(h).lower() == q.lower() for h in hits):
                kr = _search_kr(q) or []
                kr_exact = [h for h in kr if nm(h).lower() == q.lower()]
                if kr_exact:
                    hits = kr_exact
                elif not hits:
                    hits = kr
    except Exception:
        return {}
    if not hits:
        return {}

    exact = [h for h in hits if nm(h).lower() == q.lower()]
    pick = exact[0] if exact else (hits[0] if len(hits) == 1 else None)
    # 후보가 여럿인데 정확히 일치하는 이름이 없으면 고르지 않는다.
    if pick is None:
        return {}

    sym = str(pick.get('symbol') or '').strip().upper()
    if not sym:
        return {}
    d = _resolve_ticker(sym)
    if d and not d.get('name'):
        d['name'] = nm(pick)
    return d or {}


@app.get("/api/ticker/resolve")
def ticker_resolve(ticker: str = '', name: str = '',
                   cu: dict = Depends(require_approved)):
    """티커로도, 종목명으로도 같은 답을 준다."""
    if ticker.strip():
        d = _resolve_ticker(ticker)
        if not d.get('ticker'):
            raise HTTPException(400, "티커를 입력하세요.")
        return d
    if name.strip():
        d = _resolve_by_name(name)
        if not d.get('ticker'):
            raise HTTPException(404, "이름으로 종목을 찾지 못했습니다.")
        return d
    raise HTTPException(400, "티커 또는 종목명을 입력하세요.")
