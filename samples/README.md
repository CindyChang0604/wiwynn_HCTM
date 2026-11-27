# 座位匯入範例檔

欄位：`zone_code,row_label,seat_number`（CSV 需有表頭；JSON 為物件陣列，或 `{"seats": [...]}`）。
範例檔使用區域代碼 `VIP`、`A`、`B`，請先建立含這三個區域的活動（見 [`event.json`](event.json)）。

| 檔案 | 列數 | 用途 | 匯入結果 |
| --- | --- | --- | --- |
| [`seats_small.csv`](seats_small.csv) | 30 | 最小可用範例 | 30 筆成功 |
| [`seats_small.json`](seats_small.json) | 30 | JSON 格式範例（同一批座位） | 30 筆成功 |
| [`seats_10k.csv`](seats_10k.csv) | 10,000 | 壓測情境 A 的座位 | 10,000 筆成功 |
| [`seats_with_errors.csv`](seats_with_errors.csv) | 9 | 示範錯誤報告 | `all_or_nothing`：全部不匯入；`skip_invalid`：3 筆成功、6 筆錯誤 |

`seats_with_errors.csv` 以 `skip_invalid` 匯入時的錯誤報告（列號為 CSV 實體行號，表頭是第 1 行）：

| 列號 | 原因 |
| --- | --- |
| 4 | `unknown zone_code 'ZZZ'` |
| 5 | `row_label is required` |
| 6 | `seat_number must be a positive integer` |
| 7 | `seat_number must be between 1 and 100000` |
| 8 | `duplicate of row 2 in this file` |
| 10 | `missing values (fewer columns than the header)` |

## 產生更大的檔案

```bash
python3 scripts/gen_seats.py --seats 100000 -o /tmp/seats_100k.csv   # 驗證「10 萬列 60 秒內」
python3 scripts/gen_seats.py --seats 500 --format json -o /tmp/seats.json
```

## 用 curl 走一次完整流程

```bash
BASE=http://localhost:8080/api/v1
TOKEN=$(curl -s -X POST $BASE/auth/login -H 'Content-Type: application/json' \
  -d '{"email":"user@hctm.local","password":"User#2026"}' \
  | python3 -c 'import sys,json;print(json.load(sys.stdin)["access_token"])')
AUTH="Authorization: Bearer $TOKEN"

# 1. 建立活動（草稿）
EVENT_ID=$(curl -s -X POST $BASE/events -H "$AUTH" -H 'Content-Type: application/json' \
  -d @samples/event.json | python3 -c 'import sys,json;print(json.load(sys.stdin)["id"])')

# 2. 上傳座位檔（背景匯入）；同一檔案再傳一次會回 200 與同一個 job
curl -s -X POST $BASE/events/$EVENT_ID/seat-imports -H "$AUTH" \
  -F file=@samples/seats_10k.csv -F mode=all_or_nothing

# 3. 查進度（把 1 換成上一步回傳的 id）
curl -s $BASE/seat-imports/1 -H "$AUTH"

# 4. 有錯誤時下載完整錯誤報告（CSV，可用 Excel 開啟）
curl -s $BASE/seat-imports/1/errors.csv -H "$AUTH" -o import-errors.csv

# 5. 發布
curl -s -X POST $BASE/events/$EVENT_ID/publish -H "$AUTH"
```
