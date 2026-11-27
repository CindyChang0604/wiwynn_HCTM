容器資源（壓測期間每秒取樣；CPU 100% = 一顆核心）：

| 容器 | CPU 平均 | CPU 尖峰 | 記憶體尖峰 |
| --- | ---: | ---: | ---: |
| postgres-1 | 404% | 709% | 694 MB |
| loadgen-run-70a1c2940776 | 52% | 220% | 208 MB |
| api-2 | 112% | 189% | 161 MB |
| payment-mock-1 | 83% | 154% | 262 MB |
| api-1 | 111% | 149% | 162 MB |
| proxy-1 | 18% | 64% | 122 MB |
| worker-1 | 21% | 36% | 63 MB |
| redis-1 | 8% | 21% | 12 MB |

PostgreSQL 連線（22 次取樣）：

| 項目 | 平均 | 尖峰 |
| --- | ---: | ---: |
| 連線總數 | 67 | 70 |
| 執行中（active） | 12.8 | 43 |
| 交易中閒置（idle in transaction） | 31.2 | 45 |

執行中連線在等什麼（所有取樣加總）：

| 等待事件 | 佔比 |
| --- | ---: |
| CPU:(running) | 65% |
| LWLock:WALWrite | 13% |
| Client:ClientRead | 8% |
| Timeout:SpinDelay | 5% |
| Lock:transactionid | 4% |
| IO:WALSync | 2% |
| LWLock:BufferContent | 1% |
| IO:DataFileRead | 1% |

等待中的鎖：平均 0.3、尖峰 2
