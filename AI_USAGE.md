# AI_USAGE

> 記錄開發過程中使用的 AI 工具、用途，以及 AI 產生的程式碼出錯的案例。
> 錯誤案例在**發現當下**記錄，避免事後回憶失真；每一筆都附上修正 commit。

## 1. 使用的 AI 工具與用途

| 工具 | 用在哪些部分 | 人工把關方式 |
| --- | --- | --- |
| Claude（Anthropic） | 需求拆解與分階段開發計畫、技術選型討論、API 公約草稿、樣板程式碼（CRUD、schema、migration、前端頁面）、測試骨架、文件草稿 | 關鍵路徑（鎖位、限購、冪等、outbox、逾時 worker）逐行人工審查，並以併發測試驗證 |

TODO：若之後使用其他工具（如 GitHub Copilot、ChatGPT），在此補列。

## 2. AI 產生的程式碼有誤的案例（至少 3 處）

| # | 階段 / 檔案 | AI 原本寫了什麼 | 錯在哪裡 | 如何發現 | 如何修正 | 修正 commit |
| --- | --- | --- | --- | --- | --- | --- |
| 1 | P1 / `backend/alembic/versions/0001_initial_schema.py` | 把整份建表 SQL（數十條 `CREATE TABLE` / `CREATE INDEX`）以一次 `op.execute(UPGRADE_SQL)` 執行 | asyncpg 驅動使用 prepared statement，一次只能執行一條 SQL；整段送出會失敗：`cannot insert multiple commands into a prepared statement` | 在本機對真實 PostgreSQL 16 執行 `alembic upgrade head` 時直接報錯 | 新增 `_statements()` 依 `;\n` 切分並略過純註解區塊，逐條 `op.execute`；再以 `upgrade → downgrade → upgrade` 驗證可重複執行 | 於提交前修正（同 Phase 1 migration commit） |
| 2 | P1 / `proxy/nginx.conf` | upstream 只寫 `server api:8000;` 並搭配 `worker_processes auto`，宣稱 Nginx 會在 API 副本間輪流分配 | 每個 Nginx worker 各自維護輪詢位置；低流量時每個新連線落在不同 worker，而每個 worker 第一次都選第一台，結果請求全部打到同一個副本，多副本行為無從驗證 | 一鍵啟動後連打 4 次 `/healthz`，回傳的 `instance` 全部相同 | upstream 加上 `zone api_backend 64k;`，讓所有 worker 共用輪詢狀態；再次連打確認 `instance` 交替出現 | 於提交前修正（同 Phase 1 infra commit） |
| 3 | P2 / `backend/app/auth/service.py` `update_user` | 為了「不可移除最後一位 Admin」，先 `SELECT ... FOR UPDATE` 鎖住目標使用者，**之後**才取得 advisory lock 再計算 Admin 人數 | 兩位 Admin 同時互相降級時死結：A 的交易鎖住 B 的資料列，B 的交易鎖住 A 的資料列並持有 advisory lock；B 寫稽核紀錄時外鍵檢查要對 A（actor）取得共享鎖而被擋，A 又在等 advisory lock。PostgreSQL 回報 `deadlock detected`，API 回 500 | 自己寫的併發測試 `test_two_admins_demoting_each_other_at_once_leaves_one_admin` 第一次執行就失敗，錯誤訊息明確指出兩個程序互等 | 把 advisory lock 移到交易**最開頭**、任何資料列鎖之前；並在鎖內再確認操作者仍是 Admin。重跑該測試 50 次全部通過 | 於提交前修正（同 Phase 2 auth commit） |
| 4 | P3 / `backend/app/events/service.py` `list_events` | keyset 分頁把 cursor 內的時間字串直接以 `CAST(:after_v AS timestamptz)` 傳給 SQL | asyncpg 依 CAST 推斷參數型別為 timestamptz，要求傳入 Python `datetime`，收到字串就拋 `DataError`；結果只要翻到第二頁就回 500 | `test_paging_while_events_are_created_has_no_duplicates_or_gaps` 在取第二頁時失敗 | 解碼 cursor 時先 `datetime.fromisoformat()` 轉型，格式不符回 422 `INVALID_CURSOR`；移除 SQL 端的 CAST | 於提交前修正（同 Phase 3 events commit） |

### 預先列出的高風險觀察點

開發時特別檢查 AI 是否寫出以下常見錯誤，一旦出現即記入上表：

- 用 Python `round()` 計算服務費（銀行家捨入，50.5 會變 50）。
- 限購以「先 SELECT 計數、再 INSERT」實作，兩者不在同一個原子操作內。
- 列表分頁使用 OFFSET，資料持續寫入時會重複或遺漏。
- 鎖位逾時用應用程式的 `datetime.now()` 判斷，而非資料庫時鐘。
- 把各副本的 p99 直接平均成全系統 p99。
- Excel 匯出一次把所有訂單載入記憶體。
- 配位先把空位讀進記憶體再挑選，未在資料庫內鎖定。
- 冪等紀錄在處理完成後才寫入，導致並行重送時重複執行。

## 3. 心得

TODO(P10)：AI 最有幫助與最需要小心的地方。
