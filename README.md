# 直播间 ICU 中俄文案校稿台（Flask + Docker Compose）

一个面向译员 / 校对的 Flask 演示网页：录入当前**中文源稿**与**俄文现用稿**两份
ICU MessageFormat 文案，在**直播（live）/ 回放（replay）**两种状态、人数
**0 ～ 所填上限（最高 100,000,000 / 一亿）**的范围内，逐分支比对两栏最终填入正文的
变量名，定位“俄文在特定人数下漏掉回放链接”一类缺陷；支持跨标签页提交俄文修订、
**送审语法通过即发修订号、后台按送审快照异步预检并回填卡片**、旧稿 / 旧设置陈旧标注、
预检未完成可退回且迟到结果丢弃、重启后恢复未完预检（修订号不变）、服务端入账闸门与
退回附例、现用稿随时试显，并可用 Docker Compose 一键启动。

---

## 1. 快速开始（Docker Compose，交付主路径）

```bash
cd /workspace
docker compose up --build
# 浏览器打开 http://localhost:8000
```

- 容器内 gunicorn 监听 `0.0.0.0:8000`，宿主机映射 `8000:8000`。
- `./data` 绑定挂载到 `/app/data`：现用稿、修订箱、台账写入 `data/store.json`，
  重启 / 重建容器不丢；首次启动若该文件不存在会自动写入内置演示稿。
- 内置健康检查：`GET /api/health`（compose healthcheck）。
- 想回到初始演示场景：页面右下角「重置演示数据」，或
  `curl -X POST http://localhost:8000/api/reset`；也可删除 `data/store.json` 后重启。
- 停止：`docker compose down`。

> 本仓库的构建 / 自测沙箱内没有 Docker CLI 与 docker socket，因此 **未在该沙箱内实际
> 执行 `docker compose build`**；但镜像所用的 Python 3.11 依赖（Flask 3.0.3、
> gunicorn 23.0.0、PyYAML 仅用于校验 compose）已在同版本 Python 3.11.2 环境中真实
> 安装，并以与 Dockerfile 完全相同的 `gunicorn --workers 1 --threads 8 app.wsgi:app`
> 实跑全部接口、页面 DOM 流程，以及慢预检下的送审 / 换稿 / 退回 / 杀进程重启恢复
> （见第 7 节实测与 `DELIVERY.md`）。

## 2. 本地开发 / 自测（不用 Docker）

```bash
python3 -m venv .venv && .venv/bin/pip install -r requirements.txt
.venv/bin/gunicorn --bind 127.0.0.1:8000 --workers 1 --threads 8 app.wsgi:app
# 或： .venv/bin/python -m flask --app app.wsgi run --port 8000
```

一键自测（单元测试 + 启动服务 + HTTP 端到端）：

```bash
bash scripts/selftest.sh 8000
```

单独运行：

```bash
.venv/bin/python -m unittest discover -s tests -v     # 50 个用例（含异步预检 9 个）
.venv/bin/python scripts/e2e_check.py http://127.0.0.1:8000   # 75 项 HTTP 检查
.venv/bin/python scripts/slow_precheck_check.py --keep        # 慢预检：送审/换稿/退回/重启/失败注入（自管 gunicorn 子进程，36 项）
node scripts/ui_dom_smoke.cjs http://127.0.0.1:8000     # 可选：jsdom 驱动真实页面（23 项）
```

慢预检自测脚本会自行在临时 `DATA_DIR` 上启动 / 杀死 / 重启真实 gunicorn
（与 Docker 镜像同一条启动命令），用 `ICU_PRECHECK_DELAY_MS=3000` 制造
3 秒后台预检窗口，并另起一个 `ICU_PRECHECK_FAIL=1` 的实例验证失败标记。
也可以手工给 Compose 注入演练开关：

```bash
ICU_PRECHECK_DELAY_MS=4000 docker compose up --build   # 所有后台预检变慢，便于观察「预检中」
ICU_PRECHECK_FAIL=1 docker compose up --build          # 预检一律失败，卡片标红但仍可处理
```

`ui_dom_smoke.cjs` 需要 jsdom（开发期依赖，不进 Docker 镜像）：

```bash
mkdir -p /tmp/jsdom-smoke && cd /tmp/jsdom-smoke && npm i jsdom@24
node /workspace/scripts/ui_dom_smoke.cjs
```

## 3. 页面使用流程

1. **① 录入文案**：左上 / 右上两个等宽编辑器分别是中文现用稿与俄文现用稿；填写
   “人数上限”（≤ 1 亿）。「仅校检编辑器内容」对未保存内容出报告；
   「保存为现用稿并校检」通过 `PUT /api/current` 落库。
   「状态键映射」默认自动识别 `{scene, select, live{…} replay{…}}` 中的
   live/replay 键（也兼容 `直播/回放/playback/…` 等别名与自定义键、每栏复数规则
   zh/ru/en）。
2. **② 同状态同人数试显**：顶部切换直播 / 回放，输入任意人数（含快捷筹码 0/1/2/21/
   100/10000/上限），两栏用同一 `(state, n)` 渲染，占位符替换为示例值，并显示命中
   分支路径与变量名。该面板始终取**服务器现用稿**。
3. **③ 分支比对结果**：摘要卡（覆盖场景 / 合格 / 差异场景 / 差异组 / 缺参组·多参组）；
   每个差异组一张卡：状态、差异类型（缺参 / 多参 / 混合）、中俄各自命中的分支路径与
   原始 ICU 正文、变量名 chips、缺 / 多变量清单、该分支在 `0..上限` 内的命中人数说明
   （俄语 one/few/many 余数规则计数与示例），以及一个**可编辑人数的「🔍 点开试显」
   输入**，展开后在组内并排渲染两栏。可用「仅缺参 / 仅多参」筛选。
4. **④ 修订箱（送审 → 立即发修订号 → 后台预检回填）**：译员在下方表单粘贴完整俄文修订（每个浏览器标签页有独立
   `sessionStorage` 标签页 ID，提交携带 `tab_id` 与署名）。提交请求**只做同步 ICU 语法检查**：语法通过且卡片保存后
   立即返回并展示**修订号**（`rev_xxxxxxxxxx`，另带顺序号 `R-0001`…；服务重启后原号照用），卡片头部出现
   「预检中」徽标与旋转指示。后台单工作线程按**送审瞬间持久化的快照**——中俄现用稿全文、状态键映射、人数上限——
   跑原有 `gate_check` 预检，完成后把结论（可入账 / 可能被退回、修复组、原因、附例）自动填回同一张卡，徽标变为
   「预检通过 / 预检有差异」；预检抛错则徽标与红框标明失败原因，**修订仍可入账或退回**。列表每 4 秒轮询
   `/api/state` 并按预检签名增量重绘，**不同标签页 / 会话的提交与预检状态自动同步**；若现用稿或设置在送审后
   被改动，卡片顶部出现黄色提示，逐维度注明「中文源稿 / 俄文现用稿 / 人数上限 / 状态键映射」已变，结论用的是
   **旧稿 / 旧设置**快照（`precheck_stale` 由服务端按快照与当前现用稿实时比对）。若现用稿被其他标签页更新，
   页面顶部另有横幅，可一键载入。
5. **入账 / 退回（含预检未完成先退回）**：待入账卡片始终提供「✓ 入账」与「退回并填写原因」，**不必等预检完成**。
   手动退回必须填写原因；退回 / 入账一旦发生，仍在 `running` 的预检标记立即置为 `cancelled`，在途作业完成时经
   状态栅栏判定卡片已决，**迟到的预检结果直接舍弃**（不写回、不记完成台账）。入账由服务端按第 5 节闸门**重新读取
   入账当时的最新现用稿**校验（与送审快照无关）；不通过时接口返回 `422 GATE_REJECTED`，修订自动置为「已退回」，
   卡片展示中文原因与附例（状态、人数、分支、现用稿 / 修订稿正文对照）。任何退回都不改动现用稿，②号试显继续可用。
6. **⑤ 入账台账**：所有种子、保存、提交、预检完成 / 失败、入账、退回动作追加到 `ledger`（含
   `revision_precheck_done` / `revision_precheck_failed`），可展开查看；被舍弃的迟到预检不产生台账。
7. **重启恢复**：修订卡与预检快照都在 `data/store.json`。进程启动时 `PrecheckManager` 扫描所有
   `status=pending` 且 `precheck.status=running` 的卡片（进程可能在慢预检 / 被杀时留下该标记），用持久化快照
   重新入队执行，`attempt` 递增并在卡片标注「服务重启后恢复执行」；已退回 / 已入账的卡不会被重跑。容器
   `docker compose restart` / 重建（绑定挂载 `./data`）后，打开修订箱轮询即可等到恢复的预检结果，修订号不变。

## 4. 内置演示数据与“原错”场景

`app/seed.py` 内置的中俄稿是一个完整可复现的故事：外层 `{scene, select, live{…}
replay{…}}`，内层 `{viewerCount, plural, …}`。

- **缺陷 D1（缺参，题眼）**：俄文 `replay` 的 `one` 分支
  `one {Запись эфира уже посмотрел # зритель.}` 漏掉了 `{replayUrl}`。
  俄语整数 `one` 在 `n ≡ 1 (mod 10)` 且 `n % 100 ≠ 11` 时命中（1、21、31、…，
  10 万上限内约 9000 人）；而中文在 `=1` 与 `other` 分支都带 `{replayUrl}`。
  校检因此列出两个分支对组（n=1 对中文 `=1`；n=21 等对中文 `other`），差异均为
  俄文缺 `replayUrl`。
- **缺陷 D2（多参）**：俄文 `live` 的 `other` 分支多了中文源稿没有的 `{hostName}`，
  影响直播 n≥1 的回落分支（整组标为“多参 hostName”）。

**最小外科式修复**（只改 D1 的 one 分支，自测与 README 的 curl 流程使用）：

```icu
one {Запись эфира уже посмотрел # зритель. Ссылка на запись: {replayUrl}}
```

**完整修复**还需把直播 other 中的 `Ведёт эфир {hostName}. ` 删除
（见 `app/seed.py` 的 `SEED_RU_MINIMAL_FIX` / `SEED_RU_FIXED`）。

## 5. 核心实现与规则口径

- **手写 ICU 子集解析器**（`app/icu.py`，约 380 行，无第三方 ICU 依赖）：递归下降，
  支持 `{name}` 普通占位符；`{name, select, key {body} …}` 与嵌套；
  `{name, plural, =n {…} one/few/many/zero/other {…}}`（`selectordinal` 按整数
  plural 处理）；分支间逗号可有可无（兼容 ICU 官方无逗号写法与带逗号写法）；
  `'…'` 引号与 `''` 转义（引号内 `{}`、逗号为字面量）；plural 分支内的 `#`
  在 AST 中归一为绑定该 plural 变量的 `Hash` 节点；`{x, number}` 等简单样式按
  普通占位符保留变量名；语法错误返回中文错误与位置。
- **比对口径**（`app/analysis.py`）：两栏使用**同一 `(state, n)` 上下文**分别解析；
  只比较最终命中树中出现的变量名集合——普通占位符取其名，`#` 计为所在 plural 的
  人数变量（因此中文写 `{viewerCount}`、俄文写 `#` 视为同一参数）。不比较译文措辞、
  不比较占位符的示例值。
- **人数域覆盖（不靠遍历一亿次）**：plural 选择只取决于显式 `=n` 与复数类别。
  见证点集合 = 两稿全部 `=n`（落在 `[0,max]` 内）+ 各 keyword 分支在
  `0..min(max,299)` 周期扫描中取得的真实见证（俄语类别模 100 周期）+
  `0 / max / max-1` 与一组大数量锚点；嵌套 select 的选项做小笛卡尔积（上限 16 组，
  超出给覆盖提示）。每个可达分支至少被一个场景命中；组内聚合同签名 / 同差异的场景，
  并给出该分支在整个区间内的命中总数与示例。**试显接口接受 `0..1e8` 的任意 n**，
  直接渲染，不受见证点限制。另有用例对 `max=300` 做了 0..300 全量暴力扫描，证明
  符号化覆盖不漏差异类别（`tests/test_analysis.py::BruteForceCoverageTests`）。
- **复数规则**：中文列按 CLDR zh（整数恒为 `other`，`=n` 优先）；俄文列按
  CLDR ru 的 one/few/many 余数规则；默认英语式 `one iff n==1`；显式 `=n` 最高
  优先；类别分支缺失时按 ICU 语义回落 `other`（并在提示中标注“回落”）。
- **入账闸门**（`app/gate.py`）：`POST /api/revisions/<id>/accept` 时**重新读取
  当前现用稿**作为基准（“每次入账前以现用稿为准”），用同一组规范场景评估
  现用俄文与候选俄文：
  1. 候选必须能解析；
  2. 至少有一个**基准差异组被完整修复**（组内全部场景由缺/多参变为与中文一致；
     只修组内部分人数、或与现用稿相同都不算）；
  3. 对所有**基准已合格**的场景，候选俄文“解析后正文模板”（含文字与
     `{占位符}`/`#` 的规范化形态）必须与现用稿**逐字相同**——改动任何已合格分支
     的措辞 / 占位符即拒绝，并附 `(状态, n, 分支, 现用模板, 候选模板)` 例。
  满足才把候选写入现用稿、记 `accepted` 台账；否则把修订置 `rejected`，原因与
  附例持久化并在卡片展示。另有独立的手动退回接口（原因必填，可带 examples）。
- **持久化与跨标签页**（`app/store.py`）：`data/store.json` 原子写
  （tmp + `os.replace`），进程内 `RLock`；gunicorn 固定 1 worker + 8 线程
  （`--threads 8` 时 gunicorn 自动选用 `gthread` worker）。
  前端 4 秒轮询轻量签名并增量重绘修订列表 / 台账，`sessionStorage` 生成每标签页 ID。
- **异步预检管线**（`app/precheck.py`）：`POST /api/revisions` 只做语法校验与落库，
  随即返回修订号；`PrecheckManager` 单守护线程 + 队列串行执行原 `gate_check`，
  输入是修订记录里持久化的 `precheck_snapshot`（送审时 `current` 的 zh/ru/
  max_count/state 全文与时间戳），因此换稿、改设置、重启都不改变本次预检的基准。
  结果经 `Store.complete_precheck` 回写，方法内做状态栅栏：仅当卡片仍
  `pending` 且标记仍 `running` 时落结果；`decide_revision` 在入账 / 退回时把
  在途标记置 `cancelled`，迟到结果一律丢弃。作业异常走 `fail_precheck`
  （`failed` + 中文错误），不影响 accept/reject。启动时 `start()` 调用
  `recover_prechecks()` 重跑所有未决 `running` 卡（`attempt+1`、`recovered` 标记）。
  慢预检 / 故障注入开关：`ICU_PRECHECK_DELAY_MS`（默认 0）、`ICU_PRECHECK_FAIL`
  （默认关），`docker-compose.yml` 已透传这两个变量。旧版 `store.json` 中
  同步 `gate` 字段会在加载时自动迁移为 `precheck.status=done`。
- **前端**：`app/templates/index.html` + `app/static/app.js`（约 760 行原生 JS）
  + `styles.css`，**无任何 CDN / 构建步骤**，离线可用；所有用户输入经 HTML 转义。

## 6. API 一览

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| GET | `/` | 校稿页 |
| GET | `/api/health` | 健康检查 |
| GET | `/api/state` | 现用稿 + 全部修订 + 台账 + 现用稿实时报告 |
| PUT | `/api/current` | 保存现用稿 `{zh, ru, max_count, state_cfg?}`，校验 ICU |
| POST | `/api/analyze` | 不落库校检 `{zh, ru, max_count, state_cfg?}` → 报告 |
| POST | `/api/render` | 单例试显 `{state:"live\|replay", n, state_cfg?}` → 两栏渲染 |
| POST | `/api/revisions` | 提交俄文修订 `{ru, author?, note?, tab_id?}`：仅同步语法校验（失败 400 + `parse_errors`，不发号）；通过即落库并**立即返回修订号**，`revision.precheck.status="running"`，后台异步预检 |
| GET | `/api/revisions/<id>` | 修订详情（含 `precheck` 信封 `running/done/failed/cancelled`、`precheck_snapshot`、`precheck_stale`） |
| POST | `/api/revisions/<id>/accept` | 按现用稿跑入账闸门；成功 200，拦截 422 |
| POST | `/api/revisions/<id>/reject` | 手动退回 `{reason}`（必填） |
| POST | `/api/reset` | 恢复内置种子并清空修订 / 台账 |

`state_cfg` 可选，形如
`{"zh":{"var":"scene","live":"live","replay":"replay","locale":"zh"},
  "ru":{"var":"scene","live":"live","replay":"replay","locale":"ru"}}`；
省略时服务端自动识别。

### curl 走一遍“提交修复 → 入账 → 验证”

```bash
BASE=http://localhost:8000
curl -s $BASE/api/state | python3 -m json.tool | head -40

# 1) 提交最小修复（把 replay 的 one 分支补上链接）
FIX='{scene, select,
  live {
    {viewerCount, plural,
      =0 {Трансляция ещё не началась — займите место первым! Ссылка на эфир: {liveUrl}}
      other {Сейчас трансляцию смотрят # зрителей. Ведёт эфир {hostName}. Войти в эфир: {liveUrl}}
    }
  }
  replay {
    {viewerCount, plural,
      =0 {Запись эфира уже готова, просмотров пока нет. Ссылка на запись: {replayUrl}}
      one {Запись эфира уже посмотрел # зритель. Ссылка на запись: {replayUrl}}
      few {Запись эфира уже посмотрели # зрителя. Ссылка на запись: {replayUrl}}
      many {Запись эфира уже посмотрели # зрителей. Ссылка на запись: {replayUrl}}
      other {Запись эфира доступна по ссылке: {replayUrl}}
    }
  }
}'
RID=$(curl -s -X POST $BASE/api/revisions -H 'Content-Type: application/json' \
  -d "$(python3 -c 'import json,sys;print(json.dumps({"ru":sys.stdin.read(),"author":"curl译员","tab_id":"tab-curl"}))' <<<"$FIX")" \
  | python3 -c 'import json,sys;print(json.load(sys.stdin)["revision"]["id"])')
echo "revision: $RID"

# 1b) 后台预检异步回填：轮询详情直到 precheck.status=done（慢预检时可观察 running）
for i in $(seq 1 30); do
  PC=$(curl -s $BASE/api/revisions/$RID | python3 -c 'import json,sys;print(json.load(sys.stdin)["revision"]["precheck"]["status"])')
  echo "precheck: $PC"; [ "$PC" = "done" ] && break; sleep 1
done
curl -s $BASE/api/revisions/$RID | python3 -c 'import json,sys;g=json.load(sys.stdin)["revision"]["precheck"]["result"];print("precheck accepted:",g["accepted"],"fixed:",[x["id"] for x in g["fixed_groups"]])'

# 2) 入账（始终按入账当时的最新现用稿跑闸门；不必等预检。
#    闸门通过 → 200；若把已合格分支也改了 → 422 且修订被退回）
curl -s -X POST $BASE/api/revisions/$RID/accept | python3 -m json.tool | head -60

# 3) 试显原缺陷人数 n=1 的回放状态，应能看到示例回放链接
curl -s -X POST $BASE/api/render -H 'Content-Type: application/json' \
  -d '{"state":"replay","n":1}' | python3 -c 'import json,sys;print(json.load(sys.stdin)["render"]["columns"]["ru"]["text"])'
```

## 7. 实测记录（本次交付前在 /workspace 实际执行）

环境：Debian 12 容器、Python 3.11.2（无 pip / venv，已用 get-pip 引导并把
Flask 3.0.3 / gunicorn 23.0.0 / PyYAML 装到 `/tmp/icu-pydeps`，以
`PYTHONPATH` 运行；与 `requirements.txt` 固定版本一致）、Node v22.23.4、
jsdom@24（装在 `/tmp/jsdom-smoke`）；**无 Docker CLI 与 docker socket**。

### 7.1 本轮（异步预检改造）实测

| 验证 | 命令 / 方式 | 结果 |
| --- | --- | --- |
| 全部单元测试 | `PYTHONPATH=/tmp/icu-pydeps python3 -m unittest discover -s tests` | **50 tests OK**（原 41 + 新增 `tests/test_precheck.py` 9 个：快照预检回填、慢退回归栅栏、失败标记、重启恢复同号、旧 store 迁移、陈旧快照四维比对、HTTP 慢退回、HTTP 失败仍可入账） |
| 一键自测全流程 | `PYTHONPATH=/tmp/icu-pydeps bash scripts/selftest.sh 8013` | 4 个阶段全部退出 0：50 单测 OK → gunicorn 健康 → **e2e 75 checks 0 failures** → **慢预检 36 checks 0 failures** |
| HTTP 端到端（异步版） | `python scripts/e2e_check.py http://127.0.0.1:8014`（对最终代码实跑 gunicorn，`--workers 1 --threads 8`） | **75 checks, 0 failures**：提交即刻拿到 `rev_*` 且响应内 `precheck=running`；轮询到 done 后校验快照结论（坏改附例、原样不修复、最小修复 2 组、完整修复按换稿后基线 1 组）；换上限后旧卡 `precheck_stale` 命中 `max_count/人数上限`、新提交快照为 77777；reset 清箱 |
| 慢预检四场景 + 故障 + 重启 | `python scripts/slow_precheck_check.py --keep`（自管 2 个真实 gunicorn 子进程、临时 DATA_DIR、3000ms 延迟、SIGTERM 杀进程组后同目录重启） | **36 checks, 0 failures**，覆盖：①送审响应 <2s 返回修订号、3s 后结果自动回填且结论=最小修复 2 组；②换上限+自定义映射、再换俄文现用稿后，旧卡逐维标注旧稿/旧设置，换稿后新卡快照用新值；③预检中退回 → `cancelled`、等过慢作业窗口后仍无 `result`、无 `precheck_done` 台账；④杀进程重启后同 ID 卡恢复 done（落盘 `attempt=2, recovered=true`）、历史 5 卡齐全、已退卡不复活、恢复卡可正常入账全绿；⑤`ICU_PRECHECK_FAIL=1` 下卡标 failed 带中文错误、仍可 accept 成功并写入现用稿、有失败台账 |
| 真实页面 DOM 流程 | `NODE_PATH=/tmp/jsdom-smoke/node_modules node scripts/ui_dom_smoke.cjs http://127.0.0.1:8014` | **23 checks, 0 failures，无未捕获页面错误**：新增修订号标签 / `rev_` ID / 预检徽标断言、等待异步 `.gate-box.ok` 与 `pc-ok` 徽标、入账后报告刷新与编辑器同步、退回表单与原因、筛选 |
| 持久化证据 | 检查慢测保留目录 `store.json` | 5 张卡 seq=1..5；rid1/2 快照上限 100000、rid3/4/5 快照 50000；rid4 `rejected/cancelled` 无 result；rid5 `accepted/done attempt=2 recovered=true`；台账含 4 条 `revision_precheck_done`（rid4 被舍弃无记录）+ 1 条 `revision_precheck_failed`（故障实例） |
| Compose 配置 | PyYAML 解析 `docker-compose.yml` 并模拟 `${VAR:-0}` 插值；断言端口 / 挂载 / 环境变量 | YAML 合法；`8000:8000`、`./data:/app/data`、`DATA_DIR=/app/data`、两个预检开关默认插值为 `0` |
| 容器同款启动命令 | `python -m gunicorn --bind 127.0.0.1:80xx --workers 1 --threads 8 --timeout 60 app.wsgi:app`（与 Dockerfile CMD 一致） | 多端口实跑健康 200；日志确认 gunicorn 因 `--threads 8` 自动选用 `gthread` worker；SIGTERM 后 master/worker 正常退出、无残留进程 |

慢测保留目录（含两份 `server-slow.log` 代次与 `store.json`）在
`/tmp/icu-slow-precheck-crjzb1a9/`（本机沙箱路径；重跑脚本会生成新目录）。

### 7.2 基线版本（改造前）已记录的实测

环境：Debian 12 容器、Python 3.11.2、Node v22.23.4；无 Docker CLI。

| 验证 | 命令 / 方式 | 结果 |
| --- | --- | --- |
| 单元 / 分析 / 工作流 | `.venv/bin/python -m unittest discover -s tests` | 基线 **41 tests OK**（ICU 解析 12、分析/范围/符号覆盖 18、Flask 工作流 11） |
| 真实 WSGI 启动 | `.venv/bin/gunicorn --bind 127.0.0.1:8000 ... app.wsgi:app` | 健康检查 200，`/` 200（8.5KB），`app.js` 200（30KB），`styles.css` 200 |
| HTTP 端到端 | `python scripts/e2e_check.py`（对实跑 gunicorn） | 基线 **53 checks, 0 failures**：种子 3 组、n=1/21 缺陷复现、1 亿上限边界、坏修订 422 附例且现用稿不变、原样修订以“未修复”退回、最小修复入账（修好 2 个 D1 组、剩 D2）、完整修复全绿、手动退回原因、跨会话可见、台账、reset |
| 真实页面 DOM 流程 | `node scripts/ui_dom_smoke.cjs`（jsdom 加载真实模板与 app.js，注入 fetch） | 基线 **20 checks, 0 failures，无未捕获页面错误** |
| 配置交付物 | PyYAML 解析 `docker-compose.yml`；Dockerfile 关键指令断言 | YAML / Dockerfile 校验通过；`requirements.txt` 固定版本已实际安装 |
| 容器式数据目录 | `DATA_DIR=/tmp/icu-docker-sim python -c "from app.wsgi import app ..."` | 首次启动自动建目录与 `store.json`，健康 200、种子 3 组 |

基线自测过程中发现并修复的真实问题：

1. 解析器最初要求 plural/select 分支间必须有逗号，不符合 ICU 官方“空白分隔、逗号可选”
   的常见写法（种子因此解析失败）→ 已改为两者兼容并加测试。
2. 递归解析后错误地 `extend` 了 `(flat, trail)` 元组，导致序列化遇到未解析节点
   → 已修正为取内层 flat。
3. 顶层 `''` 转义与 `=-1` 键的边界处理 → 已修正并补测试。
4. 前端退回按钮使用 `CSS.escape`（jsdom 无此 API）→ 改为卡片内直接查询，去掉依赖。
5. 统一了 `state_cfg` 请求字段，避免与试显接口的 `state`（状态名）语义冲突。

本轮异步改造中发现并处理的问题：

6. 慢测脚本健康等待把 `call()` 的三元组按两元组解包，成功的健康检查被
   `except` 吞掉导致误判启动失败 → 已修正解包并加脚本语法 / 实跑验证。
7. 前端 `renderParseStatus` 原只认分析报告的 `{ok,errors}` 形态，而保存 / 提交
   接口返回的是裸 `parse_errors` 列表 / 映射，语法错误路径会二次抛错 → 已兼容
   两种形态，并在修订提交语法失败时把俄文解析错误显示到编辑器状态行。
8. 预检完成触发的列表重绘可能冲掉校对刚展开的退回表单与已填原因 →
   `renderRevisions` 重绘前后保存 / 恢复打开中的退回表单文本。
9. 自测 teardown 在后台预检线程写 `store.json` 时删除临时目录会产生竞态日志 →
   测试 `tearDown` 先 `PrecheckManager.shutdown()` 再删目录；生产路径由状态栅栏保证正确性。

## 8. 待补项 / 局限

- **未在本沙箱实跑 Docker Compose**：环境无 docker / compose / socket
  （与基线交付时相同）。已做的替代验证：PyYAML 校验 `docker-compose.yml`
  与变量插值、按 Dockerfile 的同一条 gunicorn CMD 在 Python 3.11.2 +
  固定版本依赖上实跑全部接口 / 页面 / 重启场景。需在装有 Docker 的机器执行
  `cd /workspace && docker compose up --build` 做最终冒烟（镜像为标准
  `python:3.11-slim` + 固定依赖，风险低）；可顺带用
  `ICU_PRECHECK_DELAY_MS=3000 docker compose up --build` 在浏览器里人工
  观察慢预检下的送审 / 换稿 / 退回 / `docker compose restart` 恢复。
- 异步预检为**单进程内单守护线程 + 队列**，与部署固定的 `gunicorn 1 worker`
  配套；若将来扩到多 worker / 多副本，每个进程都会恢复自己看到的
  `running` 卡且 JSON 文件锁不再跨进程，需要把预检队列 / 状态迁到
  SQLite/PostgreSQL 或独立 worker（当前 `Store` 的 RLock 只覆盖单进程）。
- 慢预检 / 失败开关 `ICU_PRECHECK_DELAY_MS` / `ICU_PRECHECK_FAIL` 是演练与
  自测钩子（Compose 透传，默认 `0` / 关）；生产环境不要设置
  `ICU_PRECHECK_FAIL=1`。
- ICU 覆盖为任务所需子集：未实现 `number/date/time` 样式的真正格式化、参数内表达式、
  复杂引号嵌套与全部 CLDR locale 复数规则；`selectordinal` 目前按整数 plural 规则
  处理。如需对接真实 ICU 库，可在 `app/icu.py` 后接 `PyICU` / `@formatjs/icu-messageformat-parser`
  做交叉校验。
- 演示应用无登录 / 权限 / 审计签名；持久化是单 JSON 文件 + 单 worker 锁。生产化建议：
  加认证与 CSRF、改用 SQLite/PostgreSQL、多 worker 时换文件锁或数据库事务、修订附件与
  差异高亮。
- 试显的占位符值是启发式示例（URL / 主播名 / 人数），不代表真实业务数据；页面未做
  真实 Chromium 截图回归（用 jsdom 流程冒烟替代），视觉细节建议在 Docker 启动后人工
  过一遍。
- 入账闸门按需求采用“合格分支模板逐字保留”的严格口径：若译员在修复时顺手调整了
  原本合格分支的缩进 / 空白，也会被拦截并给出对照例；这是有意为之的防回归保护，
  译员应只改出错分支（README 与页面提示均给出了外科式修法）。
- 预检结论是送审快照上的 `gate_check` 模拟（与入账同一套规则）；若送审后现用稿
  变化，卡片会显著标注陈旧，但预检结果本身不会自动重算——如需“换稿后自动重跑”，
  可在保存现用稿时为所有 `done/running` 未决卡重新排队（当前按需求只做标注，
  正式入账仍以实时闸门为准）。
