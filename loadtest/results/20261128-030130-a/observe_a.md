容器資源（壓測期間每秒取樣；CPU 100% = 一顆核心）：

| 容器 | CPU 平均 | CPU 尖峰 | 記憶體尖峰 |
| --- | ---: | ---: | ---: |
| payment-mock-1 | 67% | 265% | 422 MB |
| api-2 | 124% | 242% | 154 MB |
| loadgen-run-81123095bd46 | 39% | 233% | 213 MB |
| postgres-1 | 89% | 181% | 405 MB |
| api-1 | 29% | 153% | 76 MB |
| api-4 | 27% | 126% | 74 MB |
| api-3 | 27% | 85% | 75 MB |
| worker-1 | 26% | 74% | 62 MB |
| proxy-1 | 12% | 32% | 133 MB |
| redis-1 | 9% | 23% | 13 MB |

PostgreSQL 連線（24 次取樣）：

| 項目 | 平均 | 尖峰 |
| --- | ---: | ---: |
| 連線總數 | 41 | 44 |
| 執行中（active） | 1.8 | 9 |
| 交易中閒置（idle in transaction） | 18.4 | 26 |

執行中連線在等什麼（所有取樣加總）：

| 等待事件 | 佔比 |
| --- | ---: |
| Client:ClientRead | 52% |
| LWLock:WALWrite | 19% |
| CPU:(running) | 17% |
| IO:WALSync | 12% |

等待中的鎖：平均 0.0、尖峰 0
