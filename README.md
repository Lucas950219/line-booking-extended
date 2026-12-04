# LINE 餐廳訂位系統（延伸作業：候補、提醒、查詢、重複確認＋候補保留時限）

本專案依 [LINE 訂位延伸作業](https://sglin7222.github.io/line_booking.html) 規格，以 Python（FastAPI + SQLite + 記憶體資料結構）實作：
- **① 候補名單**：佇列 Queue（`collections.deque`，每個時段分成 2 人桌與 4 人桌兩條佇列）
- **② 用餐提醒**：最小堆積 Min-Heap（`heapq`，支援模擬時間與惰性作廢）
- **③ 訂位查詢**：雜湊表 Hash Table（`dict`，支援訂位編號 `Rxxxx`、候補編號 `Wxxx`、電話 `O(1)` 查詢）
- **④ 重複訂位確認**：共用「電話 → 訂位／候補」雜湊表，偵測同日時間重疊（< 90 分鐘），回覆前不佔桌位
- **加分功能 — 候補確認時限**：取消釋出桌位時先為候補第 1 位保留 10 分鐘（由 `HoldExpiryMinHeap` 追蹤最早到期，保留期間網頁顯示「保留中」且其他人無法訂位，逾時或回覆「放棄」即通知並遞補下一位或釋出桌位）

---

## 一、Windows 快速安裝與啟動

### 1. 環境需求
- **Python 3.11 以上**（建議勾選 Add Python to PATH）
- **ngrok**（或 `cloudflared`），用來把本機 `http://127.0.0.1:8000` 轉成 HTTPS 給 LINE Webhook

### 2. 一鍵啟動（最簡單）
1. 在專案資料夾**雙擊 `start_windows.bat`**，或在 PowerShell 執行：
   ```powershell
   .\start_windows.ps1
   ```
2. 第一次執行會自動建立 `.venv`、安裝 `requirements.txt`、並從 `.env.example` 複製出 `.env`。
3. 用記事本或 VS Code 打開 `.env`，填入你的 LINE 金鑰（**`.env` 已在 `.gitignore` 中，絕對不要 commit 金鑰**）：
   ```env
   LINE_CHANNEL_SECRET=你的_Channel_Secret
   LINE_CHANNEL_ACCESS_TOKEN=你的_Channel_Access_Token
   LINE_PUSH_ENABLED=true
   RESERVATION_DURATION_MINUTES=90
   ```
4. 重新啟動 `start_windows.bat`（或 `.\.venv\Scripts\python.exe -X utf8 bot.py serve --port 8000`）。

### 3. 開啟訂位網頁看板與連接 LINE Webhook
- **本機網頁看板**：直接用瀏覽器打開 `http://127.0.0.1:8000/dashboard/`（本機模式免 token，直接可查看訂位、各時段桌位 6/6、候補名單、保留狀態、通知紀錄與模擬時間控制）。
- **對外 HTTPS（連 LINE）**：另開一個 PowerShell 執行：
  ```powershell
  ngrok http 8000
  ```
  將 ngrok 顯示的 HTTPS 網址加上 `/webhook`（例如 `https://xxxx.ngrok-free.app/webhook`）貼到 [LINE Developers Console](https://developers.line.biz/console/) → **Messaging API → Webhook URL**，按 **Verify** 並開啟 **Use webhook**（同時關閉官方帳號預設自動回覆）。

### 4. 執行自動化測試
```powershell
.\.venv\Scripts\python.exe -m unittest -v test_reservations.py
```

---

## 二、LINE 指令速查表

| 功能 | LINE 輸入範例 |
| --- | --- |
| 訂位（完整寫法） | `訂位 12/24 18:00 2人 測試01 0900-000-001` |
| 訂位（簡寫代號） | `P01 訂 12/24 18:00 2人` |
| 客滿登記候補 | 回覆 `候補`（或點快捷按鈕） |
| 查詢訂位編號 | `查詢 R0003`、`查詢 R9999` |
| 查詢候補順位 | `查詢 W002` |
| 查詢電話 | `查詢 0900-000-001` |
| 取消訂位 | `取消 R0003` |
| 取消候補 | `取消候補 W002` |
| 重複訂位確認 | 回覆 `確認` 或 `取消` |
| 候補 10 分鐘保留 | 回覆 `確認`（或 `確認 W001`）／ `放棄`（或 `放棄 W001`） |
| 設定模擬時間 | `設定時間 2026-12-24 11:00`、`設定時間 2026-12-24 17:41` |
| 查看／恢復時間 | `目前時間`、`重設時間` |

---

## 三、資料結構分析（必寫）

> 本系統的所有核心操作（候補排隊、提醒排程、快速查詢、重複偵測、保留到期）皆透過記憶體中的明確資料結構執行，SQLite 僅作為持久化儲存；伺服器重啟時會由 [`ReservationBook._rebuild_in_memory_structures`](reservations.py#L637-L799) 完整重建所有佇列、最小堆積與雜湊表，**不以 SQL `ORDER BY` 或全表掃描取代資料結構**。

### 1. 佇列 Queue（① 候補名單）

1. **用了什麼結構、裡面存什麼**
   - 在 `data_structures.py` 的 `WaitlistQueueManager`（`L109–L192`）中使用 `dict[tuple[str, int], collections.deque[str]]`。
   - 外層 `dict` 以 `(時段字串, 桌型)`（例如 `("2026-12-24T18:00", 2)` 與 `("2026-12-24T18:00", 4)`）為 key，確保**每個時段獨立維護 2 人桌與 4 人桌兩條 FIFO 佇列**。
   - 每條 `deque` 內依登記先後存放候補編號（如 `"W001"`, `"W002"`），詳細資料（候補編號、LINE `userId`、姓名、電話、人數、狀態）另存於 `BookingHashIndex.waitlist_by_id` 雜湊表中，以 `O(1)` 取得完整內容。
2. **為什麼選它**
   - 候補符合先進先出（FIFO）原則：新候補加到尾端（`append`）、空出桌位時從最前面取出（`popleft`）。
   - 相較於一般 `list`（前端刪除 `pop(0)` 需要把後面元素全部前移，時間複雜度 `O(m)`）或每次對陣列依時間排序（`O(m log m)`），`collections.deque` 以雙向鏈結區塊實作，頭尾新增與取出皆為 **`O(1)`**，既能保證公平排隊又無搬移成本。
3. **主要操作的時間複雜度**（設該時段該桌型佇列長度為 $m$）
   - 加入候補（`enqueue` / `deque.append`）：**`O(1)`**
   - 取出最前面遞補（`dequeue` / `deque.popleft`）：**均攤 `O(1)`**
   - 查詢目前排第幾位（`position`）：透過雜湊表 `O(1)` 取得候補時段後，遍歷該時段佇列計數，**`O(m)`**
   - 取消候補（`remove`）：雜湊表標記狀態 `O(1)`，從該時段 `deque` 移除 **`O(m)`**
4. **程式在哪裡**
   - 佇列類別：`data_structures.py` 的 `WaitlistQueueManager`（`L109–L192`：`enqueue` `L127–L132`、`dequeue` `L134–L147`、`remove` `L149–L161`、`position` `L163–L175`）
   - 商業流程整合：`reservations.py` 的 `accept_waitlist_offer`（`L1531–L1587`）、`_offer_freed_table_db`（`L1140–L1227`）、`cancel_waitlist`（`L1909–L1924`）
5. **遇到的問題與解決方式**
   - **重啟重建順序**：伺服器重啟後記憶體中的 `deque` 會清空，因此啟動時在 `reservations.py` 的 `_rebuild_in_memory_structures`（`L637–L799`）從 `waitlist` 表依 `created_at, id` 順序讀出所有 `status = 'waiting'` 的紀錄，重新 `enqueue` 回對應的 `(slot_key, table_size)` `deque`，完整還原排隊順位。
   - **2 人桌與 4 人桌分流**：原先 11/27 版本會把 2 人訂位溢位到 4 人桌，導致 2 人桌 6/6 滿桌時沒有觸發候補；修正為 1–2 人嚴格配 2 人桌、3–4 人配 4 人桌，取消哪種桌就只從對應桌型的佇列前端取出。

---

### 2. 最小堆積 Min-Heap（② 用餐提醒）

1. **用了什麼結構、裡面存什麼**
   - 在 `data_structures.py` 的 `ReminderMinHeap`（`L195–L229`）中使用 Python 內建 `heapq` 維護最小堆積 `list[tuple[str, int, str, int]]`。
   - 每個節點存 4 元組 `(remind_at_iso, seq, reference, version)`：
     - `remind_at_iso`：用餐時間前 60 分鐘的 ISO 時間字串（作為主排序鍵，確保最早到期永遠在堆積頂端 `heap[0]`）
     - `seq`：遞增序號（相同提醒時間時維持穩定順序，避免比較後續欄位）
     - `reference`：訂位編號（如 `"R0001"`）
     - `version`：版本號（用於改期或取消時的惰性驗證）
2. **為什麼選它**
   - 如果每分鐘掃描全部 $n$ 筆訂位，每次檢查要花 `O(n)`，訂位累積越多浪費越嚴重；若改用排序陣列，每次新增訂位插入要搬移 `O(n)`。
   - 使用最小堆積時，檢查「下一筆提醒到了沒」只需要看堆積頂端 `heap[0]`（**`O(1)`**），只有當頂端時間 $\le$ 目前時間時才彈出並推播，插入與取出都只需 **`O(log n)`**。
3. **主要操作的時間複雜度**（設堆積中共有 $n$ 筆提醒、單次到期 $k$ 筆）
   - 新增提醒（`push` / `heappush`）：**`O(log n)`**
   - 查看最早提醒時間（`peek_time` / `heap[0]`）：**`O(1)`**
   - 取出到期提醒（`pop_due`）：單筆 `heappop` 為 **`O(log n)`**，共 $k$ 筆到期為 **`O(k log n)`**
   - 取消提醒（惰性作廢）：只更新雜湊表中該訂位的狀態與 `reminder_version`，**`O(1)`**
4. **程式在哪裡**
   - 最小堆積類別：`data_structures.py` 的 `ReminderMinHeap`（`L195–L229`：`push` `L206–L209`、`peek_time` `L211–L213`、`pop_due` `L215–L222`）
   - 觸發與作廢邏輯：`reservations.py` 的 `_process_due_reminders_db`（`L920–L959`）、`set_simulated_time`（`L816–L833`）、`cancel`（`L1853–L1907`）
   - 背景定期檢查：`bot.py` 的 `lifespan` 背景排程（每 15 秒呼叫 `book.tick()`）
5. **遇到的問題與解決方式**
   - **已取消或改期的提醒怎麼避免寄出**：`heapq` 不支援直接從中間刪除任意元素（硬掃要 `O(n)`）。因此採用**惰性刪除（Lazy Deletion）**：取消時僅在雜湊表將 `record.status = "cancelled"` 並遞增 `reminder_version`（`O(1)`）；等到 `pop_due` 彈出節點時，透過雜湊表 `O(1)` 檢查「狀態仍為 `confirmed`、未寄出、且 `version` 相符」，不符就靜默略過，確保 T17 中已取消的 `X (P03)` 絕對不會收到提醒。
   - **重啟重建與模擬時間**：重啟時 `_rebuild_in_memory_structures` 會把資料庫中所有 `cancelled_at IS NULL AND reminder_sent = 0` 的訂位重新 `push` 進 `ReminderMinHeap`，並從 `system_state` 表恢復模擬時間；設定模擬時間時會立即觸發 `tick()` 彈出到期提醒。

---

### 3. 雜湊表 Hash Table（③ 訂位查詢、④ 重複訂位確認）

1. **用了什麼結構、裡面存什麼**
   - 在 `data_structures.py` 的 `BookingHashIndex`（`L265–L362`）中以 Python `dict` 維護多組雜湊表：
     - `reservations_by_id: dict[str, ReservationRecord]`：訂位編號（如 `"R0001"`）→ 完整 `ReservationRecord` 物件
     - `reservations_by_phone: dict[str, list[str]]`：正規化電話（如 `"0900000001"`）→ 該電話名下的所有訂位編號清單
     - `waitlist_by_id: dict[str, WaitlistEntry]`：候補編號（如 `"W001"`）→ `WaitlistEntry`
     - `waitlist_by_phone: dict[str, list[str]]`：正規化電話 → 該電話名下的候補編號清單
     - `pending_duplicates: dict[str, PendingDuplicateBooking]`：LINE `userId` → 等待使用者回覆「確認／取消」的暫存重複訂位請求
2. **為什麼選它**
   - 訂位查詢、取消、以及訂位當下的重複檢查都是高頻點查（point lookup）操作。若用陣列線性搜尋需 `O(n)`；使用雜湊表可以依編號或電話直接定位到對應桶位，平均只要 **`O(1)`**。
3. **主要操作的時間複雜度**（設全部訂位總數 $N$，同一支電話擁有 $k$ 筆訂位與 $w$ 筆候補）
   - 加入索引（`index_reservation` / `index_waitlist`）：平均 **`O(1)`**
   - 依編號查詢／取消（`get_reservation` / `get_waitlist`）：平均 **`O(1)`**
   - 依電話查詢（`reservations_for_phone`）：雜湊定位 **`O(1)`** ＋ 走訪該電話的 $k$ 筆紀錄 **`O(k)`**，合計 **`O(1 + k)`**
   - 重複訂位檢查（`find_phone_overlaps`）：雜湊定位該電話 **`O(1)`** ＋ 檢查該電話的 $k$ 筆有效訂位與 $w$ 筆有效候補，合計 **`O(1 + k + w)`**（不會掃描全部 $N$ 筆訂位）
4. **程式在哪裡**
   - 雜湊表類別：`data_structures.py` 的 `BookingHashIndex`（`L265–L362`：`index_reservation` `L286–L292`、`get_reservation` `L294–L296`、`reservations_for_phone` `L298–L305`、`find_phone_overlaps` `L328–L353`）
   - 查詢與重複確認流程：`reservations.py` 的 `query`（`L1764–L1847`）、`_reserve`（`L1344–L1529`）、`_confirm_duplicate_booking`（`L1622–L1635`）
5. **遇到的問題與雜湊表專題回答**
   - **用電話當 key 時 value 存什麼？同一支電話有多筆訂位怎麼辦？**
     - Value 存的是「訂位編號清單 `list[str]`」（例如 `"0900000001": ["R0001", "R0008", "R0009"]`），透過 `reservations_by_id` 再以 `O(1)` 取得每筆完整資料。這樣同一支電話可自然擁有多筆訂位（例如 P01 同時訂了 12:00、18:00、18:30），不會互相覆蓋，也不會複製多份物件造成狀態不同步。
   - **怎麼判斷時間重疊？檢查一支電話的時間複雜度是多少？**
     - 透過 `reservations_by_phone` 與 `waitlist_by_phone` 以 **`O(1)`** 找到該電話名下的有效訂位（$k$ 筆）與候補／保留（$w$ 筆），篩選同一日期且滿足 `abs((existing_start - target_start).total_seconds()) < 90 * 60`（開始時間相差小於 90 分鐘）者。時間複雜度為 **`O(1 + k + w)`**，因為單一電話同日訂位數 $k, w$ 極小，實務上趨近常數時間。
   - **「等待確認」的訂位存在哪裡？為什麼不能先佔用桌位？**
     - 獨立存放在 `BookingHashIndex.pending_duplicates`（並同步寫入 SQLite `pending_duplicates` 表以便重啟保留），設定 10 分鐘自動過期（`PENDING_PROMPT_MINUTES = 10`）。
     - **不能先佔用桌位**的原因：使用者可能只是誤按重複訂位（例如 T11 最後回覆「取消」），若還沒確認就鎖桌，會讓其他真正想訂位的客人被誤判客滿，甚至造成「佔著茅坑不拉屎」的惡意鎖桌問題。因此必須等使用者明確回覆「確認」後，才重新檢查桌位並寫入 `reservations` 佔桌。
   - **電話格式正規化問題**：使用者可能輸入 `0900-000-001` 或 `0900000001`，雜湊表 key 統一去除破折號存成純數字 `"0900000001"`，顯示時再格式化為 `0900-000-001`，避免相同電話因格式不同查不到。

---

### 4. 加分功能：候補確認時限（10 分鐘保留）

1. **保留的到期時間存在哪裡？**
   - 進行中的保留存於兩處合作結構：
     - `BookingHashIndex.active_holds_by_wid: dict[str, WaitlistHold]`（`O(1)` 查詢保留詳情與該桌號，並在計算 `_occupied_tables` 時把保留中的桌號視為不可預訂，確保其他人訂不到）
     - `HoldExpiryMinHeap`（`data_structures.py` `L232–L262`），以 `heapq` 儲存 `(expires_at_iso, seq, waitlist_id, version)`。
2. **怎麼找出「最早到期」的保留（與 ② 提醒堆積比較）？**
   - 與 ② 的 `ReminderMinHeap` 採用完全相同的 **Min-Heap + 惰性作廢** 設計：堆積頂端永遠是最早到期的保留（`O(1)` 查看、`O(log h)` 彈出）。
   - 差異在於：② 的鍵值是 `用餐時間 - 60 分鐘`，到期後發送提醒並標記 `reminder_sent = True`；而 `HoldExpiryMinHeap` 的鍵值是 `通知時間（模擬時間）+ 10 分鐘`，到期後若使用者尚未回覆「確認」，會自動標記保留逾時並觸發**佇列遞補連鎖動作**（取出下一位再 `heappush` 新的 10 分鐘到期時間，若佇列為空則釋出桌位）。
3. **逾時換下一位時，佇列做了哪些操作？**
   - 在 `reservations.py` 的 `_process_expired_holds_db`（`L878–L918`）偵測到 `expires_at <= now` 後：
     1. 將原保留從 `active_holds_by_wid` 移除並標記為 `expired`，推播逾時通知給原候補者。
     2. 呼叫 `_offer_freed_table_db`（`L1140–L1227`），對該時段與桌型的 `WaitlistQueueManager` 執行 **`deque.popleft()`（均攤 `O(1)`）**。
     3. 若佇列仍有下一位，為下一位建立新的 10 分鐘 `WaitlistHold`、推入 `HoldExpiryMinHeap`（`O(log h)`）並推播通知；若佇列已空（如測試 B2），則不建立任何保留，物理桌位立刻釋出供一般訂位（網頁 2 人桌從 `6/6` 變回 `5/6`）。

---

### 5. 整體心得與 AI 協作說明

> **給同學的繳交提醒**：依評分標準，**「AI 起草的心得只加 1 分；自己寫的具體觀察與完整心得可加 2～3 分」**。請在完成 LINE 手動實測與截圖後，用自己的話改寫下面這段心得！

- **AI 協作範圍註明**：
  - 由 AI 協助產生／重構：`data_structures.py`（Queue、Min-Heap、Hash Table 類別封裝）、`reservations.py`（延伸功能邏輯與 SQLite 重啟重建）、`dashboard/` 前端即時桌位 6/6 與模擬時間介面、`test_reservations.py` 自動化測試與 `start_windows.ps1` 啟動腳本。
  - 自行理解、手動實測與驗證：本機 Windows 環境與 LINE Webhook／ngrok 串接、依作業腳本逐項執行 `T01`～`T19` 與 `B1`～`B2` 手動實測截圖、核對實際結果並撰寫 `測試報告.md` 與個人心得。
- **個人心得（請於實測完 LINE 後改成自己的觀察）**：
  - （例如：在實際跑 T14 與 B1/B2 時，發現 2 人桌與 4 人桌必須嚴格分開配桌且保留期間要把桌號一起納入佔用判斷，否則別人會搶走保留桌；另外透過模擬時間一次驗證 T16→T17→T18 的最小堆積順序與惰性刪除，確實比單純寫 SQL 查詢更能體會不同資料結構的時間複雜度差異。）
