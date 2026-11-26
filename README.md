# CI 增量编译 API

接收小型 C 工程的整份源码，由 GCC 按样例的目录顺序解析 `#include`，
以**编译单元 + 内容哈希**做对象级增量编译，并提供**合并前 GCC 警告核查**
接口的 FastAPI 服务。

## 能力一览

- 整份源码经 HTTP 提交，每次构建在独立目录中落一份**不可变快照**；
- 按 GCC 语义解析头文件：`"x.h"` 先查当前文件目录，再按 `include_dirs`
  （即 `-I`）顺序查；`<x.h>` 只走 `-I`，工程内未命中视为系统头；
- 源文件或其**直接/间接**引用的任一工程内头文件内容变化 → 该单元重编，
  其他单元的对象文件照常复用；
- **同名头抢先**：新增更靠前目录中的同名头，即使旧头与源码都没改，解析到的
  头路径变化也会改变缓存键并触发重编；撤掉抢先头后重新命中原缓存；
- 并发构建各用各提交时的快照；同一缓存键全局互斥，N 个相同并发构建只有一个
  真正调用 GCC，其余复用；
- 编译/链接失败**不写缓存槽**，原有缓存继续可用，重试好源码仍全部复用；
- 成功后可下载可执行文件，并能在构建记录里查看每个源文件 `compiled` /
  `reused`（以及头文件 `recompiled` / `reused`）。

## 合并前 GCC 警告核查（`POST /api/warning-checks`）

传入**基准**与**候选**两个构建号，比较两次**成功** C 构建的 GCC 警告，
作为合并门禁：

- **可比性前置校验**：两次构建的 GCC 签名（`gcc --version`）、`cflags` 与
  `include_dirs` 必须完全一致，否则 422；非成功构建或未知构建号同样拒绝；
- **记录优先、按需补编**：警告以编译单元为单位存于
  `builds/<id>/warnings/<unit>.json`。已有且与缓存键/编译器匹配的记录直接
  复用；只对缺记录的单元**补编**——即使该单元已命中对象缓存，也按**原构建
  的源码快照与原参数**重新执行一次 `gcc -c`；
- **补编隔离**：补编不读不写 `objects/` 对象缓存槽，只写警告记录与
  `builds/<id>/warn-tmp/` 下的临时对象，核查结束临时目录整体清理；
- **并发语义**：补编锁粒度为 `(构建号, 编译单元)`。并发核查遇到同一构建的
  同一单元正在补编时共用这一次结果（双检 + 键级锁），不同单元在线程池中
  同时补编；
- **无法判定可重试**：需要补编时若原 GCC 不可用（`compiler_path` 不在
  PATH）或补编失败/超时，核查结论为 `undetermined` 并给出原因，**不落任何
  残缺记录**，恢复后原样重试即可；
- **分组与判定**：工程内警告按
  「编译单元 + 文件相对路径 + 警告选项 + 归一化消息」分组。归一化把行号等
  数字替换为 `#`、把引号内标识符替换为 `?`，因此**行号变化与变量改名都不
  产生新分组**（如两条 `unused variable` 同属一组）。报告逐组列出基准/候选
  次数、**增加次数**与该组在候选中的全部位置（文件/行/列）；
- **通过条件**：两侧记录齐全（无 `undetermined` 单元）且**无任何新增组**
  （候选计数 > 基准计数，含新增编译单元带来的 `0→1`）才 `passed`，否则
  `failed`；删除单元导致的 `1→0` 不计为新增。

正常构建在真正调用 GCC（而非命中缓存）时会同步落一份警告记录，因此常见
路径下首次核查即可零补编；命中对象缓存的构建没有警告记录，首次核查时按需
补编补齐。

### 警告记录与核查数据布局

```
data/
  builds/<build_id>/
    src/                  # 不可变源码快照（补编的唯一输入）
    work/                 # 正常构建的对象
    warn-tmp/             # 补编临时对象，核查结束即整体删除
    warnings/<unit>.json  # 逐单元警告记录（原子写）
    record.json
  objects/<cache_key>/    # 对象缓存（补编全程不触碰）
  checks/<check_id>.json  # 每次核查的完整结论
```

### 核查响应示例（节选）

```json
{
  "check_id": "9df4…",
  "status": "failed",
  "passed": false,
  "reason": "1 warning group(s) increased vs baseline build 1b08…",
  "units": [{"unit": "proj/main.c", "status": "ok",
             "baseline": {"record_state": "reused", "warning_count": 1},
             "candidate": {"record_state": "recompiled", "warning_count": 2}}],
  "new_warning_groups": [{
    "unit": "proj/main.c", "file": "proj/main.c",
    "option": "-Wunused-variable", "message_key": "unused variable ?",
    "baseline_count": 1, "candidate_count": 2, "increase": 1,
    "candidate_locations": [
      {"file": "proj/main.c", "line": 3, "column": 20},
      {"file": "proj/main.c", "line": 3, "column": 38}
    ]
  }]
}
```

## 目录结构

```
app/
  main.py       FastAPI 路由（提交/查询/下载/缓存/样例/警告核查）
  models.py     Pydantic 模型（/docs 示例）
  builder.py    增量构建核心：快照、缓存键、键级互斥、GCC 调用、链接、警告落盘
  scanner.py    #include 扫描与 GCC 目录顺序解析（含注释/字符串剥离）
  warnings.py   警告解析/归一化/分组、按需补编、并发核查门禁
  storage.py    磁盘布局、路径安全校验、原子写、键级锁
  sample.py     内置样例工程
tests/
  selftest.py          7 个场景、37 项断言的增量构建端到端自测
  warning_selftest.py  5 个场景、66 项断言的警告核查端到端自测
Dockerfile      gcc:14 + python3 + uvicorn
docker-compose.yml
```

数据布局（`DATA_DIR`，容器内为命名卷 `/data`）：

```
data/
  builds/<build_id>/{src,work,warn-tmp,warnings,program,record.json}
  objects/<cache_key>/{object.o,meta.json}
  checks/<check_id>.json
```

## 缓存键设计

每个编译单元的缓存键是对以下内容的 SHA-256：

| 组成 | 作用 |
| --- | --- |
| 编译器签名（`gcc --version`） | 编译器变化全部失效 |
| 源文件工程路径与内容哈希 | 源文件改动重编 |
| 解析后的头文件闭包 `[(工程路径, 内容哈希)]` | 直接/间接头改动重编；同名头抢先改路径也重编 |
| `include_dirs` 顺序、`cflags` | 搜索顺序与编译参数变化重编 |
| 缓存格式版本号 | 算法升级隔离旧缓存 |

命中时把缓存对象硬链接（失败则拷贝）到构建私有 `work/` 目录再链接，
构建之间互不写对方目录。缓存发布用临时文件 + `os.replace` 原子替换，
失败路径完全不触碰缓存槽。

## API

| 方法/路径 | 说明 |
| --- | --- |
| `POST /api/builds` | 提交构建，202 返回带 `build_id` 的 running 记录 |
| `GET /api/builds/{id}` | 查询状态与逐文件 `compiled`/`reused` 明细 |
| `GET /api/builds/{id}/download` | 下载成功构建的可执行文件（失败返回 409） |
| `GET /api/builds` | 构建列表 |
| `GET /api/cache` | 当前对象缓存条目 |
| `POST /api/warning-checks` | 合并前警告核查（基准/候选构建号），同步返回结论 |
| `GET /api/warning-checks/{id}` | 按 `check_id` 回查一次核查结论 |
| `GET /api/warning-checks` | 核查记录列表 |
| `GET /api/warning-checks/stats` | 进程内补编/复用计数（验证旧缓存补编行为） |
| `GET /api/sample` | 可直接 POST 的样例工程 |
| `GET /docs` | Swagger UI，可直接试编样例与试跑核查 |
| `GET /health` | 健康检查（含编译器签名） |

警告核查请求体：

```json
{"baseline_build_id": "<build_id>", "candidate_build_id": "<build_id>"}
```

请求体示例：

```json
{
  "files": [
    {"path": "include/util.h", "content": "..."},
    {"path": "src/util.c", "content": "..."},
    {"path": "src/main.c", "content": "..."}
  ],
  "include_dirs": ["include"],
  "cflags": ["-Wall", "-Wextra", "-O2"],
  "program_name": "demo"
}
```

路径必须是工程内相对路径；绝对路径、`..` 越界、重复文件在提交时直接 422。

## 用 Docker Compose 启动

```bash
docker compose up --build
# 打开 http://localhost:8000/docs
# 1) GET /api/sample 复制响应；2) POST /api/builds 粘贴执行；
# 3) 用返回的 build_id 调 GET /api/builds/{id} 与 .../download
# 4) 再提交一次构建，用两个 build_id 在 POST /api/warning-checks 试跑核查
```

缓存与警告/核查记录持久化在 compose 命名卷 `ci-cache` 中，
`docker compose down` 后仍保留；`docker compose down -v` 清空。

## 本地（无 Docker）运行与自测

```bash
python3 -m uvicorn app.main:app --host 127.0.0.1 --port 8000
python3 tests/selftest.py --spawn           # 增量构建：37 项断言
python3 tests/warning_selftest.py --spawn   # 警告核查：66 项断言
# 或对已运行的服务：
python3 tests/selftest.py --base-url http://127.0.0.1:8000
```

## 实测结果

环境：Debian 12 / GCC 12.2.0 / Python 3.11 / FastAPI 0.165 / uvicorn 0.54。

`python3 tests/selftest.py --spawn` 全量结果 **37 passed, 0 failed**，覆盖：

1. **样例首编/下载/复用**：首编两个单元均 `compiled`，产物运行输出
   `result=42`；原样重提全部 `reused` 且缓存键不变；
2. **部分重编**：只改 `main.c`，`main.c` 重编、`util.c` 复用，链接产物反映
   新源码（`v2=2`）；
3. **间接头变更**：`app.c → a.h → b.h`，只改 `b.h` 即触发 `app.c` 重编、
   缓存键变化，输出由 `2` 变 `41`；
4. **同名头抢先**：`-I inc_first inc_a inc_b` 下新增 `inc_first/greet.h`，
   旧头未改仍重编且解析路径变为新头，输出 `A → FIRST`；恢复目录后重新复用
   最初缓存键的对象，输出回到 `A`；
5. **失败缓存存活**：提交语法错误的源码 → 构建 failed、带 GCC stderr、无下载
   链接，`/api/cache` 槽位零变化；回退好源码后全部 `reused`；
6. **并发去重**：8 个相同构建并发提交，仅 2 个对象真正 `compiled`、其余 14 个
   `reused`，8 个产物均可运行；
7. **快照隔离**：5 份不同源码并发构建，产物与各自提交一一对应、互不串。

`python3 tests/warning_selftest.py --spawn` 全量结果 **66 passed, 0 failed**，
覆盖：

8. **记录齐全零补编**：首编自带警告记录的一侧 4 单元全部 `reused`、零补编；
   全复用缓存（无记录）的一侧即使对象命中缓存仍补编 4 单元；二次核查 8 个
   单元侧全部 `reused`、零补编；
9. **旧缓存补编与同组 +1**：手工删除两构建全部警告记录（保留 `objects/` 与
   快照）后，8 个单元侧全部 `recompiled` 且对象缓存槽位零变化、临时目录整体
   清理；`util.c` 警告仅行号迁移时归一化为同组、次数不变；候选在 `main.c`
   增加一条同类型 `-Wunused-variable` 时报告 `baseline=1 → candidate=2`、
   `increase=1` 并列出候选两个位置，核查 `failed`；重试零补编且结论一致；
10. **并发共用与并行**：4 个并发核查请求下，8 个缺记录单元侧只补编 8 次
    （而非 8×4=32），证明同构建同单元共用结果；另以插桩测得补编峰值并发为
    4、10 个单元侧总耗时低于串行下界，证明不同单元同时补编；
11. **无法判定与重试**：破坏快照源文件使补编失败 → `undetermined`、原因指向
    具体单元、不写残缺记录；独立环境把 `compiler_path` 指向不存在的二进制 →
    `undetermined` 且原因含 `compiler unavailable`；恢复后原样重试 `passed`；
12. **请求校验**：未知构建号、非成功构建、`cflags`/`include_dirs`/编译器签名
    不一致均返回 422。

另经独立脚本验证：候选**新增编译单元**自带警告时按 `0→1` 计入新增组并
`failed`；基准单元被删除导致的 `1→0` 不计为新增。`/docs` 与 `/openapi.json`
在本地 uvicorn 上返回 200，新增 5 个 Schema 与 4 条路由均可见。

边界行为手工验证：路径穿越/绝对路径/重复文件/非法 include 目录均在提交时
返回 422；未知构建 404；失败构建下载 409；空 `include_dirs` 下引号 include
按当前目录语义正常编译。

> 注：本开发环境未安装 Docker 守护进程，`Dockerfile` 与
> `docker-compose.yml` 已通过 YAML/指令核对，未在本机实际构建镜像；
> 应用本身以本地 uvicorn + 系统 GCC 完成了上述全部实测（依赖安装在独立
> venv，未改动系统 Python）。

## 余项与已知限制

- 扫描器不做宏展开，`#include` 由宏拼接产生的情况不支持（条件分支保守全扫）；
- 源码以 UTF-8 文本接收，未支持二进制文件/预编译头；
- 对象缓存无 TTL 与容量淘汰，长期运行需外部清理任务（`data/objects` 可安全
  整目录删除，下次构建自动重建；`data/builds/<id>/warnings` 与 `data/checks`
  亦可独立清理，核查会按需补编重建）；
- 单元内并发受 `BUILD_WORKERS` 限制；构建/核查记录为 JSON 文件，未做数据库化
  与分页；`/api/warning-checks/stats` 为进程内计数，多进程/多副本部署时不汇总；
- 警告解析针对 GCC 英文诊断（补编固定 `LC_ALL=C`），未适配 clang/其他语言
  诊断格式；`-fdiagnostics-parseable-fixits` 等非常规格式未专门处理；
- 警告分组按「单元/文件/选项/归一化消息」聚合，消息中数字与引号标识符被
  归一化，极端情况下两条语义不同但归一化后相同的消息会同组（原始消息仍完整
  保留在记录中可人工复核）；
- 未做鉴权与配额，定位为受信网络内的内部 CI 组件；
- 链接固定使用驱动编译器（`gcc *.o -o program`），暂不支持自定义链接参数/
  静态库归档。
