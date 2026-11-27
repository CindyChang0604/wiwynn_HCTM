# ADR 0002：前端改用原生 JavaScript，不使用建置工具

- 狀態：已採用（取代 ADR 0001 中「前端：React + Vite + TypeScript」與「圖表：Recharts」兩列）
- 日期：2026-11-28
- 範圍：`proxy/html/`（使用者搶票介面與管理者監控後台）

## 背景

ADR 0001 在專案開始時選了 React + Vite + TypeScript 與 Recharts。到 Phase 8 實作前端時，後端已完成，前端要呈現的兩個重點也已確定：

1. 一萬個座位的即時座位圖。
2. 每秒更新的監控圖表。

兩者為了效能都要用 Canvas 自己畫，框架與圖表庫能省下的工夫比預期少。

## 決策

前端改為原生 JavaScript（ES modules）單頁應用：
- 由 nginx 直接提供靜態檔，**不需要建置步驟，也不引用任何外部套件或 CDN**。
- 頁面依路由動態載入（`import()`），只下載用得到的頁面。
- 座位圖與折線圖以 Canvas 自行繪製（`js/seatmap.js`、`js/charts.js`）。
- 座位即時串流的協議實作（`js/stream.js`）與 Python 參考客戶端 `backend/app/realtime/watch.py` 一一對應。
- 單元測試使用 Node 內建的 `node --test`（`proxy/tests/`），同樣不需要安裝任何套件。

## 理由

| 考量 | React + Vite | 原生 ES modules（採用） |
| --- | --- | --- |
| 一行指令啟動 | Docker 內需多一個 Node 建置階段，`docker compose up` 變慢，多一個會失敗的環節（套件下載、版本） | nginx 直接提供檔案，不需要任何建置 |
| 離線、受限網路 | 建置時要從 npm 下載套件 | 不需要網路 |
| 一萬個座位 | 若每個座位一個元件，需虛擬化或改用 Canvas | Canvas：一個元素；變更只重畫受影響的座位；點擊以座標換算 |
| 每秒更新的圖表 | Recharts 以 SVG 重繪整張圖 | Canvas 折線圖，可畫出 `partial`（未收齊）的秒 |
| 審查者讀程式 | 需理解框架與建置設定 | 每個頁面是一個模組，直接讀 |

## 代價

- 沒有型別檢查（TypeScript）。以 `node --check` 檢查語法，並以單元測試覆蓋最複雜的邏輯：串流協議的去重、補洞、重新同步、重連，以及座位圖版面與點擊判定。
- 沒有元件框架：狀態更新靠手動重繪。頁面數量少（約 10 頁），可以接受；若介面再擴大，應改回框架。
- 沒有雜湊檔名：nginx 對靜態檔送出 `Cache-Control: no-cache`，瀏覽器每次重新驗證（未變更時回 304），部署後立即生效。

## 安全

所有伺服器資料都以 `textContent` 或屬性寫入 DOM，不使用 `innerHTML`，使用者輸入的文字無法注入標記。token 存在 `localStorage`，依賴前述的不注入原則防止 XSS 竊取。若要更嚴格，可改成 HttpOnly cookie，搭配 CSRF 防護。
