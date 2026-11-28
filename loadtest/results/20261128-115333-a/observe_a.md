容器資源（壓測期間每秒取樣；CPU 100% = 一顆核心）：

| 容器 | CPU 平均 | CPU 尖峰 | 記憶體尖峰 |
| --- | ---: | ---: | ---: |
| postgres-1 | 202% | 462% | 904 MB |
| loadgen-run-ecfc5c63d50a | 85% | 343% | 207 MB |
| api-1 | 107% | 245% | 134 MB |
| api-2 | 97% | 177% | 131 MB |
| api-3 | 94% | 154% | 132 MB |
| api-4 | 92% | 151% | 124 MB |
| payment-mock-1 | 91% | 140% | 422 MB |
| proxy-1 | 27% | 102% | 120 MB |
| redis-1 | 12% | 47% | 21 MB |
| worker-1 | 19% | 43% | 62 MB |

PostgreSQL 連線（18 次取樣）：

| 項目 | 平均 | 尖峰 |
| --- | ---: | ---: |
| 連線總數 | 113 | 130 |
| 執行中（active） | 11.4 | 38 |
| 交易中閒置（idle in transaction） | 57.1 | 88 |

執行中連線在等什麼（所有取樣加總）：

| 等待事件 | 佔比 |
| --- | ---: |
| Client:ClientRead | 23% |
| CPU:(running) | 22% |
| LWLock:WALWrite | 22% |
| LWLock:BufferContent | 14% |
| LWLock:WALInsert | 12% |
| IO:WALSync | 4% |
| LWLock:LockManager | 1% |
| Lock:transactionid | 0% |

等待中的鎖：平均 0.0、尖峰 0
