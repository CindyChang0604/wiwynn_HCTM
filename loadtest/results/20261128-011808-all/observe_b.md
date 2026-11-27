容器資源（壓測期間每秒取樣；CPU 100% = 一顆核心）：

| 容器 | CPU 平均 | CPU 尖峰 | 記憶體尖峰 |
| --- | ---: | ---: | ---: |
| postgres-1 | 434% | 755% | 660 MB |
| loadgen-run-adc96c171da9 | 40% | 335% | 198 MB |
| api-1 | 71% | 161% | 219 MB |
| api-2 | 66% | 145% | 203 MB |
| test-postgres-test-1 | 59% | 137% | 424 MB |
| test-tests-run-acfe44478deb | 46% | 115% | 139 MB |
| payment-mock-1 | 38% | 85% | 180 MB |
| worker-1 | 16% | 32% | 63 MB |
| redis-1 | 9% | 31% | 11 MB |
| test-redis-test-1 | 9% | 24% | 17 MB |
| proxy-1 | 6% | 22% | 124 MB |

PostgreSQL 連線（14 次取樣）：

| 項目 | 平均 | 尖峰 |
| --- | ---: | ---: |
| 連線總數 | 63 | 68 |
| 執行中（active） | 38.1 | 58 |
| 交易中閒置（idle in transaction） | 5.3 | 23 |

執行中連線在等什麼（所有取樣加總）：

| 等待事件 | 佔比 |
| --- | ---: |
| CPU:(running) | 81% |
| LWLock:BufferMapping | 17% |
| IPC:BufferIO | 1% |
| Client:ClientRead | 0% |
| IO:DataFileRead | 0% |
| IO:WALSync | 0% |
| LWLock:WALWrite | 0% |

等待中的鎖：平均 0.0、尖峰 0
