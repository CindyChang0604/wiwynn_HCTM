# ADR 0001：技術選型

- 狀態：已採用
- 日期：2026-11-27
- 範圍：整個專案（後端、資料庫、背景工作、前端、測試、壓測、部署）

## 背景

需求指定後端必須使用 FastAPI、部署必須使用 Docker Compose 並能以 `docker compose up -d --build` 一鍵啟動；資料庫自選，但必須是訂單與座位狀態的唯一真實來源。評分重點是「正確性能被證明」：不超賣、限購、冪等、憑證立即失效、部分失敗後收斂。開發時程上限 24 小時。

## 決策

| 項目 | 選擇 | 理由 |
| --- | --- | --- |
| 語言 / 執行環境 | Python 3.12 | FastAPI 指定；async 生態成熟 |
| Web 框架 | FastAPI + Uvicorn | 需求指定；內建 OpenAPI 文件 |
| 資料驗證 | Pydantic v2 | FastAPI 原生搭配 |
| 資料庫 | PostgreSQL 16 | 見下方「為何選 PostgreSQL」 |
| ORM / Driver | SQLAlchemy 2.0（async）+ asyncpg | 關鍵路徑可直接寫 SQL，其餘用 ORM 省時間 |
| Migration | Alembic | 與 SQLAlchemy 整合；PostgreSQL DDL 可包在交易內 |
| 快取 / 訊息 | Redis 7 | 憑證撤銷快取、Pub/Sub 推播扇出、限流計數；**不是**真實來源 |
| 背景工作 | 自寫 asyncio worker，佇列存在 PostgreSQL（`FOR UPDATE SKIP LOCKED`） | 匯入 job、outbox、逾時釋放都已在 DB，少一個 Celery/RabbitMQ 元件，故障時狀態只看 DB |
| 即時推送 | WebSocket（FastAPI 原生） | 雙向、可帶心跳與 seq；可壓測（情境 B） |
| 模擬金流 | 獨立 FastAPI 服務 `payment-mock` | 獨立容器才能展示跨服務 request_id 追蹤與回呼重送 |
| 反向代理 | Nginx | 負載平衡多個 API 副本、WebSocket 升級、注入 `X-Request-ID` |
| 前端 | ~~React + Vite + TypeScript~~ → 原生 JavaScript（ES modules），見 [ADR 0002](0002-frontend-without-build.md) | 生態成熟、AI 產生樣板效率高；座位圖用 Canvas |
| 圖表 | ~~Recharts~~ → Canvas 自繪，見 ADR 0002 | 監控後台每秒更新的折線圖 |
| Excel 匯出 | XlsxWriter（`constant_memory` 模式） | 逐列寫出、記憶體固定，滿足 50 萬筆 / 512MB |
| 密碼雜湊 | argon2（argon2-cffi） | 現行建議演算法 |
| 憑證 | 短效 JWT（含 `sid`、`ver`）+ 伺服端 `sessions` 表 + 使用者 `token_version` | 登出 / 停用 / 改角色可立即失效 |
| 測試 | pytest + pytest-asyncio + httpx | 整合測試連真實 PostgreSQL（同版本映像） |
| 壓測 | ~~k6~~ → Python asyncio + aiohttp（`loadtest/`，以容器執行），見下方說明 | 支援 HTTP 與 WebSocket，可做情境 A、B |
| 程式品質 | ruff（lint + format） | 快、設定少 |

## 為何選 PostgreSQL 而非 MySQL

1. **部分唯一索引**：`UNIQUE (seat_id) WHERE status IN ('pending_payment','paid')` 直接成為不超賣的最後防線；MySQL 需以 generated column 繞道。
2. **`UPDATE ... RETURNING`**：逾時釋放、狀態轉換可在單一語句完成並得知實際影響的列，重複執行的 worker 也安全；MySQL 需先 SELECT 再 UPDATE。
3. **交易層級 advisory lock**：`pg_advisory_xact_lock` 交易結束自動釋放，適合「限購檢查 + 寫入」的原子性；MySQL 的 `GET_LOCK` 為連線層級，搭配連線池容易殘留。
4. **鎖行為可預測**：預設 READ COMMITTED 不使用 gap lock，搭配 `SKIP LOCKED` 配位不易死鎖。
5. **周邊**：`COPY` 大量匯入、server-side cursor 串流匯出、`timestamptz`、交易式 DDL。

## 被捨棄的替代方案

- **MySQL 8**：可行，但上述 1–3 點需更多程式碼與解釋成本。
- **Celery + RabbitMQ / Redis 作為佇列**：多一個可能失敗的元件；佇列與 DB 狀態可能不一致，反而增加 Q2 的時間窗。
- **以 Redis 作為座位庫存真實來源（Lua 扣庫存）**：吞吐高，但需求明訂 DB 為唯一真實來源，且 Redis 與 DB 雙寫一致性是另一個難題。可作為未來的流量削峰層。
- **SSE 取代 WebSocket**：較簡單，但心跳、雙向重同步較不自然。

## 後果

- 正確性完全由 PostgreSQL 約束與交易保證；Redis 清空後系統仍正確，只是變慢。
- 背景工作吞吐受 DB 限制，需在壓測中觀察並記錄於 LOADTEST.md。

## 修訂：壓測工具改用 Python（Phase 9）

原案為 k6。實作時改用 Python asyncio + aiohttp（`loadtest/lt/`），理由：

1. **情境 B 的觀看者必須完整重現座位圖客戶端的協議**：依 seq 套用、丟棄重複、跳號以 HTTP 補洞、心跳揭露落後、`resync_required` 重抓快照、斷線以 `since_seq` 重連。後端已有同一套協議的 Python 參考實作（`backend/app/realtime/watch.py`）與測試，用同一種語言撰寫可以逐行對照，少一份要另外驗證的 JavaScript 版本。
2. **開發環境無法取得 k6 執行檔來驗證腳本**：無法先在開發環境跑通的腳本，不適合作為交付的重跑工具。Python 版本已在開發環境以縮小規模實際跑過（LOADTEST.md §8）。
3. **一行指令、免安裝**：壓測端以容器執行（`loadtest/Dockerfile`），使用者端只需要 Docker，與 k6 官方映像的使用方式相同。

代價：Python 單一程序的吞吐低於 k6，因此虛擬使用者分散到多個程序（預設 4 個），並在取樣中列出壓測端本身的 CPU，確認它不是瓶頸。

