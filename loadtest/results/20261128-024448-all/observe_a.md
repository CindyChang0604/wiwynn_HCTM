容器資源（壓測期間每秒取樣；CPU 100% = 一顆核心）：

| 容器 | CPU 平均 | CPU 尖峰 | 記憶體尖峰 |
| --- | ---: | ---: | ---: |
| loadgen-run-06d3fb663847 | 49% | 191% | 207 MB |
| payment-mock-1 | 75% | 187% | 412 MB |
| postgres-1 | 92% | 176% | 463 MB |
| api-1 | 82% | 172% | 152 MB |
| api-2 | 81% | 148% | 164 MB |
| proxy-1 | 17% | 44% | 123 MB |
| worker-1 | 20% | 42% | 64 MB |
| redis-1 | 6% | 11% | 14 MB |

PostgreSQL 連線（25 次取樣）：

| 項目 | 平均 | 尖峰 |
| --- | ---: | ---: |
| 連線總數 | 59 | 69 |
| 執行中（active） | 1.8 | 9 |
| 交易中閒置（idle in transaction） | 29.5 | 49 |

執行中連線在等什麼（所有取樣加總）：

| 等待事件 | 佔比 |
| --- | ---: |
| Client:ClientRead | 43% |
| CPU:(running) | 28% |
| IO:WALSync | 17% |
| LWLock:WALWrite | 11% |

等待中的鎖：平均 0.0、尖峰 0
