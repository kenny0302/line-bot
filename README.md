# line-bot

Discord / Telegram 沈浸式小說 bot。AI 擔任導演與旁白、同時扮演多位 NPC，與使用者共寫互動小說；角色與劇情永久保存。

（專案與套件名稱 `line-bot` / `line_bot` 沿用最初的 LINE 版本，目前支援 Discord 與 Telegram，可以同時上線。）

## 指令

| 指令 | 說明 |
|---|---|
| `/play 編號` | 開始劇本；只打 `/play` 會列出劇本與編號（角色庫中的作者角色卡與多人劇本） |
| `/new 構想` | 開新故事，AI 依構想生成世界觀、NPC 陣容與開場，可描述多位角色 |
| `/addnpc 構想` | 在目前故事加入新 NPC |
| `/cast` | 角色陣容（不顯示秘密） |
| `/continue` | 玩家暫不行動，讓 NPC 之間互動推進劇情 |
| `/restart` | 目前的故事用同一份設定從頭開始，並刪除舊的對話、前情提要與長期記憶。會先顯示確認說明，輸入 `/restart 確定` 才執行。想保留舊進度就改用 `/play`／`/new` 另開一個 |
| `/retry` | 對上一段回覆不滿意時重新生成：玩家那句不變，新回覆成功才取代舊的。新回覆送完後會收回舊的那幾則訊息（bot 沒重啟過；Telegram 限 48 小時內），中斷時則收回送到一半的新段落、保留舊的 |
| `/undo` | 收回你剛才那句話和它的回覆，故事回到那句話之前；可以連續往回收，直到開場白或已經整理進前情提要的對話。還在生成時直接中斷，不記錄。在 Discord 直接刪除自己最後那則訊息，效果相同（Telegram 不會通知 bot，只能用指令）。bot 的訊息一定收回（bot 沒重啟過；Telegram 限 48 小時內）；你的那則訊息，Discord 要有 Manage Messages 權限、私訊裡只能自己刪，Telegram 群組要 bot 是管理員 |
| `/image`、`/sound`、`/video` | 把上一段回覆畫成圖片 / 唸出來 / 拍成短片（見「圖片、語音與影片」）。那一輪之後被 `/undo` 或 `/retry` 時一起收回 |
| `/recap` | 前情提要，以及這個故事記住的事 |
| `/switch 編號` | 切換故事；只打 `/switch` 會列出所有故事與編號 |
| `/avatar 角色 圖片` | 替目前故事的角色換頭像（也可傳圖並打 `/avatar 角色名`；僅 Discord） |
| `/portrait 角色 圖片` | 替目前故事的角色換立繪，`/image`、`/video` 會照著畫，故事裡的外貌也跟著改（要設定 `VISION_MODEL`）。也可以傳圖並打 `/portrait 角色名`；在 Telegram 用這個方式，或對一張圖回覆 `/portrait 角色名`。圖會傳給模型的廠商，不要用真人照片 |
| `/voice 角色 編號` | 替目前故事的角色換聲音，也可以填 Fish Audio 的聲音 ID；只打 `/voice` 會列出目前的聲音與編號 |
| `/mylook 描述` | 換掉影片裡你的手與袖子（膚色、袖子、配件），例如 `/mylook 深藍色風衣的袖子，黑色皮手套`；只打 `/mylook` 會顯示目前的 |
| `/name 名字` | 你在這個頻道故事裡的名字（預設是平台上的顯示名稱；`/name 重設` 改回） |
| `/adult 開` | 成人向：這個故事的親密場面直接寫出來，`/adult 關` 改回含蓄，只打 `/adult` 顯示目前的。只影響故事的文字，`/image`、`/video` 照樣畫成適合所有年齡的畫面；這類段落不要用 `/sound` 或 `/video`，兩者都會把台詞送去配音。設定裡（標題、世界觀、玩家身分、開場、每個角色的每一欄）寫著未滿 18 歲、中小學生或孩童的故事開不了；這是照字樣比對的，沒有列到的寫法（例如「今年十六」）認不出來，也會把「幼稚園老師」這類字當成未成年，`/adult` 會說是哪一處。劇本檔寫 `adult: true` 就從一開始開著 |
| `/whoami` | 你在該平台的名稱與 ID |
| 其他文字 | 你在故事中的行動或對白；`@角色名 …` 對特定角色說話；`（OOC: …）` 場外對話 |
| 語音訊息 | 用中文說話也可以：轉成文字後當成你打的字，並先顯示「🎤 聽到的內容」。要設定 `TRANSCRIBE_MODEL`（見「語音輸入」） |

## Discord

- 每個頻道（或討論串）是一個故事空間，可有多個故事、用 `/switch` 切換。
- NPC 透過頻道 webhook 以自己的名字與頭像發言；系統訊息由 bot 發。私訊沒有 webhook，改以粗體名字標示說話者。
- 串流生成，每段（角色換人）寫好就送出，生成期間顯示「正在輸入」。
- 玩家訊息會加上署名（`名字：內容`）再交給 AI 與存檔，NPC 能用名字稱呼玩家、在多人頻道分辨誰在說話；角色卡指定的稱呼方式優先。
- 斜線指令以伺服器為單位同步，bot 加入伺服器後立即可用。
- Developer Portal 需開啟 **Message Content Intent**（沒開時每 60 秒重試，開了自動連上）。
- 限制使用者：預設任何能私訊 bot、或把 bot 邀進自己伺服器的人都能用（花的是你的 LLM 額度）。設 `DISCORD_ALLOWED_USERS`（使用者 ID：在設定開啟開發者模式，再對使用者按右鍵複製）或 `DISCORD_ALLOWED_GUILDS`（伺服器 ID），逗號分隔，之後只有名單內的使用者、或名單內伺服器裡的人能用；私訊只看使用者名單。名單外的人私訊會收到拒絕訊息與自己的 ID，在伺服器裡則不回應。兩個都留空表示不限制。另外建議在 Developer Portal → Bot 關閉 **Public Bot**，別人就無法邀請這個 bot。
- 邀請權限：View Channels、Send Messages、Send Messages in Threads、Embed Links、Read Message History、Manage Webhooks、Manage Messages（`/undo` 收回玩家的訊息用）、Attach Files（`/image`、`/sound`、`/video` 用）（`permissions=275414903808`，scope `bot applications.commands`）。

## Telegram

- 每個聊天是一個故事空間：私訊、群組，或 topic（群組的 forum topic、私訊的 topic 各自獨立）。Discord 與 Telegram 的故事互不相通。
- Telegram 沒有 webhook 那種「每則訊息換名字與頭像」的功能，所有段落都由同一個 bot 發出，NPC 以粗體名字標示；不顯示頭像，`/avatar` 無效。立繪可以用 `/portrait` 換，供 `/image` 與 `/video` 使用；群組開著 privacy mode 而傳圖沒有反應時，改成對那張圖回覆 `/portrait@bot帳號 角色名`。
- 用 long polling 收訊息，不需要對外開 port 或網域。只跑 Telegram 時，Caddy、`DOMAIN`、`PUBLIC_URL` 都用不到。
- 建立：@BotFather `/newbot` 取得 token，填入 `TELEGRAM_BOT_TOKEN`。指令選單在啟動時自動註冊。
- 群組：預設的 privacy mode 下 bot 只收得到指令與對 bot 訊息的回覆。要讓一般訊息也算故事行動，在 @BotFather 的 Bot Settings → Group Privacy 關閉後，把 bot 重新加入群組。
- 限速：同一個聊天依序送出並隔開間隔（私訊 1 秒、群組 3 秒，對應 Telegram 每分鐘 20 則的群組上限），多人群組裡段落會出得比 Discord 慢；被限速時依 Telegram 指定的秒數重送。
- 限制使用者：Telegram bot 任何人找到帳號都能私訊。設 `TELEGRAM_ALLOWED_USERS`（使用者 ID，逗號分隔）後只有名單內的人能用；名單外的人私訊會收到拒絕訊息與自己的 ID，在群組裡則不回應。留空表示不限制。
- 同一個 token 只能有一個程式在收訊息；bot token 不會寫進日誌。

## 角色庫

作者撰寫的角色卡放在 `content/`（格式見 [content/README.md](content/README.md)）。角色設定全文**逐字**放進提示詞並列為最高準則，範例對話用來對齊語氣。

頭像（依優先順序）：`/avatar` 為單一故事上傳的圖 → 角色卡的 `avatar` → 依名字自動產生的圖案頭像。只接受 PNG、JPG、WebP，上限 1600 萬像素（例如 4000×4000），一律轉成 256px 正方形 PNG，由 `GET /avatars/<檔名>` 提供（需 https 的 `PUBLIC_URL`，部署時自動用 `https://$DOMAIN`）。

## 多角色

- 一次 LLM 呼叫由「導演」同時演出所有 NPC 與旁白，NPC 之間可以對話、合作、爭執，彼此影響的劇情自然一致。
- 每個 NPC 有性格、目標、與其他角色的關係，以及**秘密**；導演看得到全部，但被要求維持資訊不對稱。`/cast` 不顯示秘密。
- LLM 以劇本格式輸出（`[旁白] …`、`[角色名] （動作）「對白」`），bot 拆段後各自以該角色身分發言。

## 記憶設計

每輪送給 LLM 的內容：

```
system:   導演規則 + 設定（世界觀 + NPC 陣容）+ 前情提要
messages: 尚未摘要的近期原文 ... + [相關章節紀錄 + 相關記憶 + 最新訊息]
```

| 層 | 內容 | 儲存 |
|---|---|---|
| 設定 | 世界觀、玩家身分、NPC 陣容 | SQLite `data/story.db` |
| 完整對話 | 每一則原文，永不刪除 | SQLite `data/story.db` |
| 近期原文 | 還沒併入前情提要的全部對話，約最近 `CHAT_HISTORY_TURNS`～2 倍輪；`LLM_MAX_CONTEXT` 較小時更少 | 由對話表讀出 |
| 前情提要 | 原文超過門檻時，背景把較舊部分壓縮進摘要 | SQLite |
| 章節紀錄 | 舊原文併入前情提要時，同一段另寫一則 400 字以內的紀錄，原文直接存、不再重壓；回覆前取最相關 2 則 | qdrant（`run_id=故事:chapter`） |
| 劇情記憶 | 模型抽取事件、關係、承諾、伏筆、新人物地點；回覆前以語意＋關鍵字搜尋最相關 12 筆 | qdrant `data/qdrant`（fastembed 本機 embedding） |

- 前情提要只有 1200 字、每次都重壓，越舊的細節越模糊；章節紀錄補的就是這一塊。還沒摘要過的故事沒有章節紀錄。
- 玩家打的 `<`、`>`（名字、指令的參數、故事裡說的話、語音轉出的文字）一進來就換成全形 `＜`、`＞`；設定、前情提要、記憶、章節紀錄與模型寫過的回覆放進給文字模型的提示詞時也換（`blocks.py`，組提示詞只用它的函式；給繪圖與影片模型的是英文的畫面描述，不分段，不經過這一步）：提示詞用 `<設定>` 這類標籤分段，這樣玩家的字和模型寫過的字都不能提早關掉標籤或假造一段。整理劇情時，玩家的一則訊息併成一段，不能在自己的話中間另起一段冒充旁白或 NPC。這只擋得住假標籤；模型會不會照玩家文字裡的指示做，靠的是提示詞裡的規則，不保證。
- 用「玩家這句話」和「上一段回覆的結尾」各搜一次，依名次輪流合併，短句也找得到相關的事；`/continue` 用上一段回覆的結尾去找。
- 檢索針對中文調整（`memory/zh_index.py`）：embedding 用 `BAAI/bge-small-zh-v1.5`（一次讀 512 tokens，放得下整則章節紀錄），關鍵字以相鄰兩字為一組比對。換模型或改斷詞後，啟動時會自動重建索引並刪除舊索引。
- 相關記憶與章節紀錄附在最新訊息而非 system，前面的歷史保持不變，可吃 prompt cache。
- mem0 以 `user_id=頻道`、`run_id=故事` 劃分，故事之間互不干擾。
- 記憶抽取與摘要在單一背景 worker 依序執行；`MEMORY_DELAY_SECONDS>0` 時等頻道閒置才整理（服務商並行數少時避免搶名額）；對話快超出 context 時，前情提要不等閒置。
- 每個故事記錄「已整理進記憶到第幾則」（`stories.memorized_upto`），抽取成功才往前推。抽取失敗、或還在等閒置就被重啟的對話，下一輪或下次啟動時會補做；模型拒答、或同一段連續 3 次回傳不合格的內容時，跳過那一段並記在 log。升級時既有對話視為已整理，不會整批重抽。
- `data/` 就是全部的故事與記憶，請定期備份。

## 設定

複製 `.env.example` 為 `.env` 並填值：`DISCORD_BOT_TOKEN`、`TELEGRAM_BOT_TOKEN`（至少一個，兩個都填就同時上線），以及 LLM 設定（Claude：`ANTHROPIC_API_KEY`；OpenAI 相容服務：見下方「換模型」）。

## 開發

```sh
uv sync
./scripts/check.sh         # ruff + pytest，CI 與部署前都跑這支
uv run line-bot            # 讀 .env，連上 Discord / Telegram，HTTP 聽 PORT（預設 8080，提供頭像與 /healthz）
```

首次啟動會下載 embedding 模型（約 90MB）。本機測試頭像需要 https，可用 `cloudflared tunnel --protocol http2 --url http://localhost:8080` 並設 `PUBLIC_URL`。

## 換模型

`src/line_bot/llm/__init__.py` 定義 `Provider`（`chat`、`stream`、`structured`）。內建：

- `claude`（預設 `claude-opus-5-5`，`LLM_EFFORT` 預設 `medium`）
- `openai_compat`：ArliAI、OpenRouter、NovelAI、vLLM 等，設 `LLM_BASE_URL`、`LLM_API_KEY`、`LLM_MODEL`；`LLM_MAX_CONTEXT` 是模型的 context 大小，越小就越早把舊對話併入前情提要；`LLM_FALLBACK_MODEL` 是同一家服務的備援模型，每次先用 `LLM_MODEL`，過載或被限流時那一次才改用它，可以讓免費模型塞車時改用付費的；`LLM_MAX_PARALLEL` 限制並行請求（主對話與背景整理共用、超限自動重試）；推理模型的思考強度用 `LLM_THINKING` 設定（`off`／`low`／`medium`／`high`，預設 `medium`；OpenRouter 可分強度，vLLM 系只有開關；記憶抽取固定關閉）。

模型寫出的簡體字會自動轉成繁體，陣容與玩家的名字維持原本的寫法。

主對話、記憶抽取、前情提要走同一家服務商（避免另一家的內容政策擋掉對話紀錄）；記憶抽取可用 `MEMORY_LLM_MODEL` 改用較便宜的模型。

## 圖片、語音與影片

`/image`、`/sound`、`/video` 使用 OpenRouter 的繪圖、語音與影片模型，和主對話共用 `LLM_BASE_URL`、`LLM_API_KEY`，所以主對話也要用 OpenRouter。各自設了模型才開啟：

- `IMAGE_MODEL`：先由主對話的模型寫好分鏡，再連同角色的立繪交給繪圖模型，所以要選能吃參考圖、支援 16:9 的模型（例如 `black-forest-labs/flux-3-1-image`，每張 $0.0075 起；Recraft V4.1 不行）。畫面固定是適合所有年齡的內容。OpenRouter 的繪圖模型都要付費，每次 `/image` 收一張的錢。
- `SOUND_MODEL`：只支援 Fish Audio 的模型（`fish-audio/…`）。全部唸日文：敘述、動作與對白由主對話的模型翻譯，並依角色性格與當下情境決定每句的語氣，再由旁白與各角色用自己的聲音唸。聊天室裡的文字不變。角色檔沒有指定 `voice` 時，第一次開口從 `voices.py` 的 `VOICES`（3 女 4 男，日文聲音）選定聲音，存在故事的設定裡，之後固定不變。`SOUND_VOICE` 是旁白的聲音，要選日文的聲音，留空用 Fish 官方的しおり（女聲）。每次 `/sound` 用一次主對話的模型與一次語音模型；`:free` 的模型共用每天的次數。

  角色的長相由 `look`（一句固定的英文外觀）與立繪固定下來：角色檔沒寫時，第一次用到才由主對話的模型寫好外觀、由繪圖模型畫一張立繪（各收一張圖的錢），存在故事的設定裡，之後每次都用同一份。立繪放在 `data/portraits/`，不對外公開。
  玩家用 `/portrait` 換上自己的圖時，`VISION_MODEL`（看得懂圖的模型，和主對話同一家服務）照圖寫下新的 `look` 與故事裡的外貌，並顯示給玩家看，之後的故事、圖片、影片都照新的樣子。看圖的模型看圖時不讀設定；作者角色卡的設定全文不會改，只在後面註明外貌以新的為準；AI 生成的角色換掉外貌那一欄，再請同一個模型從原本的外貌抄出年齡與身高留著。圖上的衣著是平常穿的，劇情裡換了衣服就照劇情。沒有設定這個模型、沒看懂圖，或年齡與身高沒有抄成功時，只換立繪，故事照角色原本的設定寫。已經寫過的劇情與長期記憶不會改。
  影片是你的視角，最多只看得到你的手：手與袖子的樣子（`user_look`）在第一次 `/video` 時依你的身分寫好，存在故事的設定裡，之後每段鏡頭都照同一句畫；`/mylook` 可以換。只有文字、沒有立繪，細節仍可能有些微差異。
  衣著跟著劇情變：寫分鏡時由前文看出每個人（包括你）現在穿的和平常是否不同，不同就換掉衣服、保留臉和頭髮，不必重畫立繪。中途換裝時整段都畫換好之後的樣子，不拍穿脫的過程。影片拍完會記住衣著（包括這次沒有入鏡的人），之後的 `/image`、`/video` 從那裡接下去；外觀重新寫過的人（例如用 `/mylook`）從新的樣子重新開始；兩次影片之間隔太久、已經不在前文裡的換裝會漏掉。
  圖片與影片的畫風跟著立繪；一起入鏡的人立繪畫風不同時，照多數的那一種，中近景照說話的人自己的。依 `look` 自動畫的立繪是乾淨的賽璐璐風。
- `VIDEO_MODEL`：玩家視角的動畫，要先設好 `IMAGE_MODEL` 與 `SOUND_MODEL`。保留回覆裡的每一句對白；敘述不唸出來，由角色的表情與肢體演。
  - 做法：主對話的模型把對白翻成日文並寫好分鏡，`SOUND_MODEL` 錄好每一句。同一個人連著說的話拍成一段（最長 15 秒），換人說話就換下一段，最後接成一支。每段影片先由影片模型讓角色說同樣的話，再用 ffmpeg（`imageio-ffmpeg` 附的）逐句對齊、換成錄好的聲音、加上繁體中文字幕，所以聲音和 `/sound` 相同，原本的環境音會一起被換掉。整段沒有對白時拍 5 秒，保留影片模型的聲音。
  - 連貫：分鏡會先讀前面的對話，定下地點和每個人的位置，再畫一張全部的人都在場的定場圖。第一段（場上有兩人以上時）、沒有人說話、有人走動、別人有重要的動作，或玩家的手有作用的鏡頭會拍到全部的人，開頭圖照定場圖改。其他的只拍說話的人的中近景，因為人在畫面裡太小時，影片模型會自己把他拉近，臉就不像了：開頭圖照他的立繪畫，不附定場圖，看不到別人的反應，房間與換過的衣服只照文字畫，每段可能略有不同。整支都是中近景時不畫定場圖。劇情裡有人走動或坐下時，會在那一段演出來，下一段從那段的最後一格接下去，所以要等那段拍好才開始。場景跟著拍過的那段回覆記在故事裡：之後的 `/video` 還在同一個地方時，沿用同一個房間和座位；回覆被 `/undo`、`/retry` 或 `/restart` 收回時，它的場景也一起忘掉。定場圖放在 `data/stages/`，不對外公開。
  - 費用：`x-ai/grok-imagine-video-1.5-lite` 每秒約 $0.02，每段另加開頭圖約 $0.02，每支再加最多一張定場圖；對白一分鐘的回覆約 $1.4。最長 150 秒，超過時不拍也不收費。`VIDEO_DAILY_LIMIT` 限制所有聊天每天合計的支數，預設 10。
  - 做好的部分留在 `data/films/` 兩天：中途失敗時，對同一段回覆再打一次 `/video` 只會補做剩下的；拍好但傳不到聊天室時，再打一次會直接重傳。每日額度只算有送出影片請求的那幾次。
  - 拍到一半時，那段回覆被 `/undo`、`/retry` 或 `/restart` 收回，或在 Discord 刪掉打出來的 `/video`，還沒送出的付費請求就不會再送。

這些功能會把劇情內容傳給該模型的廠商，和主對話的廠商不同。

## 語音輸入

玩家在 Telegram 或 Discord 傳語音訊息時，`TRANSCRIBE_MODEL`（OpenRouter 的語音轉文字模型，和主對話共用 `LLM_API_KEY`）把它轉成文字，轉成繁體後當成玩家打的字，之後和打字完全相同。

- 先顯示「🎤 聽到的內容」讓玩家確認；`/undo` 時和語音訊息、回覆一起收回，`/retry` 時保留。
- 轉文字時就排好順序：比語音晚送出的訊息不會先處理；轉文字期間就能用 `/undo` 中斷。轉出來的文字一律是故事裡說的話，像指令也不會執行。
- 最長 120 秒、5MB；語音附帶的文字說明不會讀。沒聽到內容、服務失敗、或沒有設定模型時，告訴玩家原因，故事不變。
- `fish-audio/transcribe-2-pro:free` 免費，一段約 1 秒，會用掉 `:free` 每天的次數。它聽不出角色名字的寫法，同音字照它的寫（例如「艾莉絲」會變成「愛麗絲」）；顯示出來的內容就是故事裡記下的。
- 玩家的聲音會傳給 OpenRouter 與該模型的廠商。

## 部署到雲端 VM

任何雲的 Linux VM 皆可（Ubuntu / Debian / Amazon Linux 2023），建議 ≥ 2 vCPU / 2 GB RAM / 20 GB 磁碟（例如 AWS t4g.small，arm64；bot 常駐約 700MB，記憶體 < 3GB 時 install.sh 會自動建 2GB swap）。防火牆開放 **TCP 80、443**（Caddy 申請憑證、Discord 取頭像）。

`deploy/install.sh` 會：安裝 Docker + compose plugin → 同步程式到 `/opt/line-bot`（保留 `deploy/.env` 與 `deploy/data`）→ `DOMAIN` 未設定時使用 `<公網IP>.sslip.io` → `docker compose up -d --build` 並等健康檢查。第一次執行會建立 `/opt/line-bot/deploy/.env` 範本後停止，填好再執行一次。

### AWS 部署範例（不開 SSH）

一台 t4g.small（arm64）EC2，Security Group 只開 80/443，管理一律走 SSM：instance role 掛 `AmazonSSMManagedInstanceCore`，再加一條只允許 `s3:PutObject` 到備份前綴的 inline policy。目標設定複製 `deploy/remote.env.example` 為 `deploy/remote.env` 填入（已 gitignore）；S3 bucket 建議設 lifecycle：`bundles/` 7 天、`env/` 1 天、`backups/` 90 天。

```sh
./deploy/remote-deploy.sh      # 檢查工作目錄乾淨、跑 scripts/check.sh → 備份 data/ → 打包 → S3 → presigned URL → SSM 在機器上執行 install.sh → health.sh
./deploy/health.sh [分鐘]      # 容器狀態與最近的 bot log；bot 不健康時失敗
./deploy/remote-backup.sh      # 立刻備份伺服器的 data/（bot 停幾秒）；remote-deploy.sh 會先跑，失敗就不部署
./deploy/remote-run.sh '指令'  # 在伺服器執行指令；--python 檔案.py 則在 bot 容器裡執行
./deploy/push-env.sh           # 把本機 .env 更新到伺服器並重啟 bot；先列出有差異的設定名稱，伺服器有而本機沒有時中止
aws ssm start-session --profile "$AWS_PROFILE" --region "$AWS_REGION" --target "$INSTANCE_ID"   # 互動登入
```

| 項目 | 說明 |
|---|---|
| 服務 | `bot`（Discord 連線 + FastAPI，只在 compose 內網）+ `caddy`（80/443，只轉發 `/avatars/*`、`/healthz`） |
| 資料 | `/opt/line-bot/deploy/data`（SQLite + qdrant），容器以 uid 10001 執行 |
| 模型 | embedding 模型在 build 時打包進 image，啟動不需下載 |
| 備份 | `line-bot-backup.timer` 每天 04:00 JST 執行 `backup.sh`：`data/` 打包到 `/var/backups/line-bot`（保留 14 天）並上傳 `BACKUP_S3`（`deploy/remote.env`，bucket `backups/` 保留 90 天；會停 bot 數秒）。手動：`./deploy/remote-backup.sh` |
| 日誌 | `cd /opt/line-bot/deploy && sudo docker compose logs -f bot` |

bot 必須是單一 process（Discord 連線、qdrant 本機模式與 SQLite 鎖都在程序內），不要水平擴充。

## 結構

每個 module 的用途寫在檔案開頭的 docstring。名詞定義見 [GLOSSARY.md](GLOSSARY.md)。
