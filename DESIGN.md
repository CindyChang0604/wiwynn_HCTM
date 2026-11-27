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
| A5 | 活動發布後鎖定區域與票價，不可再匯入座位 | 避免已下單訂單的價格與座位被改動 | TODO(P3) 視實作調整 |
| A6 | Viewer 可瀏覽活動、座位與所有活動報表，但不可下單 | 依第四節角色定義 | — |
| A7 | 註冊一律為 User；Admin、Viewer 由 seed 或 Admin 指派 | 避免自行註冊提權 | — |
| A9 | Admin 可在監控後台與系統管理頁操作；User、Viewer 不可存取 `/admin/*` | 第四節「系統管理功能」僅列於 Admin | — |
| A10 | 系統永遠至少保留一位啟用中的 Admin | 避免無人能管理系統 | — |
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

TODO(P3)。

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

**最容易漏掉授權檢查的端點**：TODO(P3–P7) 隨端點增加補完。目前判斷是**匯入 job 的進度與錯誤報告**（`GET /seat-imports/{job_id}`、`/errors`）。原因是路徑以 `job_id` 而非 `event_id` 定位，開發者容易只檢查「已登入」，卻忘了回頭查 job 所屬活動的建立者；而錯誤報告含原始資料，會外洩他人活動的座位內容。其次是**金流回呼**：它沒有使用者身分，必須改以 HMAC 簽章驗證，最容易被當成「內部端點」而不設防。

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
| 分頁 | cursor（keyset） | OFFSET | 無法跳頁，但寫入中翻頁不重不漏 | 邊寫邊翻頁測試 |
| 同時編輯 | `If-Match` 樂觀鎖 | 悲觀鎖 / 最後寫入者勝 | 衝突時需使用者重試 | 併發 PATCH 測試 |
| 即時推送順序 | DB 每活動 `seq` | 依賴訊息佇列順序 | 多一個計數欄位，但多副本仍成立 | 推播測試 |

| Migration 撰寫方式 | 手寫 SQL（Alembic 執行） | SQLAlchemy autogenerate | 多寫一些 SQL，但部分唯一索引、CHECK、`WHERE` 索引等關鍵約束一目了然，審查者不必讀 ORM 推測 DDL | `tests/test_schema_constraints.py` 對真實 migration 驗證 |
| 未處理例外的 500 回應 | 在 `RequestContextMiddleware` 內攔截並輸出 Problem Details | 交給 Starlette 最外層的 `ServerErrorMiddleware` | 自己處理才能讓 500 回應仍帶有該請求的 `request_id` | `test_unhandled_error_returns_500_problem_with_request_id` |
| API 程序模型 | 每個容器 1 個 uvicorn 程序，以 `API_REPLICAS` 水平擴充 | 單容器多 worker（`--workers N`） | 每個程序有獨立的 `instance_id`，每秒指標主鍵 `(ts, instance_id)` 不會互相覆蓋 | P6 多副本指標測試 |

| 憑證失效 | 短效 JWT + 伺服端 session + `token_version`，Redis 快取 | 純無狀態 JWT / 黑名單 / 每次查 DB | 每請求多約 0.1ms，換得立即失效 | `tests/test_auth.py`、`bench/bench_auth.py` |
| 改角色後的舊 token | 直接失效，需重新登入 | 舊 token 沿用、以伺服端角色判斷 | 使用者需重新登入一次，但不會有「token 與實際權限不一致」的狀態 | `test_role_change_kills_old_tokens_and_new_login_carries_new_role` |
| 使用者角色 / 啟用狀態變更的併發 | 交易開頭取得 advisory lock 序列化 | 鎖住所有 Admin 資料列 | 管理操作量極低，序列化成本可忽略；避免死結 | `test_two_admins_demoting_each_other_at_once_leaves_one_admin` |
| 密碼雜湊 | argon2id（19MiB、t=2） | bcrypt / argon2 預設 64MiB | 在 512MB 容器內同時登入也不易耗盡記憶體 | — |

TODO：各階段新增決策時補列。
