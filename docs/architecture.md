# 系統架構

> 更新至 Phase 9。標示「規劃」的資料流會在後續階段實作，並隨之更新本圖。

## 元件與資料流

```mermaid
flowchart LR
    subgraph Client["使用者端"]
        U["搶票使用者<br/>瀏覽器"]
        A["管理者<br/>監控後台"]
        K["壓測端 loadgen<br/>（Python，loadtest/）"]
    end

    subgraph Edge["入口"]
        P["Nginx proxy :8080<br/>負載平衡 · WebSocket 升級<br/>產生 / 傳遞 X-Request-ID"]
    end

    subgraph App["應用層"]
        API1["api 副本 1<br/>FastAPI"]
        API2["api 副本 2<br/>FastAPI"]
        W["worker<br/>座位匯入 · 逾時釋放 · outbox relay<br/>付款對帳 · 告警評估 · 指標與日誌批次寫入"]
        PM["payment-mock<br/>模擬金流"]
    end

    subgraph Data["資料層"]
        PG[("PostgreSQL 16<br/>唯一真實來源<br/>訂單 · 座位 · outbox · 日誌 · 指標")]
        R[("Redis 7<br/>憑證撤銷快取<br/>Pub/Sub 扇出 · 限流")]
    end

    U -- "HTTPS / WebSocket" --> P
    A -- "HTTPS / WebSocket" --> P
    K --> P
    P --> API1
    P --> API2
    API1 -- "交易：鎖位 + outbox 同一交易提交" --> PG
    API2 --> PG
    API1 -. "撤銷快取 · 訂閱推播" .- R
    API2 -. "撤銷快取 · 訂閱推播" .- R
    W -- "SKIP LOCKED 認領工作" --> PG
    W -- "依 seq 發布 outbox 事件<br/>hctm:event:{id}" --> R
    R -- "每副本一條訂閱<br/>扇出到 WebSocket" --> API1
    R -- "每副本一條訂閱" --> API2
    W -- "對帳：查詢付款狀態" --> PM
    API1 -- "每秒指標 · 日誌 COPY 批次寫入" --> PG
    PM -- "日誌 COPY 批次寫入" --> PG
    W -- "告警 → hctm:alerts" --> R
    W -- "逾時釋放座位" --> PG
    API1 -- "建立付款" --> PM
    PM -- "HMAC 簽章回呼（含重試）" --> P
```

## 關鍵資料流

1. **下單（已實作，P4）**：proxy → api → 冪等紀錄（短交易）→ 單一資料庫交易內完成「限購 advisory lock、鎖座位、寫訂單、寫座位事件與 outbox、完成冪等紀錄」→ 提交。正確性只由 PostgreSQL 保證。
2. **即時推送（已實作，P5）**：業務交易內取得活動的 `seq` 並寫入 `seat_events` 與 `outbox` → worker 的 relay（同一時間只有一個）依 `seq` 發布到 Redis 頻道 `hctm:event:{id}` → 每個 api 副本以**一條**訂閱接收，放入各 WebSocket 連線的有界佇列 → 客戶端依 `seq` 去重、偵測缺號，以 `since_seq` 或 `/seat-changes` 補齊；落後太多時收到 `resync_required` 重抓快照。登出、停權經 Redis 頻道 `hctm:auth` 通知各副本立即斷開該使用者的連線。
3. **付款（已實作，P4）**：api 先寫付款紀錄並提交，再呼叫 payment-mock → payment-mock 延遲後以 HMAC 簽章回呼經 proxy 送回 api（失敗會重試、偶爾重送）→ 條件式更新訂單狀態。逾時 worker 每秒以 `SKIP LOCKED` 釋放到期未付款的座位。回呼遺失時（API 掛掉、重試用盡），worker 的對帳任務每 5 秒向 payment-mock 查詢逾 10 秒仍 pending 的付款，以同一個冪等函式補上結果。
4. **監控（已實作，P6）**：每個 api 副本與 worker 在記憶體以牆鐘整秒分桶（請求數、4xx/5xx、延遲直方圖、連線數、業務計數），每秒寫一列到 `metrics_per_second`（`ON CONFLICT DO NOTHING` 防重複）→ 查詢時跨副本加總、合併直方圖再算分位數 → 每個副本每秒算一次，推給該副本的 Admin 連線。日誌經記憶體佇列以 `COPY` 批次寫入 `access_logs`。告警由 worker 或任一 api 副本評估（每輪選一個），寫入 `alerts` 後經 Redis `hctm:alerts` 推給所有副本的 Admin。
5. **座位匯入（已實作，P3）**：api 收檔、計算 SHA-256、建立 job 並存檔於 `import_files` → worker 以 `SKIP LOCKED` 認領 → 解析驗證 → `COPY` 進暫存表 → 單一交易寫入座位、錯誤報告與 job 狀態。進度另以短交易更新，並經同一條推播通道即時送到 WebSocket（`import_progress`）。
6. **追蹤（已實作，P6）**：proxy 產生或沿用 `X-Request-ID` → api 沿用，並存進訂單、付款、匯入 job → worker 處理這些工作時沿用原本的 id → payment-mock 收到並在回呼帶回。三個服務的日誌都寫入 `access_logs`，`GET /api/v1/admin/logs?request_id=` 依時間排序查出完整經過。
7. **報表（已實作，P7）**：api 以 server-side cursor 每批 2000 筆讀取已付款訂單 → 執行緒內以 XlsxWriter `constant_memory` 寫入暫存檔 → 串流回傳後刪除。摘要與區域彙總為 SQL 聚合。每個副本同時只跑一個匯出。
8. **操作介面（已實作，P8）**：nginx 直接提供 `proxy/html/` 的靜態檔（原生 ES modules，無建置步驟）。座位頁先取快照，再以 `since_seq` 連上 `/ws/events/{id}`，依 seq 套用、補洞、重連（`js/stream.js`，與 `watch.py` 同一套協議）。監控頁以一條 `/ws/admin/monitor` 接收每秒指標與告警。

## 服務一覽

| 服務 | 映像 / 建置 | 副本 | 對外埠 | 說明 |
| --- | --- | --- | --- | --- |
| `proxy` | nginx:1.28-alpine | 1 | 8080 | 前端靜態檔、`/api/`、`/ws/`、`/payment-mock/` |
| `api` | `backend/`（target `base`） | 2（`API_REPLICAS`） | — | 記憶體上限 512MB |
| `worker` | `backend/` | 1（`WORKER_REPLICAS`） | — | 可多副本，工作以 `SKIP LOCKED` 認領 |
| `payment-mock` | `services/payment-mock/` | 1 | — | 經 proxy `/payment-mock/` 存取 |
| `migrate` | `backend/` | 一次性 | — | `alembic upgrade head` + 建立測試帳號 |
| `postgres` | postgres:16-alpine | 1 | 5433（除錯用） | 資料存於 volume `pgdata` |
| `redis` | redis:7-alpine | 1 | 6380（除錯用） | 不持久化；清空後系統仍正確 |
