"""Pydantic schemas and data models for zidongbanyun."""

from __future__ import annotations

from datetime import date
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator


AccountStatus = Literal["unknown", "normal", "not_logged_in", "abnormal"]
SourceMode = Literal["realtime", "backlog", "local"]
SelectionStatus = Literal["unselected", "queued", "published", "skipped"]
TaskStatus = Literal["pending", "downloading", "deduping", "uploading", "published", "failed", "cancelled"]
BacklogSortOrder = Literal["newest_first", "oldest_first", "most_played"]
SecUidJobStatus = Literal["running", "completed", "cancelled"]
SecUidItemStatus = Literal["pending", "running", "success", "failed", "cancelled"]
SecUidProxyMode = Literal["override", "global", "direct"]


class CreatorBindingInput(BaseModel):
    sec_uid: str
    username: str = ""
    display_name: str = ""
    avatar_url: str = ""
    video_count: int = 0
    enabled: bool = True


class ProfileCreateUpdate(BaseModel):
    browser_id: str = Field(..., min_length=1)
    name: str = ""
    group_name: str = ""
    remark: str = ""
    proxy_info: str = ""
    enabled: bool = True
    daily_backlog_quota: int = Field(default=3, ge=0, le=500)
    daily_total_limit: int | None = Field(default=0, ge=0, le=500)
    publish_window_start: str = "08:00"
    publish_window_end: str = "23:00"
    min_interval_minutes: int = Field(default=90, ge=0, le=1440)
    interval_jitter_minutes: int = Field(default=15, ge=0, le=240)
    backlog_sort_order: BacklogSortOrder = "newest_first"
    dedup_enabled: bool | None = None
    dedup_options: dict[str, Any] | None = None
    publish_options: dict[str, Any] | None = None
    local_upload_enabled: bool = False
    local_upload_dir: str = ""
    local_delete_after_upload: bool = False
    creators: list[CreatorBindingInput] | None = None


class ProfilePatch(BaseModel):
    name: str | None = None
    group_name: str | None = None
    remark: str | None = None
    proxy_info: str | None = None
    enabled: bool | None = None
    daily_backlog_quota: int | None = Field(default=None, ge=0, le=500)
    daily_total_limit: int | None = Field(default=None, ge=0, le=500)
    publish_window_start: str | None = None
    publish_window_end: str | None = None
    min_interval_minutes: int | None = Field(default=None, ge=0, le=1440)
    interval_jitter_minutes: int | None = Field(default=None, ge=0, le=240)
    backlog_sort_order: BacklogSortOrder | None = None
    dedup_enabled: bool | None = None
    clear_dedup_override: bool = False
    dedup_options: dict[str, Any] | None = None
    publish_options: dict[str, Any] | None = None
    local_upload_enabled: bool | None = None
    local_upload_dir: str | None = None
    local_delete_after_upload: bool | None = None
    creators: list[CreatorBindingInput] | None = None


class SecUidBatchRequest(BaseModel):
    inputs: list[str]
    proxy_url: str | None = None
    cookie: str | None = None
    concurrency: int = Field(default=5, ge=1, le=20)


class SecUidJobItem(BaseModel):
    raw_input: str
    username: str = ""
    status: SecUidItemStatus = "pending"
    error: str = ""
    video_count: int = 0
    sec_uid: str = ""
    display_name: str = ""
    avatar_url: str = ""


class SecUidJobSnapshot(BaseModel):
    job_id: str
    seq: int
    status: SecUidJobStatus
    proxy_mode: SecUidProxyMode
    proxy_display: str
    concurrency: int
    total: int
    completed: int
    success_count: int
    failed_count: int
    cancelled_count: int
    pending_count: int
    created_at: str
    updated_at: str
    finished_at: str | None = None
    stage_message: str = ""
    channel_label: str = ""
    collector_browser_id: str = ""
    collector_profile_id: int | None = None
    cdp_warning: str = ""
    items: list[SecUidJobItem]


class SecUidBindRequest(BaseModel):
    profile_id: int
    creators: list[CreatorBindingInput]


class FetchHistoryRequest(BaseModel):
    creator_id: int | None = None
    profile_id: int | None = None
    sec_uid: str | None = None
    username: str | None = None
    count: int = Field(default=50, ge=1, le=1000)


class VideoBatchUpdateRequest(BaseModel):
    video_ids: list[int]
    selection_status: SelectionStatus | None = None
    target_browser_id: str | None = None


class EnqueueVideosRequest(BaseModel):
    video_ids: list[int]
    immediate: bool = False


class ProfilesImportPayload(BaseModel):
    version: Literal[1] = 1
    profiles: list[dict[str, Any]]
    settings: dict[str, Any] | None = None


class UiPrefsPatch(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    theme: Literal["light", "dark"] = "dark"
    tutorial_completed: bool = False
    last_update_check_date: str | None = None

    @field_validator("last_update_check_date")
    @classmethod
    def validate_local_date(cls, value: str | None) -> str | None:
        if value is not None and date.fromisoformat(value).isoformat() != value:
            raise ValueError("日期必须为 YYYY-MM-DD")
        return value


class ProxyTestRequest(BaseModel):
    proxy_url: str = ""


class BitBrowserTestRequest(BaseModel):
    host: str = "127.0.0.1"
    port: int = 54345


class TikTokAccessTestRequest(BaseModel):
    mode: Literal["auto", "bitbrowser", "proxy"] = "auto"
    browser_id: str | None = None
    proxy_url: str | None = None
    host: str | None = None
    port: int | None = Field(default=None, ge=1, le=65535)
    sample_username: str = "tiktok"
