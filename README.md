# 内网 UDP NTP 授时服务

给内网设备开一个标准 **UDP NTP(SNTP) 授时端口**；后台**每秒**向现有的一台
模拟 NTP 时源取样，用匹配应答驯服一路连续软件钟，并通过 HTTP API 暴露同步状态
与样本年龄。未同步时 NTP 照回，但 **LI=3（alarm）**。

在旧版“双路时源探测 API”基础上演进，旧的 `/probe`、`/clock/adjust` 与
13 个测试全部保留通过。

---

## 1. 需求对照与实现要点

| 要求 | 实现 |
|---|---|
| UDP NTP 授时端口 | `app/main.py` 的 FastAPI lifespan 启动 `TimeService`，在 `NTP_LISTEN_PORT`（容器内 **123/udp**）应答 48 字节 SNTP 报文，VN 回显客户端（3/4 均可，ntplib 实测通过） |
| 每秒向一台现有模拟时源取样 | `TimeService._sample_loop` 启动即取一次，之后固定 **1s** 节拍；上游就是旧的 `app/mock_server.py`（compose 服务 `ntp-source`） |
| 只用限时内收到的**匹配应答**更新样本 | 每次请求记录 origin NTP 时间戳与单调钟截止（默认 `SAMPLE_TIMEOUT_SECONDS=1`）；非合法包 / origin 不符 / 晚到包一律丢弃，不覆盖当前样本 |
| 从**实际收包**起按单调钟计龄 | 收包协议回调第一时间打 `time.monotonic()` 作为 `recv_mono`；`sample_age = monotonic_now - recv_mono` |
| 无样本 / 样本满 5s / 偏差 >50ms → 仍回包且 LI=3 | 三个条件任一成立即 `synced=false, LI=3`，但 UDP 应答照常发出；全部恢复才 `LI=0`。阈值见 `app/timeservice.py`，可用环境变量改 |
| 上游停答、拨本机墙钟、下游查询都不能续期 | 只有“新的匹配样本”会替换 `sample`；年龄只认真实收包单调钟。`/clock/adjust` 改的是独立 `WallClock` 并对授时钟做一次**显式步进**（不影响年龄）；NTP 查询只增加 `downstream_queries` 计数 |
| 失步期间授时连续向前，走速 0.5~1.5 倍 | `app/discipline.py`：`served(m)=anchor_t + rate*(m-anchor_m)`，任何窗口的等效速率都是各段有界速率的凸组合，必在 **[0.5, 1.5]**，且 `rate≥0.5` 保证严格向前 |
| 收到新样本不能跳时 | 样本到达时在该单调时刻用完全相同的连续读值重新锚定，只改 `rate`，锚点值零跳变（测试断言 abs<1e-9） |
| 首个恢复样本偏差 ≤2s、后续稳定到达 → 8s 内恢复 | 比例律 `rate=clamp(1+0.7·e, 0.5, 1.5)`。2s 最坏初差、每秒样本的误差序列为 `2→1.5→1→0.5→0.15→0.045`，约 **5s** 进入 50ms 阈值（另有“首个样本起算”的 `last_recovery_seconds` 指标） |
| API 可查同步状态和样本年龄 | `GET /status`（另挂 `/sync`、`/sync/status`、`/api/status`、`/time`、`/now` 等别名），字段同时给 `synced/li/leap_indicator/sample_age_seconds/offset_seconds/rate/...` |
| Docker Compose 启动 | `docker compose up --build -d`：`api`（8000/tcp + 123/udp，服务别名 `ntp`）+ `ntp-source`（主取样源 + 8001 控制面），并保留旧 `ntp-a/ntp-b` |
| 附 API 与 NTP 请求，演示停答至过期、时源落后再恢复 | `./demo.sh` 一键演示并自带 9 条断言；`scripts/ntp_query.py` 是纯标准库 NTP 客户端；下文附 `curl` / `ntplib` / `ntpdate` 请求 |

---

## 2. 目录结构

```
app/
  main.py            FastAPI：/status 等状态 API、/clock、/probe、上游控制代理、lifespan
  timeservice.py     核心：1s 取样、匹配/超时、样本年龄、LI 判定、恢复状态机、应答构造
  discipline.py      DisciplinedClock：连续不跳时、速率夹 [0.5,1.5] 的驯服钟
  ntp_server.py      下游 UDP 装配 + `python -m app.ntp_server` 独立入口
  ntp.py             48 字节 SNTP 编解码（新增 li/vn 参数，向后兼容）
  mock_server.py     模拟时源；新增运行时控制（停答/恢复/改偏移）+ 可选 HTTP 控制面
  clock.py           旧的可拨动模拟墙钟（与样本年龄/授时钟分离）
  probe.py           旧双路探测（保留）
  settings.py        环境变量配置（保留 NTP_A/B_*，新增 NTP_UPSTREAM_* 等）
scripts/
  ntp_query.py       标准库 NTP 客户端（人类可读 / --json）
demo.sh              新演示：停答过期 + 拨钟不续期 + 时源落后恢复（9 项断言）
demo_probe.sh        旧演示：两路回包之间拨钟
tests/               46 个 pytest 用例（旧 13 + 新 33）
docker-compose.yml   api(API+NTP) + ntp-source(被控主时源) + ntp-a/ntp-b(旧探测)
```

---

## 3. Docker Compose 启动与请求示例

```bash
docker compose up --build -d
docker compose ps
```

宿主机 123/8000 被占用时可换宿主端口（容器内仍是 123/8000）：

```bash
NTP_HOST_PORT=8123 API_HOST_PORT=18000 ./demo.sh   # demo 自动读 NTP_PORT/BASE_URL
# 或： NTP_HOST_PORT=8123 docker compose up -d
```

### API 请求

```bash
# 同步状态 + 样本年龄（核心契约）
curl -s localhost:8000/status | python3 -m json.tool --no-ensure-ascii

# 原始指标 / 最近样本
curl -s localhost:8000/metrics
curl -s localhost:8000/samples
```

`/status` 实测摘要（字段有多个命名别名，方便不同调用方）：

```json
{
  "synced": true,
  "status": "synced",
  "li": 0,
  "leap_indicator": 0,
  "has_sample": true,
  "sample_age_seconds": 0.214905,
  "offset_seconds": 0.029968,
  "rate": 1.030619,
  "slew_rate": 1.030619,
  "sample_count": 407,
  "timeout_count": 14,
  "downstream_queries": 17,
  "last_recovery_seconds": 4.000742,
  "recovery": {"eligible": false, "deadline_seconds": 8.0,
               "sample_error_limit_seconds": 2.0},
  "thresholds": {"sample_interval_seconds": 1.0, "sample_timeout_seconds": 1.0,
                 "max_age_seconds": 5.0, "sync_tolerance_seconds": 0.05,
                 "recovery_sample_limit_seconds": 2.0,
                 "recovery_deadline_seconds": 8.0, "min_rate": 0.5, "max_rate": 1.5}
}
```

未同步时：

```json
{"synced": false, "status": "unsynced", "li": 3, "leap_indicator": 3,
 "sample_age_seconds": 6.06, "reasons": ["sample_expired"], ...}
```

### NTP 请求

```bash
# 1) 仓库自带纯标准库客户端
python3 scripts/ntp_query.py 127.0.0.1 123
python3 scripts/ntp_query.py 127.0.0.1 123 --json

# 2) ntplib（支持 VN=3/4，实测可正确读到 leap=0/3）
python3 -c "import ntplib; r=ntplib.NTPClient().request('127.0.0.1',port=123,version=4); print(r.leap, r.stratum, r.offset)"

# 3) 系统工具（若已安装 ntpdate/sntp）
ntpdate -q 127.0.0.1
```

同步态输出：

```
NTP reply from 127.0.0.1:123
  LI=0 (none(synced))  VN=4 mode=4 stratum=2
  origin matched      : True
  offset(source-local): +0.000082 s
  rtt                 : 0.268 ms
```

失步后同一请求变为 `LI=3 (alarm(unsynchronized))`，但**仍有应答**。

### 模拟时源运行时控制（演示用）

compose 里主 API 会把控制请求透传给 `ntp-source:8001`：

```bash
curl -X POST localhost:8000/upstream/control -H 'Content-Type: application/json' \
  -d '{"responding": false}'                 # 停答（丢包）
curl -X POST localhost:8000/upstream/stop    # 等价快捷方式
curl -X POST localhost:8000/upstream/resume  # 恢复应答
curl -X POST localhost:8000/upstream/offset \
  -H 'Content-Type: application/json' -d '{"offset_seconds": -1.5}'  # 时源拨落后
# 也可直连控制面 localhost:8001：GET /control，POST /control|/stop|/resume|/offset
```

### 一键演示

```bash
./demo.sh
# 本地高端口等效跑法：
# BASE_URL=http://127.0.0.1:18020 NTP_PORT=12344 ./demo.sh
```

---

## 4. 本地无 Docker 试跑（本沙箱实际使用的方式）

```bash
pip install -r requirements-dev.txt

# 模拟时源：UDP/12320，控制 HTTP/18021
SERVER_PORT=12320 SERVER_OFFSET_SECONDS=0 SERVER_DELAY_SECONDS=0.05 \
  CONTROL_PORT=18021 python3 -m app.mock_server &

# 授时服务：API/18020，NTP UDP/12344
NTP_UPSTREAM_PORT=12320 NTP_LISTEN_PORT=12344 \
  SOURCE_CONTROL_PORT=18021 \
  uvicorn app.main:app --port 18020 &

BASE_URL=http://127.0.0.1:18020 NTP_PORT=12344 ./demo.sh
```

---

## 5. 实测结果（本环境真实运行，非推断）

> 本沙箱**没有 docker / docker compose 可执行文件**，因此 compose 未在这里
> 真正 `up`；已用 PyYAML 校验 `docker-compose.yml` 语法、静态核对 Dockerfile，
> 并用**同一套代码与容器 CMD** 以本地进程完整跑通下列结果（高端口仅为避开
> 共享网络命名空间里的端口冲突；compose 中两个容器各有独立网络栈，都用 123）。

### 5.1 自测：46 passed

```
$ python3 -m pytest -q
..............................................                           [100%]
46 passed in 8.27s
```

- 旧用例 13 个全部保持通过（报文编解码、墙钟、双路探测、超时、拨钟基准换算、HTTP）。
- 新增 `tests/test_discipline.py` 15 个：假单调钟确定性验证速率界、零跳变、
  5s 过期边界、50ms 阈值、2s 内初差的 8s 恢复参数化序列、查询/拨钟不续期、
  人工拨钟步进授时钟并触发告警。
- 新增 `tests/test_timeservice_integration.py` 5 个：真实 UDP mock 时源全流程
  （同步→停答→LI3→恢复）、时源跳偏、origin 不匹配丢弃、晚到应答超时不收、
  端口绑定失败不拖垮服务。
- 新增 `tests/test_status_api.py` 13 个：`/status` 契约、8 个路径别名、
  `/health` 旧字段、`/samples`、控制代理 502/400、拨钟接口。

### 5.2 `./demo.sh` 完整运行：退出码 0，9 项断言全过

启动即同步（第 3 个样本时）：

```
{'synced': True, 'li': 0, 'sample_age_seconds': 0.405,
 'offset_seconds': 7e-06, 'rate': 1.000007, 'sample_count': 3}
NTP: LI=0 ... offset +0.000082 s, rtt 0.268 ms
```

**停答至过期 + 下游 NTP 查询不续期**（age 每秒持续增长，到 ≥5s 立即 LI=3，
API 与 NTP 报文一致）：

```
  +1s  age= 1.65  API LI=0  NTP LI=0  queries=4
  +2s  age= 2.87  API LI=0  NTP LI=0  queries=5
  +3s  age= 4.08  API LI=0  NTP LI=0  queries=6
  +4s  age= 5.30  API LI=3  NTP LI=3  queries=7
  ✅ 样本年龄 >= 5s 且仍回包、LI=3
  ✅ API 与 NTP 报文均报告 LI=3
```

**倒拨模拟墙钟 10 万秒不续期**：

```
  拨钟前 age=5.456957s
  拨钟后 age=7.106829s LI=3
  年龄增量 +1.65s -> 符合单调钟计龄
  ✅ 倒拨墙钟 10 万秒不续期；✅ 拨钟后仍为 LI=3
```

在同步态额外实测了小幅拨钟的即时告警（拨钟会显式 step 授时钟，但不续期样本）：

```
POST /clock/adjust {"delta_seconds": 1.0}
  -> 立即 synced=false li=3 offset_seconds=-0.9951 reasons=['offset_exceeded']
再拨回 -1.0 并等一个样本 -> synced=true li=0 offset≈0.001
```

**时源落后 1.5s 后恢复：首个恢复样本 ≤2s，约 4s（从首样本）恢复 <8s**，
期间速率最低夹到 0.5、授时时间戳逐次严格向前：

```
  +1.3s offset=-1.215  rate=0.5
  +2.0s offset=-0.887  rate=0.5
  +3.3s offset=-0.306  rate=0.650
  +4.0s offset=-0.127  rate=0.895
  +5.3s synced=True offset=-0.029
  从恢复应答到 LI=0：5.3s；从首个恢复样本到同步：4.0007s（要求 <=8s）
  ✅ 8 秒内恢复同步
```

**时源偏移归零（向前跳 1.5s）**：下一个样本先检出并 LI=3，速率顶到 1.5，
约 4s 重新收敛：

```
  detect +0.5s LI=3 offset=1.335 rate=1.5
  recover +1.3s offset=0.673 rate=1.5
  recover +2.6s offset=0.168 rate=1.341
  recover +3.9s synced=True offset=0.036
  ✅ 本轮 last_recovery_seconds=4.0007s <= 8s
```

### 5.3 最坏情况：首个恢复样本正好差 2.0s（真实 1Hz UDP 全链路）

把在线时源偏移一次拨到 −2.0s 后实测，约 **4.94s**（从首次 LI=3 轮询计）
恢复 LI=0，与确定性递推的 ~5s 吻合，留有 3s 裕量：

```
+0.6s off -0.756 rate 0.5     # 首个样本已到并开始 0.5x 收敛
+2.4s off -0.828 rate 0.5
+3.7s off -0.295 rate 0.650
+4.9s off -0.064 rate 0.895
+5.5s synced li0 off -0.031   # 从首次 LI3 轮询 4.94s
```

### 5.4 真实 NTP 客户端 ntplib 兼容

```
vn=3 -> leap=0, stratum=2, offset=+0.0001s
vn=4 -> leap=0, stratum=2, offset=+0.0000s
```

失步态同一调用读到 `leap=3`，且不抛异常（仍有回包）。

---

## 6. 设计说明

- **三个钟分离**：
  1. `time.monotonic()`：样本年龄、取样截止，拨墙钟完全不影响；
  2. `WallClock`（旧）：可 `/clock/adjust` 步进的“模拟本机墙钟”，旧探测报告使用它；
  3. `DisciplinedClock`：真正写进 NTP 报文的授时，以单调钟为横轴 + 有界走速。
     样本到达时只改速率、零跳变；`/clock/adjust` 作为**人工显式拨钟**会让它整体
     step 一次（与“收到样本不跳时”不冲突），从而立刻触发 50ms 告警，之后再平滑拉回。
- **样本时差不用可能被拨的墙钟**：收包点时源时间
  `src(t4) = [t2 + t3 + (t4_mono - t1_mono)] / 2`，
  与标准 offset 公式等价，但 `t4−t1` 用单调钟差值，取样途中拨钟也不污染样本。
- **同步判定按题意用“最新样本外推的时源现在时间”**：
  `source_now = sample.src_at_recv + (mono_now − recv_mono)`，
  `|served_now − source_now| ≤ 50ms` 且 `age < 5s` 才同步。
- **恢复控制律**：每秒一个误差样本，`rate = clamp(1 + 0.7·e, 0.5, 1.5)`。
  饱和段以最大 0.5s/s 修正，接近零点时比例平滑收敛、不振荡。
- **传输与状态解耦**：`TimeService.handle_datagram()` 纯计算应答，UDP 协议壳很薄，
  测试可直接喂字节；API 进程内单例由 lifespan 启停，ASGI 裸调不会偷偷开端口。
- **绑定失败不致命**：UDP 123 因权限/占用绑不上时，`/status` 的
  `ntp_listener.listen_error` 给出原因，HTTP API 与取样器继续工作
  （本沙箱同网络栈内与 mock 抢 123 时实测到该降级路径）。

---

## 7. 未完成项 / 剩余工作 / 限制

- **Docker Compose 未在本环境真正 `up`**：沙箱无 docker CLI/daemon。
  已做：PyYAML 解析 compose、静态核对 Dockerfile/EXPOSE/上下文，并用与镜像
  完全相同的命令（`uvicorn app.main:app ...`、`python -m app.mock_server`）
  在本地进程跑通全部场景。建议在有 Docker 的机器上最后执行一次
  `docker compose up --build -d && ./demo.sh` 做验收。
- 授时驯服的是**软件报告钟**（写进 NTP 报文的时间），不会去 step/slew
  操作系统自身时钟（不需要 root 能力，也避免污染宿主）。
- 只有**单上游**，未做多源选择、聚类、滤波、投票与 Cheney 频漂建模；
  控制律是简单比例律。
- 长时间停答期间走速保持失步前的值（仍在 [0.5,1.5]），未做“过期后缓慢回归
  1.0 速率”；稳定运行时该速率几乎为 1，故实测停答 20s 偏差仍可忽略。
- 未实现 NTP 对称/广播模式、认证（对称密钥/NTS）、Kiss-o'-Death、
  root delay/dispersion 动态更新；root delay/dispersion 字段当前为 0。
- `/upstream/control` 与状态 API 均无认证，仅适用于可信内网演示。
- 旧 `/probe` 与 `./demo_probe.sh` 所需的 `ntp-a`(+2.5s)/`ntp-b`(-1.2s)
  在 compose 中照常启动；新授时服务取样的是独立、可控的 `ntp-source`。
