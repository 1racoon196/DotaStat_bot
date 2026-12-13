"""Evidence-based Dota 2 replay analysis.

This module deliberately separates parser facts from coaching conclusions.
Every insight carries the data used to produce it; unavailable evidence is
reported as unavailable rather than guessed.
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
        if value is not None:
            try:
                # pandas nullable values
                if str(value) == "<NA>":
                    continue
            except Exception:
                pass
            return value
    return default


def _num(row: Dict[str, Any], *names: str) -> Optional[float]:
    value = _value(row, *names)
    try:
        number = float(value)
        if number != number or number in (float("inf"), float("-inf")):
            return None
        return number
    except (TypeError, ValueError):
        return None


def _minute(row: Dict[str, Any], *names: str = ("game_time", "time", "tick", "start_time")) -> Optional[float]:
    value = _num(row, *names)
    if value is None:
        return None
    # Gem's time columns are seconds; ticks are Source 2 ticks.
    if "tick" in [n.lower() for n in names] and value > 10000:
        return value / 30.0 / 60.0
    return value / 60.0 if value > 90 else value


def _clean(value: Any):
    if value is None:
        return None
    try:
        if str(value) == "<NA>":
            return None
        if hasattr(value, "item"):
            value = value.item()
        if isinstance(value, float) and (value != value or abs(value) == float("inf")):
            return None
        return value
    except Exception:
        return None


def build_coach_report(frames: Dict[str, Any], match_id: int) -> Dict[str, Any]:
    """Build a player-by-player report from gem's parsed replay tables."""
    summaries = _records(frames, "player_summary")
    fights = _records(frames, "fights")
    fight_players = _records(frames, "fight_players")
    objectives = _records(frames, "objectives")
    advantage = _records(frames, "radiant_advantage")
    timeseries = _records(frames, "players_minute") or _records(frames, "player_timeseries")
    routes = _records(frames, "farming_routes")
    route_segments = _records(frames, "farming_route_segments")
    roshans = _records(frames, "roshan_conversions")
    positioning = _records(frames, "fight_positioning")
    wards = _records(frames, "wards")
    purchases = _records(frames, "player_purchase_log")

    if not summaries:
        raise ValueError("В реплее не найдена таблица player_summary — отчёт построить нельзя.")

    players = []
    for summary in summaries:
        pid = _value(summary, "player_id", "player_slot", "slot")
        team = _value(summary, "team", "team_num", "team_name")
        hero = _value(summary, "hero_name", "hero", "name", default="Неизвестный герой")
        kills = _num(summary, "kills") or 0
        deaths = _num(summary, "deaths") or 0
        assists = _num(summary, "assists") or 0
        gpm = _num(summary, "gpm", "gold_per_min")
        xpm = _num(summary, "xpm", "xp_per_min")
        lh = _num(summary, "last_hits", "lh")
        nw = _num(summary, "net_worth", "final_net_worth")
        damage = _num(summary, "hero_damage", "damage")
        healing = _num(summary, "hero_healing", "healing")
        personal_fights = [r for r in fight_players if str(_value(r, "player_id", "player_slot")) == str(pid)]
        personal_routes = [r for r in routes if str(_value(r, "player_id", "player_slot")) == str(pid)]
        personal_positioning = [r for r in positioning if str(_value(r, "player_id", "player_slot")) == str(pid)]
        personal_purchases = [r for r in purchases if str(_value(r, "player_id", "player_slot")) == str(pid)]
        personal_wards = [r for r in wards if str(_value(r, "player_id", "player_slot")) == str(pid)]

        insights = []
        duration = max((_num(frames.get("match", {}).iloc[0].to_dict(), "duration") or 0) / 60, 1) if hasattr(frames.get("match"), "iloc") and len(frames["match"]) else None
        if duration and deaths / duration >= 0.30:
            insights.append({
                "type": "deaths", "severity": "review",
                "title": "Высокая частота смертей",
                "evidence": {"deaths": int(deaths), "match_minutes": round(duration, 1),
                            "deaths_per_10_min": round(deaths / duration * 10, 2)},
                "explanation": "Смерти сгруппированы по темпу матча. Чтобы определить причину, нужно смотреть конкретные эпизоды и позиции перед смертью.",
                "recommendation": "Открой таймлайн смертей и проверь, был ли рядом союзник, где находились пропавшие с карты соперники и какой объект команда могла потерять."
            })
        if duration and lh is not None and duration >= 20 and lh / duration < 4:
            insights.append({
                "type": "farm", "severity": "review",
                "title": "Низкий темп добиваний",
                "evidence": {"last_hits": int(lh), "match_minutes": round(duration, 1),
                            "last_hits_per_minute": round(lh / duration, 2)},
                "explanation": "Темп добиваний ниже 4 в минуту за всю игру. Сам по себе показатель не объясняет причину — важны роль и участие в драках.",
                "recommendation": "Сравни кривую net worth и маршрут фарма: ищи длинные промежутки без получения золота и безопасные волны, которые остались без внимания."
            })
        if personal_fights:
            deaths_in_fights = sum(_num(r, "deaths", "death_count") or 0 for r in personal_fights)
            buybacks = sum(_num(r, "buybacks", "buyback_count") or 0 for r in personal_fights)
            insights.append({
                "type": "teamfights", "severity": "info",
                "title": "Участие в командных драках",
                "evidence": {"fights_with_player": len(personal_fights),
                            "deaths_in_detected_fights": int(deaths_in_fights),
                            "buybacks_in_fights": int(buybacks)},
                "explanation": "Показатели взяты из обнаруженных парсером окон командных драк.",
                "recommendation": "Сопоставляй свою смерть и затраты на выкуп с итогом драки и ближайшим объектом."
            })
        if personal_routes:
            route = personal_routes[0]
            insights.append({
                "type": "farming_route", "severity": "info",
                "title": "Маршрут фарма",
                "evidence": {k: _clean(v) for k, v in route.items()
                            if k in {"route_available", "segment_count", "point_count", "camp_count", "coverage"}},
                "explanation": "Маршрут рассчитан по наблюдаемым позициям героя и каталогу лагерей; это не оценка качества фарма.",
                "recommendation": "Используй сегменты маршрута, чтобы увидеть повторяющиеся перемещения между линиями и лагерями."
            })
        players.append({
            "player_id": _clean(pid), "hero_id": _clean(_value(summary, "hero_id")), "team": _clean(team), "hero": _clean(hero),
            "stats": {"kills": int(kills), "deaths": int(deaths), "assists": int(assists),
                      "gpm": gpm, "xpm": xpm, "last_hits": lh, "net_worth": nw,
                      "hero_damage": damage, "hero_healing": healing},
            "evidence_counts": {"fight_rows": len(personal_fights),
                                "positioning_rows": len(personal_positioning),
                                "farm_route_rows": len(personal_routes),
                                "purchase_events": len(personal_purchases),
                                "wards": len(personal_wards)},
            "insights": insights
        })

    def compact(rows: Iterable[Dict[str, Any]], keys: Iterable[str], limit: int):
        result = []
        for row in list(rows)[:limit]:
            result.append({key: _clean(_value(row, key)) for key in keys if _value(row, key) is not None})
        return result

    return {
        "version": 1,
        "match_id": int(match_id),
        "source": "gem-dota-replay",
        "evidence": {
            "players": len(summaries), "fights": len(fights), "fight_player_rows": len(fight_players),
            "objectives": len(objectives), "economy_samples": len(timeseries),
            "advantage_samples": len(advantage), "ward_events": len(wards),
            "farm_routes": len(routes), "fight_positioning_samples": len(positioning)
        },
        "players": players,
        "timeline": {
            "fights": compact(fights, ("fight_index", "start_time", "end_time", "duration", "radiant_deaths", "dire_deaths", "winner"), 80),
            "objectives": compact(objectives, ("time", "game_time", "type", "team", "key", "x", "y"), 100),
            "radiant_advantage": compact(advantage, ("minute", "radiant_gold_advantage", "radiant_xp_advantage"), 90),
            "roshan_conversions": compact(roshans, ("time", "roshan_time", "team", "conversion", "gold_delta", "xp_delta", "availability"), 20),
            "farm_route_segments": compact(route_segments, ("player_id", "start_time", "end_time", "camp_name", "evidence_strength", "coverage"), 120)
        },
        "limitations": [
            "Выводы строятся только по фактам, присутствующим в реплее.",
            "Оценка решения требует проверки конкретного эпизода; агрегированные цифры сами по себе не доказывают ошибку.",
            "Если нужная таблица отсутствует в реплее, соответствующая метрика не считается."
        ]
    }
