"""合并前 GCC 警告核查：补编、分组与两次构建间的增量比较。

设计要点：

* 警告以**编译单元**为单位落盘（``builds/<id>/warnings/<unit>.json``）。
  已有且与当前缓存键/编译器签名匹配的记录直接复用；缺记录的单元才补编——
  即使该单元的对象已命中 ``objects/`` 缓存，也按原构建的源码快照与参数
  重新执行一次 ``gcc -c``（补编不读不写对象缓存槽）。
* 补编只写警告记录与 ``builds/<id>/warn-tmp/`` 下的临时对象，核查结束即
  清理临时文件；原 GCC 不可用或补编失败时不写任何记录，核查结论为
  ``undetermined``，之后重试即可。
* 并发核查按 ``(build_id, unit)`` 分锁：同一构建的同一单元只有一次补编，
  其他请求共用结果；不同单元在线程池中并行补编。
* 分组键忽略行号：(编译单元, 文件相对路径, 警告选项, 归一化消息)。
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import threading
import uuid
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path

from .builder import IncrementalBuilder
from .scanner import IncludeResolver
from .storage import KeyedLocks, Store

# 警告记录结构版本；解析/分组算法变化时抬升，旧记录会被视为缺记录重建。
WARNING_FORMAT_VERSION = 1
COMPILE_TIMEOUT_SECONDS = 180

# file:line:col: severity: message [-Woption]
# 列号可能缺省（部分诊断只有行号）；文件路径里不含冒号（C 工程按 POSIX 接收）。
_DIAG_RE = re.compile(
    r"^(?P<file>[^:\n]+):(?P<line>\d+)(?::(?P<col>\d+))?:\s*"
    r"(?P<sev>warning|error|fatal error|note):\s*"
    r"(?P<msg>.*?)(?:\s*\[(?P<option>-[^\]]+)\])?\s*$"
)
# GCC 源码上下文块：
#   "    6 |     if (b = 2) ..."   源码行
#   "      |         ^~~~~"        波浪线/指针行（无行号，只有空白与 |）
_CONTEXT_LINE_RE = re.compile(r"^\s*\d+\s*\|")
_CONTEXT_CARET_RE = re.compile(r"^\s*\|")
_PROSE_RE = re.compile(r"^(In function |At top level|In file included from )")
# 消息里的纯数字片段归一化为 #，使行号/列号/计数变化不产生新分组。
_DIGITS_RE = re.compile(r"\d+")
# 消息里引号包裹的标识符（变量名/函数名/类型名等）归一化为 ?，
# 使 "unused variable 'a'" 与 "unused variable 'b'" 落在同一分组；
# 格式串等含空白/百分号的引号内容不受影响。
_QUOTED_IDENT_RE = re.compile(r"['\"`][A-Za-z_$][A-Za-z0-9_$]*['\"`]")


@dataclass
class WarningItem:
    file: str           # 工程内相对路径（无法归一时为原始路径）
    line: int
    column: int | None
    option: str | None  # 如 -Wunused-variable；GCC 未附带时为 None
    message: str        # 原始消息
    message_key: str    # 归一化消息（数字 -> #），用于分组
    notes: list[dict] = field(default_factory=list)

    def to_dict(self) -> dict:
        return {
            "file": self.file,
            "line": self.line,
            "column": self.column,
            "option": self.option,
            "message": self.message,
            "message_key": self.message_key,
            "notes": self.notes,
        }


def normalize_message(message: str) -> str:
    """分组用归一化：数字 -> #，引号内标识符 -> ?，忽略行号/计数/命名差异。

    原始消息仍完整保留在警告记录里；该函数只影响分组键 ``message_key``。
    例如 ``unused variable 'a'`` 与 ``unused variable 'b'`` 归一化后均为
    ``unused variable ?``，配合 (单元, 文件, 选项) 归入同一组。
    """
    text = _QUOTED_IDENT_RE.sub("?", message.strip())
    return _DIGITS_RE.sub("#", text)


def parse_gcc_diagnostics(stderr: str) -> list[WarningItem]:
    """从 GCC stderr 抽取 warning 诊断（note 附着到前一条 warning）。

    GCC 的诊断块结构为：起始行 ``file:line:col: warning: ... [-Wopt]``，
    随后是源码上下文（``N | ...``）、波浪线、补充说明与 ``note:`` 行。
    只有起始行决定一条诊断；``error``/``fatal error`` 不进警告列表
    （补编失败由返回码单独判定），孤立 ``note`` 亦不计为警告。
    """
    items: list[WarningItem] = []
    current: WarningItem | None = None
    for raw_line in stderr.splitlines():
        line = raw_line.rstrip()
        if not line.strip():
            continue
        match = _DIAG_RE.match(line)
        if match:
            sev = match.group("sev")
            if sev == "warning":
                current = WarningItem(
                    file=match.group("file"),
                    line=int(match.group("line")),
                    column=int(match.group("col")) if match.group("col") else None,
                    option=match.group("option"),
                    message=match.group("msg").strip(),
                    message_key=normalize_message(match.group("msg")),
                )
                items.append(current)
            elif sev == "note" and current is not None:
                current.notes.append(
                    {
                        "file": match.group("file"),
                        "line": int(match.group("line")),
                        "column": (
                            int(match.group("col")) if match.group("col") else None
                        ),
                        "message": match.group("msg").strip(),
                    }
                )
            else:
                # error / fatal error / 孤立 note：结束当前附着块。
                current = None
            continue
        if _PROSE_RE.match(line):
            continue
        if _CONTEXT_LINE_RE.match(line) or _CONTEXT_CARET_RE.match(line):
            # 源码上下文与波浪线行不属于消息内容，丢弃以保证分组键稳定。
            continue
        # 真正的跨行续行消息（无 location 前缀，如 -fdiagnostics 文本续行）
        # 并入当前警告消息；源码上下文已在上面排除。
        if current is not None:
            current.message = f"{current.message} {line.strip()}"
            current.message_key = normalize_message(current.message)
    return items


def _relativize(path: str, src_root: Path) -> str:
    """尽量把 GCC 输出路径转成工程内 POSIX 相对路径。"""
    p = Path(path)
    if not p.is_absolute():
        return p.as_posix()
    try:
        return p.resolve().relative_to(src_root.resolve()).as_posix()
    except (ValueError, OSError):
        return path


def group_key(unit: str, item: WarningItem) -> list:
    """分组键：编译单元 + 文件相对路径 + 警告选项 + 归一化消息（无行号）。"""
    return [unit, item.file, item.option, item.message_key]


class CheckRequestError(Exception):
    """请求本身不合法（构建不存在、状态/编译器/参数不可比），映射 4xx。"""


class WarningChecker:
    """执行两次成功 C 构建之间的警告核查。"""

    def __init__(
        self,
        store: Store,
        locks: KeyedLocks,
        builder: IncrementalBuilder,
        max_workers: int = 4,
    ) -> None:
        self.store = store
        self.locks = locks
        self.builder = builder
        self.max_workers = max_workers
        # 可观测性：核查过程中真正发生的补编/复用次数（进程内计数）。
        self._stats_lock = threading.Lock()
        self.recompile_count = 0
        self.reuse_count = 0

    # ------------------------------------------------------------------ #
    # 入口
    # ------------------------------------------------------------------ #
    def check(self, baseline_id: str, candidate_id: str) -> dict:
        baseline = self._load_build(baseline_id)
        candidate = self._load_build(candidate_id)
        self._assert_comparable(baseline, candidate)

        check_id = uuid.uuid4().hex
        record = {
            "check_id": check_id,
            "status": "running",
            "baseline_build_id": baseline_id,
            "candidate_build_id": candidate_id,
            "compiler": baseline["compiler"],
            "cflags": list(baseline["cflags"]),
            "include_dirs": list(baseline["include_dirs"]),
            "units": [],
            "groups": [],
            "new_warning_groups": [],
            "passed": False,
            "reason": None,
        }
        self._persist_check(record)

        units = sorted(
            {u["source"] for u in baseline["units"]}
            | {u["source"] for u in candidate["units"]}
        )
        try:
            with ThreadPoolExecutor(max_workers=self.max_workers) as pool:
                unit_results = list(
                    pool.map(lambda unit: self._process_unit_pair(unit, baseline,
                                                                  candidate), units)
                )
        except _CompilerUnavailable as exc:
            record["status"] = "undetermined"
            record["reason"] = f"compiler unavailable: {exc}"
            record["units"] = []
            self._cleanup_tmp(baseline_id, candidate_id)
            self._persist_check(record)
            return record

        record["units"] = unit_results

        missing = [u["unit"] for u in unit_results if u["status"] == "undetermined"]
        if missing:
            record["status"] = "undetermined"
            record["reason"] = (
                "warning records incomplete (recompile failed or unavailable "
                f"for: {', '.join(missing)})"
            )
            self._cleanup_tmp(baseline_id, candidate_id)
            self._persist_check(record)
            return record

        groups = self._diff_groups(unit_results)
        record["groups"] = groups["all_groups"]
        record["new_warning_groups"] = groups["increases"]
        record["status"] = "passed" if not groups["increases"] else "failed"
        record["passed"] = record["status"] == "passed"
        if not record["passed"]:
            record["reason"] = (
                f"{len(groups['increases'])} warning group(s) increased "
                f"vs baseline build {baseline_id}"
            )
        self._cleanup_tmp(baseline_id, candidate_id)
        self._persist_check(record)
        return record

    def _cleanup_tmp(self, *build_ids: str) -> None:
        """补编临时对象用完即删；空的 warn-tmp 目录一并移除。"""
        for build_id in build_ids:
            tmp_dir = self.store.build_warn_tmp_dir(build_id)
            shutil.rmtree(tmp_dir, ignore_errors=True)

    # ------------------------------------------------------------------ #
    # 构建加载与可比性校验
    # ------------------------------------------------------------------ #
    def _load_build(self, build_id: str) -> dict:
        path = self.store.build_record_path(build_id)
        if not path.is_file():
            raise CheckRequestError(f"unknown build: {build_id}")
        record = self.store.read_json(path)
        if record.get("status") != "succeeded":
            raise CheckRequestError(
                f"build {build_id} is {record.get('status')}, "
                "only succeeded builds can be compared"
            )
        if not record.get("units"):
            raise CheckRequestError(f"build {build_id} has no compilation units")
        return record

    def _assert_comparable(self, baseline: dict, candidate: dict) -> None:
        if baseline["compiler"] != candidate["compiler"]:
            raise CheckRequestError(
                "compiler signature differs: "
                f"{baseline['compiler']!r} vs {candidate['compiler']!r}"
            )
        if list(baseline["cflags"]) != list(candidate["cflags"]):
            raise CheckRequestError(
                f"cflags differ: {baseline['cflags']} vs {candidate['cflags']}"
            )
        if list(baseline["include_dirs"]) != list(candidate["include_dirs"]):
            raise CheckRequestError(
                "include_dirs differ: "
                f"{baseline['include_dirs']} vs {candidate['include_dirs']}"
            )

    # ------------------------------------------------------------------ #
    # 单单元：取记录（缺则补编），两次构建各一份
    # ------------------------------------------------------------------ #
    def _process_unit_pair(self, unit: str, baseline: dict, candidate: dict) -> dict:
        result = {
            "unit": unit,
            "status": "ok",
            "baseline": None,
            "candidate": None,
            "reason": None,
        }
        for role, build in (("baseline", baseline), ("candidate", candidate)):
            build_id = build["build_id"]
            present = any(u["source"] == unit for u in build["units"])
            if not present:
                # 单元在该侧不存在：警告数为 0，无需补编。
                result[role] = {
                    "build_id": build_id,
                    "unit_present": False,
                    "record_state": "absent-unit",
                    "warning_count": 0,
                    "warnings": [],
                }
                continue
            try:
                payload = self._ensure_warning_record(unit, build)
            except _CompilerUnavailable:
                raise
            except _RecompileFailed as exc:
                result["status"] = "undetermined"
                result["reason"] = f"{role} {build_id}/{unit}: {exc}"
                result[role] = {
                    "build_id": build_id,
                    "unit_present": True,
                    "record_state": "undetermined",
                    "warning_count": None,
                    "warnings": [],
                }
                continue
            result[role] = payload
        return result

    def _ensure_warning_record(self, unit: str, build: dict) -> dict:
        """返回该构建该单元的警告负载；记录缺失时按快照补编。"""
        build_id = build["build_id"]
        src_dir = self.store.build_src_dir(build_id)
        resolver = IncludeResolver(src_dir, build["include_dirs"])
        headers = resolver.closure(unit)
        source_hash = self.builder.source_hash_for(src_dir / unit)
        cache_key = self.builder.cache_key_for(unit, source_hash, headers, build)

        record_path = self.store.warning_record_path(build_id, unit)
        if record_path.is_file():
            try:
                stored = self.store.read_json(record_path)
            except (OSError, ValueError):
                stored = {}
            if (
                stored.get("format_version") == WARNING_FORMAT_VERSION
                and stored.get("cache_key") == cache_key
                and stored.get("compiler") == build["compiler"]
            ):
                with self._stats_lock:
                    self.reuse_count += 1
                return self._record_payload(build_id, unit, cache_key, "reused", stored)

        # 缺记录（或记录不匹配）：即使对象缓存命中也必须补编。
        # 锁粒度为 (构建, 单元)：并发核查共用同一次补编，其他单元可并行。
        lock = self.locks.get(f"warning:{build_id}:{unit}")
        with lock:
            # 双检：等待锁期间可能已由别的核查请求补编完成。
            if record_path.is_file():
                try:
                    stored = self.store.read_json(record_path)
                except (OSError, ValueError):
                    stored = {}
                if (
                    stored.get("format_version") == WARNING_FORMAT_VERSION
                    and stored.get("cache_key") == cache_key
                    and stored.get("compiler") == build["compiler"]
                ):
                    with self._stats_lock:
                        self.reuse_count += 1
                    return self._record_payload(
                        build_id, unit, cache_key, "reused", stored
                    )
            stored = self._recompile(unit, build, src_dir, cache_key)

        with self._stats_lock:
            self.recompile_count += 1
        return self._record_payload(
            build_id, unit, cache_key, "recompiled", stored
        )

    # ------------------------------------------------------------------ #
    # 补编：原快照 + 原参数，只写警告记录与临时文件
    # ------------------------------------------------------------------ #
    def _recompile(
        self, unit: str, build: dict, src_dir: Path, cache_key: str
    ) -> dict:
        compiler = build.get("compiler_path") or self.builder.compiler
        if not shutil.which(compiler):
            raise _CompilerUnavailable(f"{compiler!r} not found on PATH")

        tmp_dir = self.store.build_warn_tmp_dir(build["build_id"])
        tmp_dir.mkdir(parents=True, exist_ok=True)
        tmp_obj = tmp_dir / f"{unit}.{uuid.uuid4().hex}.o"
        tmp_obj.parent.mkdir(parents=True, exist_ok=True)
        src_abs = src_dir / unit
        if not src_abs.is_file():
            raise _RecompileFailed(f"source snapshot missing: {unit}")

        cmd = [compiler, "-c", str(src_abs), "-o", str(tmp_obj)]
        for inc in build["include_dirs"]:
            cmd += ["-I", str(src_dir / inc)]
        cmd += list(build["cflags"])

        env = os.environ.copy()
        env["LC_ALL"] = "C"  # 固定英文诊断，保证解析与分组稳定
        try:
            proc = subprocess.run(
                cmd,
                capture_output=True,
                text=True,
                timeout=COMPILE_TIMEOUT_SECONDS,
                env=env,
            )
        except subprocess.TimeoutExpired as exc:
            tmp_obj.unlink(missing_ok=True)
            raise _RecompileFailed(f"gcc timed out after {COMPILE_TIMEOUT_SECONDS}s") from exc
        except OSError as exc:
            tmp_obj.unlink(missing_ok=True)
            raise _CompilerUnavailable(str(exc)) from exc

        if proc.returncode != 0:
            tmp_obj.unlink(missing_ok=True)
            raise _RecompileFailed(
                (proc.stderr or proc.stdout or "gcc failed").strip()[:2000]
            )

        items = parse_gcc_diagnostics(proc.stderr or "")
        for item in items:
            item.file = _relativize(item.file, src_dir)
            for note in item.notes:
                note["file"] = _relativize(note["file"], src_dir)

        record = {
            "format_version": WARNING_FORMAT_VERSION,
            "build_id": build["build_id"],
            "unit": unit,
            "cache_key": cache_key,
            "compiler": build["compiler"],
            "compiler_path": compiler,
            "include_dirs": list(build["include_dirs"]),
            "cflags": list(build["cflags"]),
            "command": cmd,
            "warning_count": len(items),
            "warnings": [item.to_dict() for item in items],
        }
        try:
            # 原子发布警告记录；临时对象随后清理，补编全程不碰 objects/ 缓存槽。
            self.store.write_json_atomic(
                self.store.warning_record_path(build["build_id"], unit), record
            )
        finally:
            tmp_obj.unlink(missing_ok=True)
        return record

    # ------------------------------------------------------------------ #
    # 分组与增量比较
    # ------------------------------------------------------------------ #
    def _diff_groups(self, unit_results: list[dict]) -> dict:
        def index(side: str) -> dict[str, dict]:
            out: dict[str, dict] = {}
            for ur in unit_results:
                payload = ur[side]
                if payload is None or not payload.get("unit_present"):
                    continue
                for w in payload["warnings"]:
                    key = group_key(ur["unit"], _as_item(w))
                    token = _key_token(key)
                    slot = out.setdefault(
                        token,
                        {
                            "unit": ur["unit"],
                            "file": w["file"],
                            "option": w["option"],
                            "message_key": w["message_key"],
                            "count": 0,
                            "locations": [],
                        },
                    )
                    slot["count"] += 1
                    slot["locations"].append(
                        {"file": w["file"], "line": w["line"], "column": w["column"]}
                    )
            return out

        baseline_groups = index("baseline")
        candidate_groups = index("candidate")

        all_tokens = sorted(set(baseline_groups) | set(candidate_groups))
        all_groups: list[dict] = []
        increases: list[dict] = []
        for token in all_tokens:
            b = baseline_groups.get(token)
            c = candidate_groups.get(token)
            base_count = b["count"] if b else 0
            cand_count = c["count"] if c else 0
            # 位置按 文件/行/列 稳定排序，报告顺序不依赖 GCC 诊断输出顺序。
            locations = sorted(
                (c or {"locations": []})["locations"],
                key=lambda loc: (loc["file"], loc["line"], loc["column"] or 0),
            )
            entry = {
                "unit": (c or b)["unit"],
                "file": (c or b)["file"],
                "option": (c or b)["option"],
                "message_key": (c or b)["message_key"],
                "baseline_count": base_count,
                "candidate_count": cand_count,
                "increase": cand_count - base_count,
                "candidate_locations": locations,
            }
            all_groups.append(entry)
            if cand_count > base_count:
                increases.append(entry)
        return {"all_groups": all_groups, "increases": increases}

    # ------------------------------------------------------------------ #
    # 杂项
    # ------------------------------------------------------------------ #
    @staticmethod
    def _record_payload(
        build_id: str, unit: str, cache_key: str, state: str, stored: dict
    ) -> dict:
        return {
            "build_id": build_id,
            "unit_present": True,
            "record_state": state,  # reused | recompiled
            "cache_key": cache_key,
            "warning_count": stored.get("warning_count", 0),
            "warnings": stored.get("warnings", []),
        }

    def _persist_check(self, record: dict) -> None:
        self.store.write_json_atomic(
            self.store.check_record_path(record["check_id"]), record
        )

    def stats(self) -> dict:
        with self._stats_lock:
            return {
                "recompiled_units": self.recompile_count,
                "reused_records": self.reuse_count,
            }


class _CompilerUnavailable(Exception):
    """原 GCC 不可用（PATH 上找不到或无法执行）。"""


class _RecompileFailed(Exception):
    """补编执行失败（返回码非 0、超时或快照缺失）。"""


def _as_item(warning_dict: dict) -> WarningItem:
    return WarningItem(
        file=warning_dict["file"],
        line=warning_dict["line"],
        column=warning_dict.get("column"),
        option=warning_dict.get("option"),
        message=warning_dict["message"],
        message_key=warning_dict["message_key"],
    )


def _key_token(key: list) -> str:
    import json

    return json.dumps(key, ensure_ascii=False, sort_keys=True)
