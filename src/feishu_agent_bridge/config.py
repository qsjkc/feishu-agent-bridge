from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone, tzinfo
from pathlib import Path
import re
import tomllib
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError


def minutes(value, *, end=False):
    if end and value == "24:00":
        return 1440
    if not isinstance(value, str) or not re.fullmatch(r"(?:[01]\d|2[0-3]):[0-5]\d", value):
        raise ValueError("Schedule times must be HH:MM (end also accepts 24:00).")
    hour, minute = map(int, value.split(":"))
    return hour * 60 + minute


def time_zone(name):
    if not isinstance(name, str):
        raise ValueError("Invalid timezone name.")
    if re.fullmatch(r"[+-](?:[01]\d|2[0-3]):[0-5]\d", name):
        hours, mins = map(int, name[1:].split(":"))
        return timezone((1 if name[0] == "+" else -1) * timedelta(hours=hours, minutes=mins))
    try:
        return ZoneInfo(name)
    except ZoneInfoNotFoundError as exc:
        raise ValueError("Unknown timezone. Use a UTC offset or install tzdata for IANA names.") from exc


@dataclass(frozen=True)
class Config:
    state_dir: Path
    default_agent: str
    lark_cli: str
    interval: int
    start: int
    end: int
    zone: tzinfo
    agents: dict
    channels: dict
    bot_chats: dict[str, str] = field(default_factory=dict)

    def window_start(self, now_ms):
        now = datetime.fromtimestamp(now_ms / 1000, self.zone)
        current = 60 * now.hour + now.minute
        if not self.start <= current < self.end:
            return None
        start = now.replace(hour=self.start // 60, minute=self.start % 60, second=0, microsecond=0)
        return int(start.timestamp()) * 1000


def load(path):
    with path.open("rb") as source:
        data = tomllib.load(source)
    b, schedule = data.get("bridge", {}), data.get("schedule", {})
    agents, channels = data.get("agents", {}), data.get("channels", {})
    feishu = data.get("feishu", {})
    if not all(isinstance(x, dict) for x in (b, schedule, agents, channels, feishu)):
        raise ValueError("Expected TOML tables for bridge, schedule, agents, channels and feishu.")
    bot_chats = feishu.get("bot_chats", {})
    if not isinstance(bot_chats, dict):
        raise ValueError("feishu.bot_chats must be a table mapping group chat IDs to app IDs.")
    for chat_id, app_id in bot_chats.items():
        if not re.fullmatch(r"oc_[A-Za-z0-9_-]+", chat_id):
            raise ValueError("Each feishu.bot_chats key must be an exact group chat ID (oc_…).")
        if not isinstance(app_id, str) or not re.fullmatch(r"cli_[A-Za-z0-9_-]+", app_id):
            raise ValueError("Each feishu.bot_chats value must be an exact app ID (cli_…).")
    default = b.get("default_agent", "codex")
    for name, spec in (*agents.items(), *channels.items()):
        if not isinstance(spec, dict) or not isinstance(spec.get("kind"), str):
            raise ValueError(f"Missing kind for {name}.")
    if default not in agents or not channels:
        raise ValueError("Configure the default agent and at least one notification channel.")
    start = minutes(schedule.get("start", "10:00"))
    end = minutes(schedule.get("end", "21:00"), end=True)
    if start >= end:
        raise ValueError("Schedule requires start < end on the same day.")
    interval = b.get("poll_seconds", 60)
    if type(interval) is not int or interval < 1:
        raise ValueError("poll_seconds must be a positive integer.")
    state = Path(b.get("state_dir", ".bridge-state")).expanduser()
    return Config((path.parent / state).resolve(), default, b.get("lark_cli", "lark-cli"),
                  interval, start, end, time_zone(schedule.get("timezone", "+08:00")), agents, channels,
                  bot_chats)
