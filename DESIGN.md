# DESIGN

> 本文件回答測試需求第八節的設計問答（Q1–Q6），並列出設計假設、替代方案、取捨與驗證方式。
> 每個答案都附上程式檔案與行號、測試名稱或量測數據；標示 `TODO(Px)` 的段落會在對應開發階段完成時回填。

## 0. 設計假設

| # | 假設 | 理由 | 若不成立的影響 |
| --- | --- | --- | --- |
| A1 | PostgreSQL 是訂單與座位狀態的唯一真實來源；Redis 只做快取與訊息扇出 | 需求明訂；正確性只需在一處證明 | Redis 清空後系統仍正確，只會變慢 |
| A2 | 所有時間以 UTC 儲存，逾時判斷使用資料庫時鐘 `now()` | 多個 API 副本與 worker 的時鐘可能不一致 | 詳見 Q2.3 |
| A3 | 金額以整數「元」計算；服務費以 Decimal `ROUND_HALF_UP` 四捨五入 | 需求規定四捨五入至整數元；Python `round()` 是銀行家捨入 | — |
| A4 | 限購 4 張計算「已付款 + 待付款」的有效票數；取消與過期不計 | 避免以鎖位方式囤票 | — |
| A5 | 活動發布後鎖定區域與票價，不可再匯入座位；草稿期間區域只能新增或改價，不能刪除 | 避免已下單訂單的價格與座位被改動；刪除區域會連帶刪除座位 | 若需發布後加開座位，需新增「加開場次」流程 |
| A6 | Viewer 可瀏覽活動、座位與所有活動報表，但不可下單 | 依第四節角色定義 | — |
| A7 | 註冊一律為 User；Admin、Viewer 由 seed 或 Admin 指派 | 避免自行註冊提權 | — |
| A9 | Admin 可在監控後台與系統管理頁操作；User、Viewer 不可存取 `/admin/*` | 第四節「系統管理功能」僅列於 Admin | — |
| A10 | 系統永遠至少保留一位啟用中的 Admin | 避免無人能管理系統 | — |
| A11 | 草稿活動只有擁有者與 Admin 看得到；其他人存取時回 404 | Viewer「只能瀏覽活動」指已發布的活動；草稿是未公開資訊 | — |
| A12 | `seat_number` 為 1–100000 的整數；`row_label` 為 1–20 字元文字 | 整數才能讓配位依座號正確排序（文字排序會把 10 排在 2 前面） | 若場館座號含字母，改為文字並另存排序鍵 |
| A13 | 匯入檔的「同一檔案」以內容 SHA-256 判斷，與檔名、模式無關 | 需求是「內容相同的檔案」 | 同內容改用不同模式重傳，會拿到第一次的 job |
| A8 | 單人開發、時程 24 小時，優先保證正確性與可驗證性 | 測試評分重點 | 次要功能列入 README「已知問題」 |

## 1. Q1 座位不超賣

### 1.1 指定座位購買的完整路徑與保護範圍

TODO(P4)：流程圖 + 「取得保護 / 釋放保護」的檔案與行號；保護機制（`SELECT ... FOR UPDATE` 依 id 排序上鎖、部分唯一索引）與其保證。

### 1.2 最可能讓同一座位賣兩次的故障順序

TODO(P4)：逐步時間線（候選：付款回呼遲到，逾時 worker 已釋放座位並被他人購買），說明擋得住或擋不住。

### 1.3 併發測試與「把保護拿掉」的失敗輸出

TODO(P4)：測試程式碼；移除唯一索引、移除 `FOR UPDATE`、改成先讀後寫三種版本的失敗輸出。

## 2. Q2 部分失敗後的狀態收斂

### 2.1 「資料庫已改、其他部分還不知道」的時間窗

TODO(P5)：至少 3 個時間窗與最危險的一個。

### 2.2 在最危險時刻 `kill -9` 之後如何收斂

TODO(P9)：實際演練紀錄、收斂時間、是否需要人工介入。

### 2.3 鎖位逾時使用哪一個時鐘、如何不 sleep 測試

TODO(P4)。

### 2.4 同一筆逾時工作被兩個 worker 同時執行

TODO(P4)：指出關鍵的那一行。

## 3. Q3 重試、冪等與限購

### 3.1 相同 Idempotency-Key 重送的三種情況

TODO(P4)：已成功 / 處理中 / 內容不同，各回傳什麼、為什麼（初版規則見 `docs/API_CONVENTIONS.md` §7）。

### 3.2 兩個不同 key 同時配位、合計超過 4 張

TODO(P4)：限購檢查與寫入的原子操作位置；若不是原子會發生什麼。

### 3.3 配位在資料庫內挑選，還是在應用程式記憶體挑選

TODO(P4)：選擇、會暴露問題的並行情境、測試。

## 4. Q4 即時推送

### 4.1 從資料庫提交到訂閱者收到的完整路徑與順序保證

TODO(P5)。

### 4.2 客戶端如何得知漏了事件、如何回到正確狀態

TODO(P5)。

### 4.3 慢速客戶端緩衝已滿時的行為與最壞情況

TODO(P5)。

### 4.4 壓測情境 B 的實測結果

TODO(P9)。

## 5. Q5 權限與憑證失效

### 5.1 登出、停用、修改角色後憑證如何立即失效、每請求成本、快取一致性

**機制**：access token 是短效 JWT，但**簽章有效不代表可用**。token 內含 `sid`（伺服端 session id）與 `ver`（簽發當下的 `users.token_version`），每個請求都會對照伺服端狀態（`backend/app/auth/service.py` 的 `resolve_principal`）：

| 事件 | 資料庫動作 | 失效範圍 |
| --- | --- | --- |
| 登出 | `sessions.revoked_at = now()` | 僅此 token |
| 停用使用者 | `users.is_active = false`、`token_version + 1` | 該使用者所有 token |
| 修改角色 | `users.role = …`、`token_version + 1` | 該使用者所有 token；重新登入後的新 token 才帶新角色，舊 token 不會「帶著舊權限」繼續用 |

驗證條件：session 未撤銷且未過期、使用者為啟用、token 的 `ver` 等於目前的 `token_version`。角色以伺服端狀態為準，不信任 token 內的 `role`。

**每請求成本**（`backend/bench/bench_auth.py`，各 2,000 次；2 vCPU Xeon 2.1GHz、本機 PostgreSQL 16 + Redis 7）：

| 路徑 | p50 | p95 | p99 |
| --- | --- | --- | --- |
| 只驗 JWT 簽章（無狀態設計的成本） | 13.5µs | 20.3µs | 43.2µs |
| JWT + Redis 快取命中（正常路徑） | 121.2µs | 178.9µs | 282.0µs |
| JWT + 資料庫查詢（快取未命中或停用快取） | 421.3µs | 552.6µs | 855.4µs |

也就是「立即失效」在正常路徑上每個請求多付約 0.1ms（一次 Redis `MGET`）；快取未命中時約 0.4ms（一次以主鍵 join `sessions` 與 `users`）。可於啟動後以 `docker compose exec api python -m bench.bench_auth` 在自己的機器重測。

**快取如何與資料庫保持一致**（`backend/app/auth/cache.py`）：

- 一律**先寫資料庫、提交後才寫 Redis**。
- 讀取端只用 `SET NX` 補上缺少的鍵；寫入端用一般 `SET` 覆寫。因此「讀取端在寫入提交前讀到舊狀態、之後才把舊值寫回快取」不會蓋掉新值：若讀取端先寫，寫入端會覆寫；若寫入端先寫，讀取端的 `NX` 不生效。測試：`test_stale_reader_cannot_overwrite_a_newer_revocation`。
- Redis 連不上時，讀取端直接查資料庫，結果仍正確（`test_redis_outage_falls_back_to_the_database`）。

**最長不一致時間**：

- 正常情況：資料庫提交到 Redis `SET` 之間，同機約數百微秒。
- 最壞情況：資料庫已提交，但 Redis 拒絕寫入、卻仍能回應讀取（例如記憶體滿、只讀模式）。此時舊快取最多存活 `AUTH_CACHE_TTL_SECONDS`（預設 60 秒）。若業務無法接受，可設 `AUTH_CACHE_ENABLED=false`，代價是每請求約多 0.3ms。

**在途請求（time-of-check vs time-of-use）**：授權在請求開始時檢查；若管理者在請求處理途中被降級，該請求仍可能完成。對影響權限的管理操作，`update_user` 會在交易內、取得序列化鎖後**再確認一次**操作者仍是啟用中的 Admin（`test_admin_whose_rights_were_revoked_mid_flight_cannot_finish`）。

**替代方案**：純無狀態 JWT（最便宜，但無法立即失效，只能等過期）；每請求必查資料庫（最簡單、0.4ms）；token 黑名單（只解決登出，不解決停用與改角色）。

### 5.2 使用者被停用時，他的匯入 job 正在執行

**選擇：取消**，而且**依「目前」的權限執行**，不依建立 job 時的權限（`backend/app/imports/worker.py` 的 `_creator_may_import`）。

- worker 在兩個時間點檢查建立者是否仍為啟用中的 Admin 或 User：開始處理時，以及**寫入任何座位之前**。
- 不符合就把 job 標成 `cancelled`（`error_message` 說明原因），**一筆座位都不寫**。整個匯入在同一個交易內，取消等於什麼都沒發生。
- 測試：`test_deactivated_creator_job_is_cancelled_and_imports_nothing`。

**理由**：

1. 停用通常代表「這個人不該再對系統造成影響」（離職、帳號遭盜用）。若照舊執行，等於讓已撤銷的權限在背景繼續生效，與 Q5.1「立即失效」的原則矛盾。
2. 取消的代價很低：活動仍是草稿、尚未開賣；其他有權限的人（活動擁有者以外的 Admin）可以重新上傳同一份檔案。
3. 依「建立時的權限」執行需要把權限快照存進 job，還要定義快照何時過期，複雜度高、好處少。

**取捨**：寫入前最後一次檢查之後、交易提交之前，仍有毫秒級的時間窗；若在這段時間內停用，該次匯入仍會完成。要完全消除，需在檢查時對 `users` 該列加鎖，會讓停用操作等待匯入結束（10 萬列約數秒）。考量停用是低頻管理操作、匯入只影響草稿活動，選擇不加鎖。

### 5.3 如何系統性驗證每個端點的授權

做法（`backend/tests/test_authz_matrix.py`）：

1. **授權規則集中宣告**：路由只能透過 `get_current_user`、`require_roles(...)` 等 dependency 宣告授權；需要資源擁有者的規則（例如「建立者或 Admin」）一律呼叫 `ensure_owner_or_admin`，不在 handler 內手寫。
2. **路由清單比對**：測試從 FastAPI 實際的路由表列舉所有端點，任何不在 `MATRIX`（或明確公開清單）中的端點都會讓測試失敗。新增端點時，不寫存取規則就無法通過 CI。
3. **依賴樹檢查**：遞迴檢查每個非公開路由的 dependency tree 是否包含 `get_current_user`，抓出「忘了加 `Depends`」的端點。
4. **實際請求**：對每個（端點 × 身分）組合送出真實請求。身分有 5 種：未登入、Admin、資源擁有者、其他 User、Viewer。允許者不得得到 401/403；未登入必須 401；其他人必須 403 或 404。

驗證這個測試真的有效：把 `GET /admin/users` 的 `AdminOnly` 暫時改成 `CurrentUser`，測試立即失敗：

```text
FAILED tests/test_authz_matrix.py::test_access[GET-/api/v1/admin/users-owner]
FAILED tests/test_authz_matrix.py::test_access[GET-/api/v1/admin/users-other]
FAILED tests/test_authz_matrix.py::test_access[GET-/api/v1/admin/users-viewer]
```

**最容易漏掉授權檢查的端點：匯入 job 的進度與錯誤報告**（`GET /seat-imports/{job_id}`、`/seat-imports/{job_id}/errors`）。

- 原因：路徑以 `job_id` 而非 `event_id` 定位，資源的擁有者不在路徑上。開發者很容易只放一個「已登入」的檢查，卻忘了回頭查 job 所屬活動的擁有者。而錯誤報告含有原始資料列，一旦漏檢就會外洩別人活動的座位內容；job id 又是連號，很容易被列舉。
- 本專案的做法：`_job_for_reader` 一律 join `events` 檢查擁有者或 Admin；非擁有者回 404 而非 403，不透露 job 是否存在。授權矩陣以「其他 User」身分實際呼叫這兩個端點驗證（目前共 16 個路由 × 5 種身分，82 個案例）。
- 其次是**金流回呼**（P4）：它沒有使用者身分，必須改用 HMAC 簽章驗證，最容易被當成「內部端點」而不設防。

## 6. Q6 監控數據

### 6.1 各指標的資料來源、時間窗口、儲存方式

TODO(P6)。

### 6.2 「圖表都正常但使用者正在受害」的情境

TODO(P6)。

### 6.3 多副本寫入每秒指標的去重與遺失；副本時鐘慢 20 秒的現象

TODO(P6)。

### 6.4 兩個來源的數字不一致時相信哪一個

TODO(P6)。

## 7. 替代方案與取捨總表

| 決策 | 採用 | 替代方案 | 取捨 | 驗證方式 |
| --- | --- | --- | --- | --- |
| 資料庫 | PostgreSQL | MySQL 8 | 見 `docs/adr/0001-tech-stack.md` | 併發測試 |
| 背景佇列 | DB 表 + `SKIP LOCKED` | Celery + Redis | 少一個元件，吞吐受 DB 限制 | 重複 worker 測試、壓測 |
| 即時推送順序 | DB 每活動 `seq` | 依賴訊息佇列順序 | 多一個計數欄位，但多副本仍成立 | 推播測試 |

| 程式目錄分層 | 依功能領域分（`auth/`、`events/`、`imports/`，各含 `service.py`），共用的放 `core/` | 依技術層分（`services/`、`repositories/`、`models/`） | 關鍵路徑使用手寫 SQL（列鎖、條件式更新、`SKIP LOCKED`），不使用 ORM model；省去 repository 層，讓審查者在同一個函式內就能看到加鎖與提交的位置。代價是 SQL 與業務邏輯放在一起，領域變多時需再拆分 | — |
| Migration 撰寫方式 | 手寫 SQL（Alembic 執行） | SQLAlchemy autogenerate | 多寫一些 SQL，但部分唯一索引、CHECK、`WHERE` 索引等關鍵約束一目了然，審查者不必讀 ORM 推測 DDL | `tests/test_schema_constraints.py` 對真實 migration 驗證 |
| 未處理例外的 500 回應 | 在 `RequestContextMiddleware` 內攔截並輸出 Problem Details | 交給 Starlette 最外層的 `ServerErrorMiddleware` | 自己處理才能讓 500 回應仍帶有該請求的 `request_id` | `test_unhandled_error_returns_500_problem_with_request_id` |
| API 程序模型 | 每個容器 1 個 uvicorn 程序，以 `API_REPLICAS` 水平擴充 | 單容器多 worker（`--workers N`） | 每個程序有獨立的 `instance_id`，每秒指標主鍵 `(ts, instance_id)` 不會互相覆蓋 | P6 多副本指標測試 |

| 憑證失效 | 短效 JWT + 伺服端 session + `token_version`，Redis 快取 | 純無狀態 JWT / 黑名單 / 每次查 DB | 每請求多約 0.1ms，換得立即失效 | `tests/test_auth.py`、`bench/bench_auth.py` |
| 改角色後的舊 token | 直接失效，需重新登入 | 舊 token 沿用、以伺服端角色判斷 | 使用者需重新登入一次，但不會有「token 與實際權限不一致」的狀態 | `test_role_change_kills_old_tokens_and_new_login_carries_new_role` |
| 使用者角色 / 啟用狀態變更的併發 | 交易開頭取得 advisory lock 序列化 | 鎖住所有 Admin 資料列 | 管理操作量極低，序列化成本可忽略；避免死結 | `test_two_admins_demoting_each_other_at_once_leaves_one_admin` |
| 密碼雜湊 | argon2id（19MiB、t=2） | bcrypt / argon2 預設 64MiB | 在 512MB 容器內同時登入也不易耗盡記憶體 | — |

| 分頁 | 排序欄位 + id 的 keyset cursor，cursor 綁定篩選條件 | OFFSET；伺服端快照 | 無法跳到第 N 頁，但寫入中翻頁不重不漏 | `test_paging_while_events_are_created_has_no_duplicates_or_gaps`（新資料插在游標前後都測） |
| 同時編輯 | `SELECT … FOR UPDATE` 後比對 `version`，`If-Match` 必填 | 只用 `UPDATE … WHERE version = :v` | 鎖住資料列可同時檢查擁有者與狀態；必填 If-Match 讓「最後寫入者勝」不會意外發生 | `test_concurrent_edits_with_same_version_cannot_overwrite_each_other`（5 個併發只成功 1 個） |
| 座位匯入寫入 | Python 驗證 → `COPY` 進暫存表 → 一次 join 找重複 → 一次 `INSERT … SELECT`，全部在單一交易 | 逐列 INSERT；分批提交 | 10 萬列約 3 秒；單一交易讓「全有或全無」與當機回復都簡單，代價是整段期間持有活動列鎖 | `test_100k_rows_import_within_60_seconds` |
| 匯入 job 佇列 | `import_jobs` 表 + `SKIP LOCKED` 認領 + 心跳逾時接手 + 每次認領發新 token | Celery / Redis 佇列 | 少一個元件，狀態只在 DB；token 讓「被接手的慢 worker」無法重複匯入 | `test_two_workers_never_claim_the_same_job`、`test_a_slow_worker_whose_job_was_reclaimed_cannot_double_import` |
| 列數上限的檢查時機 | CSV 在上傳時計算非空白行數，超過即 422；JSON 由背景 job 檢查 | 兩種格式都在上傳時完整解析 | CSV 計數約 10ms、不需解析；JSON 必須整份解析才知道筆數，在 512MB 的 API 容器內會占用數倍檔案大小的記憶體，故交給 worker。代價是 JSON 超限要等 job 失敗才知道 | `test_csv_over_row_limit_is_rejected_at_upload`、`test_json_over_row_limit_fails_the_job` |
| 錯誤報告下載 | 以 server-side cursor 每 1,000 筆串流輸出 CSV（含 BOM） | 一次查出全部再回傳 | 10 萬筆錯誤也不會吃滿 API 記憶體 | `test_error_csv_streams_large_reports` |
| 重複上傳 | `(event_id, file_sha256)` 唯一約束 | 先查再建 | 8 個併發上傳同一檔案只建立 1 個 job | `test_concurrent_uploads_of_the_same_file_create_one_job` |

TODO：各階段新增決策時補列。
