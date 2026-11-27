#!/usr/bin/env bash
# 罚席 API 改判演示脚本。
# 前提：服务已在 $BASE_URL（默认 http://localhost:8000）运行，且数据库为空
#      （指令号按 1..5 顺序演示；如需重跑请先清空数据：
#       docker compose down -v && docker compose up -d --build）
set -euo pipefail

BASE="${BASE_URL:-http://localhost:8000}"

pp() { python3 -m json.tool --no-ensure-ascii 2>/dev/null || cat; }

req() { # req METHOD PATH [JSON]
  local method="$1" path="$2" body="${3:-}"
  echo
  echo "==> $method $path ${body}"
  if [ -n "$body" ]; then
    curl -sS -X "$method" "$BASE$path" -H 'Content-Type: application/json' -d "$body"
  else
    curl -sS -X "$method" "$BASE$path"
  fi | pp
}

echo "########## 1. 比赛开始，登记三张两分钟罚单（C 排队）"
req POST /clock '{"second": 0}'
req POST /penalties '{"player": "17", "second": 0}'    # 罚单1：0-120 计时
req POST /penalties '{"player": "24", "second": 10}'   # 罚单2：10-130 计时
req POST /penalties '{"player": "9",  "second": 20}'   # 罚单3：排队

echo
echo "########## 2. 对方 50 秒进球：最早开始计时的 17 号提前结束，9 号递补"
req POST /goals '{"second": 50}'                        # -> 放人指令1（17号，50秒）
req GET  /releases/pending

echo
echo "########## 3. 罚席凭指令号 1 确认 17 号离席（记 55 秒，提前放人）"
req POST /releases/1/confirm '{"second": 55}'

echo
echo "########## 4. 误记进球：80 秒又登记一个对方进球（实际没进）"
req POST /goals '{"second": 80, "note": "误记"}'        # -> 放人指令2（24号，80秒）
echo
echo "########## 5. 90 秒对方又进一个（有效）：9 号提前结束"
req POST /goals '{"second": 90}'                        # -> 放人指令3（9号，90秒）
req GET  /releases/pending

echo
echo "########## 6. 100 秒：撤销 80 秒的误记进球（登记改判，尚未生效）"
req POST /goals/2/revoke '{"second": 100}'              # 预览生效后的待放名单

echo
echo "########## 7. 改判生效前：原待放名单照常可查、可确认"
req GET  /releases/pending                              # 仍是指令 2、3
req POST /releases/2/confirm '{"second": 105}'          # 24号已按原指令离场（事实保留）

echo
echo "########## 8. 110 秒：改判生效 —— 按原时刻重算，未确认指令换发"
req POST /reversals/1/apply '{"second": 110}'           # 指令3作废，换发指令4（9号）

echo
echo "########## 9. 用旧指令号 3 确认 -> 409 退回；用新指令号 4 确认 -> 成功"
req POST /releases/3/confirm '{"second": 111}'
req POST /releases/4/confirm '{"second": 115}'

echo
echo "########## 10. 再登记一张罚单并服满：对比非提前放人记录"
req POST /penalties '{"player": "5", "second": 120}'    # 罚单4：120-240
req POST /clock '{"second": 240}'                       # -> 放人指令5（5号，到期）
req POST /releases/5/confirm '{"second": 241}'

echo
echo "########## 11. 核对：罚时、待放名单、离席记录、全部指令"
req GET /penalties
req GET /releases/pending
req GET /departures
req GET /instructions

echo
echo "########## 演示完毕。可重启服务后再查 /state /penalties /departures 验证持久化："
echo "    docker compose restart && sleep 2 && curl -s $BASE/state | python3 -m json.tool"
