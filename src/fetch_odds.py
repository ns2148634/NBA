"""Pinnacle 賠率抓取層（guest API）。

``https://www.pinnacle.com/zh-TW/`` 的頁面是 SPA，HTML 本身沒有賠率；賠率由前端
向 ``guest.api.arcadia.pinnacle.com`` 取得。本模組直接打同一組端點：

* ``/leagues/487/matchups``：NBA 賽程與主客隊（``type=matchup`` 才是真實比賽）
* ``/matchups/{id}/markets/related/straight``：主市場（moneyline / spread / total）

輸出「已去水」的市場機率，供 :mod:`src.parlay` 計算串關 EV。設計原則：

* 只讀，不下注、不保存任何帳號資訊
* 非官方 API：``x-api-key`` 是頁面公開的 guest key，可用環境變數
  ``PINNACLE_API_KEY`` 覆寫；失效時丟 :class:`OddsFetchError` 讓呼叫端降級
* 任何單場失敗都只記 warning，不中斷其他場次
"""

from __future__ import annotations

import hashlib
import json
import logging
import time
import uuid
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any

import requests

from . import config

LOGGER = logging.getLogger(__name__)

_SESSION: requests.Session | None = None
_DEVICE_UUID = str(uuid.uuid4())

#: 只接受這些狀態的賽程（避開已開打 / 已結束的比賽）
_OPEN_MATCHUP_STATES = {"pending", "open"}
_OPEN_MARKET_STATES = {"open"}


class OddsFetchError(RuntimeError):
    """Pinnacle 賠率抓取或解析失敗。"""


# --------------------------------------------------------------------------
# HTTP 與快取
# --------------------------------------------------------------------------
def _headers() -> dict[str, str]:
    return {
        "x-api-key": config.PINNACLE_API_KEY,
        "x-device-uuid": _DEVICE_UUID,
        "User-Agent": (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
            "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
        ),
        "Accept": "application/json",
        "Accept-Language": "zh-TW,zh;q=0.9,en;q=0.8",
        "Referer": "https://www.pinnacle.com/zh-TW/basketball/nba/matchups",
    }


def _session() -> requests.Session:
    global _SESSION
    if _SESSION is None:
        session = requests.Session()
        session.headers.update(_headers())
        _SESSION = session
    return _SESSION


def _cache_path(url: str) -> Path:
    key = hashlib.sha1(url.encode("utf-8")).hexdigest()
    return config.CACHE_DIR / "pinnacle" / f"{key}.json"


def _cache_read(url: str, ttl_minutes: float) -> Any | None:
    path = _cache_path(url)
    if not path.exists():
        return None
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
        fetched_at = datetime.fromisoformat(payload["fetched_at"])
        body = payload["body"]
    except (OSError, ValueError, KeyError, TypeError):
        return None
    if fetched_at.tzinfo is None:
        fetched_at = fetched_at.replace(tzinfo=timezone.utc)
    age_minutes = (config.now_utc() - fetched_at).total_seconds() / 60.0
    if age_minutes > ttl_minutes:
        return None
    LOGGER.info("使用 Pinnacle 快取：%s", url)
    return body


def _cache_write(url: str, body: Any) -> None:
    path = _cache_path(url)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        temporary = path.with_suffix(".json.tmp")
        temporary.write_text(
            json.dumps(
                {"fetched_at": config.to_iso(config.now_utc()), "body": body},
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )
        temporary.replace(path)
    except OSError as exc:  # pragma: no cover - 磁碟問題
        LOGGER.debug("Pinnacle 快取寫入失敗（%s）：%s", path, exc)



def _get_json(url: str, ttl_minutes: float | None = None) -> Any:
    """取得 Pinnacle JSON（含檔案快取與指數退避重試）。"""
    use_cache = bool(config.ENABLE_CACHE)
    ttl = config.ODDS_CACHE_TTL_MINUTES if ttl_minutes is None else ttl_minutes
    if use_cache:
        cached = _cache_read(url, ttl)
        if cached is not None:
            return cached

    last_error: Exception | None = None
    attempts = max(int(config.ODDS_REQUEST_RETRIES), 1)
    for attempt in range(attempts):
        try:
            response = _session().get(url, timeout=config.ODDS_REQUEST_TIMEOUT)
        except requests.RequestException as exc:
            last_error = exc
        else:
            if response.status_code == 200:
                try:
                    body = response.json()
                except ValueError as exc:  # 回應不是 JSON
                    raise OddsFetchError(
                        f"Pinnacle 回應不是 JSON（{url}）：{exc}"
                    ) from exc
                if use_cache:
                    _cache_write(url, body)
                return body
            if response.status_code == 403:
                # 金鑰失效或地區限制（美國 IP 常見），重試沒有意義
                raise OddsFetchError(
                    "Pinnacle 拒絕存取（403）：guest key 可能失效，或此 IP 被地區限制"
                )
            if response.status_code == 404:
                raise OddsFetchError(f"Pinnacle 找不到資源（404）：{url}")
            last_error = OddsFetchError(
                f"Pinnacle 回應 HTTP {response.status_code}：{url}"
            )
        if attempt + 1 < attempts:
            time.sleep(min(2.0 ** attempt, 5.0))

    raise OddsFetchError(f"Pinnacle 請求失敗：{url}（{last_error}）")


# --------------------------------------------------------------------------
# 賠率換算
# --------------------------------------------------------------------------
def american_to_decimal(price: Any) -> float:
    """美式賠率 → 歐式（小數）賠率。``+142`` → ``2.42``、``-158`` → ``1.633``。"""
    try:
        value = float(price)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"賠率格式錯誤：{price!r}") from exc
    if value == 0 or value != value:
        raise ValueError(f"賠率不可為 0 或 NaN：{price!r}")
    if value > 0:
        return 1.0 + value / 100.0
    return 1.0 + 100.0 / abs(value)


def implied_prob(decimal: float) -> float:
    """小數賠率 → 隱含機率（含水位）。"""
    if decimal <= 1.0:
        raise ValueError(f"小數賠率必須大於 1：{decimal!r}")
    return 1.0 / decimal


def devig_multiplicative(decimals: dict[str, float]) -> dict[str, float]:
    """以乘法正規化去水（two-way 市場誤差小，Pinnacle 水位通常 2~4%）。

    回傳的機率總和為 1；輸入需全部大於 1，否則丟 ``ValueError``。
    """
    implied = {key: implied_prob(value) for key, value in decimals.items()}
    total = sum(implied.values())
    if total <= 0:
        raise ValueError("去水失敗：隱含機率總和為 0")
    return {key: value / total for key, value in implied.items()}



# --------------------------------------------------------------------------
# 賽程與主市場解析
# --------------------------------------------------------------------------
def _parse_iso(value: Any) -> datetime | None:
    """解析 Pinnacle 的 ISO 時間（支援 ``Z`` 結尾）；失敗回傳 ``None``。"""
    text = str(value or "").strip()
    if not text:
        return None
    try:
        moment = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    return moment.astimezone(timezone.utc)


def _participants(matchup: dict) -> tuple[str | None, str | None]:
    """回傳 ``(home 隊名, away 隊名)``。"""
    home = away = None
    for participant in matchup.get("participants") or []:
        if not isinstance(participant, dict):
            continue
        alignment = str(participant.get("alignment") or "").lower()
        name = str(participant.get("name") or "").strip()
        if not name:
            continue
        if alignment == "home":
            home = name
        elif alignment == "away":
            away = name
    return home, away


def _select_moneyline_market(markets: Any) -> dict | None:
    """挑出「全場、非替代盤、開放中」的 moneyline（period 0）。"""
    for market in markets or []:
        if not isinstance(market, dict):
            continue
        if str(market.get("type") or "").lower() != "moneyline":
            continue
        if int(market.get("period") or 0) != 0:
            continue
        if market.get("isAlternate"):
            continue
        if str(market.get("status") or "").lower() not in _OPEN_MARKET_STATES:
            continue
        return market
    return None


def parse_matchups(body: Any, game_date: date) -> list[dict]:
    """從 ``/leagues/487/matchups`` 回應挑出指定 ET 日期、可串關的 NBA 賽程。"""
    if not isinstance(body, list):
        raise OddsFetchError("Pinnacle matchups 回應格式錯誤（應為陣列）")
    matchups: list[dict] = []
    for item in body:
        if not isinstance(item, dict):
            continue
        if str(item.get("type") or "").lower() != "matchup":
            continue
        if str(item.get("status") or "").lower() not in _OPEN_MATCHUP_STATES:
            continue
        if str(item.get("parlayRestriction") or "").lower() == "none":
            continue
        start = _parse_iso(item.get("startTime"))
        if start is None or start.astimezone(config.TZ_ET).date() != game_date:
            continue
        home_name, away_name = _participants(item)
        home_team = config.resolve_team(home_name)
        away_team = config.resolve_team(away_name)
        if not home_team or not away_team:
            LOGGER.warning("Pinnacle 隊名無法對應：%s @ %s", away_name, home_name)
            continue
        matchups.append(
            {
                "pinnacle_id": item.get("id"),
                "home_name": home_name,
                "away_name": away_name,
                "home_team": home_team,
                "away_team": away_team,
                "start_time_utc": config.to_iso(start),
            }
        )
    return matchups


def fetch_nba_matchups(game_date: date, moment: datetime | None = None) -> dict:
    """抓取指定 ET 日期的 Pinnacle NBA 賽程。"""
    url = f"{config.PINNACLE_API_BASE}/leagues/{config.PINNACLE_LEAGUE_ID}/matchups"
    body = _get_json(url)
    matchups = parse_matchups(body, game_date)
    warnings: list[str] = []
    if not matchups:
        warnings.append(f"Pinnacle 在 {game_date}（ET）查無可用的 NBA 賽程。")
    return {"matchups": matchups, "warnings": warnings, "source": "pinnacle"}


def parse_moneyline(markets: Any) -> dict:
    """把 markets 回應解析成兩邊的小數賠率與去水機率。"""
    market = _select_moneyline_market(markets)
    if market is None:
        raise OddsFetchError("找不到開放的 moneyline 主市場")
    prices: dict[str, float] = {}
    for price in market.get("prices") or []:
        if not isinstance(price, dict):
            continue
        designation = str(price.get("designation") or "").lower()
        if designation not in ("home", "away"):
            continue
        try:
            prices[designation] = american_to_decimal(price.get("price"))
        except ValueError as exc:
            raise OddsFetchError(f"{designation} 賠率無法解析：{exc}") from exc
    if "home" not in prices or "away" not in prices:
        raise OddsFetchError("moneyline 缺少主隊或客隊價格")
    fair = devig_multiplicative(prices)
    vig = implied_prob(prices["home"]) + implied_prob(prices["away"]) - 1.0
    result: dict[str, Any] = {
        "market_id": market.get("id"),
        "vig": round(vig, 4),
    }
    american = {}
    for price in market.get("prices") or []:
        if isinstance(price, dict):
            designation = str(price.get("designation") or "").lower()
            if designation in ("home", "away"):
                american[designation] = price.get("price")
    for side in ("home", "away"):
        result[side] = {
            "american": american.get(side),
            "decimal": round(prices[side], 4),
            "fair_prob": round(fair[side], 4),
        }
    return result


def fetch_moneyline(matchup_id: Any) -> dict:
    """抓取單場比賽的全場 moneyline。"""
    url = (
        f"{config.PINNACLE_API_BASE}/matchups/{matchup_id}"
        "/markets/related/straight"
    )
    return parse_moneyline(_get_json(url))


def fetch_odds_snapshot(
    predictions: dict | None,
    game_date: date | None = None,
    moment: datetime | None = None,
) -> dict:
    """依既有預測檔的賽程抓 Pinnacle 賠率，回傳可直接寫檔的快照。

    單場失敗只記 warning；完全抓不到時回傳 ``games=[]``，由呼叫端決定如何降級。
    """
    games = [
        game
        for game in (predictions or {}).get("predictions") or []
        if game.get("game_id")
    ]
    if game_date is None:
        raw = str((predictions or {}).get("game_date") or "").strip()
        try:
            game_date = date.fromisoformat(raw)
        except ValueError:
            game_date = (moment or config.now_utc()).astimezone(config.TZ_ET).date()

    matchups_payload = fetch_nba_matchups(game_date, moment)
    warnings: list[str] = list(matchups_payload.get("warnings") or [])
    index = {
        (matchup["home_team"], matchup["away_team"]): matchup
        for matchup in matchups_payload.get("matchups") or []
    }

    rows: list[dict] = []
    unmatched: list[str] = []
    for game in games:
        home_team = str(game.get("home_team") or "")
        away_team = str(game.get("away_team") or "")
        matchup = index.get((home_team, away_team))
        if matchup is None:
            unmatched.append(f"{away_team} @ {home_team}")
            continue
        try:
            moneyline = fetch_moneyline(matchup.get("pinnacle_id"))
        except OddsFetchError as exc:
            warnings.append(f"{away_team} @ {home_team} 賠率解析失敗：{exc}")
            continue
        rows.append(
            {
                "game_id": str(game.get("game_id")),
                "pinnacle_id": matchup.get("pinnacle_id"),
                "home_team": home_team,
                "away_team": away_team,
                "start_time_utc": matchup.get("start_time_utc"),
                "moneyline": moneyline,
            }
        )
    if unmatched:
        warnings.append("Pinnacle 找不到對應賽事：" + "、".join(unmatched))
    if not rows:
        warnings.append("本次沒有任何比賽取得 Pinnacle 賠率。")

    return {
        "schema_version": 1,
        "source": "pinnacle",
        "league_id": config.PINNACLE_LEAGUE_ID,
        "game_date": game_date.isoformat(),
        "fetched_at": config.to_iso(moment or config.now_utc()),
        "warnings": warnings,
        "games": rows,
    }


def write_snapshot(payload: dict, path: str | Path | None = None) -> Path:
    """原子寫入 ``data/odds_snapshot.json``。"""
    target = Path(path or config.ODDS_SNAPSHOT_PATH)
    target.parent.mkdir(parents=True, exist_ok=True)
    temporary = target.with_suffix(target.suffix + ".tmp")
    temporary.write_text(
        json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    temporary.replace(target)
    return target

    return {"matchups": matchups, "warnings": warnings, "source": "pinnacle"}
