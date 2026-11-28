# 堂食点单与出餐协作平台

围绕**同一次用餐（桌次）**协作的系统：顾客确认页、厨房屏、**跨工位制作与装盘工作区**、传菜屏，外加一个可推进模拟时钟的厨房模拟器/管理台。
技术栈：**Vue 3 + Vite（前端） · FastAPI + SQLAlchemy 2（后端） · PostgreSQL 18（数据）**。所有菜单、员工、时间规则均为虚构资料。

---

## 1. 它解决了什么问题

服务员确认菜单只是开始，厨房“做完”不等于顾客“收到”。本系统把一次用餐拆成可核对的份级流程，并在其上叠加**按菜谱的跨工位主配件生产与齐套装盘**：

### 1.1 基础份级流程

- **桌次 ≠ 永久桌号**：每次开桌生成独立桌次号 `T-1001…`，物理桌号仅作记录，不复用。
- **顾客确认才产生厨房工作项**：未确认的购物车对厨房不可见；确认后每个点单行按份生成稳定编号的工作项 `WI-S{桌次}L{行号}-{序号}`。
- **点单行稳定快照**：保留桌次内稳定行号（撤单后不复用）、菜名/规格 JSON 快照、份数、备注、单价快照。
- **份量两段式**：下单**预留** `reserved`，开做转**实际耗用** `consumed`；只有**未开做**的退单能把预留加回可售，已耗用永不回库。
- **三段确认**：做好（厨师）→ 待传 → 接手/到桌（传菜员），各自独立确认。
- **开做后撤行**：未开做的份释放预留；已开做的份生成**处置事项**，耗用数不加回可售。
- **工位与人**：厨师只能操作本工位工作项；换人、刷新、回执重传都不产生新工作项（状态去重 + 幂等键）。
- **传菜责任到份**：传菜员只确认自己实际接手、送达的份；一份到了不能关闭两份的工作；非接手人不能替确认。
- **出餐批次**：`batch` 齐套一次放行、`immediate` 分次即好即送；成品超过菜单“做好后允许等待秒数”，时钟推进时**强制转处置**。

### 1.2 跨工位制作与装盘工作区（本次新增）

> 题面原型：主件 1 份做 8 分钟、配件 1 份做 2 分钟，工位独立，装盘再花 1 分钟，配件可等 8 分钟、整菜最迟第 12 分钟完成。

- **菜谱直接给工艺**：每道菜由若干**主件/配件**组成，菜谱逐组件给出每份用量、工位、制作耗时、做好后允许等待时长；另给装盘耗时与整菜最迟完成时长。
- **组件任务跨工位**：确认下单后，每份整菜按菜谱派生组件制作任务 `CJ-…`，不同工位各自开做/做好，互不阻塞。
- **两种开做时机**：
  - *提前备料*：两工位第 0 分钟同时开做，配件第 2 分钟做好入批号等待 6 分钟，第 8 分钟主件好、8–9 分钟装盘，第 9 分钟出菜——留故障缓冲但较不新鲜；
  - *倒排*：配件第 6 分钟才开做，无等待，同样第 9 分钟出菜——减少等待，但受工位临时停用影响。
- **工位临时停用**：经理可设置某工位停用区间，停用期间该工位不能开做新组件（含补做）；在制任务不受影响。题面把配件工位第 6–8 分钟停用：提前方案仍第 9 分钟好，倒排须第 8–10 分钟制作、10–11 分钟装盘，系统全程校验等待上限与整菜截止。
- **实体批号持有**：组件做好即生成批号 `LOT-…`，记录本厨房实物的剩余/锁定数量、做好时刻、等待截止；**批号绑定本订单本行，不跨订单合锅**。
- **齐套装盘**：装盘必须按菜谱**同时领齐**主配件，按批号行锁 FEFO 领用，**一件不能进两盘**；成功后整份才转“做好待传”进入传菜屏。
- **装盘失败可追溯，不抹实物**：
  - 欠件 → 登记失败与欠件清单，**不消耗任何实物**；
  - 领件后发现超等待上限 → 已实物锁定，登记“已用/未用”，未用部分由经理**退回复核**后才释放锁定，不能一次回滚抹掉消耗。
- **报废与补做**：批号手工报废或等待超限强制报废，都**留处置去向并生成补做待办**；耗掉的原料不返库存，补做产出新批号（标记来源），不重复占用可售额度。
- **取消不复活**：撤单/撤行后，已装盘领用与已持有实物不随取消复活、不回库；未开做组件任务随整份取消。
- **可视化演示**：跨工位甘特时间图（制作条/批号等待窗/停用带/当前时刻线）、齐套台（余量·欠件·可装盘数·装盘资格·预计等待）、批号扫码、补做待办。

### 虚构菜单（时间单位＝模拟秒）

| 代码 | 菜名 | 工位 | 制作 | 做好后可等 | 日总量 | 工艺 |
| --- | --- | --- | --- | --- | --- | --- |
| XH01 | 星焰小炒皇 | HOT 热菜 | 480（8 分钟） | 600 | 3 | 单主件 |
| JD02 | 翡翠水晶饺 | STM 蒸炖 | 120（2 分钟） | 600 | 5 | 单主件 |
| TL03 | 铁板黑椒牛柳 | HOT 热菜 | 420 | 480 | 2 | 单主件 |
| SH04 | 山泉老火汤 | STM 蒸炖 | 600 | 900 | 4 | 单主件 |
| BG05 | 冰霜鲜果杯 | CLD 冷菜 | 60 | 300 | 6 | 单主件 |
| DH06 | 招牌手作豆花 | CLD 冷菜 | 90 | 240 | 4 | 单主件 |
| **MP07** | **双拼海味盏** | HOT | 主 480 / 配 120 | 配可等 480 | 4 | **主 HOT + 配 STM，装盘 60，整菜截止 720** |
| **TC08** | **团圆双味塔** | HOT | 主 300 / 配 90 | 配可等 300 | 3 | **主 HOT + 配 CLD，每份配 2 件，装盘 60，截止 600** |

MP07 即题面那道菜：主件 8 分钟、配件 2 分钟、装盘 1 分钟、配件可等 8 分钟、整菜最迟第 12 分钟（720 秒）。

---

## 2. 目录结构

```
107-feature-1/
├── docker-compose.yml          # 一键启动 db + backend + frontend
├── backend/
│   ├── Dockerfile requirements.txt pytest.ini
│   ├── app/
│   │   ├── main.py             # FastAPI 路由（含 /api/workshop/* 工作区）
│   │   ├── models.py           # 菜谱组件/组件任务/批号/装盘/领用/补做/停用 等模型
│   │   ├── services/
│   │   │   ├── domain.py       # 基础状态机、预留耗用、齐套、超时处置、幂等（已接入组件工作流）
│   │   │   └── workshop.py     # 跨工位作业、批号持有、齐套装盘、报废补做、停用、时间图
│   │   ├── clock.py seed.py security.py serializers.py schemas.py ...
│   └── tests/
│       ├── conftest.py
│       ├── test_scenarios.py   # 14 个基础场景（五类冲突 + 两条出餐路径）
│       ├── test_workshop.py    # 13 个跨工位工作区场景
│       ├── e2e_smoke.py        # 在线端到端冒烟（基础流程）
│       └── e2e_workshop.py     # 在线端到端冒烟（工作区流程）
└── frontend/
    ├── Dockerfile nginx.conf
    └── src/views/              # 顾客/厨房/工作区/传菜/管理/登录 六个视图
```

---

## 3. 一键启动（Docker Compose）

```bash
cd /workspace/107-feature-1
docker compose up --build
```

- 前端（顾客/厨房/工作区/传菜/管理）：http://localhost:8080
- 后端 API：http://localhost:8000 ，交互式文档 http://localhost:8000/docs
- 后端启动时自动建表并写入虚构菜单、菜谱组件与员工种子，无需手动迁移。

> 当前隔离容器未安装 Docker 守护进程，故 Compose 配置作为交付物提供；下方第 4 节给出在预装运行时上的等价本地启动方式，且已实际验证。

---

## 4. 本地开发启动（使用容器预装运行时，已验证）

### 4.1 准备数据库

```bash
PGPASSWORD=ccdev psql -h 127.0.0.1 -U ccdev -d postgres \
  -c "CREATE DATABASE dining_platform OWNER ccdev;"
```

### 4.2 后端

```bash
cd /workspace/107-feature-1/backend
/opt/python-3.12/bin/python3 -m venv .venv
.venv/bin/pip install -i https://pypi.tuna.tsinghua.edu.cn/simple -r requirements.txt
.venv/bin/uvicorn app.main:app --host 127.0.0.1 --port 8000
# 首次启动自动建表 + 种子；API 文档见 http://127.0.0.1:8000/docs
```

### 4.3 前端

```bash
cd /workspace/107-feature-1/frontend
npm install --registry=https://registry.npmmirror.com --cache ./.npm-cache
npm run dev                            # http://127.0.0.1:5173 ，/api 自动代理到 8000
```

---

## 5. 测试账号（密码统一 `123456`，虚构）

| 账号 | 姓名 | 角色 | 工位/权限 |
| --- | --- | --- | --- |
| `chef_hot` / `chef_hot2` | 贺灶 / 侯焱 | 厨师 | HOT 热菜（主件工位，含 MP07/TC08 主件） |
| `chef_stm` | 沈蒸 | 厨师 | STM 蒸炖（MP07 配件工位） |
| `chef_cld` | 梁凉 | 厨师 | CLD 冷菜（TC08 配件工位） |
| `runner_a` / `runner_b` | 阮传 / 饶达 | 传菜员 | 全工位接手/送达 |
| `manager` | 管掌柜 | 值班经理 | 撤行、处置确认、工位停用、退回复核、关桌 |

顾客页无需登录；员工接口凭登录令牌访问，路由按角色拦截。**跨工位工作区**对所有登录员工开放：厨师操作本工位组件与装盘、经理管理停用/复核/报废、传菜员可查看进度。

---

## 6. 手动验证方式（建议路径）

### 6.1 基础流程（单组件菜）

1. 顾客页开桌次（如物理桌 `A1`）→ 加菜选规格 → 选“齐套/分次”→ **确认下单**，可售份数立即减少（预留）。
2. `chef_hot`/`chef_stm` 登录厨房屏对本工位工作项**开做**（预留转耗用）；`chef_cld` 操作热菜项被 403 拒绝。
3. 管理台推进时钟：快菜自动做好；齐套策略暂存、分次策略立即可接手。
4. 传菜员登录传菜屏逐份**接手 → 确认到桌**；两人抢同一份只有一人成功。
5. 成品停留超过等待秒数再推进时钟 → 自动出现处置事项，经理确认后轮次才结束。

### 6.2 跨工位工作区（MP07，对应题面）

1. 顾客页点 1 份 **MP07 双拼海味盏**并确认。
2. 分别用 `chef_hot`、`chef_stm` 登录**跨工位工作区**，在“组件制作任务”里对主件、配件**开做**（任一首个组件开做时整份预留转耗用）。
3. 管理台推进到第 2 分钟：配件做好生成批号 `LOT-MP07-SIDE-1`；齐套台显示主件欠 1、配件余 1、等待余 480s、**不可装盘**；此时点装盘返回失败且不耗实物。
4. 推进到第 8 分钟：主件做好，齐套台变**可装盘**；点“按菜谱同时领齐装盘”，第 9 分钟（540s）完成，整份进入传菜屏。
5. **停用演示**：经理在工作区设置 STM 工位 `360–480` 停用；另一桌倒排想在第 6 分钟开做配件被 409 拦截，第 8 分钟停用结束后才能 8–10 分钟制作、10–11 分钟装盘（660s，仍在 720s 截止内）。
6. **报废补做**：在“批号扫码”输入批号查实物 → 报废（或让配件停留过等待上限由时钟强制报废），生成处置事项与补做单；对应工位厨师在“补做待办”承接，做好后新批号入库、补做单完成，再装盘。
7. **退回复核**：领件后超等待上限的失败装盘会进入“装盘失败退回复核”，经理复核后锁定释放、实物退回批号。
8. 时间图实时呈现制作条、批号等待窗、停用带与当前时刻线，可直接核对题面时间关系。

### 6.3 自动化验证（已实际执行）

```bash
cd /workspace/107-feature-1/backend
# 单元/场景测试：自动创建并使用独立库 dining_test
.venv/bin/python -m pytest tests/ -v
# 在线端到端冒烟：先起指向独立库的实例（端口 8002），再分别运行
DATABASE_URL=postgresql+psycopg://ccdev:ccdev@127.0.0.1:5432/dining_e2e_ws \
  .venv/bin/uvicorn app.main:app --port 8002 &
BASE=http://127.0.0.1:8002 .venv/bin/python tests/e2e_smoke.py      # 基础流程
BASE=http://127.0.0.1:8002 .venv/bin/python tests/e2e_workshop.py  # 工作区流程
# 前端构建
cd ../frontend && npm run build
```

本工作区实际执行结论：

- `pytest tests/` → **27 passed**（`test_scenarios.py` 14 个 + `test_workshop.py` 13 个）；
- `tests/e2e_smoke.py` 对独立实例 → **ALL PASS**；
- `tests/e2e_workshop.py` 对独立实例 → **ALL PASS（15 项断言）**；
- 前端 `npm run build` → 构建成功，Vite 转译 35 个模块（含工作区视图）。

### 6.4 工作区场景与测试核对表

| 题面演示点 | 测试 | 核对点 |
| --- | --- | --- |
| 提前备料时间图 | `test_mp07_early_schedule_finishes_at_minute_9` | 配件等 6 分钟、第 8–9 分钟装盘、540s 出菜、两批号用尽 |
| 倒排无等待 | `test_mp07_backward_schedule_side_waits_zero` | 配件第 6 分钟开做、等待余 480、同样 540s 出菜 |
| 工位 6–8 分停用 | `test_downtime_early_plan_unaffected` / `test_downtime_backward_schedule_delayed` | 提前方案不受影响；倒排被 409 拦截、推迟到 660s 且仍在 720s 内 |
| 主件晚完 | `test_main_late_plating_blocked_without_consumption` | 欠件不可装盘、失败不耗实物、批号余量不变 |
| 配件超时报废补做 | `test_side_timeout_scrap_creates_rework_then_replate` | 批号报废、出补做单、耗用不回库、补做新批号后再装盘且不重复耗料 |
| 争同一配件 | `test_two_plates_compete_for_same_component_stock` | 两件各进一盘无重复；并发重复装盘恰好一次 200 一次 409 |
| 每份需 2 配件 | `test_tc08_requires_two_side_per_plate` | 按 `qty_per_plate=2` 领用，欠件时不可装盘 |
| 回执重传 | `test_job_repost_idempotent_no_duplicate` | 幂等键 + 状态去重，不产生重复任务/事件 |
| 批号不跨订单合锅 | `test_batch_scoped_to_order_no_shared_pot` | A 桌批号对 B 桌齐套台余量为 0、B 桌装盘失败 |
| 取消/撤行不复活 | `test_cancel_before_start_releases_and_withdraw_keeps_consumed` | 未开做释放预留；撤行批号报废不回库不补做、处置确认后轮次结束 |
| 装盘失败退回复核 | `test_plating_overdue_held_then_return_review` | 锁定登记、复核后 reserved 释放且 remaining 不被重复回补 |
| 扫码 + 手工报废 | `test_scan_batch_and_manual_scrap` | 按批号查实物、报废留去向出补做、重复报废 409 |

---

## 7. 主要 API 一览

### 基础协作

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| POST | `/api/auth/login` | 员工登录发令牌 |
| GET/POST | `/api/clock`、`/api/clock/advance` | 读取/推进模拟时钟（自动做好组件、批号超时报废、成品超时处置） |
| GET | `/api/dishes` | 菜单、菜谱组件与实时可售/预留/耗用 |
| POST | `/api/sessions`、`/api/sessions/{id}/confirm` | 开桌次、顾客确认（预留 + 生成工作项与组件任务） |
| POST/PATCH | `/api/lines/{id}/cancel`、`/api/lines/{id}`、`/api/lines/{id}/withdraw` | 退单 / 减份 / 经理撤行 |
| GET/POST | `/api/kitchen/board`、`/api/kitchen/start`、`/api/kitchen/complete` | 厨房屏与开做/做好（内部委托组件工作流） |
| GET/POST | `/api/runner/board`、`/api/runner/handover`、`/api/runner/serve` | 传菜屏与份级接手/送达 |
| GET/POST | `/api/disposals`、`/api/disposals/{id}/confirm` | 处置事项（含组件报废）与经理确认 |
| GET | `/api/events` | 全量事件流（审计） |
| POST | `/api/sessions/{id}/close` | 全部轮次结束后关桌结账 |

### 跨工位工作区 `/api/workshop`

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| GET | `/workshop/board` | 组件任务/批号/补做/停用综合看板（厨师按工位过滤） |
| GET | `/workshop/timeline` | 跨工位甘特时间图数据（可按桌次过滤） |
| GET | `/workshop/bench`、`/workshop/bench/{work_item_id}` | 齐套台：余量/欠件/预计等待/装盘资格 |
| POST | `/workshop/jobs/start`、`/workshop/jobs/complete` | 组件开做（含停用校验、预留转耗用）/做好入批号 |
| GET | `/workshop/batches`、`/workshop/batches/{code}` | 批号列表 / 扫码查批 |
| POST | `/workshop/batches/scrap` | 报废批号，生成处置去向与补做单 |
| GET/POST | `/workshop/reworks`、`/workshop/reworks/start` | 补做待办与承接（派生补做组件任务） |
| POST | `/workshop/plating/attempt` | 按菜谱同时领齐主配件装盘（行锁防一件进两盘） |
| GET | `/workshop/plating/records`、`/workshop/plating/returns` | 装盘记录 / 待退回复核清单 |
| POST | `/workshop/plating/returns/review` | 经理复核失败装盘，退回未用实物 |
| GET/POST | `/workshop/downtimes` | 工位停用区间查询 / 经理设置 |

写操作均接受可选 `Idempotency-Key` 请求头；服务端对组件任务与装盘状态机再做一次去重，双保险保证重传不产生重复效果。
