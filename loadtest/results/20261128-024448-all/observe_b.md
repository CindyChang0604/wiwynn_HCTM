容器資源（壓測期間每秒取樣；CPU 100% = 一顆核心）：

| 容器 | CPU 平均 | CPU 尖峰 | 記憶體尖峰 |
| --- | ---: | ---: | ---: |
| loadgen-run-04d7524a467d | 136% | 242% | 211 MB |
| api-2 | 91% | 161% | 161 MB |
| api-1 | 89% | 158% | 159 MB |
| postgres-1 | 38% | 143% | 407 MB |
| proxy-1 | 66% | 138% | 126 MB |
| payment-mock-1 | 20% | 78% | 422 MB |
| worker-1 | 16% | 39% | 65 MB |
| redis-1 | 5% | 17% | 30 MB |

PostgreSQL 連線（21 次取樣）：

| 項目 | 平均 | 尖峰 |
| --- | ---: | ---: |
| 連線總數 | 49 | 58 |
| 執行中（active） | 0.8 | 6 |
| 交易中閒置（idle in transaction） | 10.0 | 35 |

執行中連線在等什麼（所有取樣加總）：

| 等待事件 | 佔比 |
| --- | ---: |
| Client:ClientRead | 69% |
| CPU:(running) | 19% |
| LWLock:WALWrite | 6% |
| IO:WALSync | 6% |

等待中的鎖：平均 0.0、尖峰 0
