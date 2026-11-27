容器資源（壓測期間每秒取樣；CPU 100% = 一顆核心）：

| 容器 | CPU 平均 | CPU 尖峰 | 記憶體尖峰 |
| --- | ---: | ---: | ---: |
| postgres-1 | 208% | 530% | 701 MB |
| loadgen-run-8d9db8798382 | 64% | 295% | 210 MB |
| api-2 | 114% | 234% | 207 MB |
| api-1 | 106% | 184% | 224 MB |
| test-postgres-test-1 | 59% | 160% | 252 MB |
| payment-mock-1 | 68% | 150% | 178 MB |
| test-tests-run-acfe44478deb | 61% | 116% | 150 MB |
| worker-1 | 28% | 65% | 62 MB |
| proxy-1 | 14% | 54% | 121 MB |
| test-redis-test-1 | 10% | 26% | 17 MB |
| redis-1 | 10% | 26% | 11 MB |

PostgreSQL 連線（23 次取樣）：

| 項目 | 平均 | 尖峰 |
| --- | ---: | ---: |
| 連線總數 | 64 | 68 |
| 執行中（active） | 37.4 | 60 |
| 交易中閒置（idle in transaction） | 12.6 | 34 |

執行中連線在等什麼（所有取樣加總）：

| 等待事件 | 佔比 |
| --- | ---: |
| Lock:transactionid | 81% |
| CPU:(running) | 7% |
| LWLock:LockManager | 5% |
| Client:ClientRead | 3% |
| Lock:tuple | 1% |
| IO:WALSync | 1% |
| LWLock:WALWrite | 1% |
| IO:DataFileRead | 1% |

等待中的鎖：平均 31.4、尖峰 60
