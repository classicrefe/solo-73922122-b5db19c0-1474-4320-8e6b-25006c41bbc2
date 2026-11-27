# 改判演示

`demo.sh` 针对**空数据库**演示完整的改判流程（指令号按 1..5 顺序）：

```bash
docker compose up -d --build          # 启动服务（首次）
BASE_URL=http://localhost:8000 bash demo/demo.sh
# 重跑前清空数据：docker compose down -v && docker compose up -d --build
```

## 演示剧本

| 步骤 | 请求 | 预期结果 |
|---|---|---|
| 1 | `POST /clock {0}`；`POST /penalties` 17号@0、24号@10、9号@20 | 17号计时 0–120，24号计时 10–130，9号排队 |
| 2 | `POST /goals {50}` | 最早开始计时的 17 号提前结束 → 指令 1；9 号 50 秒递补 |
| 3 | `POST /releases/1/confirm {55}` | 17 号 55 秒离席，`early_release=true` |
| 4 | `POST /goals {80}`（误记） | 24 号提前结束 → 指令 2 |
| 5 | `POST /goals {90}`（有效） | 9 号提前结束 → 指令 3 |
| 6 | `POST /goals/2/revoke {100}` | 改判登记（未生效）；预览：剔除误记后 90 秒的有效进球会落到 24 号头上 |
| 7 | `GET /releases/pending`；`POST /releases/2/confirm {105}` | 生效前仍看到原名单（指令 2、3）；24 号按原指令离场，记录保留 |
| 8 | `POST /reversals/1/apply {110}` | 改判生效：指令 3 作废，按新名单换发指令 4（9 号，90 秒）。注意：因为 24 号在第 7 步已确认离场（事实冻结），90 秒的进球改落到 9 号，与第 6 步预览不同——预览是登记时刻的快照 |
| 9 | `POST /releases/3/confirm {111}` → **409**；`POST /releases/4/confirm {115}` → 成功 | 旧指令号被退回；新指令号确认 9 号离席 |
| 10 | `POST /penalties` 5号@120；`POST /clock {240}`；`POST /releases/5/confirm {241}` | 5 号服满 120 秒到期 → 指令 5；`early_release=false` 对比提前放人 |
| 11 | `GET /penalties` `/releases/pending` `/departures` `/instructions` | 罚时、待放名单（空）、离席记录（3 条提前 + 1 条服满）、指令 3 已作废 |

## 重启持久化验证

```bash
docker compose restart
sleep 2
curl -s http://localhost:8000/state | python3 -m json.tool   # 比赛秒、罚时、离席记录仍在
```
