#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
OKX 선물 포지션 <-> 텔레그램 연동 봇 (자동 매매일지)

- 개인 채널(토픽 없음) 또는 그룹 토픽 모두 지원. TELEGRAM_TOPIC_ID를 비우면 채널로 보낸다.
- 청산 메시지에 실현손익(USDT, 수수료·펀딩비 차감 후)과 월/총 수익금을 붙인다.
  월 수익금은 매월 1일 09:00 KST에 리셋, 총 수익금은 리셋 없음.
- 매일 09:00 KST 일간 리포트, 월요일 주간 리포트, 1일 월간 리포트.
  (손익 원장 코드는 "손익 원장" 섹션 참고)

- "매매할 때마다 빠짐없이 기록되는 것"을 최우선 목표로 삼는다. 이를 위해 포지션
  스냅샷의 순간적인 증감 비교가 아니라, OKX의 최근 체결 내역(/trade/fills)을 직전
  체크포인트 이후로 전부 가져와 체결 하나하나를 순서대로 재생(replay)하며 이벤트를
  만든다. 같은 폴링 구간 안에 여러 번 매매해도, 서로 상쇄되는 매매를 해도 전부
  개별 이벤트로 남는다.
- 체결을 [신규 진입 / 추가매수 / 부분청산 / 전체청산] 4가지로 분류해 텔레그램
  그룹의 지정된 토픽(message_thread_id)에 기록을 남긴다. 레버리지만 바뀌고
  수량 변화가 없는 경우는 체결 기록에 남지 않으므로, 이 부분만 별도로 포지션
  스냅샷을 비교해 감지한다.
- "진행중인 포지션" 요약 메시지는 변동(체결 또는 레버리지 변경)이 있을 때만
  매매 메시지들 맨 끝에 새로 보낸다 (고정하지 않음). 개별 이벤트는 별도의 불변 로그 메시지로 쌓이며,
  같은 포지션에 속한 이벤트는 최초 진입 메시지에 답장(reply)으로 이어붙는다.
- GitHub Actions로 몇 분 간격 폴링하는 구조라 완전한 실시간은 아니지만, 폴링 사이에
  일어난 모든 체결을 하나도 빠짐없이 반영하는 것을 정확도의 핵심으로 삼는다.

사용 전 반드시 확인할 것
1) OKX API 키는 반드시 "읽기 전용" 권한으로 발급할 것 (출금/거래 권한 부여 금지).
2) 먼저 OKX 데모 트레이딩(모의투자) 환경에서 충분히 검증한 뒤 실계좌에 연결할 것.
   데모 트레이딩 사용 시 OKX_SIMULATED=1 환경변수를 추가하면 x-simulated-trading 헤더가 붙는다.
3) 이 스크립트는 알려진 한계가 있다 (파일 하단 "알려진 한계" 주석 참고).
"""

import base64
import hashlib
import hmac
import json
import os
import time
from datetime import datetime, timezone

import requests

# ---------------------------------------------------------------------------
# 환경 설정
# ---------------------------------------------------------------------------
OKX_BASE_URL = "https://www.okx.com"
OKX_API_KEY = os.environ["OKX_API_KEY"]
OKX_API_SECRET = os.environ["OKX_API_SECRET"]
OKX_API_PASSPHRASE = os.environ["OKX_API_PASSPHRASE"]
OKX_SIMULATED = os.environ.get("OKX_SIMULATED", "0")  # "1"이면 데모 트레이딩

TELEGRAM_BOT_TOKEN = os.environ["TELEGRAM_BOT_TOKEN"]
TELEGRAM_CHAT_ID = os.environ["TELEGRAM_CHAT_ID"]
# 개인 채널에는 토픽이 없으므로 선택값. 비워두면 채널/일반 채팅에 그대로 보낸다.
TELEGRAM_TOPIC_ID = int(os.environ.get("TELEGRAM_TOPIC_ID") or 0) or None

# 감시할 상품 종류. 선물(swap)만 본다면 SWAP만 두면 된다. 무기한/현물 등 필요에 맞게 조정.
INST_TYPES = os.environ.get("OKX_INST_TYPES", "SWAP").split(",")

STATE_PATH = os.environ.get("STATE_PATH", "state.json")


# ---------------------------------------------------------------------------
# OKX API 인증 & 요청
# ---------------------------------------------------------------------------
def _iso_timestamp() -> str:
    # OKX는 밀리초 단위 ISO8601 UTC 타임스탬프를 요구한다. 예: 2020-12-08T09:08:57.715Z
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.") + \
        f"{datetime.now(timezone.utc).microsecond // 1000:03d}Z"


def _sign(timestamp: str, method: str, request_path: str, body: str) -> str:
    # 사전해시 문자열 = timestamp + method(대문자) + requestPath(쿼리스트링 포함) + body
    prehash = f"{timestamp}{method.upper()}{request_path}{body}"
    mac = hmac.new(OKX_API_SECRET.encode(), prehash.encode(), hashlib.sha256)
    return base64.b64encode(mac.digest()).decode()


def okx_request(method: str, path: str, params: dict | None = None) -> dict:
    """OKX v5 REST API에 인증된 요청을 보낸다. GET만 사용 (읽기 전용)."""
    query = ""
    if params:
        query = "?" + "&".join(f"{k}={v}" for k, v in params.items() if v is not None)
    request_path = f"{path}{query}"
    body = ""  # GET 요청은 바디 없음

    timestamp = _iso_timestamp()
    sign = _sign(timestamp, method, request_path, body)

    headers = {
        "OK-ACCESS-KEY": OKX_API_KEY,
        "OK-ACCESS-SIGN": sign,
        "OK-ACCESS-TIMESTAMP": timestamp,
        "OK-ACCESS-PASSPHRASE": OKX_API_PASSPHRASE,
        "Content-Type": "application/json",
    }
    if OKX_SIMULATED == "1":
        headers["x-simulated-trading"] = "1"

    resp = requests.get(OKX_BASE_URL + request_path, headers=headers, timeout=15)
    resp.raise_for_status()
    data = resp.json()
    if data.get("code") != "0":
        raise RuntimeError(f"OKX API 오류: {data}")
    return data.get("data", [])


def get_positions() -> list[dict]:
    """현재 보유 중인 전체 포지션 스냅샷."""
    out = []
    for inst_type in INST_TYPES:
        out.extend(okx_request("GET", "/api/v5/account/positions", {"instType": inst_type}))
    # pos == 0 인 항목은 보유하지 않는 상태이므로 제외
    return [p for p in out if float(p.get("pos", "0") or "0") != 0]


def get_account_balance() -> dict:
    """계좌 전체 자산 정보 (총 자본 totalEq 등) - 포지션 비중 계산에 사용."""
    try:
        data = okx_request("GET", "/api/v5/account/balance", {})
        return data[0] if data else {}
    except Exception as e:
        print(f"계좌 잔고 조회 실패: {e}")
        return {}


def get_positions_history(inst_id: str, limit: int = 5) -> list[dict]:
    """완전히 청산된 포지션의 정산 기록 (실현손익 등 거래소가 확정한 값)."""
    return okx_request(
        "GET",
        "/api/v5/account/positions-history",
        {"instId": inst_id, "limit": limit},
    )


def get_order_details(inst_id: str, ord_id: str) -> dict | None:
    """일반 주문 상세 조회. algoId가 채워져 있으면 이 주문이 알고(TP/SL 등) 트리거로
    발생한 것임을 뜻한다. category로 강제청산/ADL 여부도 확인 가능."""
    try:
        orders = okx_request("GET", "/api/v5/trade/order", {"instId": inst_id, "ordId": ord_id})
    except Exception:
        return None
    return orders[0] if orders else None


def get_algo_order_details(inst_id: str, algo_id: str) -> dict | None:
    """알고 주문(조건부/TP·SL 등) 상세 조회. actualSide 필드가 'tp' 또는 'sl'로
    실제 어느 쪽이 발동됐는지 알려준다."""
    try:
        algos = okx_request("GET", "/api/v5/trade/order-algo", {"instId": inst_id, "algoId": algo_id})
    except Exception:
        return None
    return algos[0] if algos else None


def classify_close_reason(inst_id: str, ord_id: str | None) -> str | None:
    """이 청산이 [직접청산 / TP(익절) / SL(손절) / 강제청산 / ADL] 중 무엇으로 발생했는지 판별.
    조회 실패 시 None (호출부에서 이 줄 자체를 생략하도록)."""
    if not ord_id:
        return None
    order = get_order_details(inst_id, ord_id)
    if not order:
        return None

    category = order.get("category", "")
    if category == "full_liquidation":
        return "강제청산(전체)"
    if category == "partial_liquidation":
        return "강제청산(일부)"
    if category == "adl":
        return "ADL(자동감산)"

    algo_id = order.get("algoId") or (order.get("linkedAlgoOrd") or {}).get("algoId")
    if not algo_id:
        return "직접청산"

    algo = get_algo_order_details(inst_id, algo_id)
    actual_side = (algo or {}).get("actualSide", "")
    if actual_side == "tp":
        return "TP(익절)"
    if actual_side == "sl":
        return "SL(손절)"
    return "자동청산"


def get_fills_history(inst_type: str, before: str | None = None, limit: int = 100) -> list[dict]:
    """체결(거래 실행) '이력' 조회 - /trade/fills-history.
    이 엔드포인트는 이름 그대로 과거 이력 조회용이라, 방금 일어난 체결이 반영되기까지
    지연이 있을 수 있다. 감지 용도로는 get_recent_fills(아래, /trade/fills)를 쓴다."""
    params = {"instType": inst_type, "limit": str(limit)}
    if before:
        params["before"] = before
    return okx_request("GET", "/api/v5/trade/fills-history", params)


def get_recent_fills(inst_type: str, limit: int = 100, after: str | None = None) -> list[dict]:
    """최근 체결 조회 - /trade/fills. fills-history와 달리 방금 일어난 체결도
    거의 실시간으로 반영되는 엔드포인트라, 신규 체결 감지는 이쪽을 쓴다.
    after를 주면 그 billId보다 오래된 것을 준다(다음 쪽)."""
    return okx_request("GET", "/api/v5/trade/fills", {"instType": inst_type, "limit": str(limit), "after": after})


def _fills_page(inst_type: str, limit: int, after: str | None = None, tries: int = 3) -> list[dict]:
    """일시 오류는 다시 시도하고, 끝내 안 되면 예외를 그대로 올린다. 못 받은 것을 '체결 없음'으로
    넘기면 새 포지션만 저장돼 그 매매 알림이 영영 빠진다."""
    for i in range(tries):
        try:
            return get_recent_fills(inst_type, limit=limit, after=after)
        except Exception as e:
            print(f"체결 내역 조회 실패 ({inst_type}, {i + 1}/{tries}): {e}")
            if i == tries - 1:
                raise
            time.sleep(2 * (i + 1))


FILL_MAX_PAGES = 20


def get_new_fills(last_bill_id: str | None) -> list[dict]:
    """직전 체크포인트 이후 발생한 모든 체결을, 오래된 순서로 정렬해 반환한다.
    최근 것부터 100건씩 체크포인트에 닿을 때까지 거슬러 받고, billId를 직접 비교해 새 것만 고른다.
    체크포인트가 없으면(비정상 복구 상황) 한 번에 텔레그램으로 쏟아붓지 않게 최근 30건만 본다."""
    last_bid = int(last_bill_id) if last_bill_id else 0
    all_fills = []
    for inst_type in INST_TYPES:
        fills = _fills_page(inst_type, 100 if last_bid else 30)
        page = fills
        for _ in range(FILL_MAX_PAGES - 1):
            if not last_bid or len(page) < 100 or min(int(f["billId"]) for f in page) <= last_bid:
                break
            page = _fills_page(inst_type, 100, after=str(min(int(f["billId"]) for f in page)))
            fills = fills + page
        new_ones = [f for f in fills if int(f["billId"]) > last_bid]
        print(f"[fills] {inst_type}: 조회 {len(fills)}건 중 신규 {len(new_ones)}건 (체크포인트={last_bid})")
        all_fills.extend(new_ones)
    all_fills.sort(key=lambda f: int(f["billId"]))
    return all_fills


def get_latest_bill_id() -> str | None:
    """최초 실행 시 체크포인트를 잡기 위한, 가장 최근 체결의 billId."""
    latest = None
    for inst_type in INST_TYPES:
        try:
            fills = get_recent_fills(inst_type, limit=1)
        except Exception:
            fills = []
        if fills:
            bid = fills[0]["billId"]
            if latest is None or int(bid) > int(latest):
                latest = bid
    return latest


FILL_MERGE_WINDOW_SECONDS = 60  # 이 시간 안에 연달아 체결되면 하나로 합친다


def merge_fills(fills: list[dict], window_seconds: int = FILL_MERGE_WINDOW_SECONDS) -> list[dict]:
    """짧은 시간 안에 같은 종목·같은 방향(posSide)·같은 매매(side)로 연달아 체결된 것들을
    하나로 합친다. 큰 주문 하나가 거래소에서 여러 체결로 쪼개져 잡히면서
    "한 번에 진입/청산했는데 여러 건으로 나뉘어 보이는" 문제를 막기 위함.
    합쳐진 체결가는 수량 가중평균, billId는 그룹의 마지막 체결 것을 쓴다
    (체크포인트가 묶인 원본 체결 전부를 지나가도록)."""
    if not fills:
        return []
    merged: list[dict] = []
    group: dict | None = None

    def flush():
        if group is None:
            return
        sz = group["_sz"]
        merged.append({
            "instId": group["instId"],
            "posSide": group["posSide"],
            "side": group["side"],
            "fillSz": str(sz),
            "fillPx": str(group["_notional"] / sz) if sz else "0",
            "billId": group["billId"],
            "ts": group["ts"],
            "ordId": group["ordId"],
        })

    for f in fills:
        key = (f["instId"], f["posSide"], f["side"])
        ts = int(f["ts"])
        sz = float(f["fillSz"])
        px = float(f["fillPx"])
        if group is not None and group["_key"] == key and (ts - group["_last_ts"]) <= window_seconds * 1000:
            group["_sz"] += sz
            group["_notional"] += sz * px
            group["_last_ts"] = ts
            group["billId"] = f["billId"]  # 마지막 체결의 billId로 갱신
            group["ts"] = f["ts"]
            group["ordId"] = f.get("ordId")  # 청산 사유 조회용 - 마지막 체결의 주문으로 갱신
        else:
            flush()
            group = {
                "_key": key, "_sz": sz, "_notional": sz * px, "_last_ts": ts,
                "instId": f["instId"], "posSide": f["posSide"], "side": f["side"],
                "billId": f["billId"], "ts": f["ts"], "ordId": f.get("ordId"),
            }
    flush()

    if len(merged) != len(fills):
        print(f"[merge] 체결 {len(fills)}건 -> {window_seconds}초 이내 연속 체결 병합 후 {len(merged)}건")
    return merged


# ---------------------------------------------------------------------------
# 계약 수 -> 실제 수량 환산
# ---------------------------------------------------------------------------
# OKX의 `pos`/`fillSz`는 "계약(contract) 개수"이지, 실제 코인/주식 수량이 아니다.
# 계약 1개가 실제로 얼마만큼의 기초자산에 해당하는지는 상품마다 다른
# ctVal(계약 액면가) x ctMult(승수) 값을 곱해야 알 수 있다.
# 예: BTC-USDT-SWAP은 1계약 = 0.01 BTC인 식이라, 계약 수를 그대로 실제 수량인
# 것처럼 보여주면 실제보다 훨씬 크게(혹은 작게) 오인하기 쉽다.
_INSTRUMENT_CACHE: dict[str, dict] = {}


def _get_instrument_meta(inst_id: str, inst_type: str = "SWAP") -> dict:
    if inst_id in _INSTRUMENT_CACHE:
        return _INSTRUMENT_CACHE[inst_id]
    try:
        # 공개 엔드포인트라 서명 불필요
        resp = requests.get(
            f"{OKX_BASE_URL}/api/v5/public/instruments",
            params={"instType": inst_type, "instId": inst_id},
            timeout=15,
        )
        resp.raise_for_status()
        data = resp.json()
        meta = data["data"][0] if data.get("code") == "0" and data.get("data") else {}
    except Exception:
        meta = {}
    _INSTRUMENT_CACHE[inst_id] = meta
    return meta


def contracts_to_actual(inst_id: str, contracts) -> tuple[float | None, str]:
    """계약 개수를 실제 기초자산 수량으로 환산. (수량, 단위통화) 반환.
    상품 정보를 못 가져오면 (None, "") 반환 - 호출부에서 계약 수만 표기하도록 폴백."""
    meta = _get_instrument_meta(inst_id)
    ct_val = meta.get("ctVal")
    if not ct_val:
        return None, ""
    ct_mult = float(meta.get("ctMult") or 1)
    qty = abs(float(contracts)) * float(ct_val) * ct_mult
    return qty, meta.get("ctValCcy", "")


def qty_line(inst_id: str, contracts, label: str = "수량") -> str:
    """'수량: 6.18계약 (0.06 BTC)' 형태의 표시용 한 줄을 만든다."""
    n_contracts = fmt_num(contracts)
    actual, ccy = contracts_to_actual(inst_id, contracts)
    if actual is not None and ccy:
        return f"{label}: {n_contracts}계약 ({fmt_num(actual)} {ccy})"
    return f"{label}: {n_contracts}계약"


def margin_line(inst_id: str, contracts, price, lever, label: str = "마진") -> str | None:
    """계약 수 대신 "실제 투입 마진"(증거금) 기준으로 표시할 때 쓴다.
    마진 = 실제 수량 x 가격 / 레버리지. 계약 액면가를 못 가져오면 None."""
    actual_qty, _ccy = contracts_to_actual(inst_id, contracts)
    if actual_qty is None or price is None:
        return None
    try:
        price = float(price)
    except (TypeError, ValueError):
        return None
    try:
        lev = float(lever or 1)
    except (TypeError, ValueError):
        lev = 1.0
    if lev <= 0:
        lev = 1.0
    margin = actual_qty * price / lev
    quote_ccy = inst_id.split("-")[1] if "-" in inst_id else ""
    return f"{label}: {fmt_num(margin)} {quote_ccy}"


_REASON_SHORT = {
    "직접청산": "직접",
    "TP(익절)": "TP",
    "SL(손절)": "SL",
    "강제청산(전체)": "청산",
    "강제청산(일부)": "청산",
    "ADL(자동감산)": "ADL",
    "자동청산": "자동",
}


# ---------------------------------------------------------------------------
# 텔레그램 API
# ---------------------------------------------------------------------------
TG_BASE = f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}"
TELEGRAM_SEND_DELAY = 1.2  # 메시지 사이 기본 대기시간(초) - 레이트리밋 예방


def tg_call(method: str, payload: dict, max_retries: int = 5) -> dict:
    """텔레그램 API 호출. 429(rate limit)를 받으면 크래시시키는 대신
    텔레그램이 알려주는 시간만큼 기다렸다가 자동으로 재시도한다."""
    for attempt in range(max_retries):
        resp = requests.post(f"{TG_BASE}/{method}", json=payload, timeout=15)
        if resp.status_code == 429:
            try:
                retry_after = int(resp.json().get("parameters", {}).get("retry_after", 5))
            except Exception:
                retry_after = 5
            print(f"[telegram] 429 rate limit - {retry_after}초 대기 후 재시도 ({attempt + 1}/{max_retries})")
            time.sleep(retry_after + 1)
            continue
        resp.raise_for_status()
        data = resp.json()
        if not data.get("ok"):
            raise RuntimeError(f"텔레그램 API 오류: {data}")
        return data["result"]
    raise RuntimeError(f"텔레그램 API 반복 실패(429 rate limit 지속): {method}")


def tg_send(text: str, reply_to: int | None = None) -> int:
    payload = {
        "chat_id": TELEGRAM_CHAT_ID,
        "text": text,
        "parse_mode": "HTML",
    }
    if TELEGRAM_TOPIC_ID:
        payload["message_thread_id"] = TELEGRAM_TOPIC_ID
    if reply_to:
        payload["reply_to_message_id"] = reply_to
    result = tg_call("sendMessage", payload)
    return result["message_id"]


def tg_edit(message_id: int, text: str) -> None:
    tg_call(
        "editMessageText",
        {
            "chat_id": TELEGRAM_CHAT_ID,
            "message_id": message_id,
            "text": text,
            "parse_mode": "HTML",
        },
    )


def tg_pin(message_id: int) -> None:
    tg_call(
        "pinChatMessage",
        {
            "chat_id": TELEGRAM_CHAT_ID,
            "message_id": message_id,
            "disable_notification": True,
        },
    )


def tg_unpin(message_id: int) -> None:
    tg_call("unpinChatMessage", {"chat_id": TELEGRAM_CHAT_ID, "message_id": message_id})


# ---------------------------------------------------------------------------
# 상태 저장 (직전 포지션 스냅샷 + 체결 체크포인트)
# ---------------------------------------------------------------------------
def load_state() -> dict:
    if not os.path.exists(STATE_PATH):
        return {"initialized": False, "positions": {}, "summary_message_id": None}
    with open(STATE_PATH, "r", encoding="utf-8") as f:
        return json.load(f)


def save_state(state: dict) -> None:
    with open(STATE_PATH, "w", encoding="utf-8") as f:
        json.dump(state, f, ensure_ascii=False, indent=2)


def position_key(p: dict) -> str:
    # 체결(fills) 데이터에는 posId/mgnMode가 없기 때문에, 포지션과 체결을 같은
    # 키로 매칭할 수 있도록 일부러 posId를 쓰지 않고 instId+posSide만 사용한다.
    return f"{p['instId']}|{p['posSide']}"


def direction_label(p: dict) -> str:
    if p["posSide"] == "net":
        return "롱" if float(p["pos"]) > 0 else "숏"
    return "롱" if p["posSide"] == "long" else "숏"


def _leading_zero_count(ax: float) -> int:
    """0 < ax < 1 일 때, 소수점 이후 첫 유효숫자가 나오기 전까지의 0 개수."""
    s = f"{ax:.15f}"
    frac = s.split(".")[1]
    count = 0
    for ch in frac:
        if ch == "0":
            count += 1
        else:
            break
    return count


def fmt_num(x, decimals: int = 3) -> str:
    """숫자를 보기 좋게 반올림한다. 기본은 소수점 3자리.
    다만 도지코인처럼 값이 작아서 3자리로도 유효숫자가 1개뿐인 경우
    (예: 0.008 -> '8' 하나만 보임) 유효숫자가 2개 이상 보일 때까지
    자릿수를 자동으로 늘린다 (예: 0.008234 -> 0.0082, 4자리)."""
    x = float(x)
    if x == 0:
        return "0"
    ax = abs(x)
    if ax >= 1:
        # 1 이상인 값은 불필요한 끝자리 0을 지워도 유효숫자 손실 걱정이 없다
        s = f"{x:.{decimals}f}".rstrip("0").rstrip(".")
        return s if s else "0"
    # 1 미만인 값은 늘린 자릿수(d)가 "최소 유효숫자 2개 보장"을 위한 것이므로,
    # 끝자리가 우연히 0이어도 지우지 않는다 (지우면 그 보장이 깨진다 - 예: 0.070 -> 0.07)
    d = min(max(decimals, _leading_zero_count(ax) + 2), 10)  # 10자리는 안전 상한
    return f"{x:.{d}f}"


def ticker(inst_id: str) -> str:
    """'BTC-USDT-SWAP' -> 'BTC' 처럼 짧은 표시용 심볼."""
    return inst_id.split("-")[0].upper()


def direction_word(p: dict) -> str:
    """'LONG' / 'SHORT' 표시용 문자열."""
    return "LONG" if direction_label(p) == "롱" else "SHORT"


# ---------------------------------------------------------------------------
# 체결 -> 이벤트 분류
# ---------------------------------------------------------------------------
def build_snapshot_map(positions: list[dict]) -> dict:
    return {position_key(p): p for p in positions}


_ZERO_EPS = 1e-8  # 이 값 이하는 "0"으로 취급 (부동소수점 오차로 완전청산이 부분청산으로 오인되는 것 방지)


def _classify(old_mag: float, new_mag: float, direction: str, common: dict) -> list[dict]:
    """포지션 크기(항상 0 이상)의 전/후 비교만으로 이벤트 하나를 만든다.
    0과의 비교는 정확히 == 0이 아니라 아주 작은 오차범위(_ZERO_EPS) 이내인지로 판단한다.
    체결 수량들을 누적해서 더하고 빼다 보면 0.00000000003 같은 부동소수점 오차가
    남을 수 있는데, 이걸 정확히 0이 아니라고 판단해버리면 완전청산이 부분청산으로
    잘못 인식된다."""
    if abs(new_mag - old_mag) < 1e-12:
        return []
    if old_mag <= _ZERO_EPS and new_mag > _ZERO_EPS:
        return [{**common, "type": "entry", "direction": direction, "size_before": 0.0, "size_after": new_mag}]
    if new_mag <= _ZERO_EPS and old_mag > _ZERO_EPS:
        return [{**common, "type": "full_close", "direction": direction, "size_before": old_mag, "size_after": 0.0}]
    if new_mag > old_mag:
        return [{**common, "type": "add", "direction": direction, "size_before": old_mag, "size_after": new_mag}]
    return [{**common, "type": "partial_close", "direction": direction, "size_before": old_mag, "size_after": new_mag}]


def process_fills(fills: list[dict], prev_positions: dict, curr_positions: dict) -> list[tuple[str, list[dict], str, dict | None]]:
    """체결들을 오래된 순서 그대로 재생하며, 체결 하나당 (billId, 이벤트목록, 포지션 키, 그 체결 직후의 포지션)
    튜플을 만든다(다 청산했으면 포지션은 None).
    체결 단위로 묶어서 반환하는 이유는, 텔레그램 전송 도중 실패하더라도 "이 체결까지는
    확실히 처리됨"을 체결 단위로 체크포인트에 반영할 수 있게 하기 위해서다.
    체결 하나하나를 다 처리하므로, 같은 폴링 구간 안에 여러 매매가 있어도
    (심지어 서로 상쇄되어도) 전부 개별 이벤트로 남는다.

    평단가(entry_px)는 반드시 이 함수 안에서 체결을 재생하며 직접 추적한다 - curr_positions
    스냅샷은 이번 폴링 구간이 "전부 끝난 뒤"의 최종 상태 하나뿐이라, 같은 구간 안에서
    청산 후 재진입처럼 같은 종목이 여러 번 바뀌면 그 스냅샷만으로는 "몇 번째 체결 시점의
    평단가인지"를 구분할 수 없다 (전체청산 이벤트에 방금 재진입한 새 평단가가 잘못
    붙어 수익률이 엉뚱하게 0%에 가깝게 나오는 등의 원인이 된다)."""
    # 원웨이(net) 모드는 부호 있는 값으로, 헤지 모드(long/short 버킷)는 0 이상 값으로 추적.
    # size와 함께 이 포지션의 평단가(avg_px)도 같이 들고 다닌다.
    ledger: dict[str, dict] = {}
    for key, p in prev_positions.items():
        size = float(p["pos"]) if p["posSide"] == "net" else abs(float(p["pos"]))
        avg_px = float(p["avgPx"]) if p.get("avgPx") else None
        ledger[key] = {"size": size, "avg_px": avg_px}

    groups: list[tuple[str, list[dict], str, dict | None]] = []

    for f in fills:
        inst_id = f["instId"]
        pos_side = f["posSide"]
        side = f["side"]
        fill_sz = float(f["fillSz"])
        fill_px = float(f["fillPx"])
        key = f"{inst_id}|{pos_side}"
        entry = ledger.get(key, {"size": 0.0, "avg_px": None})
        old_signed = entry["size"]
        old_avg = entry["avg_px"]

        if pos_side == "short":
            delta = fill_sz if side == "sell" else -fill_sz
        else:  # long 또는 net: 매수가 증가 방향
            delta = fill_sz if side == "buy" else -fill_sz

        new_signed = old_signed + delta
        if pos_side in ("long", "short"):
            new_signed = max(new_signed, 0.0)  # 버킷 내에서는 0 미만으로 내려갈 수 없음

        ctx = curr_positions.get(key) or prev_positions.get(key) or {}
        # 실제 포지션의 증거금(마진)을 OKX가 준 값 그대로 싣는다. 계약수x가격/레버리지로
        # 직접 계산하면, 배율조정 후 추가매수처럼 레버리지가 바뀐 경우 분모가 달라져
        # 마진이 뻥튀기되는 문제가 있어서, 거래소가 확정한 imr(격리모드면 margin)을 쓴다.
        actual_margin = None
        cur_ctx = curr_positions.get(key)
        if cur_ctx:
            mv = cur_ctx.get("imr") or cur_ctx.get("margin")
            if mv:
                try:
                    actual_margin = float(mv)
                except (TypeError, ValueError):
                    actual_margin = None
        common_base = {
            "instId": inst_id,
            "key": key,
            "fill_px": fill_px,
            "lever": ctx.get("lever"),
            "ord_id": f.get("ordId"),
            "ts": f.get("ts"),
            "actual_margin": actual_margin,  # 현재 이 포지션에 실제로 들어가 있는 총 마진
        }

        def _weighted_avg(old_sz, old_px, add_sz, add_px):
            if old_sz <= _ZERO_EPS or old_px is None:
                return add_px
            return (old_sz * old_px + add_sz * add_px) / (old_sz + add_sz)

        events: list[dict] = []
        if pos_side in ("long", "short"):
            direction = "롱" if pos_side == "long" else "숏"
            if new_signed > old_signed:  # 증가(진입/추가) - 평단가 갱신
                reported_avg = _weighted_avg(old_signed, old_avg, fill_sz, fill_px)
                ledger_avg = reported_avg
            else:  # 감소(청산) - 보고용 평단가는 원래 값 그대로(청산으로 원가가 바뀌지 않음).
                # 원장에 남길 값만, 완전히 0이 되면 다음 신규 진입을 위해 리셋한다.
                reported_avg = old_avg
                ledger_avg = old_avg if new_signed > _ZERO_EPS else None
            common = {**common_base, "entry_px": reported_avg}
            events.extend(_classify(old_signed, new_signed, direction, common))
            ledger[key] = {"size": new_signed, "avg_px": ledger_avg}
        else:
            if abs(old_signed) > _ZERO_EPS and abs(new_signed) > _ZERO_EPS and (old_signed > 0) != (new_signed > 0):
                # 한 체결 안에서 방향이 뒤집힌 경우 (반대매매 초과 주문) - 전체청산 + 신규진입으로 분리
                old_dir = "롱" if old_signed > 0 else "숏"
                new_dir = "롱" if new_signed > 0 else "숏"
                events.append({**common_base, "entry_px": old_avg, "type": "full_close", "direction": old_dir,
                               "size_before": abs(old_signed), "size_after": 0.0})
                events.append({**common_base, "entry_px": fill_px, "type": "entry", "direction": new_dir,
                               "size_before": 0.0, "size_after": abs(new_signed)})
                ledger_avg = fill_px  # 새로 시작된 반대 방향 포지션의 평단가
            else:
                ref = new_signed if abs(new_signed) > _ZERO_EPS else old_signed
                direction = "롱" if ref > 0 else "숏"
                if abs(new_signed) > abs(old_signed):  # 증가
                    reported_avg = _weighted_avg(abs(old_signed), old_avg, fill_sz, fill_px)
                    ledger_avg = reported_avg
                else:  # 감소
                    reported_avg = old_avg
                    ledger_avg = old_avg if abs(new_signed) > _ZERO_EPS else None
                common = {**common_base, "entry_px": reported_avg}
                events.extend(_classify(abs(old_signed), abs(new_signed), direction, common))
            ledger[key] = {"size": new_signed, "avg_px": ledger_avg}

        now = ledger[key]
        after = None
        if abs(now["size"]) > _ZERO_EPS:
            after = {**ctx, "instId": inst_id, "posSide": pos_side, "pos": str(now["size"]),
                     "avgPx": str(now["avg_px"]) if now["avg_px"] is not None else ""}
        groups.append((f["billId"], events, key, after))

    return groups


def detect_leverage_changes(prev_positions: dict, curr_positions: dict) -> list[dict]:
    """수량 변화 없이 레버리지만 바뀐 경우. 레버리지 변경은 체결 기록에 남지 않으므로
    스냅샷 비교로만 잡아낼 수 있다."""
    events = []
    for key, curr in curr_positions.items():
        prev = prev_positions.get(key)
        if prev and str(prev.get("lever")) != str(curr.get("lever")):
            events.append({"type": "leverage_change", "key": key, "prev": prev, "curr": curr})
    return events


# ---------------------------------------------------------------------------
# 메시지 포맷
# ---------------------------------------------------------------------------
def event_header(inst_id: str, direction: str, lever, reason: str | None = None) -> str:
    """'SOL 📈 10x' 또는 청산 사유가 있으면 'BTC 📈 20x SL' 형태의 짧은 헤더.
    방향은 텍스트(롱/숏) 대신 아이콘(📈/📉)으로 표시 - 요약 표와 같은 아이콘이라 일관됨.
    배율도 요약 표와 같은 표기(Nx)로 통일."""
    icon = "📈" if direction == "롱" else "📉"
    base = f"{ticker(inst_id)} {icon} {lever}x"
    if reason:
        base += f" {_REASON_SHORT.get(reason, reason)}"
    return base


_TYPE_LABEL = {
    "entry": "매수",
    "add": "추가매수",
    "partial_close": "부분매도",
    "full_close": "전량매도",
    "leverage_change": "배율조정",
}


def format_fill_event(ev: dict) -> str:
    inst_id = ev["instId"]
    direction = ev["direction"]
    lever = ev.get("lever") or "?"
    header = event_header(inst_id, direction, lever)

    if ev["type"] == "entry":
        entry_margin = margin_line(inst_id, ev["size_after"], ev["fill_px"], lever, label="마진")
        margin_line_txt = entry_margin if entry_margin else qty_line(inst_id, ev["size_after"])
        return (
            f"<b>[{_TYPE_LABEL['entry']}]</b> {header}\n"
            f"\n"
            f"체결가: {fmt_num(ev['fill_px'])}\n"
            f"\n"
            f"{margin_line_txt}"
        )

    if ev["type"] == "add":
        added = ev["size_after"] - ev["size_before"]
        add_pct = added / ev["size_before"] * 100 if ev["size_before"] else 0
        # "추가로 투입한 마진"은 이번 체결분(체결가x수량/레버리지)으로 계산.
        added_margin = margin_line(inst_id, added, ev["fill_px"], lever, label="추가 마진")
        added_line = added_margin if added_margin else qty_line(inst_id, added, label="추가 수량")
        # "현재 총 마진"은 계산으로 추정하지 않고 OKX가 확정한 실제 마진 값을 그대로 쓴다
        # (배율조정 후 추가매수 시 계산식으로는 뻥튀기되는 문제 때문).
        quote_ccy = inst_id.split("-")[1] if "-" in inst_id else ""
        if ev.get("actual_margin") is not None:
            total_line = f"현재 총 마진: {fmt_num(ev['actual_margin'])} {quote_ccy}"
        else:
            total_margin = margin_line(inst_id, ev["size_after"], ev.get("entry_px") or ev["fill_px"], lever, label="현재 총 마진")
            total_line = total_margin if total_margin else qty_line(inst_id, ev["size_after"], label="현재 총 수량")
        return (
            f"<b>[{_TYPE_LABEL['add']}]</b> {header}\n"
            f"\n"
            f"체결가: {fmt_num(ev['fill_px'])}\n"
            f"\n"
            f"{added_line}  (기존 대비 +{add_pct:.1f}%)\n"
            f"{total_line}"
        )

    if ev["type"] == "partial_close":
        closed = ev["size_before"] - ev["size_after"]
        closed_pct = closed / ev["size_before"] * 100 if ev["size_before"] else 0
        entry_px = ev.get("entry_px")
        pnl_line = ""
        if entry_px:
            sign = 1 if direction == "롱" else -1
            price_return_pct = (ev["fill_px"] - entry_px) / entry_px * 100 * sign
            try:
                lev = float(ev.get("lever") or 1)
            except (TypeError, ValueError):
                lev = 1.0
            pnl_pct_leveraged = price_return_pct * lev
            pnl_line = f"수익률: {pnl_pct_leveraged:+.2f}%"

        reason = classify_close_reason(inst_id, ev.get("ord_id"))
        header_r = event_header(inst_id, direction, lever, reason)

        closed_margin = margin_line(inst_id, closed, entry_px, lever, label="청산 마진")
        closed_line = closed_margin if closed_margin else qty_line(inst_id, closed, label="청산 수량")

        remain = margin_line(inst_id, ev["size_after"], entry_px, lever, label="잔여 마진")
        remain_line = remain if remain else qty_line(inst_id, ev["size_after"], label="잔여 수량")

        return (
            f"<b>[{_TYPE_LABEL['partial_close']}]</b> {header_r}\n"
            f"\n"
            f"체결가: {fmt_num(ev['fill_px'])}\n"
            f"\n"
            f"{closed_line}  (보유 물량의 {closed_pct:.1f}%)\n"
            f"{remain_line}\n"
            f"\n"
            f"{pnl_line}\n"
            f"{pnl_tail(ev)}"
        ).rstrip()

    if ev["type"] == "full_close":
        reason = classify_close_reason(inst_id, ev.get("ord_id"))

        entry_px = ev.get("entry_px")
        pnl_line = ""
        if entry_px:
            sign = 1 if direction == "롱" else -1
            price_return_pct = (ev["fill_px"] - entry_px) / entry_px * 100 * sign
            try:
                lev = float(ev.get("lever") or 1)
            except (TypeError, ValueError):
                lev = 1.0
            pnl_ratio = price_return_pct * lev
            pnl_line = f"실현손익률: {pnl_ratio:+.2f}%\n"

        hold_line = ""
        hold_h = ev.get("hold_hours")
        if hold_h is not None:
            hold_line = f"보유 시간: 약 {hold_h:.1f}시간\n"

        header_r = event_header(inst_id, direction, lever, reason)
        open_px = fmt_num(entry_px) if entry_px else "-"
        return (
            f"<b>[{_TYPE_LABEL['full_close']}]</b> {header_r}\n"
            f"\n"
            f"진입가: {open_px}  →  청산가: {fmt_num(ev['fill_px'])}\n"
            f"\n"
            f"{hold_line}"
            f"{pnl_line}"
            f"{pnl_tail(ev)}"
        ).rstrip()

    return ""


def format_leverage_change(prev: dict, curr: dict) -> str:
    direction = direction_label(curr)
    icon = "📈" if direction == "롱" else "📉"
    header = f"{ticker(curr['instId'])} {icon} {prev.get('lever')}x → {curr.get('lever')}x"
    # 마진은 계산식(수량x가격/레버리지)으로 추정하지 않고 OKX가 확정한 실제 값을 쓴다.
    # 크로스 마진에서는 배율을 올리면 필요 증거금이 줄어드는데, 계산식으로는 그 동작을
    # 제대로 반영 못 해 뻥튀기/역방향으로 보이는 문제가 있어서다.
    quote_ccy = curr["instId"].split("-")[1] if "-" in curr["instId"] else ""
    mv = curr.get("imr") or curr.get("margin")
    margin_txt = None
    if mv:
        try:
            margin_txt = f"마진: {fmt_num(float(mv))} {quote_ccy}"
        except (TypeError, ValueError):
            margin_txt = None
    if not margin_txt:
        margin_txt = margin_line(curr["instId"], curr["pos"], curr["avgPx"], curr.get("lever"), label="마진") \
            or qty_line(curr["instId"], curr["pos"])
    return (
        f"<b>[{_TYPE_LABEL['leverage_change']}]</b> {header}\n"
        f"\n"
        f"평단가: {fmt_num(curr['avgPx'])}\n"
        f"\n"
        f"{margin_txt}"
    )


def compute_base_eq(curr_positions: dict, total_eq: float) -> float:
    """평가자산(total_eq)에서 보유 포지션들의 미실현 손익을 뺀 "원금 성격의 계좌(시드)".
    total_eq를 그대로 쓰면 포지션이 손실 중일 때 분모 자체가 같이 줄어들어 비중이
    100%를 넘어가는 등 왜곡이 생기기 때문에, 이 값을 비중 계산과 시드 표시에 공통으로 쓴다."""
    total_upl = sum(float(p.get("upl", 0) or 0) for p in curr_positions.values())
    return total_eq - total_upl


def format_summary(curr_positions: dict, total_eq: float = 0.0) -> str:
    base_eq = compute_base_eq(curr_positions, total_eq)
    seed_line = f"시드: {fmt_num(base_eq)} USD" if base_eq > 0 else "시드: -"

    if not curr_positions:
        return f"📌 <b>진행중인 포지션</b> 📌\n{seed_line}\n\n보유 중인 포지션 없음"

    rows = []
    total_weight = 0.0
    for p in curr_positions.values():
        emoji = "📈" if direction_label(p) == "롱" else "📉"
        pnl_pct = float(p.get("uplRatio", 0) or 0) * 100
        # 이 포지션에 물려있는 증거금(imr, 격리모드면 margin) / 원금 성격의 계좌 = 계좌 대비 비중
        margin_used = float(p.get("imr") or p.get("margin") or 0)
        weight_val = margin_used / base_eq * 100 if base_eq > 0 else 0
        total_weight += weight_val
        weight = f"{weight_val:.1f}%" if base_eq > 0 else "-"
        rows.append((emoji, ticker(p["instId"]), f"{p['lever']}x", fmt_num(p["avgPx"]), f"{pnl_pct:+.2f}%", weight))

    # 시드 줄 옆에 전체 포지션 비중의 단순 합("총 사용")을 같이 표시한다
    if base_eq > 0:
        seed_line = f"시드: {fmt_num(base_eq)} USD  |  총 사용: {total_weight:.1f}%"

    # 종목마다 글자 수가 달라서, 열 너비를 데이터에 맞춰 자동으로 맞춘다
    # (참고: <pre>/<code>는 텔레그램이 "복사" 버튼을 자동으로 붙이는 코드블록 UI라
    #  일부러 안 쓰고, 일반 텍스트 + 공백 패딩으로 정렬한다. 고정폭 글꼴이 아니라서
    #  <pre>만큼 완벽히 맞진 않지만 슬래시로 나열하던 것보단 훨씬 정돈되어 보인다.
    #  수익률/비중은 같은 줄에 붙이면 모바일 화면 폭에서 줄바꿈이 씹혀 지저분해지므로
    #  아예 다음 줄로 내리고 2칸 들여쓴다.)
    tick_w = max(len(r[1]) for r in rows) + 1
    lev_w = max(len(r[2]) for r in rows) + 1

    lines = ["📌 <b>진행중인 포지션</b> 📌", seed_line, ""]
    for emoji, tk, lv, px, pnl, weight in rows:
        lines.append(f"<b>{tk.ljust(tick_w)}</b> {lv.ljust(lev_w)} {px} {emoji}")
        lines.append(f"{pnl}  (비중 {weight})")
    lines.append("")
    lines.append(f"<i>갱신: {datetime.now(timezone.utc).strftime('%Y-%m-%d %H:%M UTC')}</i>")
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# 손익 원장 (자동 매매일지) - positions-history의 realizedPnl 기준
# ---------------------------------------------------------------------------
# realizedPnl = pnl + fee + fundingFee + liqPenalty + settledPnl (OKX 공식 문서)
#  -> 수수료·펀딩비까지 차감된 순손익이라 그대로 누적한다.
# 부분청산은 positions-history에서 별도 행이 아니라 "같은 포지션 행이 갱신"되는 구조라,
# 직전에 본 누적 realizedPnl과의 차이만큼만 더해서 이중 집계를 막는다.
# posId는 전체청산 후 30일간 재사용될 수 있어 posId+cTime을 키로 쓴다.
#
# 기간 경계: 09:00 KST = 00:00 UTC. 일간/주간(월요일)/월간(1일) 모두 이 시각으로 끊는다.
DAY_MS = 86_400_000
KST_MS = 9 * 3_600_000
EVENT_RETAIN_MS = 75 * DAY_MS   # 주간·월간·전월 비교에 필요한 기간
HIST_RETAIN_MS = 100 * DAY_MS   # 중복 방지 기록 (OKX 조회 가능 기간 3개월보다 길게)
FULL_CLOSE_TYPES = {"2", "3", "6"}  # 2 전체청산 / 3 강제청산 / 6 ADL 전체
MATCH_WINDOW_MS = 15 * 60 * 1000    # 체결 이벤트와 정산 기록을 짝지을 허용 시간차


def now_ms() -> int:
    return int(time.time() * 1000)


def fnum(v) -> float:
    try:
        return float(v)
    except (TypeError, ValueError):
        return 0.0


def floor_day_utc(t: int) -> int:
    return t - (t % DAY_MS)


def month_start_utc(t: int) -> int:
    d = datetime.fromtimestamp(t / 1000, tz=timezone.utc)
    return int(datetime(d.year, d.month, 1, tzinfo=timezone.utc).timestamp() * 1000)


def prev_month_start_utc(month_start: int) -> int:
    d = datetime.fromtimestamp(month_start / 1000, tz=timezone.utc)
    y, m = (d.year - 1, 12) if d.month == 1 else (d.year, d.month - 1)
    return int(datetime(y, m, 1, tzinfo=timezone.utc).timestamp() * 1000)


def ymd(t: int) -> str:
    return datetime.fromtimestamp(t / 1000, tz=timezone.utc).strftime("%Y-%m-%d")


def ym(t: int) -> str:
    return datetime.fromtimestamp(t / 1000, tz=timezone.utc).strftime("%Y-%m")


def kst_short(t: int) -> str:
    return datetime.fromtimestamp((t + KST_MS) / 1000, tz=timezone.utc).strftime("%m/%d %H:%M")


def kst_full(t: int) -> str:
    return datetime.fromtimestamp((t + KST_MS) / 1000, tz=timezone.utc).strftime("%Y-%m-%d %H:%M")


def money(v: float) -> str:
    v = float(v or 0)
    sign = "+" if v > 0 else "-" if v < 0 else ""
    return f"{sign}{abs(v):,.2f}"


def new_ledger() -> dict:
    return {
        "started_at": 0,
        "total": 0.0,       # 총 수익금 (리셋 없음)
        "cursor": 0,        # 처리한 positions-history 최대 uTime
        "hist": {},         # posId:cTime -> {r 누적실현, c 누적청산수량, u uTime, f 전체청산여부}
        "events": [],       # 실현손익 발생 기록 {t, d, inst, dir}
        "trades": [],       # 전체청산 완료 거래 {t, inst, dir, lever, pnl, type}
        "eq": {},           # 리포트 시점 시드 YYYY-MM-DD -> 값 (수익률 분모)
        "months": {},       # YYYY-MM -> 월 수익금 (월간 리포트 때 기록, 전월 비교용)
        "last_report_day": "",
    }


def _hkey(h: dict) -> str:
    return f"{h['posId']}:{h['cTime']}"


def fetch_positions_history_since(cursor: int, max_pages: int) -> list[dict]:
    """positions-history를 최신순으로 받아 cursor 이전까지 거슬러 올라간다 (최근 3개월 범위)."""
    out: list[dict] = []
    for inst_type in INST_TYPES:
        after = None
        for _ in range(max_pages):
            params = {"instType": inst_type, "limit": "100"}
            if after:
                params["after"] = after
            data = okx_request("GET", "/api/v5/account/positions-history", params)
            if not data:
                break
            out.extend(data)
            min_u = min(int(d["uTime"]) for d in data)
            if cursor and min_u <= cursor:
                break
            if len(data) < 100:
                break
            after = str(min_u)
    return out


def ledger_month_pnl(led: dict, t: int) -> float:
    ms = month_start_utc(t)
    return sum(e["d"] for e in led["events"] if ms <= e["t"] <= t)


def init_ledger(led: dict, now: int) -> None:
    """기존 정산 기록은 기준점으로만 저장하고 수익금에는 넣지 않는다."""
    for h in fetch_positions_history_since(0, 3):
        led["hist"][_hkey(h)] = {
            "r": fnum(h.get("realizedPnl")),
            "c": fnum(h.get("closeTotalPos")),
            "u": int(h["uTime"]),
            "f": str(h.get("type")) in FULL_CLOSE_TYPES,
        }
        led["cursor"] = max(led["cursor"], int(h["uTime"]))
    led["started_at"] = now
    led["last_report_day"] = ymd(floor_day_utc(now))  # 첫 리포트는 다음 09:00부터


def start_ledger(state: dict, curr_positions: dict, total_eq: float) -> None:
    """원장이 없으면(최초 실행 또는 기존 봇 업그레이드 직후) 기준점을 잡고 시작 메시지를 보낸다."""
    if "pnl" in state:
        return
    now = now_ms()
    led = new_ledger()
    init_ledger(led, now)
    base_eq = compute_base_eq(curr_positions, total_eq)
    if base_eq > 0:
        led["eq"][ymd(floor_day_utc(now))] = base_eq
    state["pnl"] = led
    tg_send(
        f"📒 <b>매매일지 기록 시작</b>\n{kst_full(now)} KST\n\n"
        f"이 시점 이후 청산분부터 월/총 수익금에 집계합니다.\n"
        f"리포트: 매일 09:00 일간 · 월요일 주간 · 1일 월간"
    )
    time.sleep(TELEGRAM_SEND_DELAY)


def update_ledger(led: dict) -> list[dict]:
    """새로 확정된 실현손익을 원장에 반영하고, 청산 관련 변화 목록을 돌려준다."""
    hist = fetch_positions_history_since(led["cursor"], 10)
    hist.sort(key=lambda h: int(h["uTime"]))
    changes: list[dict] = []
    for h in hist:
        k = _hkey(h)
        u = int(h["uTime"])
        prev = led["hist"].get(k, {"r": 0.0, "c": 0.0, "u": 0, "f": False})
        if u <= prev["u"]:
            continue
        r = fnum(h.get("realizedPnl"))
        c = fnum(h.get("closeTotalPos"))
        full = str(h.get("type")) in FULL_CLOSE_TYPES
        delta = r - prev["r"]
        newly_full = full and not prev["f"]
        closed_more = c > prev["c"] + 1e-12
        direction = h.get("direction") or h.get("posSide")

        if abs(delta) > 1e-12:
            led["events"].append({"t": u, "d": delta, "inst": h["instId"], "dir": direction})
            led["total"] += delta
        if newly_full:
            led["trades"].append({
                "t": u, "inst": h["instId"], "dir": direction, "lever": h.get("lever"),
                "pnl": r, "type": str(h.get("type")),
            })
        # 청산이 실제로 일어난 변화만 체결 이벤트와 짝짓는다 (펀딩비만 바뀐 경우는 조용히 합산)
        if newly_full or closed_more:
            changes.append({
                "inst": h["instId"], "dir": direction, "t": u, "delta": delta, "r": r,
                "full": newly_full, "ccy": h.get("ccy") or "USDT", "lever": h.get("lever"),
                "type": str(h.get("type")), "open": h.get("openAvgPx"), "close": h.get("closeAvgPx"),
                "month_after": ledger_month_pnl(led, u), "total_after": led["total"], "used": False,
            })
        led["hist"][k] = {"r": r, "c": c, "u": u, "f": full or prev["f"]}
        led["cursor"] = max(led["cursor"], u)
    return changes


def attach_ledger(ev: dict, changes: list[dict], led: dict) -> None:
    """청산 체결 이벤트에 같은 종목·방향·근접 시각의 정산 기록을 붙인다."""
    if ev["type"] not in ("partial_close", "full_close"):
        return
    want_dir = "long" if ev["direction"] == "롱" else "short"
    ts = int(ev.get("ts") or 0)
    best = None
    for ch in changes:
        if ch["used"] or ch["inst"] != ev["instId"] or ch["dir"] != want_dir:
            continue
        if ts and abs(ch["t"] - ts) > MATCH_WINDOW_MS:
            continue
        if ev["type"] == "full_close" and not ch["full"]:
            continue
        if best is None or abs(ch["t"] - ts) < abs(best["t"] - ts):
            best = ch
    if best:
        best["used"] = True
        ev["ledger"] = best
    else:
        now = now_ms()
        ev["ledger_now"] = (ledger_month_pnl(led, now), led["total"])


def pnl_tail(ev: dict) -> str:
    """청산 메시지 하단: 실현손익(USDT) + 월/총 수익금."""
    ch = ev.get("ledger")
    if ch:
        if ev["type"] == "full_close":
            line = f"실현손익: <b>{money(ch['r'])}</b> {ch['ccy']}"
            if abs(ch["r"] - ch["delta"]) > 1e-9:
                line += f"\n(이번 청산분 {money(ch['delta'])} · 이전 부분청산 포함 합계)"
        else:
            line = f"실현손익: {money(ch['delta'])} {ch['ccy']}"
        return f"{line}\n월 {money(ch['month_after'])} · 총 {money(ch['total_after'])} USDT"
    if "ledger_now" in ev:
        m, t = ev["ledger_now"]
        return f"실현손익: 아직 정산 기록 없음 (반영되면 [정산 반영]으로 기록)\n월 {money(m)} · 총 {money(t)} USDT"
    return ""


def format_late_settlement(ch: dict) -> str:
    """체결 메시지보다 정산 기록이 늦게 들어온 경우의 후속 기록."""
    direction = "롱" if ch["dir"] == "long" else "숏"
    label = "전량매도" if ch["full"] else "부분매도"
    if ch["type"] in ("3", "4"):
        label = "강제청산"
    elif ch["type"] in ("5", "6"):
        label = "ADL"
    amount = ch["r"] if ch["full"] else ch["delta"]
    note = ""
    if ch["full"] and abs(ch["r"] - ch["delta"]) > 1e-9:
        note = f"(이번 청산분 {money(ch['delta'])} · 이전 부분청산 포함 합계)\n"
    return (
        f"<b>[정산 반영]</b> {event_header(ch['inst'], direction, ch.get('lever') or '?')} {label}\n"
        f"\n"
        f"실현손익: <b>{money(amount)}</b> {ch['ccy']}\n"
        f"{note}"
        f"월 {money(ch['month_after'])} · 총 {money(ch['total_after'])} USDT"
    )


def prune_ledger(led: dict, now: int) -> None:
    led["events"] = [e for e in led["events"] if now - e["t"] < EVENT_RETAIN_MS]
    led["trades"] = [t for t in led["trades"] if now - t["t"] < EVENT_RETAIN_MS]
    led["hist"] = {k: v for k, v in led["hist"].items() if now - v["u"] < HIST_RETAIN_MS}
    cutoff = ymd(now - EVENT_RETAIN_MS)
    led["eq"] = {k: v for k, v in led["eq"].items() if k >= cutoff}


# ---------------------------------------------------------------------------
# 리포트 (일간 / 주간 / 월간)
# ---------------------------------------------------------------------------
def window_stats(led: dict, start: int, end: int) -> dict:
    ev = sorted((e for e in led["events"] if start <= e["t"] < end), key=lambda e: e["t"])
    tr = [t for t in led["trades"] if start <= t["t"] < end]
    wins = [t for t in tr if t["pnl"] > 0]
    losses = [t for t in tr if t["pnl"] < 0]
    gp = sum(t["pnl"] for t in wins)
    gl = abs(sum(t["pnl"] for t in losses))
    best = max(tr, key=lambda t: t["pnl"]) if tr else None
    worst = min(tr, key=lambda t: t["pnl"]) if tr else None
    cum = peak = mdd = 0.0
    by_dir = {"long": 0.0, "short": 0.0}
    by_inst: dict[str, float] = {}
    for e in ev:
        cum += e["d"]
        peak = max(peak, cum)
        mdd = max(mdd, peak - cum)
        by_dir["short" if e["dir"] == "short" else "long"] += e["d"]
        by_inst[ticker(e["inst"])] = by_inst.get(ticker(e["inst"]), 0.0) + e["d"]
    return {
        "pnl": sum(e["d"] for e in ev), "n": len(tr), "w": len(wins), "l": len(losses),
        "gp": gp, "gl": gl, "best": best, "worst": worst, "mdd": mdd,
        "by_dir": by_dir, "by_inst": by_inst,
    }


def _pct(pnl: float, base) -> str:
    if not base:
        return "수익률 확인 불가"
    return f"{pnl / base * 100:+.2f}%"


def _stat_lines(s: dict) -> list[str]:
    if not s["n"]:
        return ["완료 거래 0회"]
    pf = f"{s['gp'] / s['gl']:.2f}" if s["gl"] > 0 else ("∞ (손실 없음)" if s["gp"] > 0 else "-")
    dir_ko = lambda d: "숏" if d == "short" else "롱"
    return [
        f"완료 거래 {s['n']}회 · 승률 {s['w'] / s['n'] * 100:.1f}% ({s['w']}승 {s['l']}패)",
        f"손익비(PF) {pf}",
        f"최고 {money(s['best']['pnl'])} {ticker(s['best']['inst'])} {dir_ko(s['best']['dir'])}",
        f"최저 {money(s['worst']['pnl'])} {ticker(s['worst']['inst'])} {dir_ko(s['worst']['dir'])}",
    ]


SEP = "━━━━━━━━━━━━"


def build_daily(led: dict, day_end: int, curr_positions: dict) -> str:
    start = day_end - DAY_MS
    s = window_stats(led, start, day_end)
    lines = [
        "📊 <b>일간 리포트</b>",
        f"{kst_short(start)} ~ {kst_short(day_end)}",
        SEP,
        f"실현손익 <b>{money(s['pnl'])}</b> USDT ({_pct(s['pnl'], led['eq'].get(ymd(start)))})",
        *_stat_lines(s),
        SEP,
        f"월 {money(ledger_month_pnl(led, day_end - 1))} · 총 {money(led['total'])} USDT",
        SEP,
    ]
    if not curr_positions:
        lines.append("보유 포지션 없음")
    else:
        lines.append(f"보유 포지션 {len(curr_positions)}개")
        for p in curr_positions.values():
            icon = "📈" if direction_label(p) == "롱" else "📉"
            upl_pct = fnum(p.get("uplRatio")) * 100
            lines.append(f"• {ticker(p['instId'])} {icon} {p.get('lever')}x | 평단 {fmt_num(p['avgPx'])} | {upl_pct:+.2f}%")
    return "\n".join(lines)


def build_weekly(led: dict, week_end: int) -> str:
    start = week_end - 7 * DAY_MS
    s = window_stats(led, start, week_end)
    p = window_stats(led, start - 7 * DAY_MS, start)
    return "\n".join([
        "🗓 <b>주간 리포트</b>",
        f"{kst_short(start)} ~ {kst_short(week_end)}",
        SEP,
        f"주 수익금 <b>{money(s['pnl'])}</b> USDT ({_pct(s['pnl'], led['eq'].get(ymd(start)))})",
        f"전주 대비 {money(s['pnl'] - p['pnl'])} (전주 {money(p['pnl'])})",
        *_stat_lines(s),
        SEP,
        f"월 {money(ledger_month_pnl(led, week_end - 1))} · 총 {money(led['total'])} USDT",
    ])


def build_monthly(led: dict, month_end: int) -> tuple[str, str, float]:
    start = prev_month_start_utc(month_end)
    prev_key = ym(prev_month_start_utc(start))
    key = ym(start)
    s = window_stats(led, start, month_end)
    prev_pnl = led["months"].get(prev_key)
    lines = [
        f"📅 <b>월간 리포트 · {key}</b>",
        f"{kst_short(start)} ~ {kst_short(month_end)}",
        SEP,
        f"월 수익금 <b>{money(s['pnl'])}</b> USDT ({_pct(s['pnl'], led['eq'].get(ymd(start)))})",
        "전월 대비 확인 불가 (전월 기록 없음)" if prev_pnl is None
        else f"전월 대비 {money(s['pnl'] - prev_pnl)} (전월 {money(prev_pnl)})",
        f"총 수익금 {money(led['total'])} USDT",
        SEP,
        *_stat_lines(s),
        f"월중 최대낙폭 {'-' + format(s['mdd'], ',.2f') if s['mdd'] > 0 else '0.00'} USDT (실현손익 기준)",
        SEP,
        f"롱 {money(s['by_dir']['long'])} · 숏 {money(s['by_dir']['short'])}",
    ]
    if s["by_inst"]:
        lines.append("종목별:")
        for k, v in sorted(s["by_inst"].items(), key=lambda kv: -kv[1]):
            lines.append(f"• {k} {money(v)}")
    return "\n".join(lines), key, s["pnl"]


def run_reports(led: dict, now: int, curr_positions: dict, base_eq: float) -> list[str]:
    """09:00 KST(00:00 UTC) 이후 첫 실행에서 한 번만 리포트를 만든다."""
    day_end = floor_day_utc(now)
    day_key = ymd(day_end)
    if led.get("last_report_day") == day_key:
        return []
    if base_eq > 0:
        led["eq"][day_key] = base_eq  # 오늘 시작 시점 시드 = 다음 리포트들의 수익률 분모
    reports = [build_daily(led, day_end, curr_positions)]
    d = datetime.fromtimestamp(day_end / 1000, tz=timezone.utc)
    if d.weekday() == 0:  # 월요일
        reports.append(build_weekly(led, day_end))
    if d.day == 1:
        text, key, pnl = build_monthly(led, day_end)
        led["months"][key] = pnl
        reports.append(text)
    led["last_report_day"] = day_key
    return reports


# ---------------------------------------------------------------------------
# 메인 로직
# ---------------------------------------------------------------------------
def main():
    state = load_state()
    prev_positions = state.get("positions", {})
    thread_ids = state.get("thread_root_message_id", {})  # key -> 포지션 스레드의 첫 메시지 id
    entry_ts = state.get("entry_ts", {})  # key -> 신규 진입 시각(ms) - 전체청산 때 보유시간 계산용
    last_bill_id = state.get("last_bill_id")
    print(f"[state] initialized={state.get('initialized')}, last_bill_id={last_bill_id}, "
          f"저장된 포지션 수={len(prev_positions)}, 감시 중인 상품종류={INST_TYPES}")

    curr_positions_list = get_positions()
    curr_positions = build_snapshot_map(curr_positions_list)
    total_eq = float((get_account_balance() or {}).get("totalEq") or 0)  # 계좌 총자본 - 포지션 비중 계산용

    # 최초 실행: 이미 보유 중인 포지션을 "신규 진입"으로 오인하지 않도록 베이스라인만 저장하고,
    # 이후 체결을 빠짐없이 조회하기 위한 체크포인트(가장 최근 체결의 billId)를 확보한다.
    if not state.get("initialized"):
        state["positions"] = curr_positions
        state["initialized"] = True
        state["last_bill_id"] = get_latest_bill_id()
        state["last_base_eq"] = compute_base_eq(curr_positions, total_eq)
        print(f"[init] 확보한 체크포인트 last_bill_id={state['last_bill_id']}")
        start_ledger(state, curr_positions, total_eq)
        summary_id = tg_send(format_summary(curr_positions, total_eq))
        state["summary_message_id"] = summary_id
        state["pin_cleared"] = True
        state["thread_root_message_id"] = {}
        save_state(state)
        print("최초 실행: 베이스라인 저장 및 요약 메시지 전송 완료")
        return

    # 체결부터 받는다: 여기서 실패하면 아무것도 저장하지 않고 끝나 다음 실행이 그대로 다시 한다
    fills = get_new_fills(last_bill_id)

    # 기존 봇에서 업그레이드된 직후라면 손익 원장만 새로 시작
    start_ledger(state, curr_positions, total_eq)
    led = state["pnl"]
    ledger_changes = update_ledger(led)  # 체결 메시지를 만들기 전에 정산 기록부터 반영
    save_state(state)

    # last_bill_id가 비어있어도(초기화 당시 조회 실패 등) get_new_fills가 0으로 간주해
    # 최근 체결을 전부 "새 것"으로 처리하므로, 별도 분기 없이 그대로 호출하면 된다.
    # --- 임시 진단: OKX가 실제로 뭘 돌려주는지 원본 응답을 텔레그램으로 직접 보낸다 ---
    if os.environ.get("DEBUG_FILLS") == "1":
        import json as _json
        try:
            raw = get_recent_fills(INST_TYPES[0], limit=5)
            slim = [{"billId": r.get("billId"), "instId": r.get("instId"),
                     "posSide": r.get("posSide"), "side": r.get("side"),
                     "fillSz": r.get("fillSz"), "fillPx": r.get("fillPx"),
                     "ts": r.get("ts")} for r in raw[:5]]
            dbg = (f"🔧 <b>[진단]</b> 저장된 체크포인트: <code>{last_bill_id}</code>\n\n"
                   f"OKX /trade/fills 최근 5건:\n<code>{_json.dumps(slim, ensure_ascii=False, indent=1)}</code>")
        except Exception as e:
            dbg = f"🔧 [진단] get_recent_fills 예외: {e}"
        tg_send(dbg)

    fills = merge_fills(fills)  # 1분 이내 연속 체결은 하나로 합쳐서 이벤트를 만든다
    fill_groups = process_fills(fills, prev_positions, curr_positions)
    lever_events = detect_leverage_changes(prev_positions, curr_positions)
    total_events = 0

    # 체결 단위로 처리 + 저장을 묶는다: 텔레그램 전송 도중 실패해도, 그때까지 확실히
    # 레버리지 변경은 체결처럼 정확한 시각이 안 남아서 진짜 순서를 확신할 수 없지만,
    # "배율 조정 후 매매"가 보통의 순서라 레버리지 변경을 먼저 보내는 쪽을 기본값으로 한다.
    for ev in lever_events:
        key = ev["key"]
        tg_send(format_leverage_change(ev["prev"], ev["curr"]), reply_to=thread_ids.get(key))
        time.sleep(TELEGRAM_SEND_DELAY)

    # 체결 단위로 처리 + 저장을 묶는다: 텔레그램 전송 도중 실패해도, 그때까지 확실히
    # 보낸 체결까지는 체크포인트가 전진해있어서 다음 실행이 처음부터 다시 쏟아붓지 않는다.
    for bill_id, events, pos_key, pos_after in fill_groups:
        for ev in events:
            key = ev["key"]
            if ev["type"] == "entry":
                if ev.get("ts"):
                    entry_ts[key] = ev["ts"]
                msg_id = tg_send(format_fill_event(ev))  # 신규 진입은 항상 새 스레드로 시작
                thread_ids[key] = msg_id
            else:
                if ev["type"] == "full_close":
                    start_ts = entry_ts.pop(key, None)
                    if start_ts and ev.get("ts"):
                        ev["hold_hours"] = (int(ev["ts"]) - int(start_ts)) / 1000 / 3600
                attach_ledger(ev, ledger_changes, led)
                tg_send(format_fill_event(ev), reply_to=thread_ids.get(key))
                if ev["type"] == "full_close":
                    thread_ids.pop(key, None)
            total_events += 1
            time.sleep(TELEGRAM_SEND_DELAY)
        # 이 체결(및 여기서 파생된 이벤트 전부)까지는 처리 완료 - 체크포인트 전진 후 즉시 저장
        # (포지션도 같은 시점으로 맞춘다: 체크포인트만 나아가면 재시도 때 크기·평단이 처음 것으로 계산된다)
        state["last_bill_id"] = bill_id
        if pos_after:
            prev_positions[pos_key] = pos_after
        else:
            prev_positions.pop(pos_key, None)
        state["positions"] = prev_positions
        state["thread_root_message_id"] = thread_ids
        state["entry_ts"] = entry_ts
        save_state(state)

    # 이전 실행에서 "정산 반영 대기"로 나갔던 청산의 실현손익이 이제 들어온 경우 후속 기록
    for ch in ledger_changes:
        if not ch["used"]:
            tg_send(format_late_settlement(ch))
            total_events += 1
            time.sleep(TELEGRAM_SEND_DELAY)

    # 요약은 변동(체결 이벤트 / 레버리지 변경 / 입출금으로 인한 시드 변화)이 있을 때만
    # 새 메시지로 다시 보내고, 그걸 새로 고정한 뒤 이전 고정은 해제한다.
    # (입출금은 체결이 아니라서 total_events/lever_events로는 안 잡히므로, 시드 자체를
    # 직전 실행과 비교해서 갱신 사유로 취급한다. 다만 펀딩비 정산도 시드를 미세하게
    # 흔드는데 그건 갱신 사유로 치고 싶지 않아서, 펀딩비 수준(보통 몇 달러 이내)은
    # 걸러지도록 임계값을 넉넉히(20 USD) 잡는다 - 진짜 입출금은 보통 이보다 훨씬 큼.)
    base_eq_now = compute_base_eq(curr_positions, total_eq)
    prev_base_eq = state.get("last_base_eq")
    seed_changed = prev_base_eq is not None and abs(base_eq_now - prev_base_eq) > 20.0

    # 진행중인 포지션 요약은 변동이 있을 때 매매 메시지들 맨 끝에 새로 보낸다 (고정은 하지 않음).
    summary_id = state.get("summary_message_id")

    # 예전 버전에서 고정해둔 요약 메시지는 한 번만 고정 해제한다.
    if not state.get("pin_cleared"):
        if summary_id:
            try:
                tg_unpin(summary_id)
            except Exception as e:
                print(f"이전 요약 메시지 고정 해제 실패 (무시하고 진행): {e}")
        state["pin_cleared"] = True

    if total_events or lever_events or seed_changed or not summary_id:
        summary_id = tg_send(format_summary(curr_positions, total_eq))

    state["positions"] = curr_positions
    state["summary_message_id"] = summary_id
    state["thread_root_message_id"] = thread_ids
    state["entry_ts"] = entry_ts
    state["last_base_eq"] = base_eq_now
    save_state(state)

    # 09:00 KST 이후 첫 실행이면 일간(+월요일 주간, +1일 월간) 리포트
    reports = run_reports(led, now_ms(), curr_positions, base_eq_now)
    prune_ledger(led, now_ms())
    save_state(state)  # 리포트를 보내기 전에 저장 -> 전송 도중 실패해도 같은 리포트를 다시 쏟아내지 않음
    for text in reports:
        tg_send(text)
        time.sleep(TELEGRAM_SEND_DELAY)

    print(f"실행 완료: 체결 {len(fills)}건 -> 이벤트 {total_events + len(lever_events)}건 처리"
          f"{' (+시드 변화 감지)' if seed_changed else ''}"
          f" | 리포트 {len(reports)}건 | 총 수익금 {led['total']:.2f}")


if __name__ == "__main__":
    main()


# ---------------------------------------------------------------------------
# 알려진 한계 (필요 시 직접 보완)
# ---------------------------------------------------------------------------
# 1. 체크포인트 유실 시 최대 30건까지만 복구: last_bill_id가 없어졌을 때 종목당 최근
#    30건까지만 "새 것"으로 처리한다. 그 이상 쌓여있었다면 일부는 놓친다 (반대로 30건을
#    한꺼번에 텔레그램으로 쏟아붓다 레이트리밋에 걸려 무한 실패하는 것보다는 낫다는 절충).
# 2. 청산/ADL 등 특수 체결: 강제청산(liquidation)이나 자동감산(ADL)으로 발생한 체결도
#    일반 체결과 동일하게 처리한다 (오히려 이런 경우일수록 놓치면 안 되는 이벤트라 의도된 동작).
# 3. 레버리지 변경은 체결 기록에 남지 않아 여전히 "5분 간격 스냅샷 비교"로만 감지된다
#    (수량 변화와 동시에 일어난 경우가 아니라 순수 레버리지 조정만 있었던 경우).
# 4. GitHub Actions 워크플로우의 "상태 파일 커밋" 스텝에 if: always()가 걸려있어야,
#    파이썬 스크립트가 도중에 실패해도 그때까지 진행된 state.json 변경이 커밋된다.
#    (제공한 워크플로우 파일에는 이미 반영되어 있음 - 직접 워크플로우를 고친 경우 확인 필요)
