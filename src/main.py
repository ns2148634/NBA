"""指令列入口：``python -m src.main``。

範例：

    python -m src.main --mode base
    python -m src.main --mode predict --date 2026-11-17
    python -m src.main --mode predict --next-day   # 下一賽事日 → data/next_predictions.json
    python -m src.main --mode both --skip-injuries --dry-run
    python -m src.main --mode settle
    python -m src.main --mode parlay --legs 2,3          # Pinnacle 賠率 + 串關建議
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import sys
from datetime import date, datetime, timedelta
from pathlib import Path

from . import config, fetch_injuries, fetch_odds, fetch_stats, parlay, rating_engine

LOGGER = logging.getLogger("nba.main")


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        prog="python -m src.main",
        description="NBA 每日球隊戰力評分與賽果預測（資料來源：nba_api + nbainjuries）",
    )
    parser.add_argument(
        "--mode",
        choices=("base", "predict", "both", "settle", "parlay"),
        default="both",
        help=(
            "base=只更新戰力分、predict=產生當日預測、both=兩者、settle=回填歷史賽果、"
            "parlay=抓 Pinnacle 賠率並產生 2/3 關串關建議"
        ),
    )
    parser.add_argument(
        "--date",
        dest="game_date",
        default=None,
        help="比賽日期（美東時間 YYYY-MM-DD），預設為今天",
    )
    parser.add_argument(
        "--next-day",
        dest="next_day",
        action="store_true",
        help=(
            "改為產生「下一個美東賽事日」的預測，寫入 data/next_predictions.json"
            "（不覆蓋當日預測；不適用於 settle）"
        ),
    )
    parser.add_argument(
        "--season",
        default=None,
        help="賽季字串（例如 2026-27），預設依日期自動推算",
    )
    parser.add_argument(
        "--season-type",
        default=config.SEASON_TYPE,
        choices=(config.SEASON_TYPE, config.PLAYOFF_SEASON_TYPE),
        help="球季類型",
    )
    parser.add_argument(
        "--skip-injuries",
        action="store_true",
        help="不抓取傷病報告（不套用傷病扣分）",
    )
    parser.add_argument(
        "--no-cache",
        action="store_true",
        help="忽略 .cache/ 的 API 快取，強制重新抓取",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="只計算並印出結果，不寫入 data/",
    )
    parser.add_argument(
        "--legs",
        default="2,3",
        help="串關關數（逗號分隔，例如 2,3）；僅 --mode parlay 使用",
    )
    parser.add_argument(
        "--blend-weight",
        dest="blend_weight",
        type=float,
        default=None,
        help=(
            "串關機率混合權重（0~1，預設 "
            f"{config.PARLAY_BLEND_WEIGHT}）：p = w×模型 + (1-w)×Pinnacle 去水機率"
        ),
    )
    parser.add_argument(
        "--max-edge",
        dest="max_edge",
        type=float,
        default=None,
        help=(
            "單腿 edge 上限（小數，預設 "
            f"{config.PARLAY_MAX_EDGE}）；超出視為模型盲點、不出串關"
        ),
    )
    parser.add_argument(
        "--parlay-mode",
        dest="parlay_mode",
        choices=("safe", "value", "both"),
        default="both",
        help="串關輸出模式：safe=市場穩健、value=模型價值、both=兩者（預設）",
    )
    parser.add_argument(
        "--no-parlay-log",
        dest="no_parlay_log",
        action="store_true",
        help="不寫入 data/parlay_log.csv（預設會記錄建議，供日後回測）",
    )
    parser.add_argument(
        "--log-level",
        default=config.LOG_LEVEL,
        choices=("DEBUG", "INFO", "WARNING", "ERROR"),
        help="log 等級",
    )
    return parser.parse_args(argv)


def setup_logging(level: str) -> None:
    logging.basicConfig(
        level=getattr(logging, str(level).upper(), logging.INFO),
        format=config.LOG_FORMAT,
        datefmt=config.LOG_DATEFMT,
    )


def parse_target_date(value: str | None) -> date | None:
    if not value:
        return None
    try:
        return datetime.strptime(str(value).strip(), "%Y-%m-%d").date()
    except ValueError as exc:
        raise ValueError(f"日期格式錯誤：{value}（應為 YYYY-MM-DD）") from exc


def _log_rating_table(ratings: dict) -> None:
    teams = sorted(
        (ratings.get("teams") or {}).values(),
        key=lambda item: item.get("base_rating") or 0.0,
        reverse=True,
    )
    LOGGER.info("戰力分排名（賽季 %s，共 %d 隊）", ratings.get("season"), len(teams))
    for rank, team in enumerate(teams, start=1):
        LOGGER.info(
            "#%2d %-4s %-24s 評分 %5.2f | ORtg %5.1f DRtg %5.1f Pace %5.1f | GP %2d %s",
            rank,
            team.get("abbreviation"),
            team.get("name"),
            team.get("base_rating") or 0.0,
            team.get("off_rating") or 0.0,
            team.get("def_rating") or 0.0,
            team.get("pace") or 0.0,
            team.get("games_played") or 0,
            team.get("data_quality"),
        )


def _log_predictions(payload: dict) -> None:
    predictions = payload.get("predictions") or []
    if not predictions:
        LOGGER.warning("%s（ET）沒有可預測的賽事。", payload.get("game_date"))
        return
    status = "可用" if (payload.get("injury_report") or {}).get("available") else "不可用"
    LOGGER.info(
        "%s（ET）共 %d 場預測，傷病資料：%s",
        payload.get("game_date"),
        len(predictions),
        status,
    )
    for item in predictions:
        if item.get("predicted_winner") == item.get("home_team"):
            winner, winner_score = item.get("home_team"), item.get("predicted_home_score")
            loser, loser_score = item.get("away_team"), item.get("predicted_away_score")
        else:
            winner, winner_score = item.get("away_team"), item.get("predicted_away_score")
            loser, loser_score = item.get("home_team"), item.get("predicted_home_score")
        LOGGER.info(
            "%s @ %s（%s）預測勝隊 %s %s - %s %s | 分差 %+.1f 總分 %.1f | 主勝率 %.1f%% | 信心 %s",
            item.get("away_team"),
            item.get("home_team"),
            item.get("game_time_et") or "--:--",
            winner,
            winner_score,
            loser,
            loser_score,
            item.get("predicted_margin") or 0.0,
            item.get("predicted_total") or 0.0,
            (item.get("home_win_prob") or 0.0) * 100.0,
            item.get("confidence"),
        )


def run_base(args: argparse.Namespace, season: str) -> dict:
    """更新 data/team_ratings.json。"""
    LOGGER.info("開始更新基礎戰力分（%s / %s）", season, args.season_type)
    stats_payload = fetch_stats.fetch_all_team_stats(season, args.season_type)
    for message in stats_payload.get("warnings") or []:
        LOGGER.warning("資料警告：%s", message)

    ratings = rating_engine.compute_team_ratings(stats_payload)
    if not ratings.get("teams"):
        raise fetch_stats.StatsFetchError("戰力分計算結果為空，請確認賽季參數。")
    LOGGER.info("資料來源：%s", ratings.get("data_source") or "nba_api")

    if args.dry_run:
        LOGGER.info("--dry-run：不寫入 %s", config.TEAM_RATINGS_PATH)
    else:
        rating_engine.write_json(config.TEAM_RATINGS_PATH, ratings)
        LOGGER.info("已寫入 %s", config.TEAM_RATINGS_PATH)

    _log_rating_table(ratings)
    return ratings


def load_or_refresh_ratings(
    args: argparse.Namespace,
    season: str,
    games: list[dict] | None = None,
    warnings: list[str] | None = None,
) -> dict:
    """優先沿用 26 小時內且賽季相符的戰力分，否則重新計算。

    ``games`` 是當日賽程：一旦有場次已經開球，就**不重算**戰力分
    （賽果已進入聯盟累積數據，重算等於讓模型偷看答案），改用舊快照並留下 warning。
    呼叫端可傳 ``warnings`` 收集訊息，最後寫進預測檔的 ``warnings``。
    """
    ratings = rating_engine.load_team_ratings()
    if ratings is not None:
        age = rating_engine.ratings_age_hours(ratings)
        same_season = ratings.get("season") == season
        if same_season and age is not None and age <= config.RATING_MAX_AGE_HOURS:
            LOGGER.info(
                "沿用既有戰力分（產生於 %s，距今 %.1f 小時，資料來源 %s）",
                ratings.get("generated_at"),
                age,
                ratings.get("data_source") or "未知",
            )
            return ratings
        if same_season and rating_engine.any_game_started(games):
            age_text = f"{age:.1f}" if age is not None else "未知"
            day_text = next(
                (
                    str(game.get("game_date"))
                    for game in games or []
                    if game.get("game_date")
                ),
                "",
            )
            message = (
                f"戰力分快照產生於 {ratings.get('generated_at')}"
                f"（距今 {age_text} 小時），但 {day_text or '當日'}（ET）已有場次開打："
                "為避免把已結束的賽果算進 Net Rating，本次沿用舊快照、不重新計算。"
            )
            LOGGER.warning(message)
            if warnings is not None:
                warnings.append(message)
            return ratings
        LOGGER.info(
            "既有戰力分需要更新（season=%s，age=%s 小時）",
            ratings.get("season"),
            f"{age:.1f}" if age is not None else "未知",
        )
    else:
        LOGGER.info("找不到可用的 team_ratings.json，先計算基礎戰力分。")
    return run_base(args, season)


def _prediction_target_path(args: argparse.Namespace | None = None) -> Path:
    """本次預測要寫入的檔案。

    ``--next-day`` 寫 ``data/next_predictions.json``（給頁面的「下一賽事日」區塊），
    其餘一律寫 ``data/daily_predictions.json``，避免隔日預測覆蓋當日預測。
    """
    if args is not None and getattr(args, "next_day", False):
        return Path(config.NEXT_PREDICTIONS_PATH)
    return Path(config.DAILY_PREDICTIONS_PATH)


def _load_existing_predictions(path: str | Path | None = None) -> dict:
    """讀取既有的預測檔（預設 daily_predictions.json；讀不到就回傳空 dict）。"""
    target = Path(path or config.DAILY_PREDICTIONS_PATH)
    try:
        if not target.exists():
            return {}
        with target.open("r", encoding="utf-8") as handle:
            data = json.load(handle)
    except (OSError, json.JSONDecodeError) as exc:
        LOGGER.warning("讀取既有預測檔失敗（%s）：%s", target, exc)
        return {}
    return data if isinstance(data, dict) else {}


def _should_keep_pre_game(existing: dict, payload: dict) -> bool:
    """既有檔案是賽前預測、而本次全部是賽後預測時，保留既有賽前預測。"""
    if not existing or existing.get("game_date") != payload.get("game_date"):
        return False
    old_games = existing.get("predictions") or []
    new_games = payload.get("predictions") or []
    if not old_games or not new_games:
        return False
    old_all_pre_game = all(not game.get("post_game") for game in old_games)
    new_all_post_game = all(game.get("post_game") for game in new_games)
    return old_all_pre_game and new_all_post_game


def _merge_pre_game_rows(existing: dict, payload: dict) -> list[str]:
    """逐場保留先前的賽前預測，回傳被保留的 ``game_id`` 清單。

    只有「本次在開賽後才產生、而既有檔案是賽前產生」的場次會被換回舊資料，
    其餘場次一律採用本次結果。保留舊 dict 可一併保住它自己的 ``generated_at``，
    讓 ``history_log.csv`` 的 ``predicted_at`` 不會被改寫成賽後時間。
    """
    if not existing or existing.get("game_date") != payload.get("game_date"):
        return []
    previous = {
        str(game.get("game_id") or ""): game
        for game in existing.get("predictions") or []
        if game.get("game_id")
    }
    if not previous:
        return []

    kept: list[str] = []
    merged: list[dict] = []
    for game in payload.get("predictions") or []:
        game_id = str(game.get("game_id") or "")
        before = previous.get(game_id)
        if before is not None and game.get("post_game") and not before.get("post_game"):
            merged.append(before)
            kept.append(game_id)
        else:
            merged.append(game)
    if kept:
        payload["predictions"] = merged
        payload["games_count"] = len(merged)
    return kept


def _persist_predictions(args: argparse.Namespace, payload: dict) -> None:
    target = _prediction_target_path(args)
    if args.dry_run:
        LOGGER.info(
            "--dry-run：不寫入 %s 與 %s",
            target,
            config.HISTORY_LOG_PATH,
        )
        return
    persisted = payload
    existing = _load_existing_predictions(target)
    if _should_keep_pre_game(existing, payload):
        message = (
            f"{payload.get('game_date')} 的既有預測是賽前產生，"
            "本次在開賽後才執行，因此保留賽前預測、不覆蓋（仍會回填賽果）。"
        )
        LOGGER.warning(message)
        payload.setdefault("warnings", []).append(message)
        persisted = existing
        warnings = persisted.setdefault("warnings", [])
        if message not in warnings:
            warnings.append(message)
        rating_engine.write_json(target, persisted)
    else:
        kept = _merge_pre_game_rows(existing, payload)
        if kept:
            message = (
                f"{payload.get('game_date')} 有 {len(kept)} 場在開賽後才執行，"
                "已保留先前的賽前預測（賽果仍會回填）。"
            )
            LOGGER.warning(message)
            payload.setdefault("warnings", []).append(message)
        rating_engine.write_json(target, payload)
    history_rows = rating_engine.build_history_rows(persisted)
    total_rows, written_rows = rating_engine.upsert_history(
        config.HISTORY_LOG_PATH, history_rows
    )
    LOGGER.info(
        "已寫入 %s（%d 場）與 history_log.csv（總計 %d 列，本次寫入 %d 列）",
        target,
        persisted.get("games_count") or 0,
        total_rows,
        written_rows,
    )


def _settle_history(args: argparse.Namespace, season: str, target_date: date) -> int:
    if args.dry_run:
        return 0
    try:
        game_log = fetch_stats.fetch_team_game_log(season, args.season_type)
    except fetch_stats.StatsFetchError as exc:
        LOGGER.warning("無法取得逐場資料回填賽果：%s", exc)
        return 0
    updated = rating_engine.settle_history(
        config.HISTORY_LOG_PATH, game_log, through_date=target_date
    )
    if updated:
        LOGGER.info("已回填 %d 筆歷史賽果。", updated)
    else:
        LOGGER.info("沒有需要回填的歷史賽果。")
    return updated


def _warn_late_predictions(payload: dict) -> str | None:
    """預測若在開賽後才產生，在 log 與 GitHub Actions 標註警告。

    晚班（排程延遲）最容易發生：落地時當天比賽已開打。這些場次仍會計入命中率
    （因為模型只吃賽程與戰力分快照，不會看到賽果），但代表排程延遲。
    把落後時間與比例寫進 log，Actions 上也會出現 ``::warning::`` 標註，延遲才看得見。
    """
    games = [game for game in (payload.get("predictions") or []) if game.get("game_id")]
    if not games:
        return None
    late = [game for game in games if game.get("post_game")]
    if not late:
        return None
    behind = 0
    for game in late:
        try:
            behind = max(behind, -int(float(game.get("lead_time_minutes") or 0)))
        except (TypeError, ValueError):
            continue
    message = (
        f"{payload.get('game_date')} 有 {len(late)}/{len(games)} 場在開賽後才產生預測"
        + (f"（最晚落後 {behind} 分鐘）" if behind else "")
        + "，仍會計入命中率；請確認排程是否延遲。"
    )
    LOGGER.warning(message)
    if os.environ.get("GITHUB_ACTIONS"):
        print(f"::warning title=預測在開賽後才產生::{message}", flush=True)
    return message


def _append_rating_warnings(payload: dict, rating_warnings: list[str]) -> None:
    """把戰力分沿用的提醒寫進預測檔的 ``warnings``（去重）。"""
    if not rating_warnings:
        return
    warnings = payload.setdefault("warnings", [])
    for message in rating_warnings:
        if message not in warnings:
            warnings.append(message)


def run_predict(args: argparse.Namespace, season: str, target_date: date) -> dict:
    """產生 data/daily_predictions.json 並 upsert history_log.csv。

    先抓賽程、再決定要不要更新戰力分：若當日已有場次開打就不重算
    （賽果已進入聯盟累積數據，重算等於讓模型偷看答案），改用舊快照並留下 warning。
    """
    try:
        games_payload = fetch_stats.fetch_games_for_date(
            season, target_date, args.season_type
        )
    except fetch_stats.StatsFetchError as exc:
        LOGGER.error("賽程抓取失敗：%s", exc)
        ratings = load_or_refresh_ratings(args, season)
        payload = rating_engine.build_predictions(
            [],
            ratings,
            {"available": False, "warnings": [f"賽程資料不可用：{exc}"]},
            [],
            season=season,
            target_date=target_date,
        )
        payload["warnings"].append("賽程資料不可用，本次未產生任何預測。")
        _persist_predictions(args, payload)
        _warn_late_predictions(payload)
        LOGGER.warning("本次不產生預測，結束時仍視為成功。")
        return payload

    for message in games_payload.get("warnings") or []:
        LOGGER.warning("賽程警告：%s", message)

    games = games_payload.get("games") or []
    LOGGER.info("%s（ET）共有 %d 場比賽。", target_date, len(games))

    rating_warnings: list[str] = []
    ratings = load_or_refresh_ratings(args, season, games, warnings=rating_warnings)

    if not games:
        injuries = {
            "source": "nbainjuries",
            "available": False,
            "warnings": ["當日沒有賽事，未抓取傷病報告。"],
            "by_team": {},
        }
        payload = rating_engine.build_predictions(
            [],
            ratings,
            injuries,
            [],
            season=season,
            target_date=target_date,
        )
        payload["warnings"].append("當日沒有賽事。")
        _append_rating_warnings(payload, rating_warnings)
        _persist_predictions(args, payload)
        _warn_late_predictions(payload)
        _log_predictions(payload)
        _settle_history(args, season, target_date)
        return payload

    if args.skip_injuries:
        injuries: dict = {
            "source": "disabled",
            "available": False,
            "warnings": ["--skip-injuries 已啟用，本次不套用傷病扣分。"],
            "by_team": {},
        }
    else:
        injuries = fetch_injuries.fetch_injuries(games, target_date)
    for message in injuries.get("warnings") or []:
        LOGGER.warning("傷病警告：%s", message)

    player_rows: list[dict] = []
    if injuries.get("available"):
        try:
            player_rows = fetch_stats.fetch_player_season_stats(
                season,
                args.season_type,
                warnings=injuries.setdefault("warnings", []),
            )
        except fetch_stats.StatsFetchError as exc:
            LOGGER.warning("球員數據抓取失敗，傷兵改用預設影響佔比：%s", exc)
            injuries.setdefault("warnings", []).append(str(exc))

    payload = rating_engine.build_predictions(
        games,
        ratings,
        injuries,
        player_rows,
        season=season,
        target_date=target_date,
    )
    _append_rating_warnings(payload, rating_warnings)
    _persist_predictions(args, payload)
    _warn_late_predictions(payload)
    _log_predictions(payload)
    _settle_history(args, season, target_date)
    return payload


def run_settle(args: argparse.Namespace, season: str, target_date: date) -> int:
    """只回填 history_log.csv 的賽果。"""
    if args.dry_run:
        LOGGER.info("--dry-run：不寫入 %s", config.HISTORY_LOG_PATH)
        return 0
    try:
        game_log = fetch_stats.fetch_team_game_log(season, args.season_type)
    except fetch_stats.StatsFetchError as exc:
        raise RuntimeError(f"無法取得逐場資料：{exc}") from exc
    updated = rating_engine.settle_history(
        config.HISTORY_LOG_PATH, game_log, through_date=target_date
    )
    LOGGER.info("賽果回填完成：更新 %d 筆。", updated)
    return updated


def _parse_legs(value: str) -> tuple[int, ...]:
    """解析 ``--legs 2,3``。"""
    parts = [part.strip() for part in str(value or "").split(",") if part.strip()]
    sizes: set[int] = set()
    for part in parts:
        try:
            size = int(part)
        except ValueError as exc:
            raise ValueError(f"--legs 格式錯誤：{value!r}（例：2,3）") from exc
        if size < 2:
            raise ValueError(f"--legs 不支援 {size} 關（至少 2 關）")
        sizes.add(size)
    if not sizes:
        raise ValueError("--legs 至少需要一個關數（例如 2,3）")
    return tuple(sorted(sizes))


def _load_predictions_for_parlay(target_date: date) -> dict | None:
    """找與 ``target_date`` 相符的預測檔（先看下一賽事日，再看當日）。"""
    for path in (config.NEXT_PREDICTIONS_PATH, config.DAILY_PREDICTIONS_PATH):
        payload = _load_existing_predictions(path)
        if str(payload.get("game_date") or "") != target_date.isoformat():
            continue
        games = [game for game in payload.get("predictions") or [] if game.get("game_id")]
        if games:
            return payload
    return None


def _format_american(price) -> str:
    try:
        value = float(price)
    except (TypeError, ValueError):
        return "—"
    return f"{value:+.0f}"


def _log_parlay_summary(payload: dict) -> None:
    """把每個關數／模式的頭號建議寫進 log。"""
    for size, modes in (payload.get("suggestions") or {}).items():
        for mode, rows in (modes or {}).items():
            if not rows:
                LOGGER.info("%s 關 %s：沒有符合條件的組合。", size, mode)
                continue
            top = rows[0]
            picks = " + ".join(
                f"{pick.get('team')}"
                f"（{_format_american(pick.get('american'))}，"
                f"edge {(float(pick.get('edge') or 0.0)) * 100:+.1f}pt）"
                for pick in top.get("picks") or []
            )
            LOGGER.info(
                "%s 關 %s 首選：%s | 賠率 %.2f | 估計命中 %.1f%% | EV %+.1f%% | "
                "Kelly %.2f%%（建議注碼 %.2f%%）",
                size,
                mode,
                picks,
                float(top.get("decimal") or 0.0),
                float(top.get("joint_prob") or 0.0) * 100.0,
                float(top.get("ev") or 0.0) * 100.0,
                float(top.get("kelly") or 0.0) * 100.0,
                float(top.get("stake_fraction") or 0.0) * 100.0,
            )
    for message in payload.get("warnings") or []:
        LOGGER.warning("串關提醒：%s", message)


def run_parlay(args: argparse.Namespace, season: str, target_date: date) -> dict:
    """抓 Pinnacle 賠率並產生 2/3 關串關建議。

    賠率失敗一律降級成 warning，不影響其他模式；這裡只依賴既有預測檔，
    不會重算戰力分（避免和 predict 模式的快照不一致）。
    """
    payload = _load_predictions_for_parlay(target_date)
    if payload is None:
        message = (
            f"找不到 {target_date}（ET）的預測檔，請先執行 "
            f"`python -m src.main --mode predict --date {target_date}`。"
        )
        LOGGER.warning(message)
        return {"warnings": [message], "suggestions": {}}

    try:
        sizes = _parse_legs(args.legs)
    except ValueError as exc:
        raise RuntimeError(str(exc)) from exc

    try:
        snapshot = fetch_odds.fetch_odds_snapshot(payload, target_date)
    except fetch_odds.OddsFetchError as exc:
        LOGGER.error("Pinnacle 賠率取得失敗：%s", exc)
        return {"warnings": [str(exc)], "suggestions": {}}
    LOGGER.info(
        "Pinnacle 賠率快照：%d/%d 場取得（%s）",
        len(snapshot.get("games") or []),
        len(payload.get("predictions") or []),
        snapshot.get("fetched_at"),
    )

    mode_arg = str(getattr(args, "parlay_mode", "both") or "both")
    modes = ("safe", "value") if mode_arg == "both" else (mode_arg,)
    suggestions = parlay.build_suggestions(
        payload,
        snapshot,
        legs=sizes,
        modes=modes,
        weight=getattr(args, "blend_weight", None),
        max_edge=getattr(args, "max_edge", None),
    )

    if args.dry_run:
        LOGGER.info(
            "--dry-run：不寫入 %s、%s 與 %s",
            config.ODDS_SNAPSHOT_PATH,
            config.PARLAY_SUGGESTIONS_PATH,
            config.PARLAY_LOG_PATH,
        )
    else:
        fetch_odds.write_snapshot(snapshot)
        parlay.write_suggestions(suggestions)
        LOGGER.info("已寫入 %s 與 %s", config.ODDS_SNAPSHOT_PATH, config.PARLAY_SUGGESTIONS_PATH)
        if not getattr(args, "no_parlay_log", False):
            written = parlay.log_suggestions(config.PARLAY_LOG_PATH, suggestions)
            LOGGER.info("已記錄 %d 筆串關建議到 %s", written, config.PARLAY_LOG_PATH)

    _log_parlay_summary(suggestions)
    return suggestions


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    setup_logging(args.log_level)
    if args.no_cache:
        config.ENABLE_CACHE = False

    try:
        target_date = parse_target_date(args.game_date) or config.now_utc().astimezone(
            config.TZ_ET
        ).date()
        if args.next_day:
            if args.mode == "settle":
                LOGGER.error("--next-day 只適用於預測模式（predict / both）。")
                return 2
            target_date += timedelta(days=1)
        season = args.season or config.resolve_season(target_date)
    except ValueError as exc:
        LOGGER.error("%s", exc)
        return 2

    LOGGER.info(
        "執行模式=%s 日期=%s（ET） 賽季=%s 球季類型=%s",
        args.mode,
        target_date,
        season,
        args.season_type,
    )

    try:
        if args.mode in ("base", "both"):
            run_base(args, season)
        if args.mode == "settle":
            run_settle(args, season, target_date)
        if args.mode in ("predict", "both"):
            run_predict(args, season, target_date)
        if args.mode == "parlay":
            run_parlay(args, season, target_date)
    except (
        fetch_stats.StatsFetchError,
        fetch_injuries.InjuryFetchError,
        fetch_odds.OddsFetchError,
    ) as exc:
        LOGGER.error("資料抓取失敗：%s", exc)
        return 1
    except RuntimeError as exc:
        LOGGER.error("執行失敗：%s", exc)
        return 1
    except Exception:  # noqa: BLE001 - CLI 需要統一 exit code
        LOGGER.exception("未預期的錯誤")
        return 1

    LOGGER.info("完成。")
    return 0


def _run_cli() -> None:
    """CLI 入口：清空緩衝後強制結束，避免 nbainjuries / tabula 留下的
    非 daemon 執行緒或 Java 子程序讓 process 卡在 interpreter shutdown。
    """
    code = main()
    logging.shutdown()
    sys.stdout.flush()
    sys.stderr.flush()
    os._exit(code)


if __name__ == "__main__":
    _run_cli()
