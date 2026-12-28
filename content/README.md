# 角色庫

```
content/
  characters/<角色id>.yaml   一個檔案一個角色
  characters/<圖檔>           頭像（png/jpg/webp，1600 萬像素以內，載入時自動裁成 256px 正方形 PNG）
                             立繪（同樣的格式與上限，短邊至少 256px，不裁切，長邊縮到 1024px）
  scenarios/<劇本id>.yaml    多角色劇本（選填）
```

- 角色有 `opening` 就會自動出現在 `/play` 的列表，可單獨開始。
- 多個角色同台用 `scenarios/`，`cast` 填角色 id。
- 修改後重啟 bot 生效（VM 上：`cd /opt/line-bot/deploy && sudo docker compose restart bot`）。
- 已開始的故事會保存當時的角色卡快照，修改角色卡只影響之後 `/play` 的新故事。

## 角色欄位

| 欄位 | 必填 | 說明 |
|---|---|---|
| `name` | ✓ | 顯示名稱（Discord 上最多顯示 80 字） |
| `intro` | | 簡介，`/play` 的列表與 `/cast` 給玩家看 |
| `gender` | | 性別 |
| `avatar` | | 頭像檔名（相對於此 yaml） |
| `voice` | | `/sound`、`/video` 用的 Fish Audio 聲音 ID（聲音頁網址 `/m/` 後面那串）。省略時第一次開口自動選，每個故事各選一次 |
| `look` | | 固定的外觀，一句英文，例如 `a 17-year-old girl with long black twin tails, brown eyes, wearing a navy school blazer`。`/image`、`/video` 每次都照這句畫。省略時由 AI 依 `description` 寫一次 |
| `portrait` | | 立繪檔名（相對於此 yaml），給繪圖模型當參考圖，建議單人、正面、露出衣著、背景單純。會傳給繪圖模型的廠商，不要用真人照片。省略時依 `look` 自動畫一張 |
| `description` | ✓ | 角色設定全文，**逐字**放進提示詞，AI 必須遵守。寫法自由，可用 `[Character Description]`、`[Speech Pattern & Habits]`、`[Likes]` 等段落；「玩家」「User」指使用者 |
| `examples` | | 範例回覆（列表），讓 AI 掌握語氣與格式，不會照抄 |
| `opening` | | 開場白，這個角色說的第一段話；動作寫在（）裡、對白用「」 |

## 劇本欄位

| 欄位 | 必填 | 說明 |
|---|---|---|
| `title` | ✓ | 劇本名稱 |
| `cast` | ✓ | 角色 id 列表 |
| `intro` | | 簡介 |
| `world` | | 世界觀與舞台 |
| `user_role` | | 玩家扮演的身分 |
| `user_look` | | 影片裡看得到的玩家：手、袖子、配件，一句英文，例如 `light-skinned hands, the cuffs of a gray hoodie, a black watch on the left wrist`。`/video` 每段鏡頭都照這句畫。省略時由 AI 依 `user_role` 寫一次 |
| `adult` | | `true` 表示成人向從一開始開著（見 `/adult`）；設定裡寫著未成年的故事開著也不作用 |
| `opening` | | 劇本格式開場，每段 `[角色名]` 或 `[旁白]` 開頭；省略則用第一個角色的開場白 |
