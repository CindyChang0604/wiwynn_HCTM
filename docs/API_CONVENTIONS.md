# API 設計公約

本文件是所有端點必須遵守的規則；FastAPI 自動產生的 OpenAPI（`/docs`、`/redoc`）是端點細節的唯一來源，本文件說明「為什麼這樣設計」。

## 1. 基本規則

- 版本前綴：`/api/v1`；WebSocket 為 `/ws/...`。
- 資源導向、名詞複數、kebab-case：`/api/v1/events/{event_id}/seat-imports`。
- 動作無法以 CRUD 表達時，用子資源動詞：`POST /events/{id}/publish`、`POST /orders/{id}/cancel`。
- JSON 欄位一律 `snake_case`。
- 時間：ISO 8601、UTC、結尾 `Z`（例：`2026-12-01T12:00:00Z`）。僅報表依指定時區輸出。
- 金額：整數，單位為新台幣「元」（需求規定四捨五入至整數元，不需小數）。
- ID：資料庫自增 `bigint`；對外以字串或數字皆可，文件統一為整數。

## 2. 認證

- `Authorization: Bearer <access_token>`。
- token 為短效 JWT，內含 `sub`（user_id）、`sid`（session id）、`ver`（使用者 token_version）、`role`。
- 每次請求檢查：session 未撤銷、`ver` 等於使用者目前的 `token_version`、使用者為啟用狀態。任一不符回 401。
- 登出只撤銷目前 session；停用使用者或修改角色會讓該使用者**所有** token 失效，需重新登入（新 token 才帶新角色）。
- 登入失敗一律回 401 `INVALID_CREDENTIALS`，不透露帳號是否存在；帳號已停用回 403 `USER_DISABLED`。
- WebSocket 以 query `?token=` 或第一個訊息帶 token；憑證失效時伺服器主動關閉（close code 4401）。

## 3. 錯誤格式（RFC 9457 Problem Details）

所有 4xx/5xx 回應：

```json
{
  "type": "https://hctm.example/errors/seat-unavailable",
  "title": "Seat unavailable",
  "status": 409,
  "detail": "2 of the requested seats are no longer available.",
  "code": "SEAT_UNAVAILABLE",
  "request_id": "7f3c2a9e4b1d4c0a",
  "errors": [{"seat_id": 1023, "reason": "held"}]
}
```

- `code`：穩定的機器可讀錯誤碼，前端依此判斷，不依 `detail` 字串。
- `request_id`：與回應標頭 `X-Request-ID` 相同，供 Admin 以 `request_id` 查日誌。
- `errors`：選填，欄位層級或項目層級的細節。

## 4. 狀態碼對照

| 狀態碼 | 使用時機 | 代表 code |
| --- | --- | --- |
| 200 | 成功讀取；冪等重放；同檔重複上傳回傳既有 job | — |
| 201 | 建立成功（活動、訂單） | — |
| 202 | 已受理、背景處理（座位匯入 job、大型報表） | — |
| 204 | 成功且無內容（登出、刪除） | — |
| 400 | 請求格式錯誤（JSON 壞掉、檔案格式無法辨識） | `BAD_REQUEST` |
| 401 | 未登入、token 過期或已失效；金流回呼簽章錯誤 | `UNAUTHENTICATED`、`INVALID_SIGNATURE` |
| 403 | 已登入但無權限 | `FORBIDDEN` |
| 404 | 資源不存在，或無權得知其存在 | `NOT_FOUND` |
| 409 | 狀態衝突：座位已被占、超過限購、有訂單的活動不可刪、冪等請求處理中、狀態不允許此操作、Email 已註冊、不可移除最後一位 Admin | `SEAT_UNAVAILABLE`、`INSUFFICIENT_SEATS`、`NOT_ON_SALE`、`PURCHASE_LIMIT_EXCEEDED`、`EVENT_HAS_ORDERS`、`IDEMPOTENCY_IN_PROGRESS`、`INVALID_STATE`、`EMAIL_TAKEN`、`LAST_ADMIN` |
| 412 | `If-Match` 版本不符（同時編輯） | `VERSION_MISMATCH` |
| 413 | 上傳檔案超過 20MB | `PAYLOAD_TOO_LARGE` |
| 422 | 驗證失敗：欄位錯誤、張數不在 1–4、CSV 列數超過 100,000、同 key 不同內容、cursor 無效 | `VALIDATION_ERROR`、`TOO_MANY_ROWS`、`IDEMPOTENCY_KEY_REUSED`、`INVALID_CURSOR` |
| 428 | 需要 `If-Match` 或 `Idempotency-Key` 卻未提供 | `PRECONDITION_REQUIRED` |
| 429 | 觸發限流 | `RATE_LIMITED` |
| 500 / 503 | 伺服器錯誤 / 依賴服務不可用（含金流） | `INTERNAL_ERROR` / `SERVICE_UNAVAILABLE`、`PAYMENT_PROVIDER_UNAVAILABLE` |

## 5. 分頁、篩選、排序

- 一律 **cursor（keyset）分頁**，不使用 OFFSET，避免資料持續寫入時重複或遺漏。
- 請求：`?limit=20&cursor=<opaque>`；`limit` 預設 20、上限 100。
- 回應：

```json
{ "items": [ ... ], "next_cursor": "eyJrIjpbIjIwMjYt...", "has_more": true }
```

- cursor 為 base64 編碼的「排序欄位值 + id」，並綁定排序與篩選條件；條件不同時拒用該 cursor（422）。
- 排序：`?sort=start_at` 或 `?sort=-created_at`，僅允許白名單欄位，並一律以 `id` 為最後的穩定排序鍵。
- 篩選：明確的 query 參數，例如 `category`、`venue`、`status`、`start_from`、`start_to`、`q`（關鍵字）。

## 6. 同時編輯（樂觀鎖）

- GET 單筆資源回傳 `ETag: "<version>"`。
- PATCH / DELETE 必須帶 `If-Match: "<version>"`；缺少回 428，不符回 412。

## 7. 冪等（Idempotency-Key）

- 建立訂單（`POST /events/{id}/orders`）**必須**帶 `Idempotency-Key`（8–100 字元，建議 UUID），缺少回 428。
- 業務失敗（例如 409 座位已被買走）也會被記錄並回放；非預期錯誤（5xx）不記錄，可直接重試。
- 範圍：`(user_id, key)`；保留 24 小時（可由 `.env` 調整）。

| 情況 | 回應 |
| --- | --- |
| 第一次請求已完成 | 重放當初的狀態碼與內容，加 `Idempotent-Replayed: true` 標頭 |
| 第一次請求仍在處理中 | 409 `IDEMPOTENCY_IN_PROGRESS`，附 `Retry-After` |
| 相同 key 但請求內容雜湊不同 | 422 `IDEMPOTENCY_KEY_REUSED` |

## 8. 追蹤

- 每個請求都有 `X-Request-ID`：Nginx 若未收到則產生，API 沿用並回傳於回應標頭與錯誤內容。
- API 呼叫 `payment-mock`、背景工作處理此請求衍生的工作時，沿用同一個 request_id：
  - 座位匯入 job 記住上傳請求的 id（`import_jobs.request_id`），worker 執行時沿用。
  - 逾時釋放沿用下單請求的 id，付款對帳沿用發起付款請求的 id，並以 `X-Request-ID` 帶給金流。
  - 模擬金流的回呼帶回同一個 id。
  - 其他週期任務每一輪各有一個 `<任務名>-xxxxxxxx` 的 id。
- API、worker、payment-mock 的日誌都批次寫入 `access_logs`，以 `GET /api/v1/admin/logs?request_id=` 依時間順序查出一個請求的完整經過。proxy（nginx）的存取日誌含同一個 id，輸出在 `docker compose logs proxy`。

## 9. 端點清單（初版，實作時以 OpenAPI 為準）

| 方法 | 路徑 | 說明 | 權限 |
| --- | --- | --- | --- |
| POST | `/api/v1/auth/register` | 註冊（預設 User） | 公開 |
| POST | `/api/v1/auth/login` | 登入，取得 token | 公開 |
| POST | `/api/v1/auth/logout` | 登出，撤銷目前 session | 已登入 |
| GET | `/api/v1/auth/me` | 目前使用者 | 已登入 |
| GET | `/api/v1/events` | 活動列表（分頁、篩選、排序） | 已登入 |
| POST | `/api/v1/events` | 建立活動（含區域與票價） | Admin、User |
| GET | `/api/v1/events/{id}` | 活動詳情（回傳 ETag） | 已登入 |
| PATCH | `/api/v1/events/{id}` | 修改活動（需 If-Match） | 建立者、Admin |
| DELETE | `/api/v1/events/{id}` | 刪除活動（有訂單則 409） | 建立者、Admin |
| POST | `/api/v1/events/{id}/publish` | 發布活動 | 建立者、Admin |
| GET | `/api/v1/events/{id}/seats` | 座位快照（含目前 `seq`） | 已登入 |
| GET | `/api/v1/events/{id}/seat-changes?since_seq=` | 某 seq 之後的座位變更（補洞，可分頁） | 已登入 |
| POST | `/api/v1/events/{id}/seat-imports` | 上傳 CSV/JSON，`mode=all_or_nothing|skip_invalid`；新 job 202、同檔 200 | 建立者、Admin |
| GET | `/api/v1/seat-imports/{job_id}` | job 狀態與進度 | 建立者、Admin |
| GET | `/api/v1/seat-imports/{job_id}/errors` | 錯誤報告（原始列號與原因，分頁） | 建立者、Admin |
| GET | `/api/v1/seat-imports/{job_id}/errors.csv` | 下載完整錯誤報告（CSV，串流輸出） | 建立者、Admin |
| POST | `/api/v1/events/{id}/orders` | 下單並鎖位：`{seat_ids}` 或 `{zone_code, quantity}`；需 Idempotency-Key | Admin、User |
| GET | `/api/v1/orders` | 我的訂單（Admin 可 `?scope=all`），新到舊、cursor 分頁 | Admin、User |
| GET | `/api/v1/orders/{id}` | 訂單詳情、座位、付款紀錄 | 買家本人、Admin |
| POST | `/api/v1/orders/{id}/cancel` | 取消未付款訂單並釋放座位 | 買家本人、Admin |
| POST | `/api/v1/orders/{id}/payments` | 向模擬金流發起付款（結果以回呼通知） | 買家本人 |
| POST | `/api/v1/payments/callback` | 金流回呼（HMAC 簽章驗證，不使用者 token） | 金流服務 |
| GET | `/api/v1/events/{id}/reports/sales.xlsx?tz=Asia/Taipei` | 銷售 Excel 報表 | Admin、建立者、Viewer |
| GET | `/api/v1/admin/users` | 使用者列表 | Admin |
| PATCH | `/api/v1/admin/users/{id}` | 修改角色、啟用狀態 | Admin |
| GET | `/api/v1/admin/logs?request_id=` | 依 request_id 依時間查跨服務日誌；不帶則為最新日誌（可篩 service、level） | Admin |
| GET | `/api/v1/admin/metrics?seconds=60` | 每秒全系統指標、10 秒摘要、各程序存活與時鐘偏差 | Admin |
| GET | `/api/v1/admin/alerts?state=open` | 告警列表（open / resolved / all） | Admin |
| POST | `/api/v1/admin/alerts/{id}/ack` | 確認告警 | Admin |
| WS | `/ws/events/{id}?token=&since_seq=` | 座位狀態與匯入進度即時推送 | 已登入 |
| WS | `/ws/admin/monitor?token=` | 每秒指標與即時告警 | Admin |
| GET | `/healthz`、`/readyz` | 存活 / 就緒檢查 | 公開 |

## 10. 付款流程

1. `POST /orders/{id}/payments` → 回 `payment_id`、`pay_url`，狀態 `pending`。同一訂單已有進行中的付款時回傳該筆。
2. 模擬金流延遲數百毫秒後，以 `POST /api/v1/payments/callback` 通知結果，標頭 `X-Payment-Signature: sha256=<HMAC-SHA256(PAYMENT_CALLBACK_SECRET, 原始 body)>`，並帶原請求的 `X-Request-ID`。
3. 成功：訂單 `paid`、座位 `sold`。失敗：付款 `failed`，訂單維持 `pending_payment`，可在鎖位期間內再付一次。
4. 回呼可能重送、遲到：重送回 `{"result": "duplicate"}` 不做事；訂單已逾時或取消後才到的成功回呼回 `{"result": "refund"}`，不動座位，付款標記 `needs_refund`。
