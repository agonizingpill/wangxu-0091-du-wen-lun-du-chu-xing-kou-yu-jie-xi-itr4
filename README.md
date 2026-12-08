# 渡问 · 轮渡出行口语解析

南湾岛运的 8 人客服班组可以把乘客描述转换为出发码头、到达码头、班次时间和车位要求。码头俗称由运营提交、管理员复核。词义仍有歧义时，客服可按旅客确认的码头补全，并得到实际可载班次。

这是一套 Python 3.11.2 / FastAPI 后端，带演示时刻表和合成业务数据。客服电话席原先对着 `南湾晨班.csv` 反复筛表。乘客普遍用小地名，同一简称可能指海湾东岸或岛区，班次取消和自行车位归零也需要分别核对。本服务把词表发布、口语理解、船期筛选和澄清留痕交给同一流程，输出供客服席或消息接口消费。

## 启动

```sh
cp .env.example .env
docker compose up -d --build --wait
docker compose exec -T backend python -m scripts.seed_demo
curl http://localhost:18390/health
```

网关为 `http://localhost:18390`，后端直连地址为 `http://localhost:19390`，数据库端口为 `17890`。OpenAPI 描述位于 `/openapi.json`。用 `POST /auth/login` 提交 `{"username":"operator","password":"operator-wangxu-demo"}` 得到 JWT，此后使用 `Authorization: Bearer <token>`。

| 账号 | 本地演示密码 | 权限 |
| --- | --- | --- |
| viewer | viewer-wangxu-demo | 读已发布词表、码头目录、船期、问句及结果 |
| operator | operator-wangxu-demo | 提交候选别名、发起查询、补充码头、查看候选词条 |
| admin | admin-wangxu-demo | 运营权限、批准和驳回词条、检查审计记录 |

## 客服晨班示例

1. 08:00 查看 `GET /docks` 与 `GET /sailings?day=2026-12-04`，对照南湾渡口和当日 8 条班次。
2. 08:05 运营从乘客用语记录补提“南渡”，给 `POST /aliases` 发送 `{"surface":"南渡","dock_code":"SOUTH","scope":"shared"}`。
3. 08:08 管理员通过 `POST /aliases/{id}/review` 以 `decision=approved` 发布新词，填写复核原因。`GET /aliases` 随后可读到此词。
4. 08:10 运营向 `POST /inquiries` 提交 `{"utterance":"明天早上从南渡去石港，带自行车","service_day":"2026-12-03"}`；用 `GET /jobs/{job_id}` 跟踪 worker。
5. `GET /inquiries/{id}` 返回 `clarify` 和石港东、石港岛两个候选，运营向乘客确认“石港东”。
6. 用 `POST /inquiries/{id}/resolve` 提交 `{"arrival":"STONE_E"}`，查询新任务和新问句。合法班次为 08:10 的 `SW-E-081`，仍有 5 个自行车位。
7. 09:00 运营尝试把共享词“南渡”绑定到白汐客运码头，复核时收到同范围冲突，管理员以 `decision=rejected` 留存理由。
8. `GET /inquiries?state=clarify` 检查原始旅客描述和待澄清记录。对排队中的查询可先读任务状态；没有符合条件的班次会标为 `no_sailing`。

## 匹配口径

输入为口语问句、查询基准日和可选线路范围。应用做 NFKC 归一、去空白与词典最长匹配，按“从、由”和“到、去”等方向词填槽。正式码头名称总是可识别，候选词经审批后才进入词典。省略线路范围时，跨范围同名词保留全部候选。`bay` 或 `island` 同时加载本范围与共享词。

“今、明、后天”相对于请求给出的基准日计算。时间槽采用当地时刻表的半开区间，明确钟点匹配一分钟，确认“8点前”时不含 8:00。车辆、时段或日期冲突将要求重新表达。班次结果按发船时间和编号升序，最多 12 项。无论出行方式，班次须有可用乘客位；带自行车或汽车还需对应车位。查询结果仅供咨询，车位数字来自静态演示时刻表。

同一数据可用幂等 seed 重现。澄清沿用原问句的槽位快照，以子问句记录补充选择。用于演示的班次只发布在 2026-12-04。

## 交班报告与回读

**队列口径修复**：原始问句经 `POST /inquiries/{id}/resolve` 补码头后，会在原澄清节点下追加一条子问句（`previous_id` 指向原节点），原问句的澄清快照保持不变，但它不再属于待澄清队列。`GET /inquiries?state=clarify` 现在只返回“仍是链尾、尚无补问子节点”的 clarify 节点——“四十条处理二十条还显示四十条”的计数失真由此消除；`GET /inquiries/queue-summary` 分别给出 `clarify_pending`（仍待补问）与 `clarify_answered`（已补问、原节点留痕）计数。`GET /inquiries` 支持 `limit`（≤500）与 `offset` 分页并返回 `total`。

**交班回读接口**（viewer 及以上身份可读）：

- `GET /handover/inquiries?state=&limit=&offset=`：每条原始出行问句（`previous_id IS NULL` 的链根）一行现行结果，含现行码头、状态、命中班次与完整补问经过；
- `GET /handover/inquiries/{id}`：逐条回读，`id` 可以是链根或链上任意补问节点（自动归一到链根），返回现行码头、状态和逐轮补问经过；
- `GET /handover/summary` 与 `GET /handover/report`：交班汇总计数与完整报告负载。

**不变量**：一次原始出行问句只保留一条现行结果（沿 `previous_id` 线性链取链尾；同一澄清节点至多一条补问子节点，由行锁、应用检查与 `ferry_inquiries_one_child_per_parent` 部分唯一索引共同保证）；补码头经过只追加、全程可查；记录身份是问句 id 与稳定样本编号，两位旅客说同样的话仍算两条；300 条问句的回读构建在演示库上约 10–20 ms，远低于 2 秒上限。晚到的补码头只追加新链节并产生新的报告快照，不改写历史快照。

**300 条 workload 与交接报告**由确定性脚本驱动真实的提交/补码头/回读入口（领域函数与 worker 同一路径），按 `HQ-0001..HQ-0300` 样本编号和 `HQ-xxxx-Rn` 补问编号幂等登记，重跑或续跑不新增样本：

```sh
cp .env.example .env   # 本地直连时把 DATABASE_URL 指向可达的 PostgreSQL
python -m scripts.seed_demo
# 一键全流程：第一波 300 原问句 + 首批 150 条补问（含队列块前 20 条）-> shift-01 快照；
# 晚到波 20 条补问（HQ-0021..HQ-0040）-> final 报告；随后执行 9 项验收自检
python -m scripts.handover_pipeline run
python -m scripts.handover_pipeline verify
# 跨进程分波续跑等价于：
python -m scripts.handover_pipeline ingest --wave first
python -m scripts.handover_pipeline report --label shift-01
python -m scripts.handover_pipeline ingest --wave late
python -m scripts.handover_pipeline report --label final
```

产物位于 `artifacts/handover/`（已在 `.gitignore`）：`handover-report.json`、`.csv`、`.md` 是最新现行交班报告；`snapshots/<report_id>.json|.md` 是内容寻址、只写不改的历史快照，`snapshots/shift-01.json` 与 `snapshots/final.json` 是两班交接快照（同名标签已存在时保留不改写）；`verification.json` 是自检结果。验收测试在 `backend/tests/test_handover.py`，于 `backend/` 下执行 `pytest`（使用 `DATABASE_URL` 指向的库，测试数据以 `【TEST` 前缀隔离）。

## 结构与部署

| 部分 | 实现 |
| --- | --- |
| 请求、认证、审计 | `backend/main.py`、`backend/core/`、FastAPI 与 JWT |
| 口语、别名、船期 | `backend/domain/`，入口为 `routes.py`，词表归一与时段解释使用 Python 标准库 |
| 持久化、异步任务 | `backend/migrations/`、PostgreSQL 16、Redis 7、Python worker |
| 网关 | Nginx，转发 API 与健康检查 |

`docker compose ps` 应显示 gateway、backend、worker、db、redis 健康。调试时可用 `docker compose logs backend worker`。本机开发所需依赖见 `backend/requirements.txt`。Python 3.11.2 环境下，从 `backend/` 运行 `uvicorn main:app --reload`，另行设置可达的 `DATABASE_URL`、`REDIS_URL` 与 `JWT_SECRET`。在 Compose 中，通过 `GATEWAY_PORT`、`BACKEND_PORT`、`DB_PORT` 调整宿主端口，`SEED_DEMO` 控制演示数据自动导入。面向共享环境部署时先修改演示口令、数据库口令和 JWT 密钥。Docker 清理命令为 `docker compose down -v`。

状态约束在 `010_ferry_network.sql`（班次）、`011_dock_alias_review.sql`（别名）、`012_travel_inquiries.sql`（问句）、`013_handover_chain.sql`（线性补问链索引与交班样本/补问台账）。请求类型见 `domain/alias_routes.py` 与 `domain/travel_contracts.py`，解释出的 `Vehicle` 由 `domain/understanding.py` 传给 `domain/schedule.py`；交班回读在 `domain/handover.py` 与 `domain/handover_routes.py`，300 条确定性 workload 在 `domain/handover_batch.py`，报告入口为 `scripts/handover_pipeline.py`。

MIT 许可。详见 [LICENSE](LICENSE)。

## 目录结构

```text
├── backend/                       FastAPI 应用、业务处理和后台任务
│   ├── main.py                    应用入口，注册 API 路由并在启动时执行数据库迁移
│   ├── Dockerfile                 构建 API 和 worker 共用的 Python 镜像
│   ├── requirements.txt           Python 依赖清单
│   ├── core/                      运行配置、权限、数据库、审计与任务队列
│   │   ├── config.py              读取数据库、Redis 和应用运行配置
│   │   ├── auth_routes.py         登录和身份查询接口
│   │   ├── jobs.py                后台任务入队与状态查询
│   │   └── queue_worker.py        从 PostgreSQL 取任务，执行后记录结果并更新 Redis 心跳
│   ├── domain/                    码头别名审核、口语出行解析、时刻表筛选及澄清
│   │   ├── routes.py              业务 API 的路由入口
│   │   ├── alias_review.py        审核码头俗称及其对应码头
│   │   ├── text_normalization.py  统一别名和查询文本的字符、大小写与空白
│   │   ├── understanding.py       从出行描述解析码头、时段及载运要求
│   │   ├── schedule.py            按解析或澄清后的条件筛选可载班次
│   │   ├── inquiries.py           原问句、补码头子问句与链路口径队列
│   │   ├── handover.py            交班回读读模型：一条原问句一条现行结果 + 补问经过
│   │   ├── handover_routes.py     /handover 回读与报告 API
│   │   ├── handover_batch.py      300 条确定性样本与两波补码头的幂等驱动
│   │   ├── tasks.py               为 worker 注册本项目的异步任务
│   │   └── seed.py                准备业务演示数据
│   ├── migrations/                按编号执行的 PostgreSQL 迁移，覆盖航线网络、码头别名审核、询问记录与交班台账
│   │   └── 001_core.sql           创建账号、审计事件和任务队列表
│   ├── scripts/                   演示环境初始化命令
│   │   ├── seed_demo.py           初始化演示账号并导入业务样例
│   │   └── handover_pipeline.py   300 条交班流水线：摄入、回读报告、快照与验收自检
│   └── tests/                     队列修复、链历史、300 条性能与幂等的 pytest 验收
├── gateway/                       Nginx 网关配置
│   └── default.conf               转发 HTTP 请求到 API，并限制登录频率
├── .env.example                   本地启动所需的环境变量示例
└── docker-compose.yml             编排网关、API、worker、PostgreSQL 与 Redis
```
