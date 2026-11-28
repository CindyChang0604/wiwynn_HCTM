# 高併發活動搶票與即時監控平台（wiwynn_HCTM）

> 狀態：功能、測試與壓測已完成（429 個測試通過；壓測與一致性檢查結果見 [`LOADTEST.md`](LOADTEST.md)）。尚未處理的限制列在文末的「已知問題與未完成項目」。

## 專案介紹

熱門演唱會在指定時間開賣，數千名使用者在同一秒湧入搶購有限座位。本專案提供：

- **活動搶票平台**：活動與座位管理、批量匯入座位、指定座位或由系統配位、鎖位、模擬金流付款、即時座位圖。
- **即時流量監控與分析後台**：每秒更新的 RPS、p50/p95/p99 延遲、錯誤率、即時連線數，告警、依 `request_id` 追蹤跨服務日誌、銷售 Excel 報表。

設計重點是**正確性可被證明**：同一座位不會賣兩次、每人同活動最多 4 張、重試不會重複下單、登出或停用後憑證立即失效、程序中斷後系統會自行收斂。

## 技術棧

| 層 | 技術 |
| --- | --- |
| 後端 | Python 3.12、FastAPI、SQLAlchemy 2.0（async）、Alembic、Pydantic v2 |
| 資料庫 | PostgreSQL 16（訂單與座位狀態的唯一真實來源） |
| 快取 / 訊息 | Redis 7（憑證撤銷快取、推播扇出、限流） |
| 背景工作 | asyncio worker，佇列存於 PostgreSQL（`SKIP LOCKED`） |
| 即時推送 | WebSocket |
| 前端 | 原生 JavaScript（ES modules）、Canvas 座位圖與圖表；無建置步驟、無外部套件（[ADR 0002](docs/adr/0002-frontend-without-build.md)） |
| 反向代理 | Nginx |
| 測試 / 壓測 | pytest；壓測為 Python asyncio + aiohttp（`loadtest/`，以容器執行） |
| 部署 | Docker、Docker Compose |

選型理由見 [`docs/adr/0001-tech-stack.md`](docs/adr/0001-tech-stack.md)。

## 系統架構

```mermaid
flowchart LR
    C["瀏覽器 / 壓測端"] --> P["Nginx :8080"]
    P --> A1["api 副本 1"] & A2["api 副本 2"]
    A1 & A2 --> PG[("PostgreSQL<br/>唯一真實來源")]
    A1 & A2 -.-> R[("Redis<br/>快取 · 推播扇出")]
    W["worker"] --> PG
    W -.-> R
    A1 & A2 --> PM["payment-mock"]
    PM -- "回呼" --> P
```

完整元件說明與資料流見 [`docs/architecture.md`](docs/architecture.md)。

## 快速開始（Docker）

需求：Docker Desktop（含 Docker Compose v2.24 以上）。

```bash
cp .env.example .env        # 選用；不建立也能以預設值啟動
docker compose up -d --build
```

第一次建置約需 1–3 分鐘。啟動後：

| 網址 | 內容 |
| --- | --- |
| <http://localhost:8080> | 操作介面：搶票、我的訂單、活動管理；管理者另有監控、使用者、訂單、日誌 |
| <http://localhost:8080/api/v1/docs> | API 互動式文件（Swagger UI） |
| <http://localhost:8080/api/v1/redoc> | API 文件（ReDoc） |
| <http://localhost:8080/readyz> | 就緒檢查（資料庫與 Redis 皆可連線時回 200） |

確認狀態：

```bash
docker compose ps           # 所有服務應為 running / healthy，migrate 為 exited (0)
curl http://localhost:8080/readyz
```

常用指令（完整清單見 [`Makefile`](Makefile)）：

```bash
make logs     # 追蹤所有服務日誌（JSON 格式，含 request_id）
make down     # 停止服務（保留資料）
make reset    # 停止服務並刪除資料庫 volume
make psql     # 進入資料庫
```

## 本地運行步驟（不使用 Docker 執行後端）

適合開發時快速重啟 API。資料庫與 Redis 仍以 Docker 啟動：

```bash
docker compose up -d postgres redis
cd backend
python3.12 -m venv .venv && source .venv/bin/activate
pip install -r requirements-dev.txt
export DATABASE_URL=postgresql+asyncpg://hctm:hctm@localhost:5433/hctm
export REDIS_URL=redis://localhost:6380/0
alembic upgrade head
python -m app.seed
uvicorn app.main:app --reload --port 8000   # API：http://localhost:8000/api/v1/docs
python -m app.worker.main                    # 另開終端機啟動 worker
```

## API 文件

- 設計公約與端點清單：[`docs/API_CONVENTIONS.md`](docs/API_CONVENTIONS.md)
- 互動式文件：啟動後開啟 <http://localhost:8080/api/v1/docs>（ReDoc：<http://localhost:8080/api/v1/redoc>）
- OpenAPI 規格：<http://localhost:8080/api/v1/openapi.json>

## 測試帳號

`docker compose up` 時由 `migrate` 容器自動建立（已存在則略過，不會重設密碼）。可在 `.env` 的 `SEED_*` 參數修改：

| 角色 | 帳號 | 密碼 | 可以做什麼 |
| --- | --- | --- | --- |
| Admin | `admin@hctm.local` | `Admin#2026` | 管理所有活動與訂單、使用者管理、監控後台 |
| User | `user@hctm.local` | `User#2026` | 建立活動、匯入座位、鎖位與付款；只能改自己的活動、看自己的訂單與活動報表 |
| Viewer | `viewer@hctm.local` | `Viewer#2026` | 只能瀏覽活動、座位與所有活動報表 |

**示範活動**：第一次啟動時，系統另外以 `user@hctm.local` 的名義建立 3 個活動，一進網站就有內容可看（表演者為虛構，場館為真實地點）：

| 活動 | 狀態 | 座位 | 用途 |
| --- | --- | --- | --- |
| 霧島樂團《潮汐之間》2027 巡迴演唱會－台北站 | 開賣中 | 500 席、3 區 | 直接選位、下單、付款，看即時座位圖 |
| 冬夜．布拉姆斯－北辰室內樂團 2027 新春音樂會 | 已發布，啟動約 3 小時後開賣 | 340 席、3 區 | 「下一場開賣」倒數 |
| 舞台劇《末班車之後》2027 加演場 | 草稿 | 尚未匯入（區域 A、B、C） | 在「我的活動」匯入 `samples/seats_small.csv` 後發布 |

開賣時間以第一次啟動的時間計算。之後重新啟動不會再建立，刪除後也不會補回；`APP_ENV=production` 或 `SEED_DEMO_EVENTS=false` 時不建立。要重新產生：`make reset` 後再 `docker compose up -d --build`。

在 API 文件中試用：開啟 <http://localhost:8080/api/v1/docs> → `POST /api/v1/auth/login` 取得 `access_token` → 右上角 **Authorize** 貼上 token。

```bash
TOKEN=$(curl -s -X POST http://localhost:8080/api/v1/auth/login \
  -H 'Content-Type: application/json' \
  -d '{"email":"admin@hctm.local","password":"Admin#2026"}' | python3 -c 'import sys,json;print(json.load(sys.stdin)["access_token"])')
curl -s http://localhost:8080/api/v1/auth/me -H "Authorization: Bearer $TOKEN"
```

## 操作介面（五分鐘導覽）

打開 <http://localhost:8080>，用上方「測試帳號」登入。

介面分成兩區，共用同一次登入（User 既會買票也會辦活動，所以不拆成兩個網站）：

| 區域 | 頁面 | 誰看得到 |
| --- | --- | --- |
| **前台：搶票平台** | 活動（只列已發布的活動）、座位圖與下單、我的訂單 | 活動：所有角色；下單與我的訂單：User、Admin |
| **後台：管理與監控** | User：我的活動（含草稿）、匯入座位、銷售報表；Admin：活動管理、監控、使用者、訂單、日誌 | User、Admin |

上方選單以「後台」分隔兩區；進入後台頁面時，頂端會出現「管理後台」色帶。權限由後端檢查，選單只是對應顯示。

| 想看什麼 | 怎麼做 |
| --- | --- |
| 即時座位圖 | 用 `user@hctm.local` 登入 → 活動 → 示範的開賣中演唱會。開兩個瀏覽器視窗看同一個活動，一邊下單，另一邊約 0.1 秒內就會變色 |
| 下單與付款 | 在座位圖點選座位（最多 4 張），或切到「依區域配位」→ 下單 → 結帳頁有保留倒數 → 「模擬付款成功／失敗」→ 等待金流回呼 |
| 活動管理 | 「我的活動」→ 打開示範的草稿舞台劇（或自己建立活動）→ 上傳 `samples/seats_small.csv`（可看到進度條與錯誤報告）→ 發布 → 下載銷售報表 |
| 即時監控與告警 | 用 `admin@hctm.local` 登入 → 監控：每秒 RPS、p50/p95/p99、錯誤率、連線數、業務指標；告警會即時跳出，可按「確認處理中」 |
| 一個請求的完整經過 | 管理者 → 日誌：輸入任一回應的 `X-Request-ID`，依時間列出 API、worker、模擬金流的日誌 |
| 使用者管理 | 管理者 → 使用者：改角色或停用，該使用者的登入立即失效 |

座位圖用 Canvas 繪製，一萬個座位只有一個元素。即時更新依 `seq` 套用、去重、補洞，斷線會自動重連並補回漏掉的變更（DESIGN.md Q4.2）。

前端單元測試（需要 Node 18 以上）：

```bash
make test-frontend      # 等同 node --test proxy/tests/*.test.mjs
```

## 座位匯入

- 支援 CSV 與 JSON，欄位為 `zone_code,row_label,seat_number`；單檔上限 20MB、100,000 列。超過 20MB 或 CSV 超過 10 萬列時，上傳當下即拒絕（413／422）；JSON 的列數由背景 job 檢查。
- 上傳後立即回 `202` 與 job，由背景 worker 匯入；以 `GET /api/v1/seat-imports/{id}` 查看進度，或在該活動的 WebSocket 即時收到 `import_progress`。
- 模式：`all_or_nothing`（預設，任何一列錯誤就整批不匯入）、`skip_invalid`（匯入合格列並回報錯誤列）。
- 錯誤報告附原始列號與原因：`GET /api/v1/seat-imports/{id}/errors`（分頁 JSON），或 `GET /api/v1/seat-imports/{id}/errors.csv` 下載完整 CSV（可直接用 Excel 開啟）。
- 同一活動再次上傳內容相同的檔案，回 `200` 與原本的 job，不會重複匯入。
- 範例檔與完整操作步驟見 [`samples/README.md`](samples/README.md)。

## 購票流程

1. `POST /api/v1/events/{id}/orders`（標頭 `Idempotency-Key`）：指定座位 `{"seat_ids": [...]}` 或由系統配位 `{"zone_code": "A", "quantity": 2}`，每筆 1–4 張、每人每活動最多 4 張。成功即鎖位（預設 10 分鐘，`SEAT_HOLD_SECONDS`）。
2. `POST /api/v1/orders/{id}/payments`：向模擬金流付款，結果以回呼通知，約 0.5 秒後 `GET /api/v1/orders/{id}` 會看到 `paid`。可帶 `{"outcome": "failure"}` 模擬付款失敗。
3. 逾時未付款由背景 worker 自動釋放座位；未付款訂單可 `POST /api/v1/orders/{id}/cancel` 取消。
4. 服務費為票價總和 5%，四捨五入至整數元。

如何保證座位不會賣兩次、限購不會被繞過、重試不會重複下單，見 [`DESIGN.md`](DESIGN.md) Q1–Q3；拿掉保護後測試會失敗的演練見 [`docs/drills/`](docs/drills/README.md)。

## 銷售報表

`GET /api/v1/events/{id}/reports/sales.xlsx?tz=Asia/Taipei` 下載 Excel，三張工作表：摘要、區域彙總、訂單明細。

- 只計已付款訂單。
- 時間依 `tz` 轉換，預設 `REPORT_TIMEZONE`，表頭標明時區。
- 金額為數值格式。
- Admin、Viewer 可匯出所有活動，User 只能匯出自己建立的活動。

50 萬筆訂單在 512MB 的 API 容器內約 55 秒完成，記憶體不隨訂單數成長（LOADTEST.md §3）。自行重現：

```bash
docker compose exec api python -m bench.seed_orders --orders 500000
docker compose exec api python -m bench.bench_report --event <印出的活動編號>
```

## 即時座位推播

座位每一次被鎖定、售出、釋放，都會即時推給所有正在觀看該活動的人（含 Viewer），匯入座位的進度也走同一條通道。

- 端點：`ws://localhost:8080/ws/events/{id}?token=<access_token>&since_seq=<seq>`
- 建議流程：先 `GET /api/v1/events/{id}/seats` 取得快照與 `seq`，再帶 `since_seq=<該 seq>` 連線；之後依 `seq` 套用變更，重複的丟棄、跳號的以 `GET /api/v1/events/{id}/seat-changes?since_seq=` 補齊。
- 訊息種類：`hello`、`seats`、`heartbeat`（每 5 秒，附最新 seq）、`import_progress`、`resync_required`（請重抓快照）。
- 關閉代碼：`4401` 未登入、token 無效或中途被登出／停權；`4404` 活動不存在或無權觀看；`1001` 伺服器關機，請重連。

在終端機直接觀看某個活動的推播（Ctrl+C 結束）：

```bash
docker compose exec api python -m app.realtime.watch --event 1 --email viewer@hctm.local --password 'Viewer#2026'
```

完整協議、順序保證、慢速客戶端的處理見 [`DESIGN.md`](DESIGN.md) Q4。

## 即時監控與告警

- `GET /api/v1/admin/metrics?seconds=60`（Admin）：所有 API 副本合計的每秒 RPS、錯誤率、p50 / p95 / p99、即時連線數與業務計數，附 10 秒摘要與各程序的存活、時鐘偏差。尚未收齊所有副本資料的秒標示 `partial`。
- `WS /ws/admin/monitor?token=`（Admin）：連上先收到 60 秒資料與進行中的告警，之後每秒推送最新指標，告警觸發或解除時立即推送。
- `GET /api/v1/admin/alerts`、`POST /api/v1/admin/alerts/{id}/ack`：告警列表與確認。規則包括 5xx 故障率、過載拒絕率（503 `SERVICE_BUSY`，與故障分開計算）、p99、下單量驟降、付款失敗率、付款卡住、待退款（付款成功但保留已過期）、outbox 積壓、逾時未釋放、程序停止回報、時鐘偏差、日誌丟棄；門檻見 `.env.example` 的 `ALERT_*`。監控頁另顯示累計待退款筆數。
- `GET /api/v1/admin/logs?request_id=<id>`（Admin）：一個請求在 API、worker、模擬金流留下的所有日誌，依時間排序。每個回應的 `X-Request-ID` 標頭就是它的 id。

存取日誌、應用程式日誌與每秒指標都以批次寫入資料庫（`access_logs`、`metrics_per_second`）。指標怎麼算、為什麼不平均 p99、副本時鐘不準時會怎樣，見 [`DESIGN.md`](DESIGN.md) Q6。

注入告警的演練（模擬「全是 200，但使用者付了款拿不到結果」）：

```bash
python3 scripts/drill_alert.py
```

## 故障演練（kill -9）

對執行中的 Docker Compose 以 SIGKILL 製造兩種部分失敗，並量測系統自行收斂的時間（需先有一個開賣中、尚有空位的活動）：

```bash
python3 scripts/drill_kill9.py
```

- 演練 A：付款進行中殺掉所有 API 副本，成功回呼送不進來；由 worker 的對帳任務向金流查詢後補上「已付款」。
- 演練 B：殺掉 worker（outbox relay），停機期間的座位變更在重啟後補推。

說明與結果見 [`DESIGN.md`](DESIGN.md) Q2。

## 壓測

整套系統啟動後，在專案根目錄執行（壓測端以容器執行，不需在本機安裝任何套件）：

```bash
./loadtest/run.sh a      # 情境 A：10,000 座位、3,000 人搶購 60 秒，結束後做一致性檢查
./loadtest/run.sh b      # 情境 B：2,000 條即時連線，量推播延遲與漏事件
./loadtest/run.sh all    # 兩個都跑
```

壓測期間座位保留時間會暫時改為 30 秒，結束後自動還原。結果寫在 `loadtest/results/`，說明見 [`LOADTEST.md`](LOADTEST.md)。壓測時請勿同時執行 `make test`，兩者會在同一台機器上搶 CPU。

## 執行測試

一行指令執行全部測試（單元、整合、併發），整合測試使用與正式環境相同的 PostgreSQL 16：

```bash
make test          # 等同 ./scripts/test.sh
```

傳參數給 pytest，例如只跑某些測試：

```bash
./scripts/test.sh -k schema -x
```

測試在獨立的 Docker Compose 專案中執行，每次執行各用一個專案（`hctm-test-<pid>`），資料庫放在記憶體（tmpfs），跑完自動清除（按 Ctrl+C 中斷也會清除），不影響開發中的資料；同時跑兩組測試也不會互相干擾。CI（GitHub Actions）執行同一個指令，並另外驗證 `docker compose up -d --build` 能一鍵啟動。

## 文件索引

| 文件 | 內容 |
| --- | --- |
| [`DESIGN.md`](DESIGN.md) | 設計問答 Q1–Q6、設計假設、替代方案與取捨 |
| [`AI_USAGE.md`](AI_USAGE.md) | AI 工具使用紀錄與錯誤案例 |
| [`LOADTEST.md`](LOADTEST.md) | 壓測情境 A／B、一致性檢查、瓶頸分析，以及匯入與報表的效能量測 |
| [`loadtest/`](loadtest/) | 壓測腳本（`run.sh` 一行重跑）、一致性檢查 SQL、原始結果 |
| [`samples/`](samples/) | 座位匯入範例檔（CSV、JSON、含錯誤的示範檔）與 curl 操作範例 |
| [`docs/API_CONVENTIONS.md`](docs/API_CONVENTIONS.md) | API 設計公約與端點清單 |
| [`docs/architecture.md`](docs/architecture.md) | 系統架構圖、元件與資料流 |
| [`docs/drills/`](docs/drills/README.md) | 拿掉保護機制的演練 patch 與失敗輸出（Q1.3） |
| [`scripts/drill_kill9.py`](scripts/drill_kill9.py) | kill -9 故障演練（Q2.2） |
| [`scripts/drill_alert.py`](scripts/drill_alert.py) | 告警注入演練（Q6.2） |
| [`.env.example`](.env.example) | 所有可調整參數與說明 |
| [`docs/adr/`](docs/adr/) | 架構決策紀錄（0001 技術選型、0002 前端不使用建置工具） |
| [`CONTRIBUTING.md`](CONTRIBUTING.md) | commit 與分支規範 |

## 已知問題與未完成項目

**容量**

- 在測試用的筆電上（Apple M3 8 核心，壓測端與被測端同機），3,000 人持續搶購 60 秒時約 46% 的請求被拒絕，幾乎都是過載時快速回應的 503 `SERVICE_BUSY`，不會讓使用者等到逾時。瓶頸是每個 API 副本只有一個 Python 程序（CPU 約 105%），資料庫已不是限制（[`LOADTEST.md`](LOADTEST.md) §8.11、§8.14）。
- 水平擴充需要更多核心：這台機器擴充到 4 個副本時整台 CPU 已滿，結果比 2 個副本差（§8.12）。在多核心機器上擴充的效果尚未實測。
- 每個 API 副本可改為多個 uvicorn worker 程序，但目前沒有實作：每個程序各自維護推播連線與每秒指標，需要另外驗證指標彙總與推播順序。

**功能**

- **沒有退款流程**：付款成功時若訂單已過期（座位已釋放），系統只把該筆付款標記為 `needs_refund`，需要人工處理；監控會統計這個數字（[`DESIGN.md`](DESIGN.md) Q1.2）。已付款的訂單也不能取消（假設 A14）。
- **不保證先到先得**：同一座位由誰買到，取決於誰先取得資料庫的列鎖，不一定是誰先送出請求（Q1.1）。
- **配位不保證相鄰**：系統依排號、座號挑選第一批空位（假設 A17）。
- 金流是模擬服務（`payment-mock`），沒有串接真實金流。
- **座位狀態變化事件的「批次寫入」**：存取日誌與每秒指標都經記憶體佇列批次寫入；座位事件則刻意不走跨請求的佇列，而是與座位變更在同一個交易內，以一條多列 `INSERT` 一次寫入該筆訂單的所有座位。這樣「座位變了就一定有事件」，推播補洞才可靠；代價是每筆下單多一條語句（[`DESIGN.md`](DESIGN.md) Q6.1）。

**部署與安全**

- PostgreSQL 與 Redis 各只有一個執行個體，沒有複本或自動切換。Redis 停止時訂單仍然正確（PostgreSQL 是唯一真實來源），憑證檢查改為直接查資料庫，但推播會暫停，直到 Redis 恢復後由 outbox 補送。
- 沒有設定 HTTPS；`.env.example` 中的 `JWT_SECRET`、`PAYMENT_CALLBACK_SECRET` 與測試帳號密碼只適合本機使用，正式部署前必須更換。
- 預設所有對外埠（HTTP 8080、PostgreSQL 5433、Redis 6380）只綁定 `127.0.0.1`。要讓其他機器連入，請設 `HTTP_BIND=0.0.0.0` 並同時設 `APP_ENV=production`：production 模式會拒絕預設或過短（< 24 字元）的密碼與金鑰，也不會建立測試用的 user / viewer 帳號。

**測試**

- 前端只有串流協議與版面計算的單元測試（`make test-frontend`），沒有瀏覽器端的自動化端對端測試；介面是以人工操作驗證。
