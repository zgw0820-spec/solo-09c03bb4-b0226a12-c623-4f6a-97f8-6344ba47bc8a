# 制品库 · 双卷一致性备份台（FastAPI + Docker Compose）

制品库的 **索引（index）** 与 **文件（blobs）** 分别落在两个独立的卷上，恢复时
必须使用 **同一备份轮次（round）** 的两份快照。本项目提供：

- 一个 FastAPI 备份页面（原生 JS，无外部 CDN/构建）；
- 可发布“样例制品”：每个制品分两次落盘（先文件卷、间隔可调、后索引卷），间隔在页面/API 可调；
- 双卷快照端各一个，**真实复制挂载卷内容**，可运行时调延迟、注入失败（抓取与摘要分开注入）；
- 严格的备份状态机：暂停接单 → 等在途制品写齐两卷 → 最多 **3 秒** 的停写抓取窗口等两卷副本落盘回报 → **回报即恢复接单**；逐文件 SHA-256 摘要清单与整组 ZIP 打包移到窗口外后台进行（只读本轮副本），两卷摘要齐全并打好原格式 ZIP 才开放下载；
- 抓取超时/失败仍判本轮失败并立即恢复接单；**摘要或打包失败只结案本轮**（页面给出原因、不供下载），不影响接单；
- **未结案备份最多两轮**：上一轮还在算摘要时即可发起下一轮；满额时拒绝新备份（`409 too_many_open_rounds`）且不改变接单状态；
- 轮次隔离：迟到回报只追加到原轮次的审计列表，**不改原结果、不碰接单开关、不干扰下一轮**；
- 同一轮校验的恢复脚本。

---

## 1. 快速开始

### Docker Compose（推荐）

```bash
docker compose up --build
```

打开 <http://127.0.0.1:8000>。

| 服务 | 地址（宿主机映射） | 说明 |
| --- | --- | --- |
| `web` | <http://127.0.0.1:8000> | 备份页 + API + 整组 zip 下载 |
| `snap-index` | <http://127.0.0.1:18001> | 索引卷快照端（调试用，页面已内置代理） |
| `snap-blob` | <http://127.0.0.1:18002> | 文件卷快照端（调试用） |

Compose 用三个 bind mount 分别充当两块业务卷和一块快照共享卷：

```
./data/index      -> web:/volumes/index,  snap-index:/source:ro
./data/blobs      -> web:/volumes/blobs,  snap-blob:/source:ro
./data/snapshots  -> web:/snapshots,      两个快照端:/snapshots
```

快照落在 `./data/snapshots/<round_id>/{index,blobs}/`，整组 zip 落在
`./data/snapshots/bundles/<round_id>.zip`。想换成 Docker named volume，把
`docker-compose.yml` 里的 bind 路径替换成命名卷并在底部声明 `volumes:` 即可。

### 没有 Docker 时的本地等价跑法

仓库自带脚本，用三个本地进程 + 三个真实目录复刻 Compose 拓扑：

```bash
python3 -m venv .venv && .venv/bin/pip install -r requirements.txt
scripts/run-local.sh                 # 默认数据目录 ./data-local
# 或指定目录：scripts/run-local.sh /tmp/vault-data
```

然后：

```bash
python3 scripts/trial.py             # 纯标准库，跑 A/B/C 三组实况断言
```

---

## 2. 页面操作

1. **发布样例制品**：设置“两次落盘间隔（秒）”→ 发布。明细表能看到文件卷与索引卷
   各自真实的落盘时间戳和状态（写文件卷 → 间隔等待 → 写索引卷 → 两卷写齐）。
2. **快照端面板**：分别调两个卷的**抓取**回报延迟、**摘要**延迟，选择“持续失败”，
   或点“下一次抓取失败 / 下一次摘要失败”（一次性注入）。摘要延迟/失败只影响后台
   成包，不再占用停写窗口。
3. **发起双卷备份**：
   - 一轮抓取未结束时按钮禁用，直接调 API 会得到 `409 round_already_active`；
   - 未结案（抓取成功但摘要/打包未了结）备份达到 2 轮时同样禁用，API 得到
     `409 too_many_open_rounds`，且接单状态不变；
   - 抓取期间接单暂停，发布会得到 `409 acceptance_paused`；两卷副本在窗口内落盘
     回报后**立即恢复接单**——此时上一轮往往还在后台算摘要，可直接发布、可直接
     发起下一轮；
   - 页面分开显示**抓取状态**与**成包状态**（两卷摘要进度 + 打包），失败原因分开展示；
   - 两卷摘要清单齐全且整组 ZIP 打好后才出现“下载整组快照 zip”。
4. 面板上还有三个一键试跑按钮：
   - **试跑 A**：发一个 1.2s 间隔的在途制品并立刻备份，观察“先排空、后抓取、成功下载”；
   - **试跑 B**：把索引卷抓取延迟调到 4.5s 制造超时，首轮失败后立刻发起第二轮，
     随后可看到首轮的“迟到成功回报”被归档但不改判定，第二轮照常成功；
   - **试跑 C**：把两卷摘要延迟调到 6s，发起备份；抓取成功即恢复接单后，自动在
     **慢摘要期间**发布一个制品并发起第二轮，两轮摘要并行时未结案到 2/2，
     第三轮被按预期拒绝；摘要算完后两轮各自打好 ZIP 开放下载。

---

## 3. 一致性协议（关键设计）

```
接单中 accepting=true
   │  POST /api/backup/start（同步临界区：检查无抓取中的轮次 →
   │  检查未结案轮次 < 2 → accepting=false；任一不满足即 409，接单状态不变）
   ▼
draining：等待暂停瞬间所有在 pending 集合中的制品完成两次落盘
   │  （写失败 / drain 超时 → failed，立即恢复接单并结案，不供下载）
   ▼
snapshotting：两卷已无在途写 → 开启停写窗口（SNAPSHOT_WINDOW_SECONDS，硬上限 3.0s）
   │  并行 POST 两个快照端 /snapshot（带 round_id）——只复制落盘，不算哈希
   │  · 任一卷在窗口内回报失败         → 立即 failed(agent_failure) + 恢复接单 + 结案
   │  · 到 3s 未收齐两个成功回报        → failed(capture_timeout) + 恢复接单 + 结案
   │  · 两个成功回报都在窗口内到达      → 抓取成功 + 立即恢复接单（不停等摘要）
   ▼
finalizing（后台，接单已恢复；页面“成包状态”可见）
   │  并行 POST 两个快照端 /digest：对本轮快照副本逐文件算 SHA-256，
   │  写 <round>/<volume>/_digest_manifest.json（只读本轮副本，不碰在线卷）
   │  · 两卷摘要齐全 → 打原格式整组 ZIP（manifest.json + index/ + blobs/）
   │                   → 开放下载，本轮结案
   │  · 摘要失败/超时或打包失败 → 本轮结案、页面给出原因、不供下载；
   │                              接单自始至终不受影响
   ▼
success（closed）/ failed（closed）
```

关于“最多停 3 秒”的口径：**3 秒是“两卷写齐之后、卷面静止的停写抓取/回报窗口”的
硬上限**（`SNAPSHOT_WINDOW_SECONDS` 只允许调小、代码里 clamp 到 ≤ 3.0）。在排空
阶段虽然已经“暂停接单”，但已接单制品仍在继续做两次落盘，因此这段时间不属于
“停写期间”；若把 3 秒理解成包含排空的总暂停上限，就无法同时满足“等在途制品写齐
两卷再抓取”和可调的两次落盘间隔。逐文件 SHA-256 的摘要清单计算整体移出该窗口：
两卷副本在原时限内落盘并回报即恢复接单，摘要与打包在后台进行。页面与 API 同时
展示排空耗时、窗口倒计时、抓取耗时与成包状态，几段时间可分别核对。

**未结案预算**：轮次从发起到“结案”为止计为未结案——抓取失败立即结案；抓取成功
则等摘要+打包完成（或失败）才结案。最多 2 轮未结案；满额时 `POST /api/backup/start`
返回 `409 too_many_open_rounds`，**不会**暂停接单。上一轮在后台算摘要时，下一轮
抓取可以正常开始（两者读写的目录按轮次隔离，互不干扰）。

**迟到回报隔离**：窗口超时/失败结算时，尚未返回的快照 HTTP 任务不会被取消，而是
挂一个只写旧轮次 `late_reports` 的 watcher。结算函数有终态保护（只能成功一次），
恢复接单带轮次身份判断（`active_round_id == rnd.id` 才清空）。新轮次是全新的
`Round` 对象和全新的任务集合，因此旧轮次 4.5s 的迟到响应既改不了旧结果，也碰不到
新轮次。摘要阶段同理：摘要判定失败后被剩下的摘要调用只把结果补记到本轮
`package.digests`（标记 `late`），不改变已结案的判定。

**同轮证据**：快照端复制完卷后会在快照目录写 `_snapshot_report.json`（含
`round_id`、文件数与字节数）；摘要完成后写 `_digest_manifest.json`（含 `round_id`
与逐文件 sha256）；整组 zip 的 `manifest.json` 记录同一 `round_id` 与两卷摘要摘要。

### 同轮恢复

```bash
scripts/restore.py data/snapshots/bundles/<round_id>.zip \
  --index-dir /restore/index --blob-dir /restore/blobs
```

脚本会核对 manifest 与两卷快照戳记的轮次号，不一致直接拒绝（退出码 3），
避免把不同轮次的索引和文件混着恢复。

---

## 4. HTTP API

| 方法 & 路径 | 说明 |
| --- | --- |
| `GET /` | 备份页面 |
| `GET /api/state` | 全量状态：接单开关、未结案轮次计数/上限、在途、设置、制品、轮次（抓取+成包分开的状态、迟到回报）、事件 |
| `POST /api/artifacts` | 发布样例制品；body 可选 `{"name","interval_seconds"}`；暂停时 409 |
| `POST /api/settings` | 更新默认两次落盘间隔 |
| `POST /api/backup/start` | 发起一轮双卷备份；抓取进行中 409 `round_already_active`；未结案满 2 轮 409 `too_many_open_rounds`（接单状态不变） |
| `GET /api/rounds/{id}` | 单轮详情（含 `package.digests` 每卷摘要进度） |
| `GET /api/rounds/{id}/download` | 下载整组 zip；抓取未成功 / 摘要或打包未就绪 / 成包失败分别 409 `bundle_not_available` / `bundle_not_ready` / `package_failed` |
| `GET /api/agents` | 两个快照端的连通性与故障注入配置（代理） |
| `PUT /api/agents/{index|blobs}/config` | `{"delay_seconds?","fail_mode?","fail_once?","digest_delay_seconds?","digest_fail_mode?","digest_fail_once?"}` |
| `GET /health` | 健康检查 |

快照端自身另有 `POST /snapshot`（只复制落盘）、`POST /digest`（对本轮副本算
SHA-256 清单）、`GET/PUT /admin/config`、`GET /health`。

### 环境变量

Web：`INDEX_DIR`、`BLOB_DIR`、`SNAPSHOT_DIR`、`BUNDLE_DIR`、
`SNAP_INDEX_URL`、`SNAP_BLOB_URL`、`SNAPSHOT_WINDOW_SECONDS`（>3 会被压回 3）、
`WRITE_INTERVAL_SECONDS`、`DRAIN_TIMEOUT_SECONDS`、`AGENT_HTTP_TIMEOUT_SECONDS`、
`MAX_OPEN_ROUNDS`（未结案轮次上限，默认 2）、
`DIGEST_TIMEOUT_SECONDS`（后台摘要整体预算，默认 120，只在恢复接单后使用）。

快照端：`VOLUME_LABEL`、`SOURCE_DIR`、`SNAPSHOT_ROOT`、
`AGENT_DELAY_SECONDS`、`AGENT_FAIL_MODE`、`AGENT_FAIL_ONCE`、
`AGENT_DIGEST_DELAY_SECONDS`（演示慢摘要）、`AGENT_DIGEST_FAIL_MODE`、
`AGENT_DIGEST_FAIL_ONCE`。

---

## 5. 测试与实测结果

### 自动化测试（ASGI 全链路 + 真实临时目录复制/摘要/打包）

```bash
.venv/bin/python -m pytest tests/ -v
```

11 个用例全部通过（约 10s）：

- 页面可访问；
- 两次落盘间隔真实生效且两卷文件都存在；
- 在途发布 → 备份先排空 → 抓取成功 → 两卷同轮快照目录 + 整组 zip/manifest +
  两卷 `_digest_manifest.json`（逐文件 sha256 与制品一致）；
- 并发两个 start 只有一个 201，抓取中发布 409；
- **抓取超时（0.8s 测试窗口 + 1.4s 索引延迟）→ 判 `capture_timeout`、立即恢复、
  不可下载；随后的迟到成功回报只归档，原结果不变，下一轮成功且零迟到记录**；
- **一卷注入抓取失败立即 `agent_failure` 并恢复，另一慢卷的成功转迟到归档**；
- **慢摘要（1.5s）移出停写窗口：抓取 <1s 判定成功即恢复接单，摘要期间可发布、
  可发起下一轮，摘要做完才开放下载，两轮最终都结案**；
- **未结案满 2 轮时第三轮 409 `too_many_open_rounds`，接单状态不变，结案后可再发**；
- **摘要失败只结案本轮：`digest_failed`、页面/API 给出原因、下载 409
  `package_failed`、接单不受影响，健康卷的迟到摘要只补记不改判定**；
- **打包失败同样只结案本轮（`bundle_failed`），不留残包**；
- 设置更新与非法 `round_id`（路径穿越）被快照端拒绝。

### 三进程实况试跑（真实 uvicorn + HTTP + 真实 3 秒窗口）

```bash
scripts/run-local.sh /workspace/data/final
python3 scripts/trial.py
```

最近一次结果：**52 项断言全部通过**，关键实测数字：

- 在途制品间隔 2.00s，备份排空耗时 **1.72s**（备份在发布后 0.3s 发起），随后成功；
- 索引卷抓取延迟 4.5s 时，轮次在 **3.04s** 判 `capture_timeout`（不是等到 4.5s），
  立即恢复接单、下载 409；
- **两卷摘要延迟 4s 时，抓取在 0.31s 判定成功并恢复接单**——摘要期间发布制品 201、
  第二轮备份 201；两轮摘要并行时未结案 2/2，第三轮 409 `too_many_open_rounds`
  且接单状态不变；摘要完成后两轮各自开放下载并结案（open 回到 0）；
- 摘要一次性失败注入：抓取成功 → 成包判 `digest_failed`（页面有原因）、下载 409
  `package_failed`、接单未受影响、下一轮正常成功；
- 调回延迟后第二轮成功；约 4.5s 时首轮迟到回报到达并归档，
  首轮仍为 `failed/capture_timeout`，次轮 `success` 且无迟到记录；
- 一次性抓取失败注入后 **0.20s** 判 `agent_failure` 并恢复接单；
- 成功轮次才有 `bundles/*.zip`，超时/失败/摘要失败轮没有包；
- `scripts/restore.py` 从真实 zip 恢复两卷成功；篡改 manifest 轮次号后被拒绝（exit 3）。

### 页面 DOM 冒烟（jsdom 连真实后端）

`tools/jsdom-check/smoke.mjs` 17 项检查通过：轮次/代理/制品渲染、抓取与成包状态
分开渲染、未结案计数、点击发布后出现“两卷写齐”、备份按钮在抓取中禁用、抓取后
（成包未完也）重新可用、交互后无 JS 报错、轮询重渲染不会清掉正在输入的延迟值。
`tools/jsdom-check/scenario-c.mjs` 7 项检查另验页面“试跑 C”按钮：慢摘要期间接单
保持“接单中”、未结案到 2/2、第三轮被拒、两轮最终都可下载。

---

## 6. 目录结构

```
app/
  main.py                    # FastAPI 工厂、API、下载
  manager.py                 # 发布写入 + 备份轮次状态机/迟到隔离/后台摘要+打包
  config.py                  # 环境配置与 3s 硬上限、未结案上限
  static/index.html          # 备份页（原生 JS/CSS，抓取/成包状态分开显示）
  agent/snapshot_agent.py     # 快照端工厂 + uvicorn 入口（/snapshot 复制 + /digest 摘要 + 故障注入）
tests/test_flows.py          # 11 个 ASGI 全链路用例
scripts/run-local.sh         # 无 Docker 的三进程启动
scripts/trial.py             # 实况 A/B/C/D/E 断言脚本（纯 stdlib）
scripts/restore.py           # 同轮校验恢复工具
Dockerfile  docker-compose.yml  requirements.txt
```

## 7. 已知边界 / 未完成项（如实说明）

- 本沙箱**没有安装 Docker / 守护进程**，因此 `docker compose up --build` 未能在
  此环境实际执行；`docker-compose.yml` 已通过 YAML 解析与人工核对，并用完全相同的
  代码以三进程本地拓扑完成了实况验证。首次在有 Docker 的机器上构建时可能需要按
  基础镜像拉取情况稍等。
- 快照复制目前是全量 `copytree`，摘要是对本轮副本逐文件全量 SHA-256；没有做增量
  快照/硬链接去重或滚动哈希复用。样例制品很小，生产化时应换增量或存储级快照。
- 摘要阶段用固定预算（`DIGEST_TIMEOUT_SECONDS`，默认 120s）兜底；超时只结案本轮。
  没有按卷大小自适应的预算，也没有摘要进度百分比（页面只显示“计算中”）。
- 没有加鉴权/多用户与 HTTPS；定位是本机/内网的一致性演示与运维台。
- 状态保存在进程内存 + 卷上的快照/zip；Web 重启后历史轮次元数据不保留
  （快照目录与 zip 文件仍在卷上）。重启瞬间若有未结案轮次，其后台摘要/打包
  不会续跑，需重新发起备份。
- 没有内置定时备份与保留期清理策略；备份严格手动/API 触发。
