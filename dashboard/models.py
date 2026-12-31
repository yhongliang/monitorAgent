"""Validated API input and scheduling in the execution machine's time zone."""

from datetime import datetime, time, timedelta, timezone
from pathlib import Path
from typing import Literal
from uuid import UUID
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from reviewer import validate_review


class Input(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)


class Schedule(Input):
    mode: Literal["manual", "once", "daily"] = "manual"
    timezone: str = Field(default="Asia/Shanghai", max_length=80)
    at: str | None = Field(default=None, max_length=25)
    duration_minutes: int = Field(default=480, ge=5, le=1440)
    start: str | None = Field(default=None, pattern=r"^([01][0-9]|2[0-3]):[0-5][0-9]$")
    end: str | None = Field(default=None, pattern=r"^([01][0-9]|2[0-3]):[0-5][0-9]$")

    @model_validator(mode="after")
    def validate_window(self):
        try:
            zone = ZoneInfo(self.timezone)
        except ZoneInfoNotFoundError as error:
            raise ValueError("请输入有效的 IANA 时区，例如 Asia/Shanghai") from error
        if self.mode == "daily" and (not self.start or not self.end or self.start == self.end):
            raise ValueError("每日排期需要两个不同的开始和结束时间")
        if self.mode == "once":
            if not self.at:
                raise ValueError("请选择预约日期和时间")
            try:
                local = datetime.fromisoformat(self.at)
            except ValueError as error:
                raise ValueError("预约日期和时间格式无效") from error
            if local.tzinfo or "T" not in self.at:
                raise ValueError("预约时间需使用所选时区的当地日期和时间")
            stamp = local.replace(tzinfo=zone).timestamp()
            if datetime.fromtimestamp(stamp, zone).replace(tzinfo=None) != local:
                raise ValueError("所选预约时间在该时区的时钟调整中不存在")
        return self


def next_window(schedule: Schedule, now: float) -> tuple[float, float] | None:
    """Return the single, current or next monitoring window as UTC timestamps."""
    if schedule.mode == "manual":
        return None
    zone = ZoneInfo(schedule.timezone)
    if schedule.mode == "once":
        starts = datetime.fromisoformat(schedule.at).replace(tzinfo=zone).timestamp()
        return starts, starts + schedule.duration_minutes * 60

    starts_at = time.fromisoformat(schedule.start)
    ends_at = time.fromisoformat(schedule.end)
    day = datetime.fromtimestamp(now, zone).date()
    for offset in (-1, 0, 1, 2):
        starts_on = day + timedelta(days=offset)
        ends_on = starts_on + timedelta(days=ends_at < starts_at)
        start = datetime.combine(starts_on, starts_at, zone).timestamp()
        end = datetime.combine(ends_on, ends_at, zone).timestamp()
        if end > start and end > now:
            return start, end
    raise ValueError("无法计算下一次监测窗口")


def utc_iso(timestamp: float | None) -> str | None:
    return datetime.fromtimestamp(timestamp, timezone.utc).isoformat() if timestamp is not None else None


class ReviewerSettings(Input):
    url: str = Field(min_length=1, max_length=500)
    model: str = Field(min_length=1, max_length=200)
    api_key_env: str = Field(pattern=r"^[A-Za-z_][A-Za-z_0-9]{0,119}$")

    @model_validator(mode="after")
    def validate_connection(self):
        validate_review(self.model_dump())
        return self


class JobInput(Input):
    title: str = Field(min_length=1, max_length=100)
    cwd: str = Field(min_length=1, max_length=4096)
    codex_project_id: str | None = Field(default=None, min_length=1, max_length=150)
    prompt: str | None = Field(default=None, max_length=32000)
    thread_id: str | None = Field(default=None, max_length=150)
    socket: str | None = Field(default=None, max_length=4096)
    allow_detached_resume: bool = False
    max_resumes: int = Field(default=4, ge=0, le=30)
    resume_until_complete: bool = False
    antigravity: bool = False
    routing_type: Literal["off", "development", "docs", "tests", "review"] = "off"
    max_relays: int = Field(default=0, ge=0, le=100, strict=True)
    max_stalled_relays: int = Field(default=0, ge=0, le=100, strict=True)
    task_minutes: int = Field(default=0, ge=0, le=43200, strict=True)
    max_auto_resets: int = Field(default=0, ge=0, le=20)
    reserve_reset_cards: int = Field(default=1, ge=0, le=100)
    reviewer: ReviewerSettings | None = None
    schedule: Schedule = Field(default_factory=Schedule)

    @field_validator("thread_id")
    @classmethod
    def validate_thread_id(cls, value: str | None) -> str | None:
        if not value:
            return None
        try:
            return str(UUID(value))
        except ValueError as error:
            raise ValueError("请输入会话的 UUID，项目目录请填在上方") from error

    @model_validator(mode="after")
    def validate_job(self):
        if self.max_auto_resets:
            raise ValueError("自动兑换重置卡已关闭")
        try:
            directory = Path(self.cwd).expanduser()
            if not directory.is_absolute() or not directory.is_dir():
                raise ValueError("请输入执行机上可访问的绝对项目目录")
            self.cwd = str(directory.resolve())
        except OSError as error:
            raise ValueError("无法访问指定的项目目录") from error

        self.prompt = self.prompt or None
        self.socket = self.socket or None
        if bool(self.prompt) == bool(self.thread_id):
            raise ValueError("请输入任务提示或已有线程 ID，两者选一")
        if self.routing_type != "off" and not self.antigravity:
            raise ValueError("按任务类型分配需要先启用接力")
        if self.antigravity and (self.thread_id or self.socket or len(self.prompt) > 12000):
            raise ValueError("Antigravity 接力仅支持独立新任务，指令最多 12000 字")
        if self.codex_project_id and self.thread_id:
            raise ValueError("新建会话时才可以指定 Codex 项目")
        if self.thread_id and not (self.socket or self.allow_detached_resume):
            raise ValueError("已有线程需要共享 socket，或明确确认原会话已关闭")
        if self.socket:
            socket_path = Path(self.socket).expanduser()
            if not socket_path.is_absolute():
                raise ValueError("共享 socket 需要绝对路径")
            self.socket = str(socket_path.resolve())
        return self

    def monitor_config(self):
        return self.model_dump(exclude={"title", "schedule", "max_auto_resets", "reserve_reset_cards"})
