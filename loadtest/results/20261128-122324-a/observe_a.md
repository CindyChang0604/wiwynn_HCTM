容器資源（壓測期間每秒取樣；CPU 100% = 一顆核心）：

| 容器 | CPU 平均 | CPU 尖峰 | 記憶體尖峰 |
| --- | ---: | ---: | ---: |
| postgres-1 | 132% | 256% | 438 MB |
| loadgen-run-facd187f7b5a | 52% | 214% | 209 MB |
| api-1 | 109% | 191% | 183 MB |
| payment-mock-1 | 102% | 179% | 684 MB |
| api-2 | 103% | 160% | 185 MB |
| worker-1 | 23% | 56% | 62 MB |
| proxy-1 | 18% | 48% | 129 MB |
| redis-1 | 6% | 26% | 15 MB |

PostgreSQL 連線（21 次取樣）：

| 項目 | 平均 | 尖峰 |
| --- | ---: | ---: |
| 連線總數 | 64 | 69 |
| 執行中（active） | 2.7 | 26 |
| 交易中閒置（idle in transaction） | 38.3 | 50 |

執行中連線在等什麼（所有取樣加總）：

| 等待事件 | 佔比 |
| --- | ---: |
| Client:ClientRead | 58% |
| CPU:(running) | 21% |
| LWLock:WALWrite | 11% |
| IO:WALSync | 5% |
| IO:DataFileRead | 4% |
| LWLock:WALInsert | 2% |

等待中的鎖：平均 0.0、尖峰 0
