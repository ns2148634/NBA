"""2 關 / 3 關串關建議（模型機率 × Pinnacle 去水機率）。

模型（:mod:`src.rating_engine`）只吃賽程、傷病與賽前戰力分快照，對強弱隊的機率
有明顯壓縮（市場給 81% 的比賽模型只給 64%），若直接用模型機率算 EV，會得到
+200% 以上這種不可能存在的高估。因此這裡先把兩邊機率混合：

    p_blend = w × p_model + (1 - w) × p_fair

* ``p_fair``：Pinnacle moneyline 以乘法去水後的主／客機率
* ``w = config.PARLAY_BLEND_WEIGHT``（預設 0.25，以市場為主）
* 單腿 edge = ``p_blend - p_fair``，只接受 2~8 個百分點；超過視為模型盲點

兩種輸出模式（都要求模型與市場方向一致）：

* ``safe``：每場取市場最看好的一邊（fair ≥ 55%），edge 絕對值 ≤ 8pt，
  排序用 joint probability（命中率優先，EV 可能為負，頁面會誠實標示）
* ``value``：edge 在 2~8pt 之間，排序用 EV，並過濾 EV > 60% 與 joint < 下限

串關只跨場（不支援同場串關），賠率相乘、機率相乘。
"""

from __future__ import annotations

import csv
import itertools
import json
import logging
import math
from datetime import datetime
from pathlib import Path
from typing import Any, Iterable, Sequence

from . import config

LOGGER = logging.getLogger(__name__)

LOG_FIELDS = (
    "created_at",
    "game_date",
    "mode",
    "legs",
    "picks",
    "decimal",
    "joint_prob",
    "ev",
    "kelly",
)


class ParlayError(ValueError):
    """串關參數或資料不合法。"""


def _as_float(value: Any) -> float | None:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    if number != number or number in (float("inf"), float("-inf")):
        return None
    return number


def blend_prob(model_p: float, fair_p: float, weight: float | None = None) -> float:
    """混合模型與市場機率（權重回歸 0~1，避免設定檔寫錯就爆掉）。"""
    w = config.PARLAY_BLEND_WEIGHT if weight is None else float(weight)
    w = min(max(w, 0.0), 1.0)
    return w * float(model_p) + (1.0 - w) * float(fair_p)


def same_direction(model_p: float, fair_p: float) -> bool:
    """模型與市場是否指向同一邊（都 ≥ 50% 或都 ≤ 50%；剛好 50% 視為同向）。"""
    return (float(model_p) - 0.5) * (float(fair_p) - 0.5) >= 0


def build_legs(
    predictions: dict | None,
    snapshot: dict | None,
    *,
    weight: float | None = None,
) -> list[dict]:
    """把每場比賽拆成主／客兩條腿，算出 fair / model / blend / edge。

    這裡**不**做篩選，讓呼叫端（以及頁面）能看到被排除的原因；
    真正篩選在 :func:`select_candidates`。
    """
    odds_by_game = {
        str(game.get("game_id")): game
        for game in (snapshot or {}).get("games") or []
        if game.get("game_id")
    }
    legs: list[dict] = []
    for game in (predictions or {}).get("predictions") or []:
        game_id = str(game.get("game_id") or "")
        odds_game = odds_by_game.get(game_id)
        if odds_game is None:
            continue
        moneyline = odds_game.get("moneyline") or {}
        for side in ("home", "away"):
            side_odds = moneyline.get(side) or {}
            fair = _as_float(side_odds.get("fair_prob"))
            decimal = _as_float(side_odds.get("decimal"))
            model = _as_float(game.get(f"{side}_win_prob"))
            if fair is None or decimal is None or decimal <= 1.0 or model is None:
                continue
            blend = blend_prob(model, fair, weight)
            other = "away" if side == "home" else "home"
            legs.append(
                {
                    "game_id": game_id,
                    "pinnacle_id": odds_game.get("pinnacle_id"),
                    "side": side,
                    "team": game.get(f"{side}_team"),
                    "opponent": game.get(f"{other}_team"),
                    "is_home": side == "home",
                    "start_time_utc": odds_game.get("start_time_utc"),
                    "decimal": round(decimal, 4),
                    "american": side_odds.get("american"),
                    "fair_prob": round(fair, 6),
                    "model_prob": round(model, 6),
                    "blend_prob": round(blend, 6),
                    "edge": round(blend - fair, 6),
                    "same_direction": same_direction(model, fair),
                }
            )
    return legs


def select_candidates(
    legs: Iterable[dict],
    mode: str,
    *,
    min_edge: float | None = None,
    max_edge: float | None = None,
    min_leg_prob: float | None = None,
) -> list[dict]:
    """依模式挑出每場最多一條合格的腿（同場不會出現兩條腿）。"""
    mode = str(mode or "").strip().lower()
    if mode not in ("safe", "value"):
        raise ParlayError(f"未知的串關模式：{mode!r}")
    low = config.PARLAY_MIN_EDGE if min_edge is None else float(min_edge)
    high = config.PARLAY_MAX_EDGE if max_edge is None else float(max_edge)
    floor = config.PARLAY_MIN_LEG_PROB if min_leg_prob is None else float(min_leg_prob)

    best: dict[str, tuple[float, dict]] = {}
    for leg in legs or []:
        if not leg.get("same_direction"):
            continue
        blend = float(leg.get("blend_prob") or 0.0)
        edge = float(leg.get("edge") or 0.0)
        fair = float(leg.get("fair_prob") or 0.0)
        if blend < floor:
            continue
        if mode == "value":
            if edge < low or edge > high:
                continue
            score = edge
        else:
            if abs(edge) > high:
                continue
            if fair < config.PARLAY_SAFE_MIN_PROB or blend < config.PARLAY_SAFE_MIN_PROB:
                continue
            score = fair
        game_id = str(leg.get("game_id") or "")
        current = best.get(game_id)
        if current is None or score > current[0]:
            best[game_id] = (score, leg)

    return [
        leg
        for _, leg in sorted(
            best.values(), key=lambda item: (-item[0], str(item[1].get("team")))
        )
    ]


def _pick_summary(leg: dict) -> dict:
    """建議卡上顯示的單腿資訊（去掉內部欄位）。"""
    return {
        "game_id": leg.get("game_id"),
        "team": leg.get("team"),
        "opponent": leg.get("opponent"),
        "side": leg.get("side"),
        "is_home": bool(leg.get("is_home")),
        "american": leg.get("american"),
        "decimal": leg.get("decimal"),
        "fair_prob": leg.get("fair_prob"),
        "model_prob": leg.get("model_prob"),
        "blend_prob": leg.get("blend_prob"),
        "edge": leg.get("edge"),
    }


def evaluate_combination(legs: Sequence[dict]) -> dict:
    """計算一組串關的賠率、聯合機率、EV 與 Kelly 比例。"""
    if not legs:
        raise ParlayError("串關至少需要一條腿")
    decimal = math.prod(float(leg.get("decimal") or 0.0) for leg in legs)
    joint = math.prod(float(leg.get("blend_prob") or 0.0) for leg in legs)
    if decimal <= 1.0 or joint <= 0.0:
        raise ParlayError("串關賠率或機率不合法")
    ev = decimal * joint - 1.0
    kelly = ev / (decimal - 1.0)
    return {
        "decimal": round(decimal, 4),
        "joint_prob": round(joint, 6),
        "ev": round(ev, 6),
        "kelly": round(max(kelly, 0.0), 6),
        "stake_fraction": round(
            max(kelly, 0.0) * config.PARLAY_KELLY_FRACTION, 6
        ),
    }


def rank_parlays(
    candidates: Sequence[dict],
    k: int,
    *,
    mode: str,
    top_n: int | None = None,
    max_ev: float | None = None,
    min_joint_prob: float | None = None,
) -> list[dict]:
    """列舉 k 關組合並排序。

    * ``value``：EV 由高到低
    * ``safe``：joint probability 由高到低

    同時套用兩道護欄：``joint_prob`` 下限與 ``EV`` 上限（超過幾乎一定是模型失準）。
    """
    mode = str(mode or "").strip().lower()
    if mode not in ("safe", "value"):
        raise ParlayError(f"未知的串關模式：{mode!r}")
    size = int(k)
    if size < 2:
        raise ParlayError("串關關數至少為 2")
    limit = config.PARLAY_TOP_N if top_n is None else max(int(top_n), 1)
    ev_cap = config.PARLAY_MAX_EV if max_ev is None else float(max_ev)
    if min_joint_prob is None:
        floor = float(config.PARLAY_MIN_JOINT_PROB.get(size, 0.05))
    else:
        floor = float(min_joint_prob)

    rows: list[dict] = []
    for combo in itertools.combinations(list(candidates), size):
        if len({str(leg.get("game_id")) for leg in combo}) < size:
            continue
        try:
            stats = evaluate_combination(combo)
        except ParlayError:
            continue
        if stats["joint_prob"] < floor:
            continue
        if stats["ev"] > ev_cap:
            continue
        rows.append(
            {
                "mode": mode,
                "legs": size,
                "picks": [_pick_summary(leg) for leg in combo],
                **stats,
            }
        )

    if mode == "safe":
        rows.sort(key=lambda row: (-row["joint_prob"], -row["decimal"]))
    else:
        rows.sort(key=lambda row: (-row["ev"], -row["joint_prob"]))
    return rows[:limit]


def _normalize_legs(legs: Iterable[int]) -> tuple[int, ...]:
    values = sorted({int(value) for value in legs if int(value) >= 2})
    if not values:
        raise ParlayError("至少需要 2 關")
    return tuple(values)


def build_suggestions(
    predictions: dict | None,
    snapshot: dict | None,
    *,
    legs: Iterable[int] = (2, 3),
    modes: Iterable[str] = ("safe", "value"),
    weight: float | None = None,
    min_edge: float | None = None,
    max_edge: float | None = None,
    top_n: int | None = None,
    moment: datetime | None = None,
) -> dict:
    """產生完整的串關建議 payload（可直接寫入 ``parlay_suggestions.json``）。"""
    blend_weight = config.PARLAY_BLEND_WEIGHT if weight is None else float(weight)
    low = config.PARLAY_MIN_EDGE if min_edge is None else float(min_edge)
    high = config.PARLAY_MAX_EDGE if max_edge is None else float(max_edge)
    limit = config.PARLAY_TOP_N if top_n is None else max(int(top_n), 1)
    counts = _normalize_legs(legs)
    mode_list = [str(mode).strip().lower() for mode in modes]
    for mode in mode_list:
        if mode not in ("safe", "value"):
            raise ParlayError(f"未知的串關模式：{mode!r}")

    leg_rows = build_legs(predictions, snapshot, weight=blend_weight)
    warnings: list[str] = list((snapshot or {}).get("warnings") or [])
    if not leg_rows:
        warnings.append("沒有任何比賽同時具備預測與 Pinnacle 賠率，無法計算串關。")

    selected_by_mode: dict[str, list[dict]] = {}
    candidates: dict[str, list[dict]] = {}
    for mode in mode_list:
        selected = select_candidates(leg_rows, mode, min_edge=low, max_edge=high)
        selected_by_mode[mode] = selected
        candidates[mode] = [_pick_summary(leg) for leg in selected]
        if not selected:
            warnings.append(
                f"{mode} 模式沒有合格的腿（模型與市場方向不同，或 edge 超出 "
                f"{low * 100:.0f}~{high * 100:.0f}pt）。"
            )

    suggestions: dict[str, dict[str, list[dict]]] = {}
    for size in counts:
        suggestions[str(size)] = {}
        for mode in mode_list:
            selected = selected_by_mode.get(mode) or []
            ranked = rank_parlays(
                selected,
                size,
                mode=mode,
                top_n=limit,
                min_joint_prob=config.PARLAY_MIN_JOINT_PROB.get(size),
            )
            suggestions[str(size)][mode] = ranked
            if selected and not ranked:
                if len(selected) < size:
                    warnings.append(
                        f"{size} 關 {mode}：只有 {len(selected)} 條合格腿，湊不成 "
                        f"{size} 關。"
                    )
                    continue
                floor = config.PARLAY_MIN_JOINT_PROB.get(size, 0.05)
                warnings.append(
                    f"{size} 關 {mode}：{len(selected)} 條合格腿都被 "
                    f"{floor * 100:.0f}% 機率下限或 EV 上限擋掉。"
                )

    return {
        "schema_version": 1,
        "source": str((snapshot or {}).get("source") or "pinnacle"),
        "game_date": str((predictions or {}).get("game_date") or ""),
        "generated_at": config.to_iso(moment or config.now_utc()),
        "odds_fetched_at": (snapshot or {}).get("fetched_at"),
        "blend_weight": round(blend_weight, 4),
        "params": {
            "min_edge": low,
            "max_edge": high,
            "min_leg_prob": config.PARLAY_MIN_LEG_PROB,
            "safe_min_prob": config.PARLAY_SAFE_MIN_PROB,
            "max_ev": config.PARLAY_MAX_EV,
            "min_joint_prob": {
                str(key): value for key, value in config.PARLAY_MIN_JOINT_PROB.items()
            },
            "top_n": limit,
            "kelly_fraction": config.PARLAY_KELLY_FRACTION,
        },
        "legs": leg_rows,
        "candidates": candidates,
        "suggestions": suggestions,
        "warnings": warnings,
    }


def write_suggestions(payload: dict, path: str | Path | None = None) -> Path:
    """原子寫入 ``data/parlay_suggestions.json``。"""
    target = Path(path or config.PARLAY_SUGGESTIONS_PATH)
    target.parent.mkdir(parents=True, exist_ok=True)
    temporary = target.with_suffix(target.suffix + ".tmp")
    temporary.write_text(
        json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    temporary.replace(target)
    return target


def _picks_text(picks: Sequence[dict]) -> str:
    return "|".join(
        f"{pick.get('team')}{'(主)' if pick.get('is_home') else '(客)'}" for pick in picks
    )


def log_suggestions(
    path: str | Path | None = None,
    payload: dict | None = None,
    *,
    moment: datetime | None = None,
) -> int:
    """把建議寫進 forward-test 用 CSV（同日、同模式、同組合只記一次）。

    只記錄建議本身，不寫賽果；結算留給後續版本人工／腳本回填，
    避免在半成品狀態下偽造 ROI。回傳本次新增的列數。
    """
    data = payload or {}
    target = Path(path or config.PARLAY_LOG_PATH)
    existing: set[tuple[str, str, str, str]] = set()
    if target.exists():
        try:
            with target.open("r", encoding="utf-8", newline="") as handle:
                for row in csv.DictReader(handle):
                    existing.add(
                        (
                            str(row.get("game_date") or ""),
                            str(row.get("mode") or ""),
                            str(row.get("legs") or ""),
                            str(row.get("picks") or ""),
                        )
                    )
        except OSError as exc:  # pragma: no cover - 磁碟問題
            LOGGER.warning("讀取 %s 失敗：%s", target, exc)

    created_at = str(data.get("generated_at") or config.to_iso(moment or config.now_utc()))
    fresh: list[dict] = []
    for size, modes in (data.get("suggestions") or {}).items():
        for mode, rows in (modes or {}).items():
            for row in rows or []:
                picks = _picks_text(row.get("picks") or [])
                key = (str(data.get("game_date") or ""), mode, str(size), picks)
                if key in existing:
                    continue
                existing.add(key)
                fresh.append(
                    {
                        "created_at": created_at,
                        "game_date": str(data.get("game_date") or ""),
                        "mode": mode,
                        "legs": size,
                        "picks": picks,
                        "decimal": row.get("decimal"),
                        "joint_prob": row.get("joint_prob"),
                        "ev": row.get("ev"),
                        "kelly": row.get("kelly"),
                    }
                )

    if not fresh:
        return 0
    target.parent.mkdir(parents=True, exist_ok=True)
    write_header = not target.exists() or target.stat().st_size == 0
    with target.open("a", encoding="utf-8", newline="") as handle:
        writer = csv.DictWriter(
            handle, fieldnames=list(LOG_FIELDS), lineterminator="\n"
        )
        if write_header:
            writer.writeheader()
        writer.writerows(fresh)
    return len(fresh)

