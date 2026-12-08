# 交付说明：俄文修订「送审即发号 + 后台快照预检」异步化

本次在既有「直播间 ICU 中俄文案校稿台」（Flask + 原生 JS + Docker Compose）上，
按需求把修订流程从「提交时同步跑预检、出结论才落卡」改造为
**「语法检查通过即保存并发修订号 → 后台按送审快照跑原有预检 → 结果自动回填卡片」**，
并补齐陈旧标注、退回栅栏、失败标记、重启恢复与慢预检自测。

- 交付目录：`/workspace`（代码、测试、脚本、文档均在该目录）
- 交付日期：2026-12-08
- 启动方式（交付主路径）：`cd /workspace && docker compose up --build` → http://localhost:8000
- 本沙箱无 Docker CLI / socket，未能实跑 compose；已用同版本依赖 + Dockerfile
  同款 gunicorn 命令完成全部实测（见第 4 节与 README 第 7 节）。

---

## 1. 需求逐条对照

| # | 需求（原话要点） | 实现 | 验证 |
| --- | --- | --- | --- |
| 1 | 译员送审俄文修订，**语法检查通过并保存后就给修订号，无需等预检** | `POST /api/revisions` 仅做非空 + `safe_parse` 同步语法校验；通过即 `Store.add_revision` 落库，返回稳定 `id`（`rev_<hex>`，另加顺序号 `seq`，卡片显示「修订号」）；预检改为后台线程 | 慢预检（3s）下实测提交响应 < 2s 返回 `rev_*` 且 `precheck.status=running`；坏语法仍 400 + `parse_errors` 且不产生卡片 |
| 2 | **各标签页的修订箱都能看到这张卡和预检状态** | 卡片与预检信封持久化在 `data/store.json`；`GET /api/state` 带全部修订；前端 4s 轮询并按含预检字段的签名增量重绘；卡片头部新增 `预检中/预检通过/预检有差异/预检失败/预检已取消` 徽标 | e2e「every card carries a precheck envelope」「completed cards expose …」；DOM 冒烟断言徽标与异步结论；慢测用第二个 `/api/state` 客户端确认可见 |
| 3 | **后台按送审时的中俄现用稿、状态映射和人数上限做原有预检，结果自动填回这张卡** | 新增 `app/precheck.py` 的 `PrecheckManager`（单守护线程 + 队列）；提交时 `build_snapshot(current)` 把 zh/ru 全文、`max_count`、`state` 映射、时间戳存入 `rev.precheck_snapshot`；作业调用**原有** `app/gate.py::gate_check`（同一套入账预检规则与结果结构），完成后 `Store.complete_precheck` 回写 `rev.precheck.result`，前端 `precheckBoxHtml` 自动渲染 | 慢测确认 3s 后 done，最小修复结论 `accepted=true`、`fixed_groups=2`，与改造前同步预检口径一致；50 个单测含管理器级用例 |
| 4 | **现用稿或设置变了，注明结论用的是旧稿或旧设置** | `snapshot_staleness()` 逐维比对快照与当前 `current`（zh 文本 / ru 文本 / max_count / 规范化 state_cfg），`/api/state` 与 `/api/revisions/<id>` 实时附加 `precheck_stale={stale,reasons,labels}`；卡片黄色陈旧提示列出「中文源稿 / 俄文现用稿 / 人数上限 / 状态键映射」，并说明正式入账仍按最新现用稿 | 慢测：提交后改上限+自定义映射 → 旧卡 reasons 含 `max_count,state_cfg`；再换俄文稿 → 已完成卡 reasons 含 `ru,max_count,state_cfg`；e2e 覆盖改上限 77777；单测 `StalenessTests` 四维 |
| 5 | **正式入账仍按当时的现用稿核对** | `POST /api/revisions/<id>/accept` 逻辑不变：每次重新 `store.get_current()` 后跑 `gate_check(current.zh, current.ru, rev.ru, current.max_count, current.state)`；送审快照只服务后台预检 | 单测 `test_stale_snapshot_...`：快照后换稿，再入账按新现用稿判定 422；慢测 rid5 在换稿基线（最小修复稿）上恢复后入账，闸门按当时现用稿算出剩 1 组并全绿 |
| 6 | **校对可在预检完成前退回；已退回的卡片舍弃迟到的预检结果** | 待入账卡的「入账 / 退回」按钮不依赖预检状态，始终可用；`decide_revision` 把在途 `running` 标记置 `cancelled`（`discarded_late_result=true`）；`complete_precheck/fail_precheck` 带状态栅栏：仅当 `status=pending` 且 `precheck.status=running` 才写入，否则返回 False 丢弃 | 单测 `test_reject_before_completion...`（0.5s 慢作业）与 HTTP 慢退回用例；慢测 rid4 在 3s 窗口内退回，等过窗口后持久化记录为 `rejected/cancelled`、**无 `result`**、台账无 `revision_precheck_done` |
| 7 | **预检出错就标明失败，修订仍可处理** | 作业任何异常 → `Store.fail_precheck` 写 `status=failed` + 中文错误 + `revision_precheck_failed` 台账；前端红框 + 失败徽标，按钮照旧；accept 走独立实时闸门 | 单测 `fail=True` 管理器用例与 HTTP 故障注入用例；慢测故障服务器（`ICU_PRECHECK_FAIL=1`）：卡 failed 且错误含「故障注入」，随后 accept 200 并写入修复稿 |
| 8 | **服务重启后，打开修订箱还能等到未完的预检结果，原修订号照用** | 卡片 + 快照 + `running` 标记持久化；`create_app` 启动 `PrecheckManager.start()` → `recover_prechecks()` 扫描 `pending + running` 卡，`note_precheck_recovery` 递增 `attempt/recovered` 后重新入队（用持久化快照，不读新现用稿）；前端轮询自然等到 done；旧版无 `precheck` 的记录在 `Store._migrate_locked` 自动从旧 `gate` 迁移为 done | 慢测真实杀进程组（SIGTERM）→ 同 DATA_DIR 重启（延迟改 0）→ rid5 同 ID 恢复 done；落盘 `attempt=2, recovered=true`；5 张历史卡齐全；单测 `test_recovery_re_runs_running_marker_with_same_id` 与旧 store 迁移用例 |
| 9 | **用 Docker Compose 启动校稿页** | `docker-compose.yml`（原有，已增补两个预检演练变量透传）+ 既有 Dockerfile（python:3.11-slim，gunicorn 1 worker/8 threads，`./data` 绑定挂载）；配置经 YAML 解析与插值断言 | 沙箱无 docker；以同款 gunicorn 命令实跑验证全部流程（见第 4 节）；在有 Docker 的机器执行 `docker compose up --build` 即可 |
| 10 | **交付前核对改动，自测慢预检下的送审、换稿、退回和重启，写清功能 / 实测 / 待补** | 新增 `scripts/slow_precheck_check.py`（自管服务器生命周期）并接入 `scripts/selftest.sh`；更新 e2e / DOM 冒烟 / 单元测试；本文件 + README 第 7/8 节记录真实结果与局限 | 全部命令实跑通过，数字见第 4 节 |

---

## 2. 已实现 / 修改的文件

**新增**

- `app/precheck.py`（约 233 行）：`PrecheckManager`（队列 + 守护工作线程、
  重复提交合并、优雅 shutdown）、快照构造、四维陈旧比对、环境开关
  `ICU_PRECHECK_DELAY_MS` / `ICU_PRECHECK_FAIL`、状态常量
  `running/done/failed/cancelled`。
- `tests/test_precheck.py`（258 行，9 个用例）：管理器回填 / 慢退栅栏 /
  失败标记 / 重启恢复同号 / 旧 store 迁移 / 陈旧比对 / HTTP 慢退回 /
  HTTP 故障失败仍可入账。
- `scripts/slow_precheck_check.py`（441 行）：慢预检四场景 + 故障注入的
  端到端编排，自行启动 / 健康等待 / SIGTERM 杀进程组 / 同目录重启 /
  临时 DATA_DIR 与日志保留（`--keep`），标准库实现。
- `DELIVERY.md`：本交付说明。

**修改**

- `app/store.py`：修订记录新增 `seq`、`precheck` 信封、`precheck_snapshot`、
  `gate` 语义改为「入账时闸门结果」；新增 `complete_precheck` /
  `fail_precheck` / `recover_prechecks` / `note_precheck_recovery`；
  `decide_revision` 决策时取消在途预检；`_load` 增加旧数据迁移；
  `add_revision` 改为接收快照并写异步提交台账。
- `app/routes.py`：`POST /api/revisions` 改为「语法校验 → 快照 → 落库 →
  入队 → 立即返回修订号」；`/api/state` 与 `/api/revisions/<id>`
  附加 `precheck_stale` 视图；accept/reject 逻辑保持实时闸门口径。
- `app/__init__.py`：工厂中创建并启动 `PrecheckManager`（`app.config["PRECHECK"]`）。
- `app/seed.py`：`initial_data()` 增加 `rev_seq: 0`。
- `app/static/app.js`：新增预检徽标 / 四类预检盒 / 陈旧提示 / 快照元信息 /
  恢复标注渲染；提交成功文案改为「已送审 + 修订号 + 后台预检中」并清空
  修订框；轮询签名覆盖预检状态与陈旧维度；重绘时保留打开中的退回表单与
  已填原因；`renderParseStatus` 兼容裸 `parse_errors`；本标签页自存现用稿
  不再误弹「其他标签页更新」横幅。
- `app/templates/index.html`：④ 区标题、提交按钮、占位符与流程说明更新为
  异步语义。
- `app/static/styles.css`：新增 `.pc-badge` 变体、旋转 spinner、
  `.precheck-box.running/failed/cancelled`、`.stale-note`、`.pc-meta`、
  预检附例折叠、新台账 kinds 颜色。
- `docker-compose.yml`：透传 `ICU_PRECHECK_DELAY_MS` / `ICU_PRECHECK_FAIL`
  （默认 `0` / `0`），附演练注释。
- `tests/test_workflow.py`：新增 `wait_precheck` 轮询助手；既有 11 个工作流
  用例适配异步回填（提交后先断言 running / 修订号，再等 done 校验预检结论，
  入账断言不变）；新增陈旧快照 + 实时入账用例；tearDown 先停预检线程。
- `scripts/e2e_check.py`：新增 `wait_precheck`；75 项检查覆盖即时发号、
  running 响应、异步结论、快照内容、陈旧标注、换稿后快照、预检台账。
- `scripts/ui_dom_smoke.cjs`：适配异步等待（等 `.gate-box.ok` 与 `pc-ok`
  徽标），新增修订号 / 徽标断言，共 23 项。
- `scripts/selftest.sh`：扩为 4 阶段，接入慢预检脚本。
- `README.md`：流程、API、实现口径、curl 轮询示例、实测记录（本轮 + 基线）、
  待补项全面更新。

**未改动且继续生效**：`app/icu.py`（ICU 子集解析器）、`app/analysis.py`
（比对 / 覆盖 / 试显）、`app/gate.py`（入账闸门与原有预检规则，被后台作业
原样复用）、`app/seed.py` 演示文案、`Dockerfile`、`requirements.txt`。

---

## 3. 关键语义与状态机

```
POST /api/revisions
  └─ safe_parse(ru) 失败 → 400（不建卡、不发号）
  └─ 成功 → Store.add_revision
        rev.status = pending
        rev.precheck = {status: running, attempt:1, started_at, ...}
        rev.precheck_snapshot = {zh, ru, max_count, state, captured_at, ...}
        → manager.submit(id) → 立即 200 {revision.id, precheck.running}

后台 worker（单线程串行）
  delay(可选) → [fail 注入?] → gate_check(快照.zh, 快照.ru, 候选.ru, 快照.max, 快照.state)
        ├─ 成功 → store.complete_precheck：
        │     栅栏：rev.status==pending 且 pc.status==running
        │       是 → pc=done + result + finished_at + 台账 revision_precheck_done
        │       否 → 丢弃（卡片已 accept/reject），返回 False
        └─ 异常 → store.fail_precheck（同样栅栏）→ pc=failed + error + 台账

校对动作（任何时候可用）
  reject（原因必填）/ accept（实时 gate_check 当前现用稿）
        → store.decide_revision：
              rev.status = rejected/accepted
              若 pc==running → pc=cancelled + discarded_late_result
              （在途作业结束时被栅栏丢弃）

进程启动
  Store 加载 + 旧数据迁移 → PrecheckManager.start
        → recover_prechecks(): status=pending 且 pc=running 的 id
        → note_precheck_recovery(): attempt+=1, recovered=true
        → 重新入队（快照在库，与当前稿无关）
```

陈旧判定是**读取时实时计算**的（不依赖作业完成时刻），所以预检 done 之后
才换稿，卡片下一次轮询也会立刻出现旧稿 / 旧设置提示。

并发模型与部署约束：gunicorn 固定 `--workers 1 --threads 8`（实测
`--threads>1` 时 gunicorn 自动选用 `gthread`）；JSON 存储由进程内 RLock +
原子 replace 保护；预检线程与请求线程同进程，单 worker 下没有跨进程竞争。

---

## 4. 实测结果（均在 /workspace 或 /tmp 实际执行）

环境：Python 3.11.2（系统解释器无 pip/venv，经 get-pip 引导后把
Flask 3.0.3、gunicorn 23.0.0、PyYAML、jsdom 运行依赖装入 `/tmp/icu-pydeps`
与 `/tmp/jsdom-smoke`，版本与 `requirements.txt` 一致）、Node v22.23.4；
无 docker / compose / socket。

| 命令 | 结果 |
| --- | --- |
| `PYTHONPATH=/tmp/icu-pydeps python3 -m unittest discover -s tests` | **Ran 50 tests … OK**（基线 41 + 新增 9） |
| `PYTHONPATH=/tmp/icu-pydeps bash scripts/selftest.sh 8013` | 四阶段全过、退出 0：50 单测 OK；gunicorn 健康；**e2e 75 checks / 0 failures**；**slow 36 checks / 0 failures** |
| `python scripts/e2e_check.py http://127.0.0.1:8014`（最终代码、实跑 gunicorn） | **75 checks, 0 failures — ALL E2E CHECKS PASSED** |
| `node scripts/ui_dom_smoke.cjs http://127.0.0.1:8014`（jsdom@24 真实模板 + app.js） | **23 checks, 0 failures，无未捕获页面错误 — ALL DOM SMOKE CHECKS PASSED** |
| `python scripts/slow_precheck_check.py --keep`（最终代码） | **36 checks, 0 failures — ALL SLOW PRECHECK CHECKS PASSED** |
| PyYAML 解析 `docker-compose.yml` + 插值断言 | YAML 合法；端口 / 挂载 / 环境变量 / `${ICU_PRECHECK_DELAY_MS:-0}` 等断言通过 |
| `node --check app/static/app.js`、`python3 -m py_compile app/*.py scripts/*.py` | 全部通过 |

慢预检脚本 36 项检查覆盖的关键断言（全部 PASS）：

- 送审：HTTP 200 且立即返回 `rev_...`；提交耗时 < 2s（慢窗口 3s）；
  响应内 `precheck.status=running`；约 3s 后轮询到 `done`，
  `result.accepted=true`、`fixed_groups` 为 2 个 D1 组；快照
  `max_count=100000`、`state=null`；另一客户端经 `/api/state` 可见卡与状态。
- 换稿：rid2 在途时 `PUT /api/current` 改为上限 50000 + 自定义 zh/ru 映射；
  rid2 完成后 `precheck_stale.reasons` 含 `max_count` 与 `state_cfg`、
  labels 含「人数上限」「状态键映射」，且其快照仍是旧上限 / 自动映射；
  再把俄文现用稿换成最小修复稿后，rid1（早已 done）的陈旧 reasons 含
  `ru,max_count,state_cfg`；换稿后提交的 rid3 快照 `max_count=50000`、
  `state=explicit_cfg`、`ru=minimal`。
- 退回：rid4 在 3s 慢窗口内 `POST /reject`（原因必填）→ 200 且响应
  `precheck=cancelled`；等待 4.5s 后详情仍 `rejected/cancelled` 且
  **无 `result` 键**；台账中没有该 rid 的 `revision_precheck_done`；
  原因持久化。
- 重启：rid5（候选=完整修复）提交 1.2s 后确认仍 running，随后
  `killpg(SIGTERM)` 停止 gunicorn（日志可见 `Handling signal: term` /
  `Worker exiting` / `Shutting down: Master`）；以同一端口、同一
  `DATA_DIR`、`ICU_PRECHECK_DELAY_MS=0` 重启（日志新增第二个启动代次，
  append 模式保留两代记录）；轮询 rid5 → done，`id` 不变、`status=pending`，
  结果按持久化快照（换稿后的最小修复基线）判定 full 可入账、修复剩余
  hostName 组；`/api/state` 中 rid1..rid5 齐全，rid4 保持 rejected/
  cancelled；对 rid5 调 accept → 200 且入账报告 0 差异组。
- 失败注入：独立故障实例（`ICU_PRECHECK_FAIL=1`）提交最小修复 →
  `precheck=failed`、错误含「故障注入」、卡仍 pending；随后 accept →
  200，现用稿写入含 `{replayUrl}` 的修复稿；台账有
  `revision_precheck_failed`。

落盘证据（慢测保留目录 `/tmp/icu-slow-precheck-crjzb1a9/slow-data/store.json`）：

```
rev_seq: 5 | revisions: 5
rev_7a7282edaf seq=1 pending  pc=done      attempt=1 recovered=None    has_result=True  snap_max=100000  accepted=True fixed=[BASE-G01, BASE-G02]
rev_68cb0accb9 seq=2 pending  pc=done      attempt=1 recovered=None    has_result=True  snap_max=100000  accepted=True fixed=[BASE-G01, BASE-G02]
rev_8d5a7ed6a9 seq=3 pending  pc=done      attempt=1 recovered=None    has_result=True  snap_max=50000  accepted=False fixed=[]
rev_742f483cb2 seq=4 rejected pc=cancelled attempt=1 recovered=None  has_result=False snap_max=50000
rev_3d6542da46 seq=5 accepted pc=done     attempt=2 recovered=True   has_result=True  snap_max=50000  accepted=True fixed=[BASE-G01]
ledger kinds: seed=1 revision_submitted=5 revision_precheck_done=4
              current_saved=2 revision_rejected=1 accepted_into_current=1 revision_accepted=1
```

（rid3 的候选与换稿后的现用稿相同，预检正确判为不可入账；rid5 入账后状态
accepted，其 done 预检为重启恢复的那次。）

DOM 冒烟新增断言在真实页面中验证：提交后卡片含「修订号」标签与 `rev_` ID、
出现 `.pc-badge`；轮询重绘后出现 `.gate-box.ok` 与 `.pc-badge.pc-ok`，
文案含「预检结论：可入账」；随后卡片入账、③号报告刷新为 1 个剩余组、
俄文编辑器同步；第二张卡的退回表单与原因流程正常；全程无页面脚本错误。

---

## 5. Docker Compose 启动与本次沙箱限制

在装有 Docker 的机器上（交付主路径）：

```bash
cd /workspace
docker compose up --build        # 首次构建 python:3.11-slim + requirements
# 浏览器打开 http://localhost:8000
docker compose logs -f           # 看 gunicorn / 预检日志
docker compose restart           # 可人工验证重启恢复（data/ 绑定挂载）
docker compose down
```

慢预检人工演练：

```bash
ICU_PRECHECK_DELAY_MS=3000 docker compose up --build
# 提交修订后可看到约 3 秒「预检中」；期间换稿 / 退回 / docker compose restart 均可观察
```

沙箱内已做的等价验证：

- `docker-compose.yml` 通过 PyYAML 解析，服务 / 镜像 / 端口 / 挂载 /
  healthcheck / 环境变量断言通过；两个新变量使用
  `${ICU_PRECHECK_DELAY_MS:-0}` 形式，未设置时默认普通速度。
- 用与 `Dockerfile` CMD 完全相同的命令
  `python -m gunicorn --bind 127.0.0.1:PORT --workers 1 --threads 8
  --timeout 60 app.wsgi:app` 在 Python 3.11.2 + Flask 3.0.3 +
  gunicorn 23.0.0 下实跑，健康检查 200，全部 HTTP / DOM / 重启场景通过。
- `./data` 绑定挂载与原子写 `store.json` 的持久化 / 恢复语义由慢测脚本
  的真实杀进程 + 同目录重启覆盖。

**未能执行**：本沙箱没有 `docker` / `docker compose` 二进制与
`/var/run/docker.sock`（也无 root 安装），因此没有真正 `docker compose
build/up`；镜像构建本身沿用基线已验证的标准 Dockerfile（仅 `COPY app`
与依赖安装，本轮未改 Dockerfile / requirements）。

---

## 6. 待补事项 / 建议

1. **在带 Docker 的环境做一次 `docker compose up --build` 最终冒烟**
   （含浏览器人工走一遍慢预检 UI；jsdom 不能替代真实 Chromium 视觉回归）。
2. 异步预检目前是**单进程单队列**，与「gunicorn 1 worker」部署约束绑定；
   若改多 worker / 多副本，需要把预检任务与 `running` 状态迁到
   SQLite/PostgreSQL 或独立 worker，避免多进程重复恢复与 JSON 文件竞争。
3. 送审后现用稿变化时，当前按需求只做**陈旧标注**，不自动重算预检；
   若产品希望「换稿后未决卡自动按新稿重跑」，可在 `PUT /api/current`
   成功后对未决卡重新排队（注意保留首次快照结论供审计）。
4. `ICU_PRECHECK_DELAY_MS` / `ICU_PRECHECK_FAIL` 是自测 / 演练钩子，
   生产部署不要设置 `ICU_PRECHECK_FAIL=1`；可考虑改为仅在
   `FLASK_DEBUG` 下生效或加测试专用端点。
5. 延续基线局限：无登录 / 权限 / CSRF / 审计签名；ICU 为任务所需子集；
   占位符示例值为启发式；建议生产化时加认证、数据库与差异高亮。
6. 本次自测在 `/tmp` 下生成了若干 `icu-slow-precheck-*` 保留目录与
   `/tmp/icu-*-data`、`/tmp/icu-pydeps`、`/tmp/jsdom-smoke`
   （均在 /workspace 之外，不影响交付仓库）；交付仓库内的
   `data/store.json` 与 `__pycache__` 已在交付前清理，Compose 首次
   启动会以内置干净种子初始化。

---

## 7. 交付前核对清单

- [x] 50 个单元测试全部通过（含 9 个新增异步预检测试）
- [x] `scripts/selftest.sh` 四阶段一键全过（单测 + e2e 75 + 慢测 36）
- [x] 最终代码上重跑 e2e（75/0）与 jsdom DOM 冒烟（23/0）
- [x] 慢预检下实测：送审即时发号、换稿陈旧标注、预检前退回舍弃迟到结果、
      杀进程重启同号恢复、预检失败仍可处理（36/0）
- [x] Python / JS 语法检查通过；无遗留对同步 `rev.gate` 提交结论的引用
- [x] `docker-compose.yml` YAML 与变量插值校验通过；Dockerfile 未改、
      依赖版本固定且已实装实跑
- [x] README 与本说明写清功能、实测数字与待补事项
- [x] 清理仓库内自测数据与 `__pycache__`（`data/.gitkeep` 保留）
- [ ] （需在有 Docker 的机器）`docker compose up --build` 人工最终冒烟
