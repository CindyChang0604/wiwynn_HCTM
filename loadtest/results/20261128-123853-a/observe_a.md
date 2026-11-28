容器資源（壓測期間每秒取樣；CPU 100% = 一顆核心）：

| 容器 | CPU 平均 | CPU 尖峰 | 記憶體尖峰 |
| --- | ---: | ---: | ---: |
| postgres-1 | 92% | 199% | 497 MB |
| api-2 | 106% | 186% | 174 MB |
| api-1 | 101% | 149% | 174 MB |
| payment-mock-1 | 82% | 136% | 727 MB |
| loadgen-run-fb25d433ca59 | 37% | 79% | 207 MB |
| worker-1 | 19% | 43% | 63 MB |
| redis-1 | 7% | 37% | 13 MB |
| proxy-1 | 16% | 24% | 130 MB |

PostgreSQL 連線（21 次取樣）：

| 項目 | 平均 | 尖峰 |
| --- | ---: | ---: |
| 連線總數 | 65 | 68 |
| 執行中（active） | 3.1 | 23 |
| 交易中閒置（idle in transaction） | 38.8 | 53 |

執行中連線在等什麼（所有取樣加總）：

| 等待事件 | 佔比 |
| --- | ---: |
| Client:ClientRead | 61% |
| LWLock:WALWrite | 17% |
| IO:WALSync | 8% |
| CPU:(running) | 8% |
| LWLock:LockManager | 3% |
| Lock:transactionid | 3% |
| IO:WALWrite | 2% |

等待中的鎖：平均 0.0、尖峰 0
