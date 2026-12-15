# Glossary

程式與討論裡用的詞。新增 module 或釐清含糊的詞時更新這裡。

| 詞 | 意思 |
|---|---|
| story（故事） | 一個聊天空間（`chat_id`）裡的一份進度：card、對話、前情提要、長期記憶。同一個聊天空間同時只有一個 active story。 |
| turn（一輪） | 玩家一句話加上 bot 的一段回覆。`/continue` 也算一輪，玩家那句是 `（繼續）`。 |
| card | 故事的設定：title、world、user_role、cast、opening_scene。程式裡是 `card.py` 的 `Card`；陣容的增改、頭像、開場段落與介紹都透過它的 method。NPC 仍是 dict，作者角色（有 `description`）與 AI 生成角色欄位不同。 |
| beat（段落） | 一個說話者的一段文字；speaker 為 `None` 的是系統訊息。 |
| Reply | `Bot.respond` 的回傳：還沒送出的 beats 加上 kind。kind 是 `story`（新的劇情回覆）、`retry`（取代上一段劇情回覆）、`notice`（指令回覆與開場白）或 `failed`（這輪沒完成，故事沒變，串流中已送出的段落不算數）。平台依 kind 決定收回哪些訊息。 |
| 前情提要（summary / recap） | 較舊的對話壓縮成的滾動摘要。最後一輪永遠不會被摘要，`/retry` 改寫它時不必動到提要。 |
| chapter（章節紀錄） | 每次摘要時同一段原文另存的一則紀錄，之後依相關度取回。 |
| 長期記憶（memories） | mem0 從對話抽取的事實。被 `/retry` 取代的回覆抽出的事實不會刪除，新回覆會再抽一次。 |
| watermark（進度） | `memorized_upto`、`summarized_upto`：已整理進長期記憶、前情提要的最後一則訊息 id。只在 Chronicler 的佇列上改寫。 |
| Chronicler | 一輪結束後在背景整理的 module：抽取長期記憶、壓前情提要、存章節紀錄；也負責倒回進度（`/retry`）、清除記憶（`/restart`）與啟動時補做。所有工作在同一條單一 worker 佇列上依序執行。 |
| 指令表（`COMMANDS`） | `bot.py` 裡所有指令的唯一清單：名稱、別名、參數、選單說明、`/help` 說明、處理函式與可用平台。`/help` 文字、各平台的指令選單和 `respond` 的分派都由它產生。 |
| ChannelSession | `session.py`：平台無關的一輪處理。檢查名單（不在名單內時私訊回覆對方 ID）、在工作執行緒跑 `Bot.respond`、把串流段落送回 event loop、依 Reply 的 kind 收回訊息。以（聊天空間、故事 id）記住每個故事最近一段劇情回覆。 |
| Platform | ChannelSession 需要平台提供的東西：`send`（回傳之後可以 delete 的訊息參照）、`delete`、`typing`、`permitted`、`is_private`、`chat_id`。`DiscordChannel` 與 `TelegramChannel` 各自實作；切字、格式與指令選單註冊也留在平台裡。 |
