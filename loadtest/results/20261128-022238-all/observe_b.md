容器資源（壓測期間每秒取樣；CPU 100% = 一顆核心）：

| 容器 | CPU 平均 | CPU 尖峰 | 記憶體尖峰 |
| --- | ---: | ---: | ---: |
| postgres-1 | 175% | 304% | 607 MB |
| loadgen-run-d8888aefabaa | 132% | 197% | 214 MB |
| api-2 | 102% | 169% | 157 MB |
| api-1 | 104% | 161% | 154 MB |
| proxy-1 | 57% | 92% | 126 MB |
| payment-mock-1 | 29% | 86% | 261 MB |
| worker-1 | 17% | 38% | 65 MB |
| redis-1 | 7% | 17% | 24 MB |

PostgreSQL 連線（19 次取樣）：

| 項目 | 平均 | 尖峰 |
| --- | ---: | ---: |
| 連線總數 | 53 | 70 |
| 執行中（active） | 2.9 | 12 |
| 交易中閒置（idle in transaction） | 10.7 | 42 |

執行中連線在等什麼（所有取樣加總）：

| 等待事件 | 佔比 |
| --- | ---: |
| CPU:(running) | 47% |
| Client:ClientRead | 31% |
| IO:DataFileRead | 9% |
| IO:WALSync | 7% |
| LWLock:WALWrite | 5% |

等待中的鎖：平均 0.0、尖峰 0
