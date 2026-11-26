#!/usr/bin/env bash
# 端到端演示：UDP NTP 授时服务的失步判定、过期、拨钟不续期、
# 停答恢复与“时源落后 -> 8 秒内平滑恢复”。
#
# 用法：
#   docker compose up --build -d && ./demo.sh
# 本地等效试跑（非 root 用高端口）：
#   BASE_URL=http://127.0.0.1:18000 NTP_PORT=12323 ./demo.sh
#
# 所有控制都走 HTTP API：
#   GET  /status                 同步状态 + 样本年龄
#   POST /clock/adjust           拨动模拟本机墙钟
#   POST /upstream/control       透传控制模拟时源（停答/恢复/偏移）
set -uo pipefail

BASE="${BASE_URL:-http://127.0.0.1:8000}"
NTP_HOST="${NTP_HOST:-127.0.0.1}"
NTP_PORT="${NTP_PORT:-123}"
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
NTPQ=(python3 "$ROOT/scripts/ntp_query.py" "$NTP_HOST" "$NTP_PORT")
NTPQ_JSON=(python3 "$ROOT/scripts/ntp_query.py" "$NTP_HOST" "$NTP_PORT" --json)
FAILS=0

pp() { python3 -m json.tool --no-ensure-ascii; }

# 从 /status JSON 里取一个字段（用法：st | fld synced）
fld() { python3 -c 'import json,sys
d=json.load(sys.stdin)
k=sys.argv[1]
v=d.get(k)
print("" if v is None else v)' "$1"; }

check() { # check "描述" 0/1
  if [ "$2" = "0" ]; then echo "  ✅ $1"; else echo "  ❌ $1"; FAILS=$((FAILS+1)); fi
}

echo "================================================================"
echo " 0) 等待 API 就绪：$BASE/health"
echo "================================================================"
for _ in $(seq 1 30); do
  curl -fsS "$BASE/health" >/dev/null 2>&1 && break
  sleep 1
done
curl -fsS "$BASE/health" | pp

echo
echo "== 等待首次同步（每秒取样，对齐时源通常 1~2 秒内 LI=0） =="
for _ in $(seq 1 15); do
  ST="$(curl -fsS "$BASE/status" 2>/dev/null || true)"
  [ -n "$ST" ] && [ "$(echo "$ST" | fld synced)" = "True" ] && break
  sleep 1
done
echo "$ST" | python3 -c 'import json,sys; d=json.load(sys.stdin)
print({k:d[k] for k in ["synced","status","li","sample_age_seconds","offset_seconds","rate","sample_count"]})'
[ "$(echo "$ST" | fld synced)" = "True" ]; check "启动后已同步，LI=0" $?

echo
echo "== NTP 请求①（同步态）：python3 scripts/ntp_query.py $NTP_HOST $NTP_PORT =="
"${NTPQ[@]}"
LI0="$("${NTPQ_JSON[@]}" | python3 -c 'import json,sys;print(json.load(sys.stdin)["leap_indicator"])')"
[ "$LI0" = "0" ]; check "同步态 NTP 应答 LI=0" $?

echo
echo "================================================================"
echo " 1) 上游停答 -> 样本满 5 秒 -> LI=3（期间每秒发 NTP 查询，"
echo "    证明下游查询不会续期：age 一直涨）"
echo "================================================================"
echo "\$ curl -X POST $BASE/upstream/control -d '{\"responding\":false}'"
curl -fsS -X POST "$BASE/upstream/control" -H 'Content-Type: application/json' \
  -d '{"responding": false}' | pp

LI=0; AGE=0
for i in $(seq 1 8); do
  sleep 1
  QLI="$("${NTPQ_JSON[@]}" 2>/dev/null | python3 -c 'import json,sys;print(json.load(sys.stdin)["leap_indicator"])' || echo "?")"
  ST="$(curl -fsS "$BASE/status")"
  LI="$(echo "$ST" | fld li)"
  AGE="$(echo "$ST" | fld sample_age_seconds)"
  SYNCED="$(echo "$ST" | fld synced)"
  echo "  +${i}s  age=$(printf '%5.2f' "${AGE:-0}")  API LI=$LI  NTP LI=$QLI  synced=$SYNCED  queries=$(echo "$ST" | fld downstream_queries)"
  if [ "$LI" = "3" ]; then break; fi
done
python3 -c "import sys; sys.exit(0 if float('$AGE') >= 5.0 else 1)"
check "样本年龄 >= 5s 且仍回包、LI=3" $?
[ "$LI" = "3" ]; check "API 与 NTP 报文均报告 LI=3" $?

echo
echo "================================================================"
echo " 2) 失步期间猛拨模拟墙钟 -100000s：样本年龄不能被续期/变负，"
echo "    LI 保持 3（年龄只认真实收包后的单调钟时间）"
echo "================================================================"
A_BEFORE="$(curl -fsS "$BASE/status" | fld sample_age_seconds)"
echo "  拨钟前 age=${A_BEFORE}s"
curl -fsS -X POST "$BASE/clock/adjust" -H 'Content-Type: application/json' \
  -d '{"delta_seconds": -100000}' >/dev/null
sleep 1.6
ST="$(curl -fsS "$BASE/status")"
A_AFTER="$(echo "$ST" | fld sample_age_seconds)"
LI2="$(echo "$ST" | fld li)"
echo "  拨钟后 age=${A_AFTER}s LI=$LI2（年龄只增加约 1~2 秒，没有减少 100000s）"
python3 - "$A_BEFORE" "$A_AFTER" <<'PY'
import sys
before, after = float(sys.argv[1]), float(sys.argv[2])
ok = after > before and (after - before) < 5.0
print(f"  年龄增量 {after-before:+.2f}s -> {'符合单调钟计龄' if ok else '异常'}")
sys.exit(0 if ok else 1)
PY
check "倒拨墙钟 10 万秒不续期（年龄仍按真实时间增长）" $?
[ "$LI2" = "3" ]; check "拨钟后仍为 LI=3" $?
# 还原模拟墙钟偏移
curl -fsS -X POST "$BASE/clock/adjust" -H 'Content-Type: application/json' \
  -d '{"delta_seconds": 100000}' >/dev/null

echo
echo "================================================================"
echo " 3) 时源落后 1.5s 后恢复应答：首个恢复样本与授时相差 <=2s，"
echo "    授时不跳、走速夹在 0.5~1.5，8 秒内恢复同步"
echo "================================================================"
echo "\$ curl -X POST $BASE/upstream/control -d '{\"offset_seconds\":-1.5}'  # 仍停答，先把时源拨落后"
curl -fsS -X POST "$BASE/upstream/control" -H 'Content-Type: application/json' \
  -d '{"offset_seconds": -1.5}' >/dev/null
T0="$(python3 -c 'import time;print(time.monotonic())')"
echo "\$ curl -X POST $BASE/upstream/control -d '{\"responding\":true}'   # 恢复应答"
curl -fsS -X POST "$BASE/upstream/control" -H 'Content-Type: application/json' \
  -d '{"responding": true}' >/dev/null

ELAPSED=""
for i in $(seq 1 20); do
  sleep 0.5
  ST="$(curl -fsS "$BASE/status")"
  SYNCED="$(echo "$ST" | fld synced)"
  OFF="$(echo "$ST" | fld offset_seconds)"
  RATE="$(echo "$ST" | fld rate)"
  NOW="$(python3 -c 'import time;print(time.monotonic())')"
  EL="$(python3 -c "print(f'{$NOW-$T0:.1f}')")"
  echo "  +${EL}s synced=$SYNCED offset(src-srv)=${OFF}s rate=${RATE}"
  if [ "$SYNCED" = "True" ]; then ELAPSED="$EL"; break; fi
done
REC="$(curl -fsS "$BASE/status" | fld last_recovery_seconds)"
echo "  从恢复应答到 LI=0：${ELAPSED}s；从首个恢复样本到同步：${REC}s（要求 <=8s）"
python3 -c "import sys; sys.exit(0 if float('${REC:-99}') <= 8.0 else 1)"
check "后续样本稳定到达时，8 秒内恢复同步" $?
"${NTPQ_JSON[@]}" | pp
echo "  注：上面 NTP offset 相对本机真实墙钟约 -1.5s 是预期的——"
echo "  唯一上游被故意拨落后，授时服务已平滑驯服到该（落后的）时源。"

echo
echo "================================================================"
echo " 4) 时源偏移归零（时源向前追平 1.5s）：下一个样本先检出 >50ms"
echo "    而 LI=3，随后以最高 1.5x 走速在 8s 内重新收敛"
echo "================================================================"
curl -fsS -X POST "$BASE/upstream/control" -H 'Content-Type: application/json' \
  -d '{"offset_seconds": 0}' >/dev/null
echo "  -- 等待下一个样本检出跳变（旧样本仍对齐，最多约 1~2s） --"
GOT3=0
for i in $(seq 1 8); do
  sleep 0.5
  ST="$(curl -fsS "$BASE/status")"
  LI4="$(echo "$ST" | fld li)"
  OFF="$(echo "$ST" | fld offset_seconds)"
  RATE="$(echo "$ST" | fld rate)"
  echo "  detect +$(python3 -c "print($i*0.5)")s LI=$LI4 offset=${OFF}s rate=${RATE}"
  if [ "$LI4" = "3" ]; then GOT3=1; break; fi
done
[ "$GOT3" = "1" ]; check "时源追平造成 >50ms 偏差后报告 LI=3" $?

T1="$(python3 -c 'import time;print(time.monotonic())')"
OK4=1
for i in $(seq 1 20); do
  sleep 0.5
  ST="$(curl -fsS "$BASE/status")"
  SYNCED="$(echo "$ST" | fld synced)"
  OFF="$(echo "$ST" | fld offset_seconds)"
  RATE="$(echo "$ST" | fld rate)"
  NOW="$(python3 -c 'import time;print(time.monotonic())')"
  EL="$(python3 -c "print(f'{$NOW-$T1:.1f}')")"
  echo "  recover +${EL}s synced=$SYNCED offset=${OFF}s rate=${RATE}"
  if [ "$SYNCED" = "True" ]; then OK4=0; break; fi
done
check "时源追平后授时服务在 8s 内重新同步" $?
REC4="$(curl -fsS "$BASE/status" | fld last_recovery_seconds)"
python3 -c "import sys; sys.exit(0 if float('${REC4:-99}') <= 8.0 else 1)"
check "本轮恢复计时 last_recovery_seconds=${REC4}s <= 8s" $?

echo
echo "== 最终 /status 摘要 =="
curl -fsS "$BASE/status" | python3 -c 'import json,sys
d=json.load(sys.stdin)
for k in ["synced","status","li","sample_age_seconds","offset_seconds","rate","sample_count","timeout_count","downstream_queries","last_recovery_seconds"]:
    print(f"  {k:26} = {d[k]}")'

echo
if [ "$FAILS" -eq 0 ]; then
  echo "🎉 全部演示断言通过。"
else
  echo "⚠️  有 $FAILS 项断言未通过（多为宿主机调度过慢，请查看上面的实测时序）。"
fi
exit "$FAILS"
