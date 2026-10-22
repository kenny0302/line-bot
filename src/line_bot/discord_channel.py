"""Discord 串接：每個頻道（或討論串）是一個故事空間；NPC 透過 webhook 以各自的名字與頭像發言。"""

import asyncio
import logging

import discord
from discord import app_commands

from .bot import Bot, Player
from .story import Beat

log = logging.getLogger(__name__)

# Discord 單則訊息上限 2000 字、webhook 名稱上限 80 字
MAX_TEXT = 2000
MAX_NAME = 80
WEBHOOK_NAME = "NPC"


def chat_id(channel: discord.abc.Messageable) -> str:
    return f"discord:{channel.id}"


def split_beats(beats: list[Beat]) -> list[Beat]:
    return [Beat(b.speaker, b.text[i : i + MAX_TEXT]) for b in beats for i in range(0, max(len(b.text), 1), MAX_TEXT)]


class DiscordChannel:
    def __init__(self, bot: Bot, token: str):
        self.bot = bot
        self.token = token
        self._webhooks: dict[int, discord.Webhook] = {}
        self._build()

    def _build(self) -> None:
        intents = discord.Intents.default()
        intents.message_content = True
        self.client = discord.Client(intents=intents, allowed_mentions=discord.AllowedMentions.none())
        self.tree = app_commands.CommandTree(self.client)
        self._register()

    async def start(self) -> None:
        while True:
            try:
                await self.client.start(self.token)
                return
            except discord.PrivilegedIntentsRequired:
                # 還沒在 Developer Portal 開 Message Content Intent：稍後重試，開了就會自動連上
                log.error("Discord 需要開啟 Message Content Intent，60 秒後重試")
            except discord.LoginFailure:
                log.error("Discord bot token 無效，停止連線")
                return
            await self.client.close()
            await asyncio.sleep(60)
            self._build()

    async def close(self) -> None:
        await self.client.close()

    def _register(self) -> None:
        client, tree = self.client, self.tree

        @client.event
        async def on_ready():
            log.info("discord connected as %s, guilds=%s", client.user, [g.name for g in client.guilds])
            for guild in client.guilds:
                await self._sync(guild)

        @client.event
        async def on_guild_join(guild: discord.Guild):
            await self._sync(guild)

        @client.event
        async def on_message(message: discord.Message):
            if message.author.bot or message.webhook_id or not message.content.strip():
                return
            text = message.content.strip()
            if text.lower().startswith("/avatar"):
                await self.avatar(message.channel, text[len("/avatar"):].strip(), message.attachments)
                return
            await self.handle(message.channel, text, message.author)

        @tree.command(name="avatar", description="替目前故事的角色換頭像")
        @app_commands.rename(name="角色", image="圖片")
        async def avatar_cmd(interaction: discord.Interaction, name: str, image: discord.Attachment):
            await interaction.response.defer(ephemeral=True, thinking=True)
            await self.avatar(interaction.channel, name, [image])
            await interaction.delete_original_response()

        # 斜線指令：對應到同名的文字指令
        commands = {
            "list": ("劇本列表", None),
            "play": ("開始劇本", "編號"),
            "new": ("讓 AI 依構想開新故事", "構想"),
            "addnpc": ("在目前故事加入新角色", "構想"),
            "cast": ("角色陣容", None),
            "continue": ("你暫不行動，讓角色們推進劇情", None),
            "recap": ("前情提要", None),
            "memory": ("故事記住的事", None),
            "stories": ("這個頻道的所有故事", None),
            "switch": ("切換故事", "編號"),
            "name": ("設定你在這個頻道故事裡的名字（重設：改回 Discord 名稱）", "名字"),
            "help": ("指令說明", None),
        }
        for name, (desc, arg) in commands.items():
            tree.add_command(self._slash(name, desc, arg))

    def _slash(self, name: str, desc: str, arg: str | None) -> app_commands.Command:
        async def run(interaction: discord.Interaction, value: str = ""):
            await interaction.response.defer(ephemeral=True, thinking=True)
            await self.handle(interaction.channel, f"/{name} {value}".strip(), interaction.user)
            await interaction.delete_original_response()

        if arg:
            async def callback(interaction: discord.Interaction, value: str):
                await run(interaction, value)

            callback = app_commands.rename(value=arg)(callback)
        else:
            async def callback(interaction: discord.Interaction):
                await run(interaction)

        return app_commands.Command(name=name, description=desc, callback=callback)

    async def _sync(self, guild: discord.Guild) -> None:
        # 以伺服器為單位同步，指令立即生效（全域同步要等最多一小時）
        try:
            self.tree.copy_global_to(guild=guild)
            await self.tree.sync(guild=guild)
        except discord.HTTPException:
            log.exception("sync commands to %s failed", guild.name)

    async def handle(self, channel, text: str, user: discord.abc.User) -> None:
        cid = chat_id(channel)
        if text.lower() == "/me":
            await channel.send(f"名稱：{user.display_name}\nID：{user.id}")
            return
        loop = asyncio.get_running_loop()

        def emit(beats: list[Beat]) -> None:
            # 在工作執行緒裡呼叫：排進 event loop 並等它送完，維持段落順序
            asyncio.run_coroutine_threadsafe(self.send(channel, beats, cid), loop).result()

        try:
            async with channel.typing():
                rest = await loop.run_in_executor(
                    None, lambda: self.bot.respond(text, cid, emit=emit, player=Player(str(user.id), user.display_name))
                )
            await self.send(channel, rest, cid)
        except Exception:
            log.exception("discord handle failed")

    async def avatar(self, channel, name: str, attachments: list[discord.Attachment]) -> None:
        images = [a for a in attachments if (a.content_type or "").startswith("image/")]
        if not name or not images:
            await channel.send("用法：傳一張圖片，並在訊息裡打「/avatar 角色名」（或用斜線指令 /avatar）")
            return
        if images[0].size > 8 * 1024 * 1024:
            await channel.send("圖片太大，請小於 8MB")
            return
        data = await images[0].read()
        result = await asyncio.get_running_loop().run_in_executor(None, self.bot.set_avatar, chat_id(channel), name, data)
        await channel.send(result)

    async def send(self, channel, beats: list[Beat], cid: str) -> None:
        if not beats:
            return
        icons = self.bot.icons(cid)
        for beat in split_beats(beats):
            if not beat.speaker:
                await channel.send(beat.text)
                continue
            webhook = await self._webhook(channel)
            if webhook is None:
                # 私訊沒有 webhook：用粗體名字標示說話者
                await channel.send(f"**{beat.speaker}**\n{beat.text}"[:MAX_TEXT])
                continue
            kwargs = {"thread": channel} if isinstance(channel, discord.Thread) else {}
            await webhook.send(
                beat.text,
                username=beat.speaker[:MAX_NAME],
                avatar_url=icons.get(beat.speaker),
                allowed_mentions=discord.AllowedMentions.none(),
                **kwargs,
            )

    async def _webhook(self, channel) -> discord.Webhook | None:
        parent = channel.parent if isinstance(channel, discord.Thread) else channel
        if not isinstance(parent, discord.TextChannel):
            return None
        if hook := self._webhooks.get(parent.id):
            return hook
        try:
            hook = next((w for w in await parent.webhooks() if w.user == self.client.user and w.name == WEBHOOK_NAME), None)
            hook = hook or await parent.create_webhook(name=WEBHOOK_NAME, reason="NPC 發言")
        except discord.Forbidden:
            log.warning("缺少 Manage Webhooks 權限：%s", parent.name)
            return None
        self._webhooks[parent.id] = hook
        return hook
