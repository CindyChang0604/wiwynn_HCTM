# DESIGN

> 本文件回答測試需求第八節的設計問答（Q1–Q6），並列出設計假設、替代方案、取捨與驗證方式。
> 每個答案都附上程式檔案與行號、測試名稱或量測數據。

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
| A18 | 銷售報表只計已付款訂單；待付款、已取消、已過期不計入金額與明細 | 「銷售」指已成交；待付款可能逾時釋放，計入會高估營收 | 若需「含待付款」的報表，加一個 `status` 參數 |
| A8 | 單人開發、時程 24 小時，優先保證正確性與可驗證性 | 測試評分重點 | 次要功能列入 README「已知問題」 |

## 1. Q1 座位不超賣

### 1.1 指定座位購買的完整路徑與保護範圍

`POST /api/v1/events/{id}/orders`，body `{"seat_ids": [...]}`，標頭 `Idempotency-Key`。行號已於 2026-11-28 依目前程式重新核對。

| 步驟 | 位置 | 做什麼 |
| --- | --- | --- |
| 1 | `backend/app/api/routers/orders.py:81` | 驗證 Idempotency-Key |
| 2 | `orders.py:85` → `app/orders/idempotency.py:83` | 冪等紀錄 `INSERT … ON CONFLICT DO NOTHING`（獨立短交易，立即提交） |
| 3 | `orders.py:90` → `app/orders/service.py:87` `place_order` | **開始主交易**（同一個 session，尚未提交） |
| 4 | `service.py:98–109` | 讀活動：須為已發布，且以**資料庫時鐘**判斷在開賣時間內 |
| 5 | `service.py:111–133` | **取得限購保護**：`pg_advisory_xact_lock(使用者, 活動)` 後計算已持有張數（見 Q3.2） |
| 6 | **`service.py:136–148`** | **取得座位保護**：`SELECT … WHERE id = ANY(:ids) ORDER BY s.id FOR UPDATE OF s` |
| 7 | `service.py:156` | 在**已鎖住的最新版本**上檢查 `status = 'available'`，否則 409 `SEAT_UNAVAILABLE` |
| 8 | `service.py:185–214` | 計價；`INSERT orders`；`INSERT order_items`（受部分唯一索引約束） |
| 9 | `service.py:216–220` | `UPDATE seats SET status='held' … WHERE status='available'` |
| 10 | `service.py:221` → `app/realtime/changes.py:36` | 寫 `outbox`（一則訊息）與 `seat_events`（每座位一列），**尚未編號**、不碰活動資料列；序號由 relay 在提交後指派（Q4.1） |
| 11 | `orders.py:93` | 冪等紀錄改為 completed 並存回應（同一交易，且需 owner token 仍相符） |
| 12 | **`orders.py:94`** | **`COMMIT`：釋放所有保護**（座位列鎖、advisory lock） |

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

**本系統為何擋得住**（`service.py:353`）：付款成功的處理是 `UPDATE orders SET status='paid' WHERE id = A AND status = 'pending_payment'`。A 已是 `expired`，影響 0 列，於是只把該筆付款標成 `needs_refund = true`，**不碰座位**。座位只會跟著「仍在 pending 的訂單」走。若回呼與逾時 worker **同時**執行，兩者都要更新 A 這一列，PostgreSQL 的列鎖讓它們排隊：先提交者勝，後者看到新狀態而不動作。測試：`test_late_success_after_expiry_never_sells_the_seat`、`test_payment_and_expiry_racing_agree_on_one_outcome`。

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

| # | 時間窗 | 誰還不知道 | 會造成什麼 | 如何自行收斂 | 驗證 |
| --- | --- | --- | --- | --- | --- |
| ① | 交易已提交，outbox 尚未發布到 Redis | 所有觀看者 | 畫面晚一點更新（正常約 50ms，worker 掛掉時直到重啟） | outbox 列與業務變更同一交易提交，relay 重啟後從 `published_at IS NULL` 繼續；發布後、標記前當機只會重送（同 seq，客戶端丟棄） | `test_nothing_is_lost_when_redis_is_down`、`test_crash_between_publish_and_mark_only_duplicates`、演練 B |
| ② | 已發布到 Redis，某個 API 副本尚未推給客戶端（副本與 Redis 斷線、客戶端斷線） | 該副本 / 該客戶端 | 畫面停在舊狀態 | 副本重連 Redis 後對所有連線送 `resync_required`；客戶端以 seq 缺號或心跳發現落後，以 `since_seq` 補齊（Q4.2） | `test_redis_reconnect_asks_clients_to_resync`、`test_every_client_converges_to_the_database` |
| ③ | 鎖位已到期，逾時 worker 尚未釋放 | 想買該座位的人 | 座位多被占用至多約 1 秒（worker 每秒掃描）；worker 掛掉時直到重啟 | 判斷用資料庫時鐘，worker 重啟後一次處理所有到期訂單（Q2.3） | `test_expiry_releases_seats_without_sleeping` |
| ④ | **金流已扣款，付款成功的回呼尚未進來**（API 掛掉、回呼重試用盡、處理回呼途中當機） | **我們的資料庫** | **買家已付錢、訂單仍是待付款；鎖位到期後座位被釋放並賣給別人** | 對帳 worker（`app/payments/reconcile.py`）向金流查詢逾 10 秒仍 pending 的付款，以與回呼相同的冪等函式套用結果（Q2.2） | `tests/test_reconcile.py`、演練 A |
| ⑤ | 匯入 job 寫到一半 worker 當機 | 活動擁有者 | 進度停住 | 寫入在單一交易，當機即整批回滾；心跳逾時後由其他 worker 以新 token 接手重做 | `test_a_slow_worker_whose_job_was_reclaimed_cannot_double_import` |
| ⑥ | 登出 / 停權已寫入 DB，Redis 憑證快取尚未更新、WebSocket 尚未斷線 | 其他 API 副本 | 舊 token 多用一瞬間 | DB 先寫、快取後寫（Q5.1）；WebSocket 由 `hctm:auth` 通知立即斷線，另每次心跳重新驗證 | `test_logout_closes_the_stream_immediately`、`test_revocation_is_caught_by_heartbeat_even_without_the_announcement` |

**最危險的是 ④**，原因有三：
1. 牽涉金錢：買家付了錢卻拿不到票，是客訴與法律責任，不只是畫面延遲。
2. 會擴大成超賣般的結果：鎖位到期後座位回到可售，被第二人買走；第一人的錢已被扣。
3. 我們無法從自己的系統察覺：資料庫內一切看起來都「一致」（一筆待付款訂單），真相只在金流那邊。①②③⑤⑥ 最壞只是延遲，且由我們自己的資料就能修復。

### 2.2 在最危險時刻 `kill -9` 之後如何收斂

**機制**：
- 回呼與對帳走**同一個**冪等函式 `apply_payment_result`（`app/orders/service.py`）：先 `SELECT … FOR UPDATE` 鎖付款列，非 `pending` 即視為重複、什麼都不做。回呼、重送的回呼、對帳三者怎麼交錯，都只會生效一次（`test_callback_and_reconciliation_settle_once`）。
- 對帳 worker（`app/payments/reconcile.py`，每 5 秒）只看 `status = 'pending'` 且建立超過 `PAYMENT_RECONCILE_AFTER_SECONDS`（10 秒）的付款，向金流 `GET /payments/{id}` 查詢：

  | 金流回答 | 處理 |
  | --- | --- |
  | succeeded | 訂單改為已付款、座位改為已售，並照常寫 outbox 推播；若鎖位已到期，則標記 `needs_refund`（與遲到回呼相同規則，Q1.2） |
  | failed | 付款標記失敗，訂單維持待付款，買家可在鎖位內重試 |
  | pending / 無法連線 | 下一輪再問 |
  | 查無此筆，且已超過 `PAYMENT_UNKNOWN_FAIL_SECONDS`（300 秒） | 付款標記失敗（金流沒有紀錄代表沒有扣款） |
  | 金額不符 | 不處理，記錄 error，**需要人工**（可能是竄改或金流錯誤，不應自動決定） |

- 對帳跑在 worker 容器內，**不依賴 API**：API 全部掛掉時，訂單照樣會被修正。

**收斂時間**：最壞約 `10 秒（等待回呼的寬限）+ 5 秒（對帳間隔）+ 金流查詢時間` ≈ 15 秒，遠小於 600 秒的鎖位時間，所以座位不會在對帳前被釋放轉售。若 worker 也一起掛掉，收斂時間是「worker 重啟時間 + 上述 15 秒」；只要在鎖位到期前重啟，結果不變；超過鎖位時間才重啟，會走 `needs_refund` 路徑（座位可能已轉售，退款需人工處理，見已知限制）。

**是否需要人工**：一般情況不需要。需要人工的只有兩種：金額不符（error），以及 `needs_refund = true` 的退款（本系統未實作退款 API，見假設 A14）。

**實際演練**：`python3 scripts/drill_kill9.py`（對執行中的 Docker Compose）。

- 演練 A：付款開始後立刻以 SIGKILL 殺掉**所有** API 副本並保持停機，讓成功回呼無法送達。
- 演練 B：SIGKILL worker（outbox relay），在停機期間提交一筆座位變更，再重啟 worker。

實測結果（2026-11-27，MacBook Air M 系列，Docker Desktop，API 2 副本）：

| 演練 | 製造的故障 | 收斂時間 | 是否需要人工 | 結果 |
| --- | --- | --- | --- | --- |
| A | 付款開始後 0.3 秒 SIGKILL 所有 API 副本並保持停機；金流於約 4 秒扣款，回呼全部送不進來 | 付款開始後 **10.6 秒**訂單成為已付款（API 仍停機中） | 否 | 座位為已售、需退款筆數 0；鎖位尚餘 589 秒，遠在可能被轉售之前就已收斂；API 重啟後查詢訂單為 `paid` |
| B | SIGKILL worker（outbox relay）並保持停機，期間提交 1 筆座位變更 | 重啟指令完成後 **1.6 秒**推出（含容器啟動 5.7 秒） | 否 | 停機期間該筆一直留在 outbox（延遲，未遺失），重啟後推出 |

演練 A 的 10.6 秒符合預期：`PAYMENT_RECONCILE_AFTER_SECONDS`（10 秒）加上對帳間隔的等待。若要更快，可調低這兩個值，代價是對金流的查詢變多。

<details><summary>原始輸出</summary>

```text
=== Drill A: SIGKILL every API replica while a charge is in flight ===
[   0.2s] payment-mock: callback delay 4000 ms for this drill
[   5.7s] order 3 (event 2, seat 3): payment pay_87e8abce756b450f80e2b8e976f2ff21 started
[   6.0s] all API replicas killed with SIGKILL (and kept down)
[   6.1s] provider charges at ~4s; its callbacks will fail
[  16.3s] order 3 is PAID with the API still down (converged 10.6s after the charge started)
[  16.4s] seat hold had 589s left: settled well before it could be resold
[  30.0s] API back: GET /orders/3 -> 200 status=paid
[  30.4s] seat 3 is sold; payments needing refund: 0
RESULT A: converged in 10.6s, no manual step, API was down throughout.

=== Drill B: SIGKILL the worker (outbox relay) around a seat change ===
[  35.6s] worker killed with SIGKILL (and kept down)
[  36.0s] order 4 committed; outbox rows waiting to be pushed: 1
[  39.4s] 3s later, worker still down: 1 waiting (delayed, not lost)
[  43.5s] worker restarted
[  45.1s] outbox drained 1.6s after the restart command (5.7s incl. container start)
[  45.2s] cleanup: cancelled order 4 -> 200
RESULT B: every committed change was pushed after restart (1.6s).
```

</details>

### 2.3 鎖位逾時使用哪一個時鐘、如何不 sleep 測試

**使用資料庫（PostgreSQL）的時鐘。** 下單時寫入 `hold_expires_at = now() + make_interval(secs => SEAT_HOLD_SECONDS)`（`service.py:191`），逾時判斷是 `WHERE hold_expires_at <= now()`（`service.py` `expire_holds`），開賣時間判斷 `sale_start_at <= now() AND now() < sale_end_at` 也一樣。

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
    FOR UPDATE SKIP LOCKED)                                     -- 第 273 行
UPDATE orders o SET status = 'expired', ...
FROM due
WHERE o.id = due.id AND o.status = 'pending_payment'           -- 第 277 行（讓它正確的那一行）
RETURNING o.id
```

- 第 273 行：兩個 worker 同時掃描時，A 已鎖住的列 B 會**略過**而不是等待，兩者自然分到不同的訂單。
- **第 277 行是讓它正確的那一行**：即使沒有 `SKIP LOCKED`（例如 B 在 A 提交後才讀到同一列），條件 `status = 'pending_payment'` 也讓第二次更新影響 0 列。後續的座位釋放只處理 `RETURNING` 回來的訂單，所以不會重複釋放。
- 釋放座位同樣是條件式更新：`UPDATE seats … WHERE order_id = ANY(:ids) AND status = 'held'`。

測試：`test_two_expiry_workers_release_each_order_once`。4 個逾時任務同時處理 20 筆到期訂單，結果恰好 20 筆 `expired`、20 筆座位釋放事件。

## 3. Q3 重試、冪等與限購

### 3.1 相同 Idempotency-Key 重送的三種情況

實作：`backend/app/orders/idempotency.py`。紀錄以 `(user_id, key)` 唯一，同時存請求內容的雜湊（方法、路徑、canonical JSON body）。

| 情況 | 回傳 | 理由 |
| --- | --- | --- |
| **第一次已成功** | 原本的 **201 與完全相同的訂單內容**，加標頭 `Idempotent-Replayed: true` | 用戶端逾時不代表請求失敗。回放原結果，用戶端可以安全重試，不會產生第二張訂單。冪等紀錄與訂單**在同一個交易提交**（`orders.py:93–94`），所以「訂單成立了但紀錄沒寫到」不會發生。若第一次是業務失敗（例如 409 座位已被買走），也回放同一個失敗。 |
| **第一次仍在處理中** | **409 `IDEMPOTENCY_IN_PROGRESS`** 加 `Retry-After: 1` | 不能平行再執行一次（會重複下單），也不能等待（佔住連線）。告訴用戶端稍後再試，屆時就會拿到第一種情況的結果。若原請求已當機（`kill -9`），紀錄的租約 `locked_until`（30 秒）過期後，重試會接手處理。接手時發出新的 owner token；原請求若其實只是很慢，它在提交前檢查 token 不符就回滾（`idempotency.py:145`），不會兩邊都成立。 |
| **相同 key、內容不同** | **422 `IDEMPOTENCY_KEY_REUSED`** | 這幾乎一定是用戶端的 bug（重用了 key）。回放舊結果會讓用戶端誤以為新請求成功；執行新請求又違反「同 key 同結果」。所以明確拒絕。 |

另外：沒帶 key 回 428。非預期錯誤（5xx）會刪除紀錄，讓用戶端可以直接重試。紀錄保留 24 小時（`IDEMPOTENCY_TTL_HOURS`）。

測試：`backend/tests/test_idempotency.py`（三種情況各一個測試，另有當機接手、慢請求不得提交、10 個併發重試只產生 1 張訂單）。

### 3.2 同一使用者同時以兩個不同的 key 配位，合計超過 4 張

**是，限購檢查與寫入在同一個原子操作內。** 位置：`backend/app/orders/service.py:111–133`（檢查）與 `:188`（INSERT），兩者在同一個資料庫交易裡，並由交易層級的 advisory lock 序列化：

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

**在資料庫內**（`service.py:168–178`）：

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

| 步驟 | 位置 | 做什麼 |
| --- | --- | --- |
| 1 | `app/realtime/changes.py:36–56` | 業務交易內以**一個語句**寫入 `outbox`（一則訊息，含寫入時間 `changed_at_ms`）與 `seat_events`（每座位一列，永久歷史，以 `outbox_id` 連結）。**尚未編號**，不碰任何共用的資料列 |
| 2 | 業務交易 `COMMIT` | 座位變更與它的訊息一起生效或一起消失（transactional outbox） |
| 3 | `app/realtime/relay.py` | worker 每 50ms（`RELAY_INTERVAL_MS`）執行；`pg_try_advisory_xact_lock` 保證同一時間只有一個 relay |
| 4 | `relay.py:42–94` `number_once` | **編號**：取已提交、未編號的訊息（`ORDER BY id`），依活動遞增 `events.last_seq`，把連續的 seq 寫進訊息與對應的 `seat_events`，**提交** |
| 5 | `relay.py:97–` `publish_once` | 取已編號、未推送的訊息（`ORDER BY event_id, seq`） |
| 6 | 同上 | 以 pipeline 依序 `PUBLISH hctm:event:{id}`；失敗則回滾，整批下輪重送 |
| 7 | 同上 | Redis 接受後才 `UPDATE outbox SET published_at = now()` 並提交 |
| 8 | `app/realtime/hub.py:201` | 每個 API 副本**只有一條** Redis 訂閱（`PSUBSCRIBE hctm:event:*`），由單一 task 依收到順序分派 |
| 9 | `hub.py:75` `offer` | 放進該連線的有界佇列（不等待） |
| 10 | `app/api/routers/realtime.py` `_send` | 每條連線一個 task 依佇列順序送出 WebSocket 文字框 |

**順序由資料庫保證，不靠訊息系統**：
- **序號由唯一的 relay 指派，不在業務交易內**。同一活動的 seq 連續、不重複、不跳號，因為只有持有 relay 鎖的那一個在遞增 `events.last_seq`。
- **同一座位的變更，seq 順序一定等於提交順序**：第二個交易要先取得同一座位的列鎖，必須等第一個提交後才能寫入自己的訊息，所以 outbox `id` 一定比較大。relay 能看到第二筆時，第一筆早已提交、也看得到；relay 依 `id` 編號，所以第一筆的 seq 較小（`test_one_seat_changing_hands_is_numbered_in_commit_order`）。**不同座位**的變更彼此可交換，順序不影響最終畫面。
- **先編號並提交，才推送**：推送出去的每個 seq 都已存在資料庫，因此補洞（`seat_events`）與重連補送看到的，和客戶端收到的完全一致。編號後、推送前當機，下一輪會推送已編號的訊息。
- **為什麼不在業務交易內編號**：原設計在下單交易內 `UPDATE events SET last_seq = last_seq + 1`，這把活動列鎖要持有到提交，同一活動的所有購買因此一次只能進行一筆。持鎖時間包含提交時的磁碟同步，以及 API 程序在高負載下送出下一個指令的延遲。正式壓測 A 只有每秒約 40 筆完成、70% 逾時（LOADTEST.md §8.3）。改由 relay 編號後，業務交易不再有任何共用的資料列，等鎖降為 0。
- 之後每一段都是 FIFO：Redis Pub/Sub 對單一訂閱連線依發布順序送達；hub 單一 task 分派；佇列 FIFO；WebSocket 建立在 TCP 上。
- **但以上只是「通常有序」的最佳化，正確性不依賴它**：每則訊息都帶 seq，客戶端只接受 `seq == 目前 + 1`、丟棄 `≤ 目前`、遇到跳號就補洞（Q4.2）。所以即使某段出現重送（relay 當機重發）或缺漏（斷線），畫面仍會回到正確狀態。

**多副本仍成立**：所有副本訂閱同一個 Redis 頻道，收到同一串依 seq 排列的訊息；每個副本獨立轉送，彼此不需協調。客戶端連到哪一個副本、中途換副本（重連時 nginx 可能分到另一台），都以 `since_seq` 接續。

驗證：
- `test_committed_changes_are_published_in_seq_order`、`test_only_one_relay_publishes_at_a_time`（4 個 relay 同時跑，仍是 1–10 不重不亂）
- `test_every_replica_delivers_every_change`（兩個真實 uvicorn 副本，兩邊都收到 1、2、3）
- `test_one_redis_subscription_per_replica`（3 個客戶端，`PUBSUB NUMPAT = 1`）
- `test_every_client_converges_to_the_database`：兩個副本、15 人併發搶 60 席並隨機取消，3 個觀看者（其一每 150ms 被斷線一次），結束時三者的座位狀態都與資料庫**完全相同**、seq 無缺號。一次實測：77 筆變更，被斷線的客戶端重連 35 次，仍套用全部 77 筆。

### 4.2 客戶端如何得知漏了事件、如何回到正確狀態

協議（參考實作 `app/realtime/watch.py`，前端照同一份邏輯）：

1. `GET /events/{id}/seats`：拿到座位快照與快照的 `seq`（`REPEATABLE READ` 下同一個快照讀出 seq 與座位）。快照可能已包含「已提交、relay 還沒編號」的變更；這些變更之後會拿到比快照 seq 大的編號再送來，客戶端再套用一次。同一座位的後續變更也一定排在它之後（Q4.1），所以畫面最多短暫回到稍舊的狀態，下一則訊息就收斂，不會停在錯的狀態。
2. 連線 `/ws/events/{id}?token=…&since_seq=<快照 seq>`：伺服器先註冊連線、再讀目前 seq、送 `hello`，接著從 `seat_events` 補送快照之後的變更，然後才送即時訊息。先註冊再讀 seq，所以讀取之後提交的變更一定已在佇列中，不會落在兩者之間。
3. 收到 `seats` 時（`SeatView.apply`）：
   - `seq ≤ 目前`：重複（at-least-once），丟棄
   - `seq == 目前 + 1`：套用
   - `seq > 目前 + 1`：**漏了**，呼叫 `GET /events/{id}/seat-changes?since_seq=<目前>` 補齊後再套用
4. **心跳**（每 5 秒，帶該副本已送出的最新 seq）：就算沒有新事件，客戶端也能發現自己落後（心跳的 seq 比自己大）。
5. 收到 `resync_required`：重抓快照（第 1 步）。
6. 斷線（4401 / 4404 以外）：以 `since_seq=<目前>` 重連，伺服器補送期間漏掉的變更。

補送的訊息由 `seat_events` 重建（`app/realtime/replay.py`），與當初即時推送的內容逐位元組相同（`test_reconnect_with_since_seq_replays_what_was_missed`），客戶端只需一套處理邏輯。超過 1000 筆或 seq 不合理時，伺服器改送 `resync_required`，因為重抓快照比補 1000 筆便宜。

驗證：`tests/test_ws_resume.py`（補送、補送後接即時不缺號、不合理的 seq、落後太多、HTTP 分頁補洞、跳號偵測、收斂測試）。

**已知限制**：心跳的 seq 來自副本自己收到的最新訊息。若副本漏掉的恰好是「最後一則」且之後再無變更，心跳無法揭露；但副本只會在 Redis 連線中斷時漏訊息，而重連時已對所有客戶端送出 `resync_required`，所以這個情況已被涵蓋。

### 4.3 慢速客戶端緩衝已滿時的行為與最壞情況

**行為**：每條連線的送出佇列上限為 `WS_SEND_QUEUE_SIZE`（256 則）。hub 放入佇列時從不等待（`hub.py:75`）；佇列滿時（`hub.py:81`）**清空該連線的積壓，只放一則 `resync_required`**，連線不中斷。

| | 內容 |
| --- | --- |
| **捨棄了什麼** | 該慢速客戶端積壓的增量訊息 |
| **換來什麼** | ① 每條連線的記憶體有上限（256 則 × 約 150 bytes），2000 個慢速客戶端也只約 75MB；② 一個慢客戶端不會拖慢 hub，因此**不影響同一副本上的其他客戶端**；③ 不必斷線重連，省去重新驗證與重建連線的成本 |
| **替代方案** | 讓 hub 等待（一個慢客戶端拖住所有人）；無上限佇列（記憶體被耗盡，512MB 容器會被 OOM kill）；直接斷線（效果類似，但客戶端多一次重連與重新驗證） |

**最壞情況：畫面錯多久、錯到什麼程度**：
- **多久**：最多約「慢速客戶端讀完已送進 TCP 緩衝區的資料的時間 + 重抓快照的時間」。`resync_required` 一放進佇列就是下一則要送的訊息，不必等心跳。若連客戶端的網路都斷了，則在重連後以 `since_seq` 或快照修正。
- **錯成什麼樣**：只會是「顯示的座位狀態比實際舊」，例如顯示可選、實際已被鎖住或售出（或反過來）。
- **不影響正確性**：下單一律由資料庫在列鎖下判斷（Q1.1），畫面過期的使用者點下去只會收到 409 `SEAT_UNAVAILABLE`，**不會因此超賣**。

驗證：`test_slow_consumer_gets_resync_instead_of_unbounded_backlog`（佇列上限 3、塞入 10 則：佇列不超過 3 則且含 `resync_required`）。

### 4.4 壓測情境 B 的實測結果

情境設計與量測方式見 [LOADTEST.md §6](LOADTEST.md#6-情境-b2000-條即時連線訂閱同一活動lt-02dq-44)。

正式壓測（2026-11-28 第三次，Apple M3 / Docker Desktop，API ×2，壓測端在同一台機器；原始輸出 `loadtest/results/20261128-024448-all/scenario_b.md`）：

| 指標 | 結果 |
| --- | ---: |
| 連線成功率 | **2,000 / 2,000（100%）** |
| 建立連線到 `hello` p50 / p95 / p99 | 18.7 / 613 / 789 ms |
| 座位事件 | 1,054 個（每秒 17.6 個），推出 2,108,000 則訊息 |
| **推播延遲 p50 / p95 / p99**（寫入 → 收到） | **185.1 / 675.5 / 1,113 ms**（最大 2,266 ms） |
| 即時串流中的缺號、重同步、非預期重連 | 0 / 0 / 0 |
| **結束時漏事件的連線** | **0** |

延遲的定義：伺服器寫入變更時的資料庫時鐘（`changed_at_ms`，提交前數毫秒）到觀看者收到為止，包含提交、relay 輪詢、Redis、副本分派與 WebSocket 傳送。資料庫與壓測端在同一個 Docker 虛擬機內，共用時鐘。

**怎麼解讀**：
- 主要時間花在 API 副本逐一送出：每個副本要把每個事件送給約 1,000 條連線，兩個副本的 CPU 約 90%；資料庫執行中的連線平均只有 0.8 個。
- 第一次正式壓測連線成功率只有 1.5%，原因是每條連線都數一次座位，修正後才有這組結果（LOADTEST.md §8.4）。
- 要再降低延遲：增加副本，讓每個副本負責更少連線；或者同一則訊息只序列化一次，再送給所有連線。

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
- 本專案的做法：`_job_for_reader` 一律 join `events` 檢查擁有者或 Admin；非擁有者回 404 而非 403，不透露 job 是否存在。授權矩陣以「其他 User」身分實際呼叫這兩個端點驗證（2026-11-28 共 28 個路由 × 5 種身分，140 個案例）。
- 其次是**金流回呼**（P4）：它沒有使用者身分，必須改用 HMAC 簽章驗證，最容易被當成「內部端點」而不設防。

## 6. Q6 監控數據

### 6.1 各指標的資料來源、時間窗口、儲存方式

| 指標 | 資料來源（量測層） | 時間窗口 | 儲存 | 全系統怎麼算 |
| --- | --- | --- | --- | --- |
| RPS | 每個 API 副本的請求 middleware（`app/core/middleware.py` → `app/monitoring/metrics.py` `observe_request`），以**請求結束時**的牆鐘整秒分桶；`/healthz`、`/readyz`、指標 API 本身不計 | 1 秒 | `metrics_per_second`，主鍵 `(ts, instance_id)`，每副本每秒一列 | 同一秒各副本的 `requests` **加總** |
| 錯誤率 | 同上，分別計數 4xx、5xx；5xx 之中的 503 `SERVICE_BUSY`（過載時的快速拒絕）另計於 `counters` 的 `error:SERVICE_BUSY`，圖表與告警把它和真正的故障分開（6.2） | 1 秒；摘要取最近 10 個完整秒 | 存**分子與分母**（`errors_4xx`、`errors_5xx`、`requests`），不存比率 | 先各自加總再相除；不平均各副本的比率 |
| p50 / p95 / p99 | 同上，延遲寫入**固定邊界的直方圖**（`app/monitoring/histogram.py`，1ms–10s 共 23 桶） | 1 秒；摘要合併 10 秒的直方圖 | `latency_hist`（jsonb，只存非零桶） | **合併直方圖後**再算分位數，桶內線性內插，誤差不超過該桶寬度。不平均各副本的 p99（`test_merged_p99_is_not_the_average_of_replica_p99s`：平均法會高估約 50 倍） |
| 即時連線數 | 每個副本 WebSocket hub 的 gauge（`Hub.connection_count`），每秒寫入時取樣 | 瞬時值 | `ws_connections` | 同一秒各副本加總 |
| 業務指標 | 程式內計數：`orders_created`、`tickets_held`、`error:<code>`（如 `error:SEAT_UNAVAILABLE` 即座位衝突）、`payment_<結果>`、`holds_expired`、`reconcile_<結果>`、`outbox_published`、`logs_dropped` | 1 秒 | `counters`（jsonb） | 各副本加總 |
| 程序存活與時鐘 | 每個程序（API 與 worker）**沒有流量的秒也寫一列**；`db_received_at` 由資料庫 `now()` 填入 | — | `service`、`db_received_at` | `instances`：最後回報時間、時鐘偏差（見 6.3） |

**寫入方式（F4-02）**：
- 每秒指標：每個程序每秒一次多列 `INSERT`。
- 存取日誌與應用程式日誌：放進記憶體佇列，每 500ms 或累積 1000 筆，以 `COPY` 一次寫入（`app/monitoring/batch.py`）。請求處理只做 `deque.append`，從不等資料庫。佇列上限 5 萬筆，滿了丟棄新的一筆並計入 `logs_dropped`，也會觸發告警。寧可丟日誌也不阻塞請求或耗盡記憶體，因為日誌是診斷資料，不是業務資料。
- **座位狀態變化事件（`seat_events`）刻意不走批次佇列**：它與座位變更在同一個交易內以一條多列 `INSERT` 寫入（`app/realtime/changes.py`）。原因是它是推播補洞（Q4.2）的來源，必須保證「座位變了就一定有事件」。若改成跨交易批次寫入，API 在佇列寫出前當機就會永久遺失事件，客戶端也補不回來。代價是每筆下單交易多一次寫入，壓測時一併量測（LOADTEST.md）。

**資料流**：程序內計數 → 每秒寫入 → `GET /api/v1/admin/metrics` 或 `WS /ws/admin/monitor`（每個副本每秒只查一次，推給該副本所有 Admin 連線）。

### 6.2 「圖表都正常但使用者正在受害」的情境

以下情境中 HTTP 回應全是 2xx，5xx 率與 p99 都正常，但使用者已經受害。告警規則（`app/monitoring/alerts.py`）因此直接看資料庫裡的業務狀態，而不只看 HTTP 數字：

| 情境 | 使用者遭遇 | 偵測規則 |
| --- | --- | --- |
| **金流收款後遲遲不給結果**（回呼遺失、金流延遲，對帳也問不到結果） | 已付款，訂單一直待付款 | `payments_stuck`：付款 pending 超過 60 秒（critical） |
| 逾時 worker 停擺 | 座位看起來被占用，其實沒人在付款，別人買不到 | `holds_not_released`：鎖位過期 10 秒仍未釋放（critical） |
| outbox relay 停擺或 Redis 有問題 | 座位圖停在舊狀態，點了才發現已售出 | `outbox_backlog`：未推送 > 100 筆或最舊 > 5 秒 |
| 每筆下單都得到「正確的」409 / 422（例如配位邏輯出錯） | 一直買不到 | `order_rate_drop`：下單速度不到前 5 分鐘平均的 20%，但流量還在 |
| worker 掛掉 | 以上全部 | `instance_silent`：由 **API 副本**評估，所以 worker 自己掛了也會發出 |
| 付款在保留過期**之後**才成功（2026-11-28 新增） | 已扣款卻沒有座位（Q1.2 的「擋不住的部分」） | `payments_need_refund`：過去 10 分鐘內有這種付款就告警（critical）；監控頁另顯示累計待退款筆數。沒有退款流程，需人工處理 |
| 買家不停重試失敗的付款 | 一直付不了款，但每個回應都是 200 | `payment_fail_rate`：最近 2 分鐘、至少 10 筆結果中失敗超過 30% |

**過載與故障分開**（2026-11-28 新增）：連線池用完時回 503 `SERVICE_BUSY`，這是刻意的快速拒絕（人太多），不是程式壞掉。它另外計數（`error:SERVICE_BUSY`），監控頁的錯誤率圖分成「5xx 故障」與「503 過載拒絕」兩條線；`high_5xx_rate` 不再計入 503，過載改由 `overloaded`（warning，超過 5% 的請求被拒）告警。否則壓測時 46% 的 503 會讓「系統故障」的 critical 告警一直亮著，真正的故障反而被淹沒。

**注入演練**（`python3 scripts/drill_alert.py`，2026-11-27，Docker Desktop）：把模擬金流的處理時間調成 10 分鐘，然後下單、付款。

```text
[   7.6s] order 5: payment started -> 200; the buyer saw only successes
[  68.8s] ALERT critical: 1 payment(s) pending for over 60s: buyers paid and are waiting, and reconciliation could not settle them
[  68.8s] meanwhile the charts: 5xx rate 0.0%, p99 145.5 ms
RESULT: alert 61.1s after the payment started (threshold ALERT_PAYMENT_STUCK_SECONDS=60 + evaluation every 2 s).
```

買家看到的每個回應都成功，5xx 率 0.0%、p99 145.5ms。告警在付款開始後 **61.1 秒**送達 Admin，等於門檻 60 秒加上一次評估間隔。自動化測試 `test_payments_stuck_fires_although_nothing_returned_an_error` 驗證同一情境，並確認 5xx 告警**沒有**觸發。

### 6.3 多副本寫入每秒指標的去重與遺失；副本時鐘慢 20 秒的現象

**不重複**：
- 主鍵 `(ts, instance_id)` 加 `ON CONFLICT DO NOTHING`。若寫入其實已提交、只是回應遺失，同一批重送時不會讓數字加兩次（`test_retrying_a_flush_never_counts_twice`）。
- 用 `DO NOTHING` 而不是累加是安全的：一秒結束後才會寫出，之後不會再有資料落進那一秒，所以重送的內容必定與已存的相同。
- 不同副本的 `instance_id` 是容器主機名稱，彼此不會互相覆蓋。這也是每個容器只跑一個 uvicorn 程序的原因（取捨表）。

**不默默遺失**：
- 寫入失敗時，那幾秒留在記憶體，下一秒重試（`test_a_failed_flush_is_retried_not_lost`）。最多保留 600 秒，超過則丟最舊的並計入 `metrics_rows_dropped`（`test_a_long_outage_drops_the_oldest_seconds_and_counts_them`）。
- **仍會遺失的部分**：程序被 `kill -9` 時，尚未寫出的最近 1–2 秒。這部分無法避免，除非每個請求都同步寫資料庫。
- **看得出遺失**：每個程序沒有流量的秒也寫一列 0，所以「這一秒沒有資料」與「這一秒沒有流量」分得開。前者會讓該秒標成 `partial`，持續 5 秒則觸發 `instance_silent`。正常關閉（部署、縮減副本、重啟）的程序，最後一列會帶 `"stopped": 1`，告警規則略過它，監控頁顯示「已正常停止」；`kill -9` 之類的當機不會留下這一列，所以照樣告警（`test_a_gracefully_stopped_process_is_not_reported_silent`）。

**副本時鐘慢 20 秒**（`test_a_replica_20_seconds_slow_backfills_the_past` 完整重現）：
1. 慢的副本把「現在」的請求記在 20 秒前的那一秒，圖表上**過去的點被回填**：20 秒前的數字事後變大。
2. 「現在」那一秒只有其他副本的流量，**最新幾秒看起來偏低**，像是流量下跌。
3. 對策一：慢副本最新的一列落在 20 秒前，所以之後 20 秒都被標成 `partial`，前端畫淡顯示，不會被讀成真的下跌。
4. 對策二：時鐘偏差以 `min(db_received_at − (ts + 1 秒))` 估計。取最小值可扣掉寫入延遲，因為一列不可能在那一秒結束前送達。超過 5 秒即觸發 `clock_skew` 告警，標示是哪個副本。

**為什麼不自動校正 ts**：可以用估計的偏差把該副本的資料平移回來，但估計值本身有約 1 秒的誤差。直接平移會讓圖表「看起來正常」，反而掩蓋了時鐘錯誤這個需要修的問題。所以選擇標示加告警，讓人去修 NTP。

### 6.4 兩個來源的數字不一致時相信哪一個

依「這個數字要回答什麼問題」決定，而不是固定相信某一邊：

| 問題 | 相信 | 理由 |
| --- | --- | --- |
| 賣了幾張、收了多少錢、某座位是誰的 | **資料庫的業務表**（`orders`、`order_items`、`payments`、`seats`） | 唯一真實來源（A1），正確性在交易內保證。`counters` 裡的 `orders_created` 是程序內計數：程序當機會少算最後 1–2 秒，回滾的交易也可能已計數，只適合看趨勢 |
| 使用者實際體驗到的成功率與延遲 | **壓測工具（客戶端）** | 伺服器量不到沒進到 API 的失敗：nginx 的 502、連線逾時、TCP 被拒、排隊等待連線的時間 |
| 問題出在哪一層、哪個副本 | **伺服器端每秒指標** | 能分副本、分秒，並與日誌用 request_id 對照 |

**預期的差異**（壓測時用來判斷「差異可解釋」）：
- 客戶端的 RPS 依送出時間計，伺服器依完成時間計，尖峰會錯開約一個延遲。
- 伺服器不計健康檢查。
- 客戶端的延遲包含網路與 nginx，所以通常比伺服器高。
- 伺服器的 5xx 若少於客戶端看到的錯誤，差額就是 API 之前就失敗的請求，應去看 nginx 日誌。

壓測後的一致性檢查一律以資料庫為準（Q1：一座位至多一筆有效訂單、座位與訂單狀態一致）。

**壓測中實際遇到的兩次不一致**：
- **成交筆數，相信資料庫**：第五次壓測情境 A，壓測端只統計到 907 筆付款成功，資料庫是 1,640 筆。差額是壓測端在 20 秒內等不到付款結果就放棄計數（「等不到付款結果」1,019 筆），付款其實已完成；一致性檢查以資料庫的 1,640 筆核對實收金額，完全相符（LOADTEST.md §8.14）。
- **使用者看到的錯誤，相信壓測端**：第三次壓測，壓測端收到 13,870 個 502，API 的指標與日誌卻幾乎沒有錯誤，因為這些請求在 nginx 就失敗了，根本沒進到 API。只看伺服器端的錯誤率會以為系統健康；兩邊的差額正是指向 nginx 的線索（LOADTEST.md §8.9、§8.10）。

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
| 座位事件順序號 | **relay 在提交後編號**（業務交易只寫未編號的訊息） | 業務交易內更新 `events.last_seq`（原設計）；資料庫 sequence | 原設計的活動列鎖讓同一活動的購買一次只能一筆，正式壓測 A 70% 逾時（LOADTEST.md §8.3）。sequence 會因回滾跳號，客戶端會誤以為漏了事件。relay 編號的代價：seq 順序是「relay 看到的順序」而非全域提交順序，但同一座位的變更仍依提交順序（座位列鎖保證），不同座位的變更可交換；推送多一個編號步驟（同一輪內，延遲不變） | `test_purchases_do_not_queue_on_the_event_row`、`test_one_seat_changing_hands_is_numbered_in_commit_order`、P5 推播測試 |
| WebSocket 連線的權限檢查 | 只查活動是否存在且可見（`ensure_visible`） | 沿用 `get_event`（含座位總數） | 2,000 人同時連線時，每條連線都數一次 1 萬個座位，資料庫被吃滿、連線成功率 1.5%（LOADTEST.md §8.4） | 情境 B |
| 熱路徑查詢的索引 | 以 `pg_stat_statements` 找出實際耗時的查詢，補 `seats(order_id)`（部分索引）、`metrics_per_second(db_received_at)`；測試檢查每個外鍵與這些欄位都有索引 | 開發時資料量小，看不出差別 | 每個索引讓寫入多一點成本；換來付款與釋放從全表掃描（平均 312 ms）變成索引查詢，資料庫總時間降為約 1/46（LOADTEST.md §8.8） | `test_hot_lookups_have_an_index`、`test_every_foreign_key_has_a_usable_index` |
| nginx 對上游的失敗判定與副本探索 | `max_fails=0`，副本健康交給 Docker healthcheck；uvicorn 保持連線 75 秒，長於 nginx 的 60 秒；`resolve` 每 5 秒重新查詢副本位址 | nginx 預設 `max_fails=1 fail_timeout=10s`；uvicorn 預設保持連線 5 秒 | 預設值讓一次偶發的連線錯誤停用副本 10 秒，兩個副本都停用時全部 502（第三次壓測 13,870 個）；只在啟動時解析位址，擴充到 4 個副本後流量仍集中在一個（LOADTEST.md §8.12）。代價：真正掛掉的副本，要等 healthcheck 或連線錯誤才被避開；需要 nginx 1.27.3 以上（LOADTEST.md §8.10） | 壓測 A |
| 等待付款結果 | 長輪詢 `GET /orders/{id}?wait=10`：回呼套用後經 Redis 喚醒所有副本上的等待者，等待期間不佔資料庫連線 | 每 0.5–1 秒輪詢；個人 WebSocket 頻道 | 一筆付款從 2–4 個請求變成 1 個；不必為個人頻道處理訂閱授權。代價：每個等待中的請求佔一條 HTTP 連線，最多 10 秒（LOADTEST.md §8.14） | `test_answers_as_soon_as_the_callback_is_applied`、`test_waiting_holds_no_database_connection` |
| 存取日誌寫入資料庫 | 高峰時抽樣：例行請求每程序每秒最多 200 筆，警告、錯誤、4xx/5xx、慢請求一律寫入 | 全部寫入；全部不寫（只留 stdout） | 日誌查詢頁要的是「出事的請求」，它們都保留；代價是高峰時部分成功請求在查詢頁看不到存取紀錄（`docker logs` 仍有），並以 `logs_sampled_out` 計數（LOADTEST.md §8.14） | `test_routine_access_lines_beyond_the_budget_are_counted_not_stored` |
| 查詢計畫 | 只有讀取／發布活動的交易 `SET LOCAL plan_cache_mode = force_custom_plan`；其餘維持 PostgreSQL 預設 | 每條連線都設定 `force_custom_plan`（第一版，已撤回） | 座位在各活動間分佈極不平均，通用計畫會把「數某活動座位」變成全表平行掃描；但購買路徑上統計資料落後於剛開賣的活動，依實際參數規劃反而選錯索引，限購檢查從 0.25 ms 變 1.8 ms（LOADTEST.md §8.13、§8.14） | `test_event_reads_plan_with_actual_parameters_for_that_transaction_only` |
| 過載時的回應 | 等不到資料庫連線超過 `DB_POOL_TIMEOUT_SECONDS`（10 秒）回 503 `SERVICE_BUSY` + `Retry-After` | 等到 30 秒後回 500 | 用戶端可分辨「過載請稍後再試」與「程式錯誤」；快速拒絕避免請求排隊到用戶端自己逾時 | 壓測 A |
| 連線池的使用規則 | 請求絕不在持有一條池連線時等待另一條：授權檢查後立即歸還連線 | 加大連線池；授權改用獨立 session | 加大連線池只是把死結的門檻往上移；規則加上回歸測試才能根除（LOADTEST.md §8.1） | `test_concurrent_orders_on_a_small_pool_all_succeed` |
| 冪等紀錄的寫入時機 | 處理前寫 in_progress（立即提交），完成紀錄與訂單同一交易 | 只在完成後寫 | 併發重送能立即看到「處理中」；當機時不會留下「有訂單但沒紀錄」 | `test_idempotency.py` |
| 付款結果的真實來源 | 金流回呼（HMAC 簽章），條件式更新訂單 | API 同步等待金流結果 | 金流可延遲、重送、亂序；回呼冪等即可正確 | `test_payments.py` |

| 推播傳遞 | Transactional outbox → 單一 relay → Redis Pub/Sub | API 提交後直接 PUBLISH；Redis Streams；PostgreSQL LISTEN/NOTIFY | 多一張表與 50ms 延遲，換得「提交了就一定會推、沒提交就不會推」；Pub/Sub 不保存訊息，遺漏由 `seat_events` 補送，所以不需要 Streams 的持久化 | `test_relay.py`、`test_crash_between_publish_and_mark_only_duplicates` |
| 副本訂閱 Redis 的方式 | 每副本一條 `PSUBSCRIBE hctm:event:*` | 每個活動各自 SUBSCRIBE / UNSUBSCRIBE | 沒人看的活動訊息也會收到（一次字典查找後丟棄），換得沒有「訂閱尚未生效就漏訊息」的競態，連線數也固定 | `test_one_redis_subscription_per_replica` |
| 慢速客戶端 | 有界佇列，滿了清空並送 `resync_required` | 等待；無上限佇列；直接斷線 | 慢客戶端要重抓快照，換得記憶體上限與其他客戶端不受影響（Q4.3） | `test_slow_consumer_gets_resync_instead_of_unbounded_backlog` |
| WebSocket 認證 | `?token=` 查詢參數（也接受 `Authorization` 標頭），先 accept 再以 4401 / 4404 關閉 | 握手時回 HTTP 403；cookie | 瀏覽器無法在 WebSocket 帶標頭；先 accept 才能讓前端分辨原因。token 可能出現在 proxy 日誌，nginx 的日誌格式只記 `$uri`（不含查詢字串） | `test_missing_or_bad_token_is_closed_4401` |
| 遺失回呼的補救 | 對帳 worker 查詢金流，與回呼共用冪等函式 | 只靠金流重試；人工對帳 | 每 5 秒一次輕量查詢，換得最危險時間窗（Q2.1 ④）約 15 秒內自動收斂 | `tests/test_reconcile.py`、演練 A |
| 每秒指標的去重 | 主鍵 `(ts, instance_id)` + `ON CONFLICT DO NOTHING`；只寫已結束的秒 | 寫入時累加（`DO UPDATE SET requests = requests + …`）；Redis 計數 | 重送不會重複計算；代價是當機時遺失最後 1–2 秒 | `test_retrying_a_flush_never_counts_twice` |
| 延遲分位數 | 固定邊界直方圖，跨副本合併後算 | 各副本自算 p99 再平均；存原始延遲 | 誤差不超過桶寬；儲存小、可任意合併 | `test_merged_p99_is_not_the_average_of_replica_p99s` |
| 日誌入庫 | 記憶體佇列 + `COPY` 批次；滿了丟新的並計數 | 每請求同步 INSERT；滿了阻塞 | 請求從不等資料庫；極端負載下可能丟日誌，但丟了看得到 | `test_batch_logs.py` |
| 座位事件的寫入 | 與座位變更同一交易（多列 INSERT） | 走批次佇列 | 推播補洞的正確性優先；每筆下單多一次寫入 | `test_crash_between_publish_and_mark_only_duplicates`、Q6.1 |
| 副本時鐘不準 | 標示 `partial` + `clock_skew` 告警，不自動平移 | 依估計偏差自動校正 ts | 不掩蓋需要修的錯誤 | `test_a_replica_20_seconds_slow_backfills_the_past` |
| 告警評估者 | worker 與所有 API 副本都嘗試，每輪 Redis `SET NX` 選一個 | 只在 worker 評估 | worker 掛掉時仍有人發出告警 | `test_an_api_replica_alerts_when_the_worker_is_dead` |
| 告警去重 | 部分唯一索引（每個 key 至多一筆進行中）+ 消失 10 秒才解除 + 60 秒冷卻內靜默重開 | 每次評估都通知；只靠程式判斷 | 不洗版；多個評估者同時寫入也只有一筆 | `test_concurrent_evaluators_open_one_alert`、`test_flapping_within_the_cooldown_reopens_silently` |
| 過載與故障的告警 | 503 `SERVICE_BUSY` 另計，`high_5xx_rate`（critical）不計入，另由 `overloaded`（warning）告警 | 所有 5xx 一起算 | 多一條規則與一個計數；換得壓測時 46% 的過載拒絕不會讓「故障」告警一直亮著，真正的故障不被淹沒 | `test_overload_503s_are_not_counted_as_faults` |
| 遲到付款（已扣款、無座位） | `payments_need_refund` 告警（過去 10 分鐘有新案例）＋監控頁顯示累計待退款筆數 | 只記在 `payments.needs_refund`，等人去查 | 每秒多一次走部分索引的計數；沒有退款流程時，至少讓人立刻知道要處理 | `test_a_late_payment_means_a_buyer_paid_without_a_seat` |
| 模擬金流的日誌 | 它自己以 `COPY` 寫入同一張 `access_logs` | 只輸出到 stdout | 一個 request_id 能查到金流端發生的事；真實金流的日誌拿不到，屆時改記錄我們這端的呼叫與回呼 | 手動驗證 + `test_one_request_across_services_in_time_order` |

| 報表的產生方式 | 同步：請求中產生，寫成暫存檔再串流回傳 | 背景 job：建立匯出 job，完成後以連結下載 | 50 萬筆約 55 秒，在 nginx 的 300 秒逾時內，實作與使用都簡單；代價是等待期間沒有進度。若資料再多一個數量級或要排程寄送，改成背景 job（可沿用座位匯入的 job 機制）。見 §8 | `test_reports.py`、LOADTEST.md §3 |
| 報表的記憶體 | server-side cursor 每批 2000 筆 + XlsxWriter `constant_memory` + 暫存檔 | 一次查出全部；openpyxl 一般模式 | 記憶體不隨訂單數成長；代價是工作表必須依列順序寫入、寫完不能回頭改 | `test_memory_does_not_grow_with_the_number_of_orders` |
| 同時匯出 | 每個副本同時只跑一個，第二個回 429 + `Retry-After` | 不限制；全系統排隊 | 單一副本的記憶體可預測；其他副本仍可接受匯出 | `test_one_export_at_a_time_per_replica` |
| 報表的時區 | 由 PostgreSQL `AT TIME ZONE` 轉換，表頭標明時區 | 在 Python 逐列轉換 | 少一次逐列計算；時區名稱先以 `zoneinfo` 驗證 | `test_times_are_in_the_requested_zone_and_say_so` |
| 前端技術 | 原生 JavaScript（ES modules），nginx 直接提供，無建置步驟 | React + Vite + TypeScript（ADR 0001 原案） | 一行指令啟動、離線可用、少一個會失敗的建置環節；代價是沒有型別檢查與元件框架。見 ADR 0002 | `node --test proxy/tests/*.test.mjs` |
| 座位圖的繪製 | 一個 Canvas；變更只重畫受影響的座位，同一畫格內合併 | 每座位一個 DOM 元素；虛擬化列表 | 一萬個座位仍流暢；代價是無障礙需另外提供文字（游標提示、計數） | `seatmap.test.mjs`、瀏覽器實測 |
| 座位圖的上限 | 超過 20,000 席不載入座位圖，只提供依區域配位 | 一律載入 | 避免 125 萬席的壓測活動把瀏覽器卡死；需求是一萬席 | 瀏覽器實測 |
| 前端快取 | nginx 對靜態檔送 `Cache-Control: no-cache`（每次 304 重新驗證） | 雜湊檔名 + 長效快取 | 無建置就沒有雜湊檔名；重新驗證讓部署立即生效 | 瀏覽器實測 |

## 8. 報表匯出（F5-01 ～ F5-04）

`GET /api/v1/events/{id}/reports/sales.xlsx?tz=Asia/Taipei`（`app/reports/sales.py`）。

**內容**：三張工作表。
- **摘要**：活動資訊、已付款訂單數、總售出張數、票價總額、服務費總額、總營收、匯出時間、時區與計入範圍說明。
- **區域彙總**：每區的座位數、已售、保留中、可售、售出金額、售出率。
- **訂單明細**：每筆已付款訂單一列。

摘要與區域彙總都是 SQL 聚合，不是在 Python 加總明細。

**時區（F5-02）**：`tz` 參數預設為 `REPORT_TIMEZONE`，先以 `zoneinfo` 驗證，不合法回 422 `INVALID_TIMEZONE`。轉換由 PostgreSQL `AT TIME ZONE` 處理。每個時間欄的表頭都寫明時區，例如「下單時間（Asia/Taipei）」，摘要頁另有一行說明。

**金額（F5-03）**：一律以數值寫入，套用 `#,##0` 數字格式，Excel 可直接加總。測試檢查儲存格類型是數字，不是文字。

**512MB 內完成（F5-04）**：
1. 資料庫以 server-side cursor（`session.stream`）每次取 2000 筆，不一次載入。
2. XlsxWriter 使用 `constant_memory` 模式，每寫完一列就存到暫存檔。
3. 完成的活頁簿是暫存檔，串流回傳後刪除。
4. 寫 Excel 是 CPU 工作，放在執行緒（`asyncio.to_thread`），匯出期間該副本仍能回應其他請求。
5. 每個副本同時只跑一個匯出，避免多個大匯出疊加。

實測：50 萬筆（45 萬筆已付款）在 512MB 的 API 容器內 54.9 秒完成，API 程序 RSS 只增加 3 MB，容器匿名記憶體峰值 99 MB（LOADTEST.md §3）。

**權限**：Admin 與 Viewer 可匯出所有看得到的活動；User 只能匯出自己建立的活動，其他活動回 403；看不到的草稿回 404。已納入權限矩陣測試。

**同步還是背景 job**：目前採同步，因為 50 萬筆約 55 秒，在 nginx 300 秒的逾時內，而且使用者只要點一次就拿到檔案。缺點是等待時沒有進度，連線中斷就要重來。若資料量再大一個數量級、需要排程寄送，或要顯示進度，就改成背景 job：沿用座位匯入的 job 表與 `SKIP LOCKED` 認領機制，worker 產生檔案、存入資料庫或物件儲存，完成後推播下載連結。
