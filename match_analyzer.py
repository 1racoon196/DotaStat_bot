"""Replay-first coaching report for DotaStat.

The parser supplies observations; this module turns only available observations
into a compact, player-focused review. Missing evidence is kept missing.
"""
from __future__ import annotations

from typing import Any, Dict, Iterable, List, Optional


def _records(frames: Dict[str, Any], table: str) -> List[Dict[str, Any]]:
    frame = frames.get(table)
    if frame is None or not hasattr(frame, "to_dict"):
        return []
    try:
        return frame.to_dict(orient="records")
    except Exception:
        return []


def _value(row: Dict[str, Any], *names: str, default=None):
    lowered = {str(k).lower(): v for k, v in row.items()}
    for name in names:
        value = lowered.get(name.lower())
        if value is None or str(value) in {"<NA>", "nan", "NaT"}:
            continue
        return value
    return default


def _number(row: Dict[str, Any], *names: str) -> Optional[float]:
    value = _value(row, *names)
    try:
        result = float(value)
        return result if result == result and abs(result) != float("inf") else None
    except (TypeError, ValueError):
        return None


def _clean(value: Any):
    if value is None or str(value) in {"<NA>", "nan", "NaT"}:
        return None
    try:
        if hasattr(value, "item"):
            value = value.item()
        if isinstance(value, float) and (value != value or abs(value) == float("inf")):
            return None
        return value
    except Exception:
        return None


def _player_id(row: Dict[str, Any]):
    return _value(row, "player_id", "player_slot", "slot", "player_index")


def _time_minutes(row: Dict[str, Any]) -> Optional[float]:
    """Normalize documented game-time fields; ticks are Source 2 ticks."""
    for key in ("minute", "game_minute"):
        value = _number(row, key)
        if value is not None:
            return value
    for key in ("game_time", "time", "time_seconds", "start_time", "end_time"):
        value = _number(row, key)
        if value is not None:
            return value / 60.0 if value > 90 else value
    tick = _number(row, "tick", "start_tick", "end_tick")
    if tick is not None:
        return tick / 30.0 / 60.0
    return None


def _duration_minutes(frames, timeseries, fights) -> Optional[float]:
    match_rows = _records(frames, "match")
    if match_rows:
        match = match_rows[0]
        seconds = _number(match, "duration", "duration_seconds", "game_duration")
        if seconds and seconds > 0:
            return seconds / 60.0
        ticks = _number(match, "ticks", "total_ticks", "last_tick")
        if ticks and ticks > 0:
            return ticks / 30.0 / 60.0
    observed = [_time_minutes(row) for row in timeseries]
    observed += [_time_minutes(row) for row in fights]
    valid = [v for v in observed if v is not None and v > 0]
    return max(valid) if valid else None


def _compact(rows: Iterable[Dict[str, Any]], keys: Iterable[str], limit: int):
    output = []
    for row in list(rows)[:limit]:
        item = {key: _clean(_value(row, key)) for key in keys if _value(row, key) is not None}
        if item:
            output.append(item)
    return output


def build_coach_report(frames: Dict[str, Any], match_id: int) -> Dict[str, Any]:
    summaries = _records(frames, "player_summary")
    if not summaries:
        raise ValueError("В реплее не найдена таблица player_summary — отчёт построить нельзя.")

    fights = _records(frames, "fights")
    fight_players = _records(frames, "fight_players")
    objectives = _records(frames, "objectives")
    advantage = _records(frames, "radiant_advantage")
    timeseries = _records(frames, "player_timeseries") or _records(frames, "players_minute")
    purchases = _records(frames, "player_purchase_log")
    kills_log = _records(frames, "player_kills_log")
    combat_log = _records(frames, "combat_log")
    routes = _records(frames, "farming_routes")
    route_segments = _records(frames, "farming_route_segments")
    roshans = _records(frames, "roshan_conversions")
    wards = _records(frames, "wards")
    positioning = _records(frames, "fight_positioning")
    duration = _duration_minutes(frames, timeseries, fights)

    # Use the same canonical player key across all per-player tables.
    players = []
    for summary in summaries:
        pid = _player_id(summary)
        pid_key = str(pid)
        personal = lambda rows: [r for r in rows if str(_player_id(r)) == pid_key]
        p_fights = personal(fight_players)
        p_series = personal(timeseries)
        p_purchases = personal(purchases)
        p_kills = personal(kills_log)
        p_routes = personal(routes)
        p_wards = personal(wards)
        p_positioning = personal(positioning)

        kills = _number(summary, "kills") or 0
        deaths = _number(summary, "deaths") or 0
        assists = _number(summary, "assists") or 0
        gpm = _number(summary, "gpm", "gold_per_min")
        xpm = _number(summary, "xpm", "xp_per_min")
        last_hits = _number(summary, "last_hits", "lh")
        net_worth = _number(summary, "net_worth", "final_net_worth")
        hero_damage = _number(summary, "hero_damage", "damage")
        hero_healing = _number(summary, "hero_healing", "healing")

        # Economy checkpoints and growth between samples.
        series_points = []
        for row in p_series:
            minute = _time_minutes(row)
            if minute is None:
                continue
            nw = _number(row, "net_worth", "networth")
            gold = _number(row, "gold")
            xp = _number(row, "xp", "total_earned_xp")
            lh = _number(row, "lh", "last_hits")
            series_points.append({"minute": minute, "net_worth": nw, "gold": gold, "xp": xp, "last_hits": lh})
        series_points.sort(key=lambda x: x["minute"])
        checkpoints = []
        for target in (5, 10, 15, 20, 25, 30, 35, 40):
            candidates = [p for p in series_points if p["net_worth"] is not None]
            if not candidates:
                break
            nearest = min(candidates, key=lambda p: abs(p["minute"] - target))
            if abs(nearest["minute"] - target) <= 1.25:
                checkpoints.append({
                    "minute": round(nearest["minute"], 1),
                    "net_worth": round(nearest["net_worth"]),
                    "gold": round(nearest["gold"]) if nearest["gold"] is not None else None,
                    "last_hits": round(nearest["last_hits"]) if nearest["last_hits"] is not None else None,
                })
        economy_changes = []
        for before, after in zip(series_points, series_points[1:]):
            if before["net_worth"] is None or after["net_worth"] is None:
                continue
            gap = after["minute"] - before["minute"]
            if gap >= 3:
                economy_changes.append({
                    "from_minute": round(before["minute"], 1),
                    "to_minute": round(after["minute"], 1),
                    "net_worth_delta": round(after["net_worth"] - before["net_worth"]),
                    "minutes": round(gap, 1),
                })

        # Exact item timings, when the parser exposed the purchase projection.
        item_events = []
        for row in p_purchases:
            minute = _time_minutes(row)
            item = _value(row, "item_key", "item_name", "key", "item", "name")
            if item is not None:
                item_events.append({"minute": round(minute, 2) if minute is not None else None, "item": str(item)})
        item_events.sort(key=lambda x: x["minute"] if x["minute"] is not None else 1e9)

        # Kill log is a per-player projection. Death causes are not inferred from it.
        kill_events = []
        for row in p_kills:
            minute = _time_minutes(row)
            victim = _value(row, "victim_name", "target_name", "victim", "target")
            kill_events.append({"minute": round(minute, 2) if minute is not None else None,
                                "victim": str(victim) if victim is not None else None})

        fight_rows = []
        for row in p_fights:
            fight_rows.append({
                "fight_index": _clean(_value(row, "fight_index")),
                "start_minute": round(_time_minutes(row), 2) if _time_minutes(row) is not None else None,
                "deaths": _number(row, "deaths", "death_count"),
                "damage": _number(row, "damage", "hero_damage"),
                "healing": _number(row, "healing", "hero_healing"),
                "gold_delta": _number(row, "gold_delta"),
                "xp_delta": _number(row, "xp_delta"),
            })

        insights = []
        if duration and deaths / duration >= 0.25:
            insights.append({
                "type": "deaths", "severity": "review",
                "title": "Смерти требуют разбора по эпизодам",
                "evidence": {"deaths": int(deaths), "duration_minutes": round(duration, 1),
                             "deaths_per_10_minutes": round(deaths / duration * 10, 2)},
                "explanation": "Частота смертей выше четверти смерти в минуту. Это сигнал открыть эпизоды смертей, но не доказательство плохой позиции само по себе.",
                "recommendation": "Для каждой смерти проверь ближайших союзников, видимость соперников, потраченные способности и объект, который команда получила или потеряла."
            })
        if duration and last_hits is not None and duration >= 20:
            lhpm = last_hits / duration
            if lhpm < 4:
                insights.append({
                    "type": "farm", "severity": "review",
                    "title": "Проверь темп фарма",
                    "evidence": {"last_hits": int(last_hits), "duration_minutes": round(duration, 1),
                                 "last_hits_per_minute": round(lhpm, 2)},
                    "explanation": "Среднее число добиваний за матч невысокое. Оно не учитывает вынужденные драки и роль, поэтому важно смотреть отрезки экономики.",
                    "recommendation": "Сверь прирост net worth между контрольными точками и найди длинные интервалы без фарма."
                })
        if item_events:
            blink = next((x for x in item_events if "blink" in x["item"].lower()), None)
            if blink:
                insights.append({
                    "type": "item_timing", "severity": "info",
                    "title": "Тайминг Blink Dagger",
                    "evidence": {"minute": blink["minute"], "item": blink["item"]},
                    "explanation": "Тайминг взят из журнала покупок реплея.",
                    "recommendation": "Сопоставь момент покупки с безопасностью линии, смертями и доступными волнами. Не ускоряй предмет ценой повторных смертей."
                })

        players.append({
            "player_id": _clean(pid),
            "account_id": _clean(_value(summary, "account_id", "steam_id")),
            "hero_id": _clean(_value(summary, "hero_id")),
            "hero": _clean(_value(summary, "hero_name", "hero", "name", default="Неизвестный герой")),
            "player_name": _clean(_value(summary, "player_name", "name")),
            "team": _clean(_value(summary, "team", "team_num", "team_name")),
            "role": _clean(_value(summary, "lane_role", "role", "position")),
            "stats": {"kills": int(kills), "deaths": int(deaths), "assists": int(assists),
                      "gpm": gpm, "xpm": xpm, "last_hits": last_hits, "net_worth": net_worth,
                      "hero_damage": hero_damage, "hero_healing": hero_healing},
            "economy": {"checkpoints": checkpoints, "changes": economy_changes[-12:]},
            "items": item_events,
            "kills_timeline": kill_events[:30],
            "fights": fight_rows[:40],
            "evidence_counts": {"fight_rows": len(p_fights), "positioning_rows": len(p_positioning),
                                "farm_route_rows": len(p_routes), "purchase_events": len(p_purchases),
                                "ward_events": len(p_wards)},
            "insights": insights,
        })

    return {
        "version": 2,
        "match_id": int(match_id),
        "source": "gem-dota-replay",
        "duration_minutes": round(duration, 2) if duration else None,
        "evidence": {"players": len(summaries), "fights": len(fights),
                     "fight_player_rows": len(fight_players), "objectives": len(objectives),
                     "economy_samples": len(timeseries), "advantage_samples": len(advantage),
                     "ward_events": len(wards), "farm_routes": len(routes),
                     "fight_positioning_samples": len(positioning),
                     "purchase_events": len(purchases), "kill_log_events": len(kills_log)},
        "players": players,
        "timeline": {
            "fights": _compact(fights, ("fight_index", "start_time", "end_time", "duration",
                                         "radiant_deaths", "dire_deaths", "winner"), 80),
            "objectives": _compact(objectives, ("time", "game_time", "type", "team", "key", "x", "y"), 100),
            "radiant_advantage": _compact(advantage, ("minute", "radiant_gold_advantage",
                                                       "radiant_xp_advantage"), 90),
            "roshan_conversions": _compact(roshans, ("time", "roshan_time", "team", "conversion",
                                                       "gold_delta", "xp_delta", "availability"), 20),
        },
        "limitations": [
            "Тайминги и показатели берутся из таблиц реплея; отсутствующие поля не заменяются догадками.",
            "Смерть не объявляется ошибкой без анализа позиции, видимости, союзников и результата эпизода.",
            "Маршруты фарма и позиционирование — реконструкция по выборочным данным, а не запись каждого действия игрока."
        ],
    }
