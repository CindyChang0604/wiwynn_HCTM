# 保護機制演練：把保護拿掉，證明測試抓得到

DESIGN.md Q1.3 要求「實際把保護機制拿掉或改壞，貼出測試失敗的輸出」。本資料夾的每個 patch 都只做一件破壞，任何人都能重現：

```bash
git apply docs/drills/2-no-row-lock-no-unique-index.patch    # 套用破壞
./scripts/test.sh tests/test_orders_concurrency.py           # 執行併發測試
git apply -R docs/drills/2-no-row-lock-no-unique-index.patch # 還原
```

> 套用後**不要提交**。演練 2 改的是 migration，跑完請 `git apply -R` 還原，並以 `make reset` 重建開發資料庫。

## 結果

| 演練 | 拿掉了什麼 | 結果 | 說明 |
| --- | --- | --- | --- |
| [1-no-row-lock](1-no-row-lock.patch) | 指定座位查詢的 `FOR UPDATE`（變成「先讀後寫」） | **測試仍通過** | 第二道防線（部分唯一索引 `order_items_active_seat_uq`）擋下了第二筆銷售：30 人搶 1 位仍只有 1 人成功，其餘得到 409。證明防線是多層的。 |
| [2-no-row-lock-no-unique-index](2-no-row-lock-no-unique-index.patch) | 列鎖 **與** 部分唯一索引 | **失敗：30 人全部買到同一個座位** | `assert 30 == 1`；重疊座位組合的測試中，8 個座位被賣出 109 次。 |
| [3-no-quota-lock](3-no-quota-lock.patch) | 限購的 advisory lock | **失敗：同一人買到 6 張、12 張** | `assert 20 == 10`（10 人 × 2 個 key 各 3 張，應只有一半成功）；另一測試 12 筆 1 張的訂單全部成功（上限 4）。 |
| [4-allocate-in-app-memory](4-allocate-in-app-memory.patch) | 配位改成「讀出空位後在應用程式記憶體挑選」 | **失敗：40 人只有 1 人買到** | `assert 1 == 25`。不會超賣（唯一索引仍在），但所有人同時挑中同樣的前 2 個空位，39 人被誤判「座位不足」，48 個空位賣不出去。 |

## 失敗輸出（節錄）

演練 2：

```text
_____________ test_30_buyers_racing_for_one_seat_exactly_one_wins ______________
>       assert codes.count(201) == 1, codes
E       AssertionError: [201, 201, 201, 201, 201, 201, ...]
E       assert 30 == 1
tests/test_orders_concurrency.py:73: AssertionError
FAILED tests/test_orders_concurrency.py::test_30_buyers_racing_for_one_seat_exactly_one_wins
E       assert 109 == 8
FAILED tests/test_orders_concurrency.py::test_overlapping_seat_sets_never_double_sell_or_deadlock
```

演練 3：

```text
E       AssertionError: [201, 201, 201, 201, 201, 201, ...]
E       assert 20 == 10
FAILED tests/test_orders_concurrency.py::test_one_user_two_keys_at_once_cannot_exceed_the_limit
E       assert 12 == 4
FAILED tests/test_orders_concurrency.py::test_many_small_orders_from_one_user_stop_at_four
```

演練 4：

```text
E       AssertionError: [409, 409, 409, 409, 409, 409, ...]
E       assert 1 == 25
FAILED tests/test_orders_concurrency.py::test_zone_allocation_hands_out_each_seat_once
```

演練 1（保護少一層仍正確）：

```text
tests/test_orders_concurrency.py ..                                       [100%]
```
