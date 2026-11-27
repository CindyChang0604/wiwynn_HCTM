容器資源（壓測期間每秒取樣；CPU 100% = 一顆核心）：

| 容器 | CPU 平均 | CPU 尖峰 | 記憶體尖峰 |
| --- | ---: | ---: | ---: |
| api-1 | 116% | 252% | 175 MB |
| postgres-1 | 99% | 195% | 502 MB |
| api-2 | 104% | 169% | 174 MB |
| loadgen-run-5032b14a5659 | 55% | 162% | 207 MB |
| payment-mock-1 | 73% | 113% | 420 MB |
| proxy-1 | 19% | 56% | 121 MB |
| worker-1 | 23% | 42% | 63 MB |
| redis-1 | 6% | 12% | 14 MB |

PostgreSQL 連線（20 次取樣）：

| 項目 | 平均 | 尖峰 |
| --- | ---: | ---: |
| 連線總數 | 63 | 69 |
| 執行中（active） | 3.2 | 13 |
| 交易中閒置（idle in transaction） | 36.5 | 49 |

執行中連線在等什麼（所有取樣加總）：

| 等待事件 | 佔比 |
| --- | ---: |
| Client:ClientRead | 39% |
| LWLock:WALWrite | 17% |
| LWLock:WALInsert | 16% |
| IO:WALSync | 12% |
| CPU:(running) | 11% |
| Timeout:VacuumTruncate | 3% |
| IO:WALWrite | 2% |

等待中的鎖：平均 0.0、尖峰 0
