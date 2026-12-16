# Glossary

程式與討論裡用的詞。新增 module 或釐清含糊的詞時更新這裡。

| 詞 | 意思 |
|---|---|
| story（故事） | 一個聊天空間（`chat_id`）裡的一份進度：card、對話、前情提要、長期記憶。 |
| turn（一輪） | 玩家一句話加上 bot 的一段回覆。`/continue` 也算一輪，玩家那句是 `（繼續）`。 |
| card | 故事的設定（`card.py` 的 `Card`）。 |
| beat（段落） | 一個說話者的一段文字；speaker 為 `None` 的是系統訊息。 |
| Reply | `Bot.respond` 的回傳：還沒送出的 beats 加上 kind。`story` 是新的劇情回覆，`retry` 取代上一段劇情回覆，`notice` 是指令回覆與開場白，`failed` 表示這輪沒完成、故事沒變，串流中已送出的段落不算數。 |
| 前情提要（summary / recap） | 較舊的對話壓縮成的滾動摘要。 |
| chapter（章節紀錄） | 每次摘要時同一段原文另存的一則紀錄，之後依相關度取回。 |
| 長期記憶（memories） | 模型從對話抽取的事實，存在 mem0。被 `/retry` 取代的回覆抽出的事實不會刪除，新回覆會再抽一次。 |
| watermark（進度） | `memorized_upto`、`summarized_upto`：已整理進長期記憶、前情提要的最後一則訊息 id。 |
| ContextWindow | `window.py`：決定每一輪送哪些內容給模型，以及舊對話何時併入前情提要。還沒併入的對話一定會送出。 |
| Chronicler | 一輪結束後在背景整理長期記憶、前情提要、章節紀錄的 module，也負責倒回與清除。 |
| 指令表（`COMMANDS`） | `bot.py` 裡所有指令的唯一清單；`/help`、平台選單與分派都由它產生。 |
| ChannelSession | `session.py`：平台無關的一輪處理。 |
| Platform | ChannelSession 需要平台提供的介面；`DiscordChannel` 與 `TelegramChannel` 各自實作。 |
