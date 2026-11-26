"""Pydantic 请求/响应模型（同时为 /docs 提供示例）。"""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, Field


class FilePayload(BaseModel):
    path: str = Field(
        ...,
        description="工程内相对路径，使用 / 分隔；禁止绝对路径与 .. 越界",
        examples=["src/main.c"],
    )
    content: str = Field(..., description="文件文本内容（UTF-8）")


class BuildRequest(BaseModel):
    files: list[FilePayload] = Field(
        ..., min_length=1, description="整份小型 C 工程源码（含头文件）"
    )
    include_dirs: list[str] = Field(
        default_factory=list,
        description="GCC 头文件搜索目录（工程内相对路径），顺序即 -I 顺序；"
        "引号 include 始终先查当前文件目录",
        examples=[["include"]],
    )
    cflags: list[str] = Field(
        default_factory=list,
        description="透传给 gcc 的额外编译参数，例如 -Wall、-O2",
        examples=[["-Wall", "-O2"]],
    )
    program_name: str = Field(
        default="program", description="产物名称（下载时使用的文件名）"
    )


class FileStatus(BaseModel):
    path: str
    kind: Literal["source", "header"]
    status: Literal["compiled", "reused", "failed", "recompiled", "unknown"]


class UnitStatus(BaseModel):
    source: str
    status: Literal["compiled", "reused", "failed"]
    cache_key: str
    included_headers: list[str]
    error: str | None = None


class BuildRecord(BaseModel):
    build_id: str
    status: Literal["running", "succeeded", "failed"]
    compiler: str
    include_dirs: list[str]
    cflags: list[str]
    program_name: str
    files: list[FileStatus]
    units: list[UnitStatus]
    error: str | None = None
    download_path: str | None = None


class CacheEntry(BaseModel):
    cache_key: str
    source: str
    source_sha256: str
    headers: list[dict]
    compiler: str
    cflags: list[str]


class WarningCheckRequest(BaseModel):
    baseline_build_id: str = Field(
        ..., description="基准（合并前）成功构建号", examples=["<build_id>"]
    )
    candidate_build_id: str = Field(
        ..., description="候选（合并后）成功构建号", examples=["<build_id>"]
    )


class WarningLocation(BaseModel):
    file: str
    line: int
    column: int | None = None


class WarningGroup(BaseModel):
    unit: str = Field(..., description="编译单元（工程内相对路径）")
    file: str = Field(..., description="警告所在文件的工程内相对路径")
    option: str | None = Field(..., description="警告选项，如 -Wunused-variable")
    message_key: str = Field(..., description="归一化消息（数字替换为 #，忽略行号）")
    baseline_count: int
    candidate_count: int
    increase: int = Field(..., description="候选相对基准的新增次数（<=0 不计为新增）")
    candidate_locations: list[WarningLocation] = Field(
        ..., description="该组在候选构建中的全部位置"
    )


class UnitCheckSide(BaseModel):
    build_id: str
    unit_present: bool
    record_state: Literal["reused", "recompiled", "absent-unit", "undetermined"]
    cache_key: str | None = None
    warning_count: int | None = None
    warnings: list[dict] = Field(default_factory=list)


class UnitCheckStatus(BaseModel):
    unit: str
    status: Literal["ok", "undetermined"]
    baseline: UnitCheckSide | None = None
    candidate: UnitCheckSide | None = None
    reason: str | None = None


class WarningCheckRecord(BaseModel):
    check_id: str
    status: Literal["running", "passed", "failed", "undetermined"]
    baseline_build_id: str
    candidate_build_id: str
    compiler: str
    cflags: list[str]
    include_dirs: list[str]
    units: list[UnitCheckStatus]
    groups: list[WarningGroup]
    new_warning_groups: list[WarningGroup]
    passed: bool
    reason: str | None = None


class WarningCheckStats(BaseModel):
    recompiled_units: int
    reused_records: int
