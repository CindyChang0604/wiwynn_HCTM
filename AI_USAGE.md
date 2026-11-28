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
| 5 | P4 / `services/payment-mock/app.py` 付款頁 `GET /pay/{payment_id}` | 把網址中的 `payment_id` 直接以 f-string 放進回傳的 HTML | 反射型 XSS：`/pay/<script>…</script>` 會在瀏覽器執行任意腳本 | 自我審查「哪些輸出來自使用者輸入」時發現（尚未被測試覆蓋） | 以 `html.escape()` 處理所有放進 HTML 的值 | 於提交前修正（同 Phase 4 payment-mock commit） |
| 6 | P4 / `backend/app/worker/main.py` | AI 以「搜尋字串後替換」的方式把鎖位逾時任務 `expire_holds` 加進 worker 的任務清單，但搜尋的原文已被格式化工具改成單行，替換**靜默未生效**；接著 lint 的自動修正把變成「未使用」的 import 刪掉 | 逾時任務從未註冊：所有測試都直接呼叫 `expire_holds()` 所以全數通過（273 passed），但實際部署時**未付款的座位永遠不會釋放** | 同步檔案前比對使用者端的差異時，發現 `worker/main.py` 不在變更清單中；再以三個獨立程序（API、worker、模擬金流）跑端對端流程確認 | 補上任務註冊；新增 `tests/test_worker.py` 檢查任務清單本身（之後漏註冊會直接失敗）；端對端流程確認訂單在鎖位 3 秒後由 worker 釋放。此後每次以腳本修改檔案都先 `assert` 錨點存在 | 於提交前修正（同 Phase 4 worker commit） |
| 7 | P5 / `backend/tests/test_relay.py` | 驗證「多個 relay 同時執行不會重複發布」的測試：同一位買家連續下 10 筆單製造 10 則變更，再用 `while sum(results) < 10:` 反覆呼叫 relay 直到湊滿 10 則 | 每人每活動限購 4 張，第 5 筆起下單都失敗，只會有 4 則變更；`while` 迴圈永遠湊不滿 10，**測試卡住而不是失敗**，整個測試程序逾時 | 執行時整批測試超過 2 分鐘沒有結果；逐一單獨執行並加上逾時，定位到這個測試，印出每輪結果是 `[0, 4, 0, 0, 0 …]` | 改為直接呼叫 `record_seat_changes` 製造 10 則變更（不受限購影響）；等待迴圈一律改成有上限的 `for _ in range(N)`，讓錯誤以「失敗」呈現而不是「卡住」 | 於提交前修正（同 Phase 5 relay commit） |
| 8 | P7 / `backend/bench/bench_report.py` | 驗證報表列數時，以 1MB 為單位串流讀取工作表 XML，每段各自計算 `<row ` 出現次數後相加 | 跨在兩段交界的標籤不在任何一段內完整出現，因此被漏算。50 萬筆訂單的報表回報 449,998 列（實際 450,000），看起來像報表遺失資料 | 實測輸出的列數與已付款訂單數不符；在本機用同樣 50 萬筆資料重現，比對「每段各自計算」與「帶上前一段尾端再計算」兩種方法，前者 449,999、後者 450,000，與資料庫相同 | 每段讀取時帶上前一段的最後 4 個位元組（比標籤短，不會重複計算）；加入一個刻意讓標籤跨越交界的檢查 | 於提交前修正（同 Phase 7 bench commit） |
| 9 | P8 / `proxy/html/js/app.js`、`css/app.css` | ① 前端路由以整個 hash 比對路由表；② 樣式表把所有按鈕設為 `display: inline-block` | ① `#/admin/logs?request_id=…` 帶了查詢字串，比對不到路由，顯示「找不到頁面」，從其他頁連到日誌查詢的連結全部失效；② 作者樣式覆蓋了瀏覽器對 `[hidden]` 的 `display: none`，已無下一頁時「載入更多」按鈕仍然顯示 | 用內建瀏覽器實際操作每一頁時發現（單元測試只涵蓋串流協議與版面計算，沒有涵蓋路由與樣式） | ① 比對前先去掉 `?` 之後的部分；② 加上 `[hidden] { display: none !important; }`。兩者都在瀏覽器重測確認 | 於提交前修正（同 Phase 8 前端 commit） |
| 10 | P2 / `backend/app/auth/deps.py` `get_current_user` | 授權依賴在 Redis 驗證快取未命中時，用**請求本身的 session** 查詢 session 與使用者狀態，查完直接回傳 | 這個查詢開啟的交易讓連線一直被佔住到請求結束；下單接著又為冪等紀錄向連線池要**第二條**連線。同時湧入的請求一多於連線數，每條連線都被「拿著一條、等第二條」的請求佔住，形成連線池死結：30 秒內沒有任何請求完成，之後全部 500。411 個測試都沒抓到，因為測試關閉了連線池（每次都開新連線） | 壓測情境 A 在開發 VM 以 300 個虛擬使用者試跑：97% 請求逾時或 500，API 日誌全是 `QueuePool limit … timed out`；資料庫卻很閒，顯示問題不在資料庫的鎖 | 授權檢查後若開了交易就立即提交、歸還連線；新增 `tests/test_pool_starvation.py`（連線池 2 條、8 人同時下單），先確認修正前失敗、修正後通過。錯誤率 97.17% → 0%（LOADTEST.md §8.1） | 於提交前修正（同 Phase 9 修正 commit） |
| 11 | P5 / `backend/app/api/routers/realtime.py` WebSocket 連線 | 連線時直接重用 `get_event()` 來檢查「活動是否存在、使用者看不看得到」 | `get_event` 為了活動詳情頁會一併計算座位總數（`count(*)` 1 萬列）。單一請求時看不出來，但 2,000 人同時連線就變成 2,000 萬列讀取，資料庫 CPU 吃滿，只有 1.5% 的連線成功。HTTP 補洞端點也有同樣的問題。功能測試全部通過，因為測試只連 1–3 條 | 正式壓測情境 B：連線成功率 1.5%；取樣顯示資料庫 CPU 434%、執行中連線 81% 在跑 CPU，與只有每秒 1.5 個事件的寫入量完全不成比例，由此回頭追查連線路徑上的查詢 | 新增只查權限的 `ensure_visible`，WebSocket 與補洞改用它；開發 VM 400 條連線全部成功、推播 p99 123 ms（LOADTEST.md §8.4）。教訓：重用函式前先看它「多做了什麼」，熱路徑只取需要的欄位 | 於提交前修正（同 Phase 9 修正 commit） |
| 12 | P1 / `backend/alembic/versions/0001_initial_schema.py` | 建表時為 `order_items.seat_id` 建了部分唯一索引（`WHERE is_active`，防止重複售出），就當作這個欄位「有索引了」；`seats.zone_id` 的外鍵則完全沒有索引 | 外鍵檢查需要涵蓋所有資料列的索引，部分索引用不到。刪除座位或區域時，每一列都要全表掃描另一張表。資料少時完全看不出來；有 125 萬筆訂單明細時，刪除兩個萬席活動要花數十分鐘，看起來像當機 | 第二次執行壓測腳本時卡在清理舊資料；在開發 VM 灌入 25 萬筆明細後重現（超過 100 秒），用 `pg_stat_activity` 看到卡在 `DELETE` | migration `0007` 補上兩個索引，清理降到 0.96 秒；新增從系統目錄檢查「每個外鍵都有可用索引」的測試，修正前會同時抓到這兩處（LOADTEST.md §8.6） | 於提交前修正（同 Phase 9 修正 commit） |
| 13 | P4 / `backend/app/orders/service.py` 付款回呼與座位釋放 | 以 `UPDATE seats … WHERE order_id = $1` 找出訂單的座位，但建表時沒有為 `seats.order_id` 建索引 | 每筆付款成功、每次取消或逾時釋放，都把整張座位表掃一遍。正式機座位表 128 萬列，單一查詢平均數百毫秒，還會啟動平行工作程序佔用多顆 CPU；壓測時這一條查詢佔了資料庫 94% 的時間 | 第二次正式壓測：等鎖已消失，資料庫 CPU 卻 404%。累計統計看到 `seats` 被大量全表掃描，但分不出是哪條查詢；加上 `pg_stat_statements` 後在開發 VM 重現，第一名就是它 | migration `0008` 新增部分索引 `seats(order_id) WHERE order_id IS NOT NULL`，資料庫總時間 129 秒 → 2.8 秒、錯誤率 12.2% → 0.4%；新增檢查熱路徑索引的測試（LOADTEST.md §8.8）。教訓：效能問題要用查詢層級的數據定位，不要從等待事件或累計統計猜 | 於提交前修正（同 Phase 9 修正 commit） |
| 14 | P1 / `proxy/nginx.conf`、`backend/Dockerfile` | upstream 只寫 `server api:8000;`（沿用 nginx 預設 `max_fails=1 fail_timeout=10s`）；uvicorn 沿用預設保持連線 5 秒 | 兩個預設值單獨看都合理，合在一起卻會出事：uvicorn 比 nginx 先關閉閒置連線，nginx 把請求送到正在關閉的連線上，得到一次失敗；nginx 因為這一次失敗就停用該副本 10 秒。兩個副本都被停用時，所有請求直接 502。壓測 A 有 13,870 個 502，API 的日誌裡卻沒有任何錯誤 | 第三次正式壓測：資料庫和 API 都不忙，錯誤卻是大量 502；nginx 錯誤日誌全是 `no live upstreams` | `max_fails=0`、upstream `keepalive_timeout 60s`、uvicorn `--timeout-keep-alive 75`（LOADTEST.md §8.10）。教訓：反向代理與應用伺服器之間的逾時要成對設定，代理端要先關 | 於提交前修正（同 Phase 9 修正 commit） |
| 15 | P1 / `proxy/nginx.conf` | upstream 寫 `server api:8000;`，說明文件寫「nginx 會把流量分散到所有 API 副本」 | nginx 只在啟動時解析一次 `api` 這個名稱。之後擴充或重建 API 容器，nginx 不會知道新副本，也不會知道換了 IP 的副本。擴充到 4 個副本後，流量仍幾乎全部送進其中一個（CPU 124%，其餘三個約 27%），結果比 2 個副本更差。2 個副本時 Docker 剛好沿用原 IP，所以之前一直沒發現 | 依瓶頸分析的建議擴充到 4 個副本，結果反而變差；取樣顯示 4 個副本的 CPU 極度不平均 | 上游加 `resolve` 與 `resolver 127.0.0.11 valid=5s`，nginx 映像升到 1.28（開源版 1.27.3 起支援）（LOADTEST.md §8.12）。教訓：「可以水平擴充」要實際擴充一次並看流量分佈才算驗證，只看設定檔推論不夠 | 於提交前修正（同 Phase 9 修正 commit） |

### 預先列出的高風險觀察點

開發時特別檢查 AI 是否寫出以下常見錯誤，一旦出現即記入上表：

- 用 Python `round()` 計算服務費（銀行家捨入，50.5 會變 50）。→ 已以 `Decimal` + `ROUND_HALF_UP` 實作，並以 `test_python_round_would_be_wrong_here` 記錄差異。
- 限購以「先 SELECT 計數、再 INSERT」實作，兩者不在同一個原子操作內。
- 列表分頁使用 OFFSET，資料持續寫入時會重複或遺漏。
- 鎖位逾時用應用程式的 `datetime.now()` 判斷，而非資料庫時鐘。
- 把各副本的 p99 直接平均成全系統 p99。
- Excel 匯出一次把所有訂單載入記憶體。
- 配位先把空位讀進記憶體再挑選，未在資料庫內鎖定。
- 冪等紀錄在處理完成後才寫入，導致並行重送時重複執行。

### 從錯誤案例學到的檢查習慣

- 「測試全過」不等於「系統會動」：測試直接呼叫函式時，函式**有沒有被接上**（路由、排程、設定）需要另外驗證。
- 修改後一律以端對端流程（真實程序、真實 HTTP）走一次關鍵路徑。
- 介面要真的打開來操作：單元測試證明邏輯正確，但路由、樣式、瀏覽器快取這類問題只有在瀏覽器裡點過一遍才看得到。
- 量測工具本身也會錯：數字和預期不符時，先用另一種方法驗證量測，再懷疑被量測的系統。
- 測試裡的等待迴圈一定要有上限：AI 依「預期結果」寫的 `while` 條件，在前提錯誤時會讓測試卡住，比失敗更難定位。
- 熱路徑上重用「方便的」函式要先看它多做了什麼：單一請求時微不足道的查詢，乘上 2,000 個同時連線就是瓶頸。
- 測試環境與正式環境的差異本身就是盲點：測試為了隔離關閉了連線池，正好遮住了只有連線池才會發生的死結。高併發的問題要用接近正式的設定（真實連線池、多副本、冷快取）壓一次才看得到。

## 3. 心得

TODO(P10)：AI 最有幫助與最需要小心的地方。
