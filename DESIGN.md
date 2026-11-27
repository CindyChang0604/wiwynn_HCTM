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
| A14 | 只有未付款的訂單可以取消；已付款訂單不可取消（無退款流程） | 需求只要求「取消訂單」，未定義退款 | 若要支援，需新增退款狀態與模擬金流退款 API |
| A15 | 付款失敗時訂單維持待付款，買家可在鎖位期間內重新付款 | 單次付款失敗多為暫時性問題，不應讓買家失去座位 | 鎖位到期仍未付款即釋放 |
| A16 | 只有買家本人能付款；Admin 可查看與取消任何訂單，但不能代付 | 代付牽涉金流身分 | — |
| A17 | 配位依排號、座號順序挑選第一批空位，不保證相鄰 | 需求只要求「由系統配位」 | 若需相鄰座位，需改為區段搜尋 |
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

`POST /api/v1/events/{id}/orders`，body `{"seat_ids": [...]}`，標頭 `Idempotency-Key`。行號為撰寫當下的版本。

| 步驟 | 位置 | 做什麼 |
| --- | --- | --- |
| 1 | `backend/app/api/routers/orders.py:73` | 驗證 Idempotency-Key |
| 2 | `orders.py:77` → `app/orders/idempotency.py:83` | 冪等紀錄 `INSERT … ON CONFLICT DO NOTHING`（獨立短交易，立即提交） |
| 3 | `orders.py:82` → `app/orders/service.py:84` `place_order` | **開始主交易**（同一個 session，尚未提交） |
| 4 | `service.py:95–106` | 讀活動：須為已發布，且以**資料庫時鐘**判斷在開賣時間內 |
| 5 | `service.py:108–130` | **取得限購保護**：`pg_advisory_xact_lock(使用者, 活動)` 後計算已持有張數（見 Q3.2） |
| 6 | **`service.py:132–142`** | **取得座位保護**：`SELECT … WHERE id = ANY(:ids) ORDER BY s.id FOR UPDATE OF s` |
| 7 | `service.py:153` | 在**已鎖住的最新版本**上檢查 `status = 'available'`，否則 409 `SEAT_UNAVAILABLE` |
| 8 | `service.py:182–210` | 計價；`INSERT orders`；`INSERT order_items`（受部分唯一索引約束） |
| 9 | `service.py:214` | `UPDATE seats SET status='held' … WHERE status='available'` |
| 10 | `service.py:218` → `app/realtime/changes.py:34` | `UPDATE events SET last_seq = last_seq + 1`（取得活動列鎖，最後才取）、寫 `seat_events` 與 `outbox` |
| 11 | `orders.py:85` | 冪等紀錄改為 completed 並存回應（同一交易，且需 owner token 仍相符） |
| 12 | **`orders.py:86`** | **`COMMIT`：釋放所有保護**（列鎖、advisory lock、活動列鎖） |

**保護機制與保證（三層，任一層單獨存在都能防止重複售出）**：

1. **列鎖**（步驟 6–7）：同一座位的購買者在 `FOR UPDATE` 排隊；後到者取得鎖時讀到的是先到者已提交的 `held`，因而得到 409。依座位 id 排序上鎖，兩人要搶重疊的座位組合時不會互相死鎖。
2. **條件式狀態轉換**：所有座位與訂單的狀態變更都帶「預期舊狀態」（例如 `WHERE status='available'`、`WHERE status='pending_payment'`），影響 0 列代表別人先做了。
3. **部分唯一索引** `order_items_active_seat_uq ON order_items (seat_id) WHERE is_active`（`backend/alembic/versions/0001_initial_schema.py:147`）：資料庫層級保證「一個座位最多只在一筆有效訂單中」。即使前兩層的程式有 bug，第二筆也會因違反約束而失敗，轉成 409。

**保證的內容**：任何時刻，一個座位至多屬於一筆 `pending_payment` 或 `paid` 的訂單，座位狀態與訂單狀態一致（壓測後的一致性檢查即驗證這兩點）。**不保證**的內容：請求公平性（先到不一定先得，取決於誰先取得列鎖）。

### 1.2 最可能讓同一座位被賣兩次的故障順序

**情境：付款回呼遲到，座位已被逾時釋放並轉售。**

| 時間 | 事件 | 資料庫狀態 |
| --- | --- | --- |
| t0 | 甲下單，座位 S `held`，訂單 A `pending_payment`，`hold_expires_at = t0 + 10 分` | S→A |
| t0+9:50 | 甲在金流頁付款成功；金流服務排程回呼，但我方 API 剛好重啟，回呼逾時 | 不變 |
| t0+10:00 | 逾時 worker：`UPDATE orders … WHERE status='pending_payment' AND hold_expires_at <= now()` → A 變 `expired`，S 變 `available`，`order_items.is_active=false` | S 無主 |
| t0+10:01 | 乙買下 S → 訂單 B，S `held` | S→B |
| t0+10:05 | 金流重試成功送達甲的回呼 | ？ |

若實作是「收到成功就把訂單設為 paid、座位設為 sold」，S 就會同時屬於 A 與 B：**賣兩次**。

**本系統為何擋得住**（`service.py:352`）：付款成功的處理是 `UPDATE orders SET status='paid' WHERE id = A AND status = 'pending_payment'`。A 已是 `expired`，影響 0 列，於是只把該筆付款標成 `needs_refund = true`，**不碰座位**。座位只會跟著「仍在 pending 的訂單」走。若回呼與逾時 worker **同時**執行，兩者都要更新 A 這一列，PostgreSQL 的列鎖讓它們排隊：先提交者勝，後者看到新狀態而不動作。測試：`test_late_success_after_expiry_never_sells_the_seat`、`test_payment_and_expiry_racing_agree_on_one_outcome`。

**擋不住的部分**：甲已被扣款卻沒有座位。系統只標記 `needs_refund`，**退款流程尚未實作**，需人工處理（列於 README「已知問題」，監控會統計此數字）。這是刻意的取捨：在「賣兩次」與「需要退款」之間，選擇後者。

其他可能的故障順序及結果：
- worker 在逾時交易中途被 `kill -9`：交易未提交，全部回滾，下一輪重新處理。
- 同一請求重送：由 Idempotency-Key 擋下（Q3.1）。
- 兩個 worker 同時跑逾時：`SKIP LOCKED` 加上條件式更新（Q2.4）。

### 1.3 併發測試與「把保護拿掉」的失敗輸出

測試（`backend/tests/test_orders_concurrency.py`）：30 位使用者同時搶同一個座位，必須**恰好 1 人成功**；另有重疊座位組合、區域配位、限購等併發測試。每個測試最後都執行 `assert_consistent`（沒有座位在兩筆有效訂單中、座位與訂單狀態一致、每人不超過 4 張）。

```python
async def test_30_buyers_racing_for_one_seat_exactly_one_wins(arena, db):
    c, setup = arena
    event_id, seats = await setup({"A": (1000, 5)}, buyers=30)
    heads = await _tokens(c, 30)
    seat = seats["A"][0]
    results = await asyncio.gather(*(order(c, h, event_id, {"seat_ids": [seat]}) for h in heads))
    codes = [r.status_code for r in results]
    assert codes.count(201) == 1, codes
    assert codes.count(409) == 29
    await assert_consistent(db, event_id)
```

**實際把保護拿掉**：四個可重現的 patch 與完整說明見 [`docs/drills/`](docs/drills/README.md)。

| 演練 | 拿掉什麼 | 結果 |
| --- | --- | --- |
| 1 | 只拿掉 `FOR UPDATE`（先讀後寫） | 測試**仍通過**：部分唯一索引擋下了第二筆。證明是多層防護。 |
| 2 | `FOR UPDATE` **加上**唯一索引 | **30 人全部買到同一座位** |
| 3 | 限購的 advisory lock | 同一人買到 6 張；12 筆 1 張訂單全部成功 |
| 4 | 配位改在應用程式記憶體挑選 | 40 人只有 1 人成功，48 個空位賣不出去 |

演練 2 的失敗輸出：

```text
_____________ test_30_buyers_racing_for_one_seat_exactly_one_wins ______________
>       assert codes.count(201) == 1, codes
E       AssertionError: [201, 201, 201, 201, 201, 201, ...]
E       assert 30 == 1
tests/test_orders_concurrency.py:73: AssertionError
FAILED tests/test_orders_concurrency.py::test_30_buyers_racing_for_one_seat_exactly_one_wins
E       assert 109 == 8
FAILED tests/test_orders_concurrency.py::test_overlapping_seat_sets_never_double_sell_or_deadlock
```

## 2. Q2 部分失敗後的狀態收斂

### 2.1 「資料庫已改、其他部分還不知道」的時間窗

TODO(P5)：至少 3 個時間窗與最危險的一個。

### 2.2 在最危險時刻 `kill -9` 之後如何收斂

TODO(P9)：實際演練紀錄、收斂時間、是否需要人工介入。

### 2.3 鎖位逾時使用哪一個時鐘、如何不 sleep 測試

**使用資料庫（PostgreSQL）的時鐘。** 下單時寫入 `hold_expires_at = now() + make_interval(secs => SEAT_HOLD_SECONDS)`（`service.py:185`），逾時判斷是 `WHERE hold_expires_at <= now()`（`service.py` `expire_holds`），開賣時間判斷 `sale_start_at <= now() AND now() < sale_end_at` 也一樣。

**理由**：
- 寫入期限與判斷期限的是**同一個時鐘**。多個 API 副本與 worker 各自的系統時間可能不同（容器、VM 的時鐘漂移），若由應用程式計算，一台快 30 秒的 worker 就會提早 30 秒釋放別人仍在付款的座位。
- 資料庫只有一個，所有程序對「現在」的判斷一致。
- 代價：每次判斷都在 SQL 內完成，無法在應用程式層「取得現在時間再決定」。對本系統的規則而言這反而更簡單。

**如何不 sleep 就測試逾時**：因為判斷在資料庫內，測試直接把資料的期限改到過去，不必等待真實時間，也不必替換應用程式的時鐘：

```python
await db.execute("UPDATE orders SET hold_expires_at = now() - interval '1 second' WHERE id=$1", oid)
assert await service.expire_holds() == 1
```

（`test_expiry_releases_seats_without_sleeping`；同一做法也用於匯入 job 的心跳逾時。）

**時鐘不一致的情境**：`test_app_clock_skew_does_not_change_expiry` 把 worker 程序的 `datetime.now()` 調快 1 小時後執行逾時任務，結果**沒有任何訂單被提早釋放**，證明規則完全不依賴應用程式時鐘。另外，`expire_holds` 每秒執行一次，這個間隔只影響「逾時後多久釋放」（最多約 1 秒），不影響「是否逾時」的判斷。

### 2.4 同一筆逾時工作被兩個 worker 同時執行

**結果仍正確**：每筆訂單只會被逾時一次，座位只釋放一次，座位事件只產生一次。

關鍵在 `backend/app/orders/service.py` 的 `expire_holds`：

```sql
WITH due AS (
    SELECT id FROM orders
    WHERE status = 'pending_payment' AND hold_expires_at <= now()
    ORDER BY hold_expires_at
    LIMIT :batch
    FOR UPDATE SKIP LOCKED)                                     -- 第 271 行
UPDATE orders o SET status = 'expired', ...
FROM due
WHERE o.id = due.id AND o.status = 'pending_payment'           -- 第 275 行（讓它正確的那一行）
RETURNING o.id
```

- 第 271 行：兩個 worker 同時掃描時，A 已鎖住的列 B 會**略過**而不是等待，兩者自然分到不同的訂單。
- **第 275 行是讓它正確的那一行**：即使沒有 `SKIP LOCKED`（例如 B 在 A 提交後才讀到同一列），條件 `status = 'pending_payment'` 也讓第二次更新影響 0 列。後續的座位釋放只處理 `RETURNING` 回來的訂單，所以不會重複釋放。
- 釋放座位同樣是條件式更新：`UPDATE seats … WHERE order_id = ANY(:ids) AND status = 'held'`。

測試：`test_two_expiry_workers_release_each_order_once`。4 個逾時任務同時處理 20 筆到期訂單，結果恰好 20 筆 `expired`、20 筆座位釋放事件。

## 3. Q3 重試、冪等與限購

### 3.1 相同 Idempotency-Key 重送的三種情況

實作：`backend/app/orders/idempotency.py`。紀錄以 `(user_id, key)` 唯一，同時存請求內容的雜湊（方法、路徑、canonical JSON body）。

| 情況 | 回傳 | 理由 |
| --- | --- | --- |
| **第一次已成功** | 原本的 **201 與完全相同的訂單內容**，加標頭 `Idempotent-Replayed: true` | 用戶端逾時不代表請求失敗。回放原結果，用戶端可以安全重試，不會產生第二張訂單。冪等紀錄與訂單**在同一個交易提交**（`orders.py:85–86`），所以「訂單成立了但紀錄沒寫到」不會發生。若第一次是業務失敗（例如 409 座位已被買走），也回放同一個失敗。 |
| **第一次仍在處理中** | **409 `IDEMPOTENCY_IN_PROGRESS`** 加 `Retry-After: 1` | 不能平行再執行一次（會重複下單），也不能等待（佔住連線）。告訴用戶端稍後再試，屆時就會拿到第一種情況的結果。若原請求已當機（`kill -9`），紀錄的租約 `locked_until`（30 秒）過期後，重試會接手處理。接手時發出新的 owner token；原請求若其實只是很慢，它在提交前檢查 token 不符就回滾（`idempotency.py:145`），不會兩邊都成立。 |
| **相同 key、內容不同** | **422 `IDEMPOTENCY_KEY_REUSED`** | 這幾乎一定是用戶端的 bug（重用了 key）。回放舊結果會讓用戶端誤以為新請求成功；執行新請求又違反「同 key 同結果」。所以明確拒絕。 |

另外：沒帶 key 回 428。非預期錯誤（5xx）會刪除紀錄，讓用戶端可以直接重試。紀錄保留 24 小時（`IDEMPOTENCY_TTL_HOURS`）。

測試：`backend/tests/test_idempotency.py`（三種情況各一個測試，另有當機接手、慢請求不得提交、10 個併發重試只產生 1 張訂單）。

### 3.2 同一使用者同時以兩個不同的 key 配位，合計超過 4 張

**是，限購檢查與寫入在同一個原子操作內。** 位置：`backend/app/orders/service.py:108–130`（檢查）與 `:185`（INSERT），兩者在同一個資料庫交易裡，並由交易層級的 advisory lock 序列化：

```python
await session.execute(
    text("SELECT pg_advisory_xact_lock(hashtext('quota'), hashtext(:k))"),
    {"k": f"{principal.id}:{event_id}"},
)
held = ...  # SELECT sum(quantity) ... status IN ('pending_payment', 'paid')
if held + n > limit: raise 409 PURCHASE_LIMIT_EXCEEDED
... INSERT INTO orders ...
# 鎖在 COMMIT 時自動釋放
```

兩個請求（key 不同，冪等機制不會攔）同時到達時，第二個請求在 advisory lock 排隊，直到第一個提交後才計算，因此看得到第一筆的 3 張：3 + 3 > 4，回 409。

**若不是原子操作**（先查再寫，中間沒有鎖）：兩個請求都讀到「目前 0 張」，都通過檢查，都寫入，最後同一人持有 6 張。這不是推論：拿掉這把鎖（[演練 3](docs/drills/README.md)）後，`test_one_user_two_keys_at_once_cannot_exceed_the_limit` 失敗（`assert 20 == 10`），另一個測試中 12 筆 1 張的訂單全部成功。

**為何用 advisory lock 而不是鎖住某一列**：「使用者在此活動已買幾張」沒有一列可鎖（第一次購買前不存在任何訂單）。advisory lock 只鎖這位使用者在這個活動的購買，不影響其他人。

### 3.3 配位在資料庫內挑選，還是讀出後在應用程式記憶體挑選

**在資料庫內**（`service.py:172`）：

```sql
SELECT ... FROM seats
WHERE event_id = :e AND zone_code = :z AND status = 'available'
ORDER BY row_label, seat_number, id
LIMIT :n
FOR UPDATE OF s SKIP LOCKED
```

挑選與上鎖是同一個動作；別人正在鎖定的座位直接略過（`SKIP LOCKED`），所以同時配位的人會拿到**不同的**座位，也不會互相等待。

**會暴露問題的並行情境**：同一區**大量使用者同時**要求配位。若改成「讀出空位清單後在記憶體挑前 N 個」，所有人讀到的清單相同，挑中的也是同一批座位。接下來：
- 沒有其他防護時：同一座位被配給多人，造成超賣；
- 有唯一索引時：不會超賣，但除了第一人之外全部失敗，明明還有大量空位卻回「座位不足」。

測試：`test_zone_allocation_hands_out_each_seat_once`。40 人各要 2 張、該區 50 個座位，必須恰好 25 人成功、50 個座位全部配出。改成在記憶體挑選（[演練 4](docs/drills/README.md)）後，結果是 **40 人只有 1 人成功**（`assert 1 == 25`）。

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

| 防止超賣 | 列鎖 + 條件式更新 + 部分唯一索引（三層） | 只靠樂觀鎖重試；Redis 分散式鎖；SERIALIZABLE 隔離 | 多層防護讓單一 bug 不致超賣（演練 1 證實）；代價是同一座位的請求在列鎖排隊 | `test_orders_concurrency.py`、`docs/drills/` |
| 限購的原子性 | 交易層級 advisory lock（使用者 × 活動） | 鎖使用者資料列；SERIALIZABLE | 只序列化同一人在同一活動的購買，不影響他人 | `test_one_user_two_keys_at_once_cannot_exceed_the_limit` |
| 座位事件順序號 | 在交易**最後**更新 `events.last_seq` | 全域 sequence；不編號 | 同一活動的序號連續且依提交順序，客戶端可用缺號偵測漏事件；代價是同一活動的下單在提交前最後一小段序列化（壓測要觀察的瓶頸） | P5 推播測試 |
| 冪等紀錄的寫入時機 | 處理前寫 in_progress（立即提交），完成紀錄與訂單同一交易 | 只在完成後寫 | 併發重送能立即看到「處理中」；當機時不會留下「有訂單但沒紀錄」 | `test_idempotency.py` |
| 付款結果的真實來源 | 金流回呼（HMAC 簽章），條件式更新訂單 | API 同步等待金流結果 | 金流可延遲、重送、亂序；回呼冪等即可正確 | `test_payments.py` |

TODO：各階段新增決策時補列。
