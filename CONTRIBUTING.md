# 開發規範

## Commit

- **commit 與 push 一律由開發者本人執行**，不由自動化工具或 AI 代為提交。
- **一個 commit 對應一個可驗證的工作項目**（約為開發計畫中的一個 checkbox）：不把整個階段塞進一個 commit，也不為改錯字等瑣碎變更單獨提交。每個階段約 3–8 個 commit。
- **以子階段為單位提交**：每個階段拆成 3–4 個子階段（例如「推播管線」「WebSocket 端點」「重新同步」「測試與文件」），每完成一個就提交該段的 1–3 個 commit，讓歷史呈現逐步推進的過程。需求編號（例如 `F3-04`、`DQ-1.3`）寫在內文的 `Refs:` 行，讓 commit 可對照需求追溯矩陣。
- 歷史說明：Phase 0–4 採「整個階段完成後再按功能分批提交」，因此這些階段的 commit 時間較集中；Phase 5 起改為以子階段提交。commit 時間一律保留真實時間，不改寫。
- 修正 AI 產生的錯誤時，以獨立的 `fix` commit 提交，並在 `AI_USAGE.md` 引用該 commit。
- **保留完整 commit 歷史，禁止 squash**（交付要求）。合併分支一律使用 merge commit，或直接在 `main` 上提交。
- 訊息格式採 [Conventional Commits](https://www.conventionalcommits.org/)：

```
<type>(<scope>): <簡短說明>

<選填：為什麼這樣做，或不明顯的細節>
Refs: <需求編號，例如 F3-04, DQ-1.3>
```

### 撰寫規則

- **標題 50 字元以內**，最多不超過 72；`git log --oneline` 與 GitHub 只顯示標題，太長會被截斷。
- 標題用英文祈使句、小寫開頭、結尾不加句號，只寫「做了什麼」，例如 `feat(orders): lock seats in a single transaction`。
- 原因、取捨、需求編號一律放在空一行之後的**內文**，不塞進標題。
- 單行指令可用兩個 `-m`：第一個是標題，第二個是內文。

```bash
git commit -m "feat(auth): add login with revocable sessions" -m "Refs: F1-01, F1-02, DQ-5.1"
```

| 寫法 | 範例 |
| --- | --- |
| ✅ 好 | `fix(orders): round service fee half up` |
| ❌ 太長 | `fix(orders): use ROUND_HALF_UP for service fee instead of Python round() which uses banker's rounding (F3-07)` |

| type | 用途 |
| --- | --- |
| `feat` | 新功能 |
| `fix` | 修正錯誤（若修正 AI 產生的錯誤，同步記入 `AI_USAGE.md`） |
| `test` | 新增或修改測試 |
| `docs` | 文件 |
| `refactor` | 不改變行為的重構 |
| `perf` | 效能改善（附前後數據） |
| `chore` | 建置、設定、依賴 |

常用 scope：`auth`、`events`、`imports`、`orders`、`payments`、`realtime`、`monitoring`、`reports`、`admin`、`frontend`、`infra`、`loadtest`。

## 里程碑

每個里程碑完成時由開發者 commit 並推上 GitHub，在該次最後一個 commit 的內文加上 `Milestone: M1`…`M5`：

| 里程碑 | 條件 |
| --- | --- |
| M1 | 乾淨環境 `docker compose up -d --build` 全部服務 healthy，一行指令可跑測試 |
| M2 | 訂票核心併發測試全綠（不超賣、限購、冪等、逾時） |
| M3 | 功能完整 |
| M4 | 壓測情境 A、B 與一致性檢查通過 |
| M5 | 文件完成、交付 |

## 文件邊做邊寫

每個階段結束時回填 `DESIGN.md` 對應題目與測試輸出；AI 產生的程式碼出錯時，當下記入 `AI_USAGE.md`。
