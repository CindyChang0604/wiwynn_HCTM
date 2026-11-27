# LOADTEST

> 進行中。壓測情境 A、B 與一致性檢查將於 Phase 9 完成；本文件先記錄各階段的效能驗證。

## 1. 測試機器規格

| 環境 | 規格 |
| --- | --- |
| 開發 VM（Phase 1–3 量測） | 2 vCPU Intel Xeon 2.1GHz、Linux、PostgreSQL 16 與 Redis 7 為本機程序（非 Docker） |
| 開發者 Mac（Docker 內量測） | MacBook Air、Docker Desktop；測試容器使用 PostgreSQL 16（`postgres:16-alpine`），與正式環境相同 |
| 正式壓測機 | TODO(P9)：Docker Desktop 的 CPU／記憶體配置 |

## 2. 座位匯入：10 萬列需在 60 秒內完成（F2-11）

檔案：100,000 列 CSV（約 1.9 MB），區域 A、B 各 250 排 × 200 位。結果皆為 100,000 筆全部寫入、0 錯誤。

| 環境 | 上傳（收檔、SHA-256、建立 job） | 上傳到 job 完成（含解析、驗證、寫入） |
| --- | --- | --- |
| 開發者 Mac，Docker 內 PostgreSQL 16 | 0.04 秒 | **2.51 秒** |
| 開發 VM，本機 PostgreSQL 16 | 0.08 秒 | 2.80 秒 |

兩個環境都遠低於 60 秒的要求（約 4%）。

重現方式（在 Docker 內、與正式環境相同的 PostgreSQL）：

```bash
./scripts/test.sh -k 100k -s
```

輸出最後會印出 `100k-row import: upload …s, total …s`。

**為什麼快**：每列先在 Python 驗證（區域是否存在、格式、檔內重複），合格的列以 PostgreSQL `COPY` 一次載入暫存表，再用一次 join 找出與既有座位重複的列，最後以一次 `INSERT … SELECT` 寫入。整個過程只有常數次資料庫往返，不隨列數增加。

## 3. 憑證檢查的每請求成本（DQ-5.1）

見 [`DESIGN.md` §5.1](DESIGN.md#51-登出停用修改角色後憑證如何立即失效每請求成本快取一致性)。

## 4. 情境 A：10,000 座位、3,000 虛擬使用者搶購 60 秒

TODO(P9)

## 5. 情境 B：2,000 條即時連線訂閱同一活動

TODO(P9)

## 6. 一致性檢查

TODO(P9)

## 7. 瓶頸分析

TODO(P9)
