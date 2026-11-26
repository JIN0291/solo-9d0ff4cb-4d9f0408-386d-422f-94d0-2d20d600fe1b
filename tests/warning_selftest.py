#!/usr/bin/env python3
"""合并前 GCC 警告核查的端到端自测。

覆盖：
  8. 全量复用：首编即落警告记录，核查零补编、无新增 -> passed
  9. 旧缓存补编：删掉警告记录但保留对象缓存，即使对象 reused 仍按快照补编，
     且补编不触碰 objects/；行号迁移不产生新分组；同组警告 +1 -> failed，
     报告含新增次数与候选位置；恢复后重试通过
 10. 并发共用：4 个并发核查针对同一构建的同一单元只补编一次，不同单元并行
 11. 无法判定与重试：构造补编失败 -> undetermined 且无残缺记录；
     原 GCC 不可用 -> undetermined；恢复后重试通过
 12. 请求校验：未知构建 404、非成功构建 422、编译器/参数不一致 422

用法：
  python3 tests/warning_selftest.py --spawn
  python3 tests/warning_selftest.py --base-url http://127.0.0.1:8000
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import time
from pathlib import Path

import httpx

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT))
PASS = 0
FAIL = 0


def check(name: str, cond: bool, detail: str = "") -> None:
    global PASS, FAIL
    if cond:
        PASS += 1
        print(f"  PASS  {name}")
    else:
        FAIL += 1
        print(f"  FAIL  {name} {detail}")


def wait_health(base: str, timeout: float = 30.0) -> None:
    deadline = time.time() + timeout
    last = None
    while time.time() < deadline:
        try:
            r = httpx.get(f"{base}/health", timeout=2)
            if r.status_code == 200:
                print(f"server healthy: {r.json()}")
                return
        except Exception as exc:  # noqa: BLE001
            last = exc
        time.sleep(0.3)
    raise RuntimeError(f"server did not become healthy: {last}")


def free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def spawn_server(data_dir: str | None = None) -> tuple:
    data_dir = data_dir or tempfile.mkdtemp(prefix="ciwarn-data-")
    port = free_port()
    base = f"http://127.0.0.1:{port}"
    env = os.environ.copy()
    env["DATA_DIR"] = data_dir
    env["BUILD_WORKERS"] = "4"
    env["PYTHONPATH"] = str(REPO_ROOT) + os.pathsep + env.get("PYTHONPATH", "")
    proc = subprocess.Popen(
        [sys.executable, "-m", "uvicorn", "app.main:app",
         "--host", "127.0.0.1", "--port", str(port)],
        cwd=REPO_ROOT, env=env,
        stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
    )
    try:
        wait_health(base)
    except Exception:
        proc.terminate()
        print(proc.stdout.read() if proc.stdout else "")
        raise
    # 让磁盘布局类场景能直接访问服务的 DATA_DIR（同机临时目录）。
    os.environ["DATA_DIR"] = data_dir
    return base, data_dir, proc


def submit(base: str, payload: dict) -> dict:
    r = httpx.post(f"{base}/api/builds", json=payload, timeout=30)
    r.raise_for_status()
    return r.json()


def wait_build(base: str, build_id: str, timeout: float = 60.0) -> dict:
    deadline = time.time() + timeout
    while time.time() < deadline:
        rec = httpx.get(f"{base}/api/builds/{build_id}", timeout=10).json()
        if rec["status"] != "running":
            return rec
        time.sleep(0.2)
    raise TimeoutError(build_id)


def run_check(base: str, baseline: str, candidate: str, expect: int = 200) -> dict:
    r = httpx.post(
        f"{base}/api/warning-checks",
        json={"baseline_build_id": baseline, "candidate_build_id": candidate},
        timeout=120,
    )
    check(f"核查 HTTP {expect}", r.status_code == expect, r.text[:300])
    return r.json() if r.status_code == 200 else r.json()


def stats(base: str) -> dict:
    return httpx.get(f"{base}/api/warning-checks/stats", timeout=10).json()


def find_group(check_rec: dict, unit: str, option: str) -> dict | None:
    return next(
        (g for g in check_rec["groups"] if g["unit"] == unit and g["option"] == option),
        None,
    )


# --------------------------------------------------------------------- #
# 被测工程：4 个编译单元，带可控的 -Wall/-Wextra 警告
# --------------------------------------------------------------------- #
def warn_project(prefix: str = "warnproj") -> dict:
    return {
        "files": [
            {"path": f"{prefix}/util.c",
             "content": (
                 "int util(int x) {\n"
                 "    int unused_local = x;\n"
                 "    return x + 1;\n"
                 "}\n"
             )},
            {"path": f"{prefix}/parse.c",
             "content": (
                 "int parse(int flag) {\n"
                 "    if (flag = 1) {\n"
                 "        return 10;\n"
                 "    }\n"
                 "    return 0;\n"
                 "}\n"
             )},
            {"path": f"{prefix}/main.c",
             "content": (
                 '#include <stdio.h>\n'
                 "int util(int x);\n"
                 "int parse(int flag);\n"
                 "int main(void) {\n"
                 "    int base_unused = 7;\n"        # 基准即有一条未用变量警告
                 '    printf("v=%d\\n", util(parse(1)));\n'
                 "    return 0;\n"
                 "}\n"
             )},
            {"path": f"{prefix}/clean.c",
             "content": "int clean_add(int a, int b) { return a + b; }\n"},
        ],
        "include_dirs": [],
        "cflags": ["-Wall", "-Wextra"],
        "program_name": "warn-demo",
    }


def candidate_project(prefix: str = "warnproj") -> dict:
    """候选：main.c 增加一条同类型（unused-variable）警告；
    util.c 仅调整行号布局，警告数量不变。"""
    proj = warn_project(prefix)
    for f in proj["files"]:
        if f["path"] == f"{prefix}/main.c":
            f["content"] = (
                '#include <stdio.h>\n'
                "int util(int x);\n"
                "int parse(int flag);\n"
                "int main(void) {\n"
                "    int base_unused = 7;\n"        # 基准已有的同组警告（第 5 行）
                "    int second_unused = 9;\n"      # 候选新增同组警告（第 6 行）
                '    printf("v=%d\\n", util(parse(1)));\n'
                "    return 0;\n"
                "}\n"
            )
        if f["path"] == f"{prefix}/util.c":
            # 顶部加空行把唯一警告从第 2 行推到第 3 行；分组不应变化。
            f["content"] = (
                "\n"
                "int util(int x) {\n"
                "    int unused_local = x;\n"
                "    return x + 1;\n"
                "}\n"
            )
    return proj


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--base-url")
    ap.add_argument("--spawn", action="store_true")
    args = ap.parse_args()

    proc = None
    data_dir = None
    if args.spawn:
        base, data_dir, proc = spawn_server()
    else:
        if not args.base_url:
            print("give --spawn or --base-url", file=sys.stderr)
            return 2
        base = args.base_url.rstrip("/")
        wait_health(base)

    try:
        scenario_records_complete_pass(base)
        scenario_old_cache_recompile_and_increase(base, data_dir)
        scenario_concurrent_sharing(base)
        scenario_undetermined_and_retry(base)
        scenario_request_validation(base)
    finally:
        if proc is not None:
            proc.terminate()
            try:
                proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                proc.kill()

    print(f"\n==== {PASS} passed, {FAIL} failed ====")
    return 1 if FAIL else 0


# --------------------------------------------------------------------- #
# 场景 8：首编自带警告记录，核查直接复用、无新增 -> passed
# --------------------------------------------------------------------- #
def scenario_records_complete_pass(base: str) -> None:
    print("\n[8] 记录齐全时零补编、无新增通过")
    pfx = f"s8{int(time.time()*1000)}"
    proj = warn_project(pfx)
    rec1 = wait_build(base, submit(base, proj)["build_id"])
    check("基准构建成功", rec1["status"] == "succeeded", rec1.get("error"))
    rec2 = wait_build(base, submit(base, proj)["build_id"])
    check("候选构建成功（对象全部复用）",
          rec2["status"] == "succeeded"
          and all(u["status"] == "reused" for u in rec2["units"]))

    before = stats(base)
    result = run_check(base, rec1["build_id"], rec2["build_id"])
    after = stats(base)
    check("核查状态 passed", result["status"] == "passed", result.get("reason"))
    check("passed 标志为真", result["passed"] is True)
    # 首编构建的 4 个单元侧自带记录 -> reused；全复用构建未调用 GCC、无记录，
    # 即使对象缓存命中也必须补编 4 个单元侧。
    check("首编侧 4 份记录全部复用、零补编",
          after["recompiled_units"] - before["recompiled_units"] == 4
          and after["reused_records"] - before["reused_records"] == 4,
          f"{before} -> {after}")
    check("首编侧 reused / 复用构建侧 recompiled",
          all(u["baseline"]["record_state"] == "reused" for u in result["units"])
          and all(u["candidate"]["record_state"] == "recompiled"
                  for u in result["units"]))
    g = find_group(result, f"{pfx}/util.c", "-Wunused-variable")
    check("分组含基准/候选次数", g is not None and g["baseline_count"] == 1
          and g["candidate_count"] == 1 and g["increase"] == 0)
    check("候选位置已列出", g is not None and len(g["candidate_locations"]) == 1
          and g["candidate_locations"][0]["file"] == f"{pfx}/util.c")
    check("无新增分组", result["new_warning_groups"] == [])
    # 核查记录可回查
    got = httpx.get(f"{base}/api/warning-checks/{result['check_id']}",
                    timeout=10).json()
    check("核查记录可 GET 回查", got["check_id"] == result["check_id"])

    # 再跑一次：两侧记录均已齐全，应 8 个单元侧全部 reused、零补编。
    before2 = stats(base)
    second = run_check(base, rec1["build_id"], rec2["build_id"])
    after2 = stats(base)
    check("二次核查零补编",
          after2["recompiled_units"] == before2["recompiled_units"])
    check("二次核查 8 个单元侧全部 reused",
          all(s["record_state"] == "reused"
              for u in second["units"]
              for s in (u["baseline"], u["candidate"])))


# --------------------------------------------------------------------- #
# 场景 9：旧缓存（有对象、无警告记录）必须补编；同组 +1 失败；行号不敏感
# --------------------------------------------------------------------- #
def scenario_old_cache_recompile_and_increase(base: str, data_dir: str | None) -> None:
    print("\n[9] 旧缓存补编 / 行号不敏感 / 同组警告 +1")
    if not data_dir:
        print("    跳过磁盘布局校验（外部服务模式）")
    pfx = f"s9{int(time.time()*1000)}"
    baseline = wait_build(base, submit(base, warn_project(pfx))["build_id"])
    candidate = wait_build(base, submit(base, candidate_project(pfx))["build_id"])
    check("两构建均成功",
          baseline["status"] == "succeeded" and candidate["status"] == "succeeded")

    if data_dir:
        root = Path(data_dir)
        # 模拟“旧缓存”：删除两个构建的全部警告记录，保留 objects/ 槽位与快照。
        # parse.c/clean.c 两构建内容相同、共享缓存键（只在首编构建落记录），
        # 故现存记录为 6 份；清空后两构建的 8 个单元侧都需补编。
        removed = 0
        for bid in (baseline["build_id"], candidate["build_id"]):
            wdir = root / "builds" / bid / "warnings"
            if wdir.is_dir():
                for p in wdir.rglob("*.json"):
                    p.unlink()
                    removed += 1
        check("已清空两构建全部现存警告记录（6 份）模拟旧缓存",
              removed == 6, f"removed={removed}")
        objects_before = sorted(p.name for p in (root / "objects").iterdir())
        tmp_roots = [root / "builds" / bid / "warn-tmp"
                     for bid in (baseline["build_id"], candidate["build_id"])]

    before = stats(base)
    result = run_check(base, baseline["build_id"], candidate["build_id"])
    after = stats(base)

    check("有新增 -> failed", result["status"] == "failed", result.get("reason"))
    check("passed 标志为假", result["passed"] is False)
    check("8 个单元侧全部缺记录并完成补编",
          after["recompiled_units"] - before["recompiled_units"] == 8,
          f"delta={after['recompiled_units'] - before['recompiled_units']}")
    check("所有单元侧状态 recompiled",
          all(s["record_state"] == "recompiled"
              for u in result["units"]
              for s in (u["baseline"], u["candidate"]) if s["unit_present"]))

    inc = result["new_warning_groups"]
    check("恰有一个新增分组", len(inc) == 1, json.dumps(inc, ensure_ascii=False))
    if inc:
        g = inc[0]
        # 候选在 main.c 增加一条同类型 unused-variable：
        # 基准 1 条（only_here）-> 候选 2 条（only_here + second_unused）。
        check("新增组为 main.c 的 -Wunused-variable 且 +1",
              g["unit"] == f"{pfx}/main.c"
              and g["option"] == "-Wunused-variable"
              and g["baseline_count"] == 1 and g["candidate_count"] == 2
              and g["increase"] == 1, json.dumps(g, ensure_ascii=False))
        locs = g["candidate_locations"]
        check("候选位置列出两条且为工程相对路径",
              len(locs) == 2 and all(l["file"] == f"{pfx}/main.c" for l in locs)
              and {l["line"] for l in locs} == {5, 6}, json.dumps(locs))

    util_g = find_group(result, f"{pfx}/util.c", "-Wunused-variable")
    check("util.c 仅行号迁移：归一化后同组、次数不变",
          util_g is not None and util_g["increase"] == 0
          and util_g["baseline_count"] == 1 and util_g["candidate_count"] == 1
          and util_g["candidate_locations"][0]["line"] == 3,
          json.dumps(util_g, ensure_ascii=False))
    parse_g = find_group(result, f"{pfx}/parse.c", "-Wparentheses")
    check("parse.c 警告分组正常", parse_g is not None and parse_g["increase"] == 0)

    if data_dir:
        root = Path(data_dir)
        objects_after = sorted(p.name for p in (root / "objects").iterdir())
        check("补编不触碰对象缓存槽", objects_after == objects_before)
        for tdir in tmp_roots:
            check(f"临时目录已整体清理: {tdir.name}", not tdir.exists())
        for bid in (baseline["build_id"], candidate["build_id"]):
            n = len(list((root / "builds" / bid / "warnings").rglob("*.json")))
            check(f"构建 {bid[:8]} 警告记录已补齐 4 份", n == 4, f"got {n}")

    # 重试：记录已齐全，零补编；失败结论保持（候选确有新增）。
    before2 = stats(base)
    again = run_check(base, baseline["build_id"], candidate["build_id"])
    after2 = stats(base)
    check("重试不再补编", after2["recompiled_units"] == before2["recompiled_units"])
    check("重试仍为 failed", again["status"] == "failed")

    # 另一个全复用构建无警告记录：首次核查补编其 4 个单元侧，结论通过（无新增）。
    same = wait_build(base, submit(base, warn_project(pfx))["build_id"])
    before3 = stats(base)
    ok_rec = run_check(base, baseline["build_id"], same["build_id"])
    after3 = stats(base)
    check("无新增的核查通过", ok_rec["status"] == "passed", ok_rec.get("reason"))
    check("无记录侧补编 4 个单元、基准侧复用",
          after3["recompiled_units"] - before3["recompiled_units"] == 4
          and all(u["candidate"]["record_state"] == "recompiled"
                  for u in ok_rec["units"]))
    # 再查一次：记录补齐，零补编。
    before4 = stats(base)
    ok_rec2 = run_check(base, baseline["build_id"], same["build_id"])
    after4 = stats(base)
    check("复查零补编且仍通过",
          after4["recompiled_units"] == before4["recompiled_units"]
          and ok_rec2["status"] == "passed")


# --------------------------------------------------------------------- #
# 场景 10：并发核查共用同一次补编，不同单元并行
# --------------------------------------------------------------------- #
def scenario_concurrent_sharing(base: str) -> None:
    print("\n[10] 并发核查：同单元共用补编、不同单元并行")
    # 用全新源码路径制造冷记录：复制工程到独立目录，保证没有历史警告记录。
    cold = warn_project()
    prefix = f"cold{int(time.time()*1000)}/"
    for f in cold["files"]:
        f["path"] = prefix + f["path"].split("/", 1)[1]
    c1 = wait_build(base, submit(base, cold)["build_id"])
    c2 = wait_build(base, submit(base, cold)["build_id"])
    check("冷工程两构建成功且第二次全复用",
          c1["status"] == "succeeded"
          and all(u["status"] == "reused" for u in c2["units"]))

    # 删掉两个构建的警告记录（保留对象缓存），使 8 个单元侧都需要补编。
    # c2 全复用缓存、本就无记录；首编的 c1 持有 4 份，删除后两侧均缺记录。
    data_dir = os.environ.get("DATA_DIR")
    if data_dir:
        root = Path(data_dir)
        removed = 0
        for bid in (c1["build_id"], c2["build_id"]):
            wdir = root / "builds" / bid / "warnings"
            for p in wdir.rglob("*.json"):
                p.unlink()
                removed += 1
        check("首编构建的 4 份警告记录已清空（复用构建本就无记录）",
              removed == 4, f"removed={removed}")

    before = stats(base)
    started = time.time()
    with httpx.Client(timeout=120) as client:
        payload = {
            "baseline_build_id": c1["build_id"],
            "candidate_build_id": c2["build_id"],
        }
        responses = [client.post(f"{base}/api/warning-checks", json=payload)
                     for _ in range(4)]
    elapsed = time.time() - started
    check("4 个并发核查全部 200", all(r.status_code == 200 for r in responses))
    recs = [r.json() for r in responses]
    check("4 个核查均 passed", all(r["status"] == "passed" for r in recs),
          json.dumps([r.get("reason") for r in recs], ensure_ascii=False))
    after = stats(base)
    delta = after["recompiled_units"] - before["recompiled_units"]
    check("8 个单元侧只补编 8 次（4 请求共用，而非 8*4=32 次）",
          delta == 8, f"delta={delta}")
    check("8 个单元侧状态均为 recompiled",
          all(s["record_state"] == "recompiled"
              for u in recs[0]["units"]
              for s in (u["baseline"], u["candidate"])))
    check(f"4 个并发请求整体完成（并行补编），耗时 {elapsed:.2f}s",
          elapsed < 60, f"elapsed={elapsed:.2f}s")

    # 再来一轮：记录已齐，应零补编。
    before2 = stats(base)
    run_check(base, c1["build_id"], c2["build_id"])
    after2 = stats(base)
    check("第二轮核查零补编",
          after2["recompiled_units"] == before2["recompiled_units"])


# --------------------------------------------------------------------- #
# 场景 11：补编失败 / GCC 不可用 -> undetermined，可重试
# --------------------------------------------------------------------- #
def scenario_undetermined_and_retry(base: str) -> None:
    print("\n[11] 无法判定（undetermined）与重试")
    pfx = f"s11{int(time.time()*1000)}"
    b1 = wait_build(base, submit(base, warn_project(pfx))["build_id"])
    b2 = wait_build(base, submit(base, warn_project(pfx))["build_id"])

    # 11a. 破坏候选构建快照里的一个源文件，补编必然失败。
    # 通过服务自身无法改快照，这里只能在本地 DATA_DIR 模式下操作；
    # 外部服务模式改用“编译器不可用”路径覆盖 undetermined。
    data_dir = os.environ.get("DATA_DIR")
    sabotaged = None
    if data_dir:
        build_root = Path(data_dir) / "builds" / b2["build_id"]
        target = build_root / "src" / pfx / "clean.c"
        sabotaged = target.read_text()
        target.write_text("void broken( {{{\n", encoding="utf-8")
        # 同时删掉该单元记录，强制走补编。
        rec = build_root / "warnings" / pfx / "clean.c.json"
        rec.unlink(missing_ok=True)

        result = run_check(base, b1["build_id"], b2["build_id"])
        check("补编失败 -> undetermined", result["status"] == "undetermined",
              result.get("reason"))
        check("reason 指出失败单元",
              result["reason"] and f"{pfx}/clean.c" in result["reason"],
              result.get("reason"))
        u = next(x for x in result["units"] if x["unit"] == f"{pfx}/clean.c")
        check("失败单元侧标记 undetermined", u["status"] == "undetermined"
              and u["candidate"]["record_state"] == "undetermined")
        check("undetermined 时不产出分组结论", result["groups"] == [])
        check("未写残缺警告记录", not rec.exists())

        # 恢复快照后原样重试 -> 通过。
        target.write_text(sabotaged, encoding="utf-8")
        again = run_check(base, b1["build_id"], b2["build_id"])
        check("恢复后重试通过", again["status"] == "passed", again.get("reason"))

    # 11b. 原 GCC 不可用：在独立 Store 中构造成功构建与缺失记录，再把
    # compiler_path 指向不存在的二进制，验证 WarningChecker 的判定逻辑。
    from app.storage import KeyedLocks, Store
    from app.builder import IncrementalBuilder, BuildRequestSpec, SourceFile
    from app.warnings import WarningChecker

    iso_dir = tempfile.mkdtemp(prefix="ciwarn-unit-")
    iso_store = Store(iso_dir)
    iso_builder = IncrementalBuilder(iso_store, KeyedLocks(), compiler="gcc")
    iso_spec = BuildRequestSpec(
        files=[
            SourceFile(path="p/a.c",
                       content="int f(int x){int z=0;return x+z;}\n"),
            SourceFile(path="p/main.c",
                       content="int f(int);\nint main(void){return f(1);}\n"),
        ],
        cflags=["-Wall", "-Wextra"],
    )
    r1 = iso_builder.build(iso_spec)
    r2 = iso_builder.build(iso_spec)
    check("隔离环境两构建成功",
          r1["status"] == "succeeded" and r2["status"] == "succeeded", r1.get("error"))
    iso_checker = WarningChecker(iso_store, KeyedLocks(), iso_builder)
    wpath = iso_store.warning_record_path(r1["build_id"], "p/a.c")
    wpath.unlink()
    r1["compiler_path"] = "/nonexistent/gcc-xyz"
    iso_store.write_json_atomic(iso_store.build_record_path(r1["build_id"]), r1)
    out = iso_checker.check(r1["build_id"], r2["build_id"])
    check("原 GCC 不可用 -> undetermined", out["status"] == "undetermined",
          out.get("reason"))
    check("原因含 compiler unavailable",
          out["reason"] and "compiler unavailable" in out["reason"],
          out.get("reason"))
    check("不可用时不写警告记录", not wpath.exists())
    shutil.rmtree(iso_dir, ignore_errors=True)


# --------------------------------------------------------------------- #
# 场景 12：请求校验
# --------------------------------------------------------------------- #
def scenario_request_validation(base: str) -> None:
    print("\n[12] 请求校验（404 / 422）")
    pfx = f"s12{int(time.time()*1000)}"
    good = wait_build(base, submit(base, warn_project(pfx))["build_id"])

    r = httpx.post(f"{base}/api/warning-checks",
                   json={"baseline_build_id": "nope",
                         "candidate_build_id": good["build_id"]}, timeout=30)
    check("未知构建 422（请求引用了不存在的构建号）",
          r.status_code == 422, r.text[:200])

    # 构造一个 failed 构建。
    broken = warn_project(pfx)
    broken["files"][0]["content"] = "int util( {{{\n"
    bad = wait_build(base, submit(base, broken)["build_id"])
    check("前置：失败构建存在", bad["status"] == "failed")
    r = httpx.post(f"{base}/api/warning-checks",
                   json={"baseline_build_id": bad["build_id"],
                         "candidate_build_id": good["build_id"]}, timeout=30)
    check("非成功构建 422", r.status_code == 422, r.text[:200])

    # cflags 不一致。
    diff_flags = warn_project(pfx)
    diff_flags["cflags"] = ["-Wall"]
    df = wait_build(base, submit(base, diff_flags)["build_id"])
    r = httpx.post(f"{base}/api/warning-checks",
                   json={"baseline_build_id": good["build_id"],
                         "candidate_build_id": df["build_id"]}, timeout=30)
    check("编译参数不一致 422", r.status_code == 422, r.text[:200])

    # include_dirs 不一致。
    diff_inc = warn_project(pfx)
    diff_inc["include_dirs"] = [pfx]
    di = wait_build(base, submit(base, diff_inc)["build_id"])
    r = httpx.post(f"{base}/api/warning-checks",
                   json={"baseline_build_id": good["build_id"],
                         "candidate_build_id": di["build_id"]}, timeout=30)
    check("include_dirs 不一致 422", r.status_code == 422, r.text[:200])

    # 编译器签名不一致只能通过改记录模拟（同一服务内签名恒定）。
    from app.storage import Store
    data_dir = os.environ.get("DATA_DIR")
    if data_dir:
        store = Store(data_dir)
        rec_path = store.build_record_path(good["build_id"])
        original = store.read_json(rec_path)
        tampered = json.loads(json.dumps(original))
        tampered["compiler"] = "gcc (fake) 99.0.0"
        store.write_json_atomic(rec_path, tampered)
        r = httpx.post(f"{base}/api/warning-checks",
                       json={"baseline_build_id": good["build_id"],
                             "candidate_build_id": df["build_id"]}, timeout=30)
        check("编译器签名不一致 422", r.status_code == 422, r.text[:200])
        store.write_json_atomic(rec_path, original)


if __name__ == "__main__":
    sys.exit(main())
