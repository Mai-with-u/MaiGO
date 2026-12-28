"""按共同的活动历史估算共享精力，不保存每个端各自的余量。"""

from sqlite3 import Connection

_MINUTE = 60_000
_WINDOW = 24 * 60
_FRESH = 3 * _MINUTE


def energy_view(conn: Connection, now_ms: int) -> dict[str, int | bool]:
    """使用与日内时间线相同的已持久化事实，断线补报后下次读取自然校正。"""
    # 以当前分钟为右边界，同一分钟多次轮询不会多扣。重叠的直播、游戏和发言只计最高强度。
    end = now_ms // _MINUTE
    start = end - _WINDOW
    load = [0] * _WINDOW

    def occupy(begin_ms: int, until_ms: int, rate: int) -> None:
        lo = max(0, begin_ms // _MINUTE - start)
        hi = min(_WINDOW, until_ms // _MINUTE - start)
        for minute in range(lo, hi):
            load[minute] = max(load[minute], rate)

    busy = False
    last_end = 0
    sessions = conn.execute(
        """SELECT kind, started_at_ms, last_heartbeat_ms, ended_at_ms, active
           FROM checkout_sessions WHERE visibility IN ('public','group')
           AND started_at_ms <= ? AND (active=1 OR ended_at_ms >= ?)""",
        (now_ms, start * _MINUTE),
    )
    for kind, began, beat, ended, active in sessions:
        # 失联的场次只计算到最后一次心跳，避免一次断线导致无限疲劳。
        fresh = bool(active and now_ms - beat <= _FRESH)
        busy |= fresh
        until = now_ms if fresh else (ended or beat)
        occupy(began, until, 18 if kind == "live" else 12)
        if not active and kind == "live" and ended and ended <= now_ms:
            last_end = max(last_end, ended)

    last_speech = 0
    events = conn.execute(
        """SELECT occurred_at_ms, kind, json_extract(metadata_json, '$.window_turns')
           FROM experience_events WHERE occurred_at_ms BETWEEN ? AND ?
           AND visibility IN ('public','group') AND
           ((kind='speech' AND actor_role='self') OR
            (kind='browsed' AND json_extract(metadata_json,'$.sighting_direct')=1))""",
        (start * _MINUTE, now_ms),
    )
    for at, kind, turns in events:
        # 聊天窗口按轮次估时，浏览只认直接见闻，不把转交的留言当成第二次浏览。
        if kind == "speech":
            last_speech = max(last_speech, at)
            minutes = min(6, max(1, turns)) if isinstance(turns, int) else 1
            occupy(at - minutes * _MINUTE, at, 12)
        else:
            occupy(at - 5 * _MINUTE, at, 8)

    # 单位为六十分之一点，逐分钟限幅避免满精力时囤积恢复量。
    remaining = 6000
    for rate in load:
        remaining = max(0, remaining - rate) if rate else min(6000, remaining + 10)
    return dict(energy=round(remaining / 60), busy=busy, last_speech_ms=last_speech,
                last_live_end_ms=last_end, as_of_ms=now_ms)


def energy_hint(value: int) -> str:
    """只供即时感知，不能让动态数值改变稳定背景或要求各端做指定动作。"""
    level = "有些疲惫" if value < 40 else "精力一般" if value < 70 else "精力充足"
    return f"当前{level}，这是自身感受，无需主动向别人汇报。"
