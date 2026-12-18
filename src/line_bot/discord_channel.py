"""Discord 串接：每個頻道（或討論串）是一個故事空間；NPC 透過 webhook 以各自的名字與頭像發言。"""

import asyncio
import io
import logging

import discord
from discord import app_commands

from .bot import Bot, Command, Player, Unheard, menu
from .media import Media
from .session import ChannelSession, audio_format, check_voice
from .story import Beat

log = logging.getLogger(__name__)

# Discord 單則訊息上限 2000 字、webhook 名稱上限 80 字
MAX_TEXT = 2000
MAX_NAME = 80
WEBHOOK_NAME = "NPC"


def chat_id(channel: discord.abc.Messageable) -> str:
    return f"discord:{channel.id}"


def player(user: discord.abc.User) -> Player:
    return Player(str(user.id), user.display_name)


def split_text(text: str, head: str = "") -> list[str]:
    """拆成不超過上限的訊息，每則都以 head 開頭。"""
    room = MAX_TEXT - len(head)
    return [head + text[i : i + room] for i in range(0, max(len(text), 1), room)]


class DiscordChannel:
    name = "discord"

    def __init__(
        self,
        bot: Bot,
        token: str,
        allowed_users: frozenset[int] = frozenset(),
        allowed_guilds: frozenset[int] = frozenset(),
    ):
        self.bot = bot
        self.token = token
        # 有設定任一份名單時，只有名單內的使用者、或名單內伺服器裡的人能用；兩份都空表示不限制
        self.allowed_users = allowed_users
        self.allowed_guilds = allowed_guilds
        self._webhooks: dict[int, discord.Webhook] = {}
        self.session = ChannelSession(bot, self)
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
            if not self.allowed_users and not self.allowed_guilds:
                log.warning(
                    "Discord 未設定 DISCORD_ALLOWED_USERS / DISCORD_ALLOWED_GUILDS：任何能私訊或邀請這個 bot 的人都能使用"
                )
            for guild in client.guilds:
                await self._sync(guild)

        @client.event
        async def on_guild_join(guild: discord.Guild):
            await self._sync(guild)

        @client.event
        async def on_message(message: discord.Message):
            if message.author.bot or message.webhook_id:
                return
            if voice := next((a for a in message.attachments if a.is_voice_message()), None):
                await self.hear(message.channel, voice, message.author, message)
                return
            if not message.content.strip():
                return
            text = message.content.strip()
            command, _, name = text.partition(" ")
            if command.lower() in ("/avatar", "/portrait"):
                await self.picture(command[1:].lower(), message.channel, name.strip(), message.attachments, message.author)
                return
            await self.handle(message.channel, text, message.author, message)

        @client.event
        async def on_message_delete(message: discord.Message):
            await self.session.said_deleted(message.channel, message)

        tree.add_command(self._slash_picture("avatar", "替目前故事的角色換頭像"))
        tree.add_command(self._slash_picture("portrait", "替目前故事的角色換立繪，/image 與 /video 會照著畫"))

        # 斜線指令：對應到同名的文字指令
        for command in menu("discord"):
            tree.add_command(self._slash(command))

    def _slash_picture(self, command: str, desc: str) -> app_commands.Command:
        @app_commands.rename(name="角色", image="圖片")
        async def run(interaction: discord.Interaction, name: str, image: discord.Attachment):
            await interaction.response.defer(ephemeral=True, thinking=True)
            await self.picture(command, interaction.channel, name, [image], interaction.user)
            await interaction.delete_original_response()

        return app_commands.Command(name=command, description=desc, callback=run)

    def _slash(self, command: Command) -> app_commands.Command:
        async def run(interaction: discord.Interaction, value: str = ""):
            await interaction.response.defer(ephemeral=True, thinking=True)
            await self.handle(interaction.channel, f"/{command.name} {value}".strip(), interaction.user)
            await interaction.delete_original_response()

        if command.arg:
            if command.arg_optional:
                async def callback(interaction: discord.Interaction, value: str = ""):
                    await run(interaction, value)
            else:
                async def callback(interaction: discord.Interaction, value: str):
                    await run(interaction, value)

            callback = app_commands.rename(value=command.arg)(callback)
        else:
            async def callback(interaction: discord.Interaction):
                await run(interaction)

        return app_commands.Command(name=command.name, description=command.menu, callback=callback)

    async def _sync(self, guild: discord.Guild) -> None:
        # 以伺服器為單位同步，指令立即生效（全域同步要等最多一小時）
        try:
            self.tree.copy_global_to(guild=guild)
            await self.tree.sync(guild=guild)
        except discord.HTTPException:
            log.exception("sync commands to %s failed", guild.name)

    async def handle(self, channel, text: str, user: discord.abc.User, said: discord.Message | None = None) -> None:
        await self.session.handle(channel, text, player(user), said)

    async def hear(self, channel, voice: discord.Attachment, user: discord.abc.User, said: discord.Message | None = None) -> None:
        async def record() -> tuple[bytes, str]:
            # 長度是傳送的那一端自己填的，大小才可靠
            check_voice(voice.duration, voice.size)
            try:
                data = await voice.read()
            except discord.HTTPException as e:
                log.warning("discord voice download failed: %s", e)
                raise Unheard("語音下載失敗，請再傳一次") from None
            return data, audio_format(voice.content_type)

        await self.session.hear(channel, record, player(user), said)

    # --- Platform：給 ChannelSession 用 ---

    def chat_id(self, channel) -> str:
        return chat_id(channel)

    def is_private(self, channel) -> bool:
        # 私訊沒有伺服器
        return getattr(channel, "guild", None) is None

    def permitted(self, channel, player: Player) -> bool:
        # 有設定任一份名單時，只有名單內的使用者、或名單內伺服器裡的人能用；兩份都空表示不限制
        if not self.allowed_users and not self.allowed_guilds:
            return True
        guild = getattr(channel, "guild", None)
        return int(player.id) in self.allowed_users or (guild is not None and guild.id in self.allowed_guilds)

    def typing(self, channel):
        return channel.typing()

    async def delete(self, channel, messages: list) -> None:
        """收回訊息。bot 與 webhook 自己發的不需要額外權限；玩家的要有 Manage Messages，私訊裡則一律刪不掉。"""
        for message in messages:
            try:
                await message.delete()
            except discord.HTTPException as e:
                log.warning("discord retract failed: %s", e)

    async def picture(
        self, command: str, channel, name: str, attachments: list[discord.Attachment], user: discord.abc.User
    ) -> None:
        """/avatar 與 /portrait：把附圖設成角色的頭像或立繪。"""
        change = {"avatar": self.bot.set_avatar, "portrait": self.bot.set_portrait}[command]
        if not await self.session.admit(channel, player(user)):
            return
        images = [a for a in attachments if (a.content_type or "").startswith("image/")]
        if not name or not images:
            await channel.send(f"用法：傳一張圖片，並在訊息裡打「/{command} 角色名」（或用斜線指令 /{command}）")
            return
        if images[0].size > 8 * 1024 * 1024:
            await channel.send("圖片太大，請小於 8MB")
            return
        result = await self.session.in_turn(channel, images[0].read, lambda data: change(chat_id(channel), name, data))
        await channel.send(result)

    async def send(self, channel, beats: list[Beat], sent: list | None = None) -> None:
        """送出段落；有給 sent 時，每送出一則就把訊息記進去（之後可以 delete）。"""
        if not beats:
            return
        sent = [] if sent is None else sent
        icons = self.bot.icons(chat_id(channel))
        for beat in beats:
            webhook = await self._webhook(channel) if beat.speaker else None
            if webhook is None:
                # 私訊沒有 webhook：用粗體名字標示說話者
                head = f"**{beat.speaker[:MAX_NAME]}**\n" if beat.speaker else ""
                for text in split_text(beat.text, head):
                    sent.append(await channel.send(text))
                continue
            kwargs = {"thread": channel} if isinstance(channel, discord.Thread) else {}
            for text in split_text(beat.text):
                sent.append(
                    await webhook.send(
                        text,
                        username=beat.speaker[:MAX_NAME],
                        avatar_url=icons.get(beat.speaker),
                        allowed_mentions=discord.AllowedMentions.none(),
                        wait=True,
                        **kwargs,
                    )
                )

    async def send_media(self, channel, media: Media, sent: list) -> None:
        sent.append(await channel.send(file=discord.File(io.BytesIO(media.data), media.filename)))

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
