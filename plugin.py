"""在当前 QQ 会话发送自定义说话人的合并转发。"""

import asyncio
import base64
import hashlib
import logging
import re
import unicodedata

from maibot_sdk import Command, Field, HookHandler, MaiBotPlugin, PluginConfigBase, Tool
from maibot_sdk.types import HookOrder
from pydantic import field_validator

from .pictures import (
    MAX_MEDIA_PAYLOAD, PICTURE_TYPES, IncomingPictures, fill_command_pictures,
    fill_tool_pictures, pictures_in,
)
from .group_interactions import GroupInteractions
from .qq_backend import ConnectionSettings, connection, forward_messages, post_action, qq_api, use_current_connection, verified_stream

COMMAND = re.compile(r"^\s*/(?:模拟转发|假消息)(?=\s|$)\s*(?P<body>[\s\S]*)$")
SPEAKER = re.compile(
    r"@?(?P<qq>[1-9][0-9]{4,11})(?:\[(?P<name>[^\]\r\n]+)\])?"
    r"(?:[ \t]*[:：][ \t]*|[ \t]+|(?=\x00))(?P<line>.+)"
)
QQ = re.compile(r"[1-9][0-9]{4,11}")
NAMED_LINE = re.compile(r"(?P<speaker>[^：:\n]+?)\s*[:：]\s*(?P<line>.+)")
HELP = (
    "用法：/模拟转发 QQ号[显示昵称] 台词\n"
    "示例：/模拟转发 12345678[小林] 到了吗？ | 23456789[阿夏] 刚到。\n"
    "群里可以直接 @成员，也可以写「群名片：台词」「对方：台词」或「麦麦：台词」。每条台词单独一行，"
    "或用「空格 | 空格」隔开。可在台词位置附图，或先发图片，再写「对方：[上图1]」。"
)
LOG = logging.getLogger(__name__)


def command_input(message: dict, text: str) -> tuple[str, dict[str, str]]:
    """从原始 QQ 消息里取出 @ 的号码；昵称可能重名或包含分隔符。"""
    names = {}
    pieces = []
    image_index = 0
    for segment in message.get("raw_message") or []:
        kind = segment.get("type")
        data = segment.get("data")
        if kind == "text":
            if "\x00" in (data or ""):
                raise ValueError("命令文字含无效控制字符。")
            pieces.append(data or "")
        elif kind in PICTURE_TYPES:
            pieces.append(f"\x00{image_index}\x00")
            image_index += 1
        elif kind == "at":
            qq = str(data.get("target_user_id") or "")
            name = data.get("target_user_cardname") or data.get("target_user_nickname")
            if name:
                names[qq] = name
            pieces.append(f" @{qq} ")
        elif kind != "reply":
            raise ValueError("台词支持文字、图片和图片型表情包。请移除其他附件后再发。")
    source = "".join(pieces) if pieces else text
    match = COMMAND.fullmatch(source)
    if not match:
        raise ValueError(HELP)
    return match["body"].strip(), names


def parse_dialogue(body: str) -> list[tuple[str, str, str]]:
    rows = []
    for row in re.split(r"\r\n?|\n|[ \t]+\|[ \t]+", body):
        row = row.strip()
        if not row:
            continue
        # 部分 QQ 客户端会在附图前插入换行，把单独占行的原生图片留给上一位说话人。
        if rows and re.fullmatch(r"(?:\x00\d+\x00[ \t]*)+", row):
            rows[-1] += row
        else:
            rows.append(row)
    lines = []
    for row in rows:
        match = SPEAKER.fullmatch(row)
        if match and match["line"].strip():
            if "\x00" in (match["name"] or ""):
                raise ValueError("请把图片放在台词里，显示昵称只能填写文字。")
            lines.append((match["qq"], (match["name"] or "").strip(), match["line"].strip()))
            continue
        match = NAMED_LINE.fullmatch(row)
        if not match or not match["line"].strip():
            raise ValueError(f"第 {len(lines) + 1} 条格式有误。请写「群名片：台词」或「QQ号[昵称] 台词」。")
        if "\x00" in match["speaker"]:
            raise ValueError("请把图片放在说话人后面的台词里。")
        lines.append((match["speaker"].strip(), "", match["line"].strip()))
    if not lines:
        raise ValueError(HELP)
    return lines


def normalized_name(value: str) -> str:
    return unicodedata.normalize("NFKC", value).strip().casefold()


def member_for_name(speaker: str, members: list) -> tuple[str, str]:
    """只采用能唯一确定账号的群名片或昵称。"""
    target = normalized_name(speaker.removeprefix("@"))
    matches = {}
    for member in members:
        if not isinstance(member, dict):
            continue
        qq = str(member.get("user_id") or "")
        names = [value for key in ("card", "nickname") if isinstance(value := member.get(key), str) and value.strip()]
        if QQ.fullmatch(qq) and target in map(normalized_name, names):
            matches[qq] = names[0]
    if len(matches) > 1:
        raise ValueError(f"「{speaker}」对应多个 QQ 账号，请用原生 @、QQ 号或唯一的群名片。")
    if not matches:
        raise ValueError(f"找不到「{speaker}」，请核对群名片、使用 QQ 号，或用「对方」和对方的当前原话。")
    return next(iter(matches.items()))


def speaker_from_quote(messages: list, quote: str) -> tuple[str, str]:
    """在当前会话按真实消息定位接梗对象。不得把自编台词用作查询条件。"""
    quote = quote.strip()
    matches = {}
    for msg in messages:
        if msg.get("is_command") or msg.get("is_notify"):
            continue
        sender = (msg.get("message_info") or {}).get("user_info") or {}
        qq = str(sender.get("user_id") or "")
        if not QQ.fullmatch(qq) or qq == str(msg.get("account_id")):
            continue
        text = str(msg.get("processed_plain_text") or "").strip()
        parts = msg.get("raw_message") or []
        literal = "".join(str(p.get("data") or "") for p in parts if p.get("type") == "text").strip()
        if quote and quote in (text, literal):
            matches[qq] = sender.get("user_cardname") or sender.get("user_nickname") or ""
    if len(matches) != 1:
        raise ValueError("无法从这句原话唯一确定说话人。请改用对方在群里的准确昵称或群名片。")
    return next(iter(matches.items()))


class PluginSettings(PluginConfigBase):
    enabled: bool = Field(default=True, description="启用麦麦小剧场")
    config_version: str = Field(default="1.5.0", description="配置格式版本")


class ForwardPermissionError(ValueError):
    """当前权限不允许发送这张卡片。"""


def qq_list(value):
    if not isinstance(value, list):
        raise ValueError("请以列表填写 QQ 号")
    ids = [str(item).strip() for item in value]
    if any(not QQ.fullmatch(qq) for qq in ids):
        raise ValueError("每一项都要填写完整的 QQ 号")
    return list(dict.fromkeys(ids))


class RepeaterSettings(PluginConfigBase):
    __ui_label__ = "复读机"
    admin_qq: list[str] = Field(default_factory=list, description="只有这些 QQ 账号可以在群里开启或关闭复读，留空时无人可开启。",
                                json_schema_extra={"label": "复读机管理员 QQ"})
    avatar_shared_dir: str = Field(default="", description="通常留空。旧版 SnowLuma 需走文件方式时，填写由双方共享、麦麦可写的目录。",
                                   json_schema_extra={"label": "头像共享目录（麦麦侧）"})
    avatar_peer_dir: str = Field(default="", description="两端挂载路径不同时，填写同一目录在 SnowLuma 侧的路径。",
                                 json_schema_extra={"label": "头像共享目录（SnowLuma 侧）"})

    @field_validator("admin_qq", mode="before")
    @classmethod
    def validate_admins(cls, value):
        return qq_list(value)


class AccessSettings(PluginConfigBase):
    __ui_label__ = "转发权限"

    whitelist_enabled: bool = Field(default=False, description="开启后只有白名单用户能发起转发。空白名单会禁止所有人。",
                                    json_schema_extra={"label": "启用发起人白名单"})
    whitelist: list[str] = Field(default_factory=list, description="允许发起转发的 QQ 号。仅在启用白名单后生效。",
                                 json_schema_extra={"label": "发起人白名单"})
    blacklist: list[str] = Field(default_factory=list, description="禁止发起转发的 QQ 号。优先于白名单。",
                                 json_schema_extra={"label": "发起人黑名单"})
    protected_users: list[str] = Field(default_factory=list, description="禁止出现在卡片说话人位置的 QQ 号，对所有发起人生效。",
                                       json_schema_extra={"label": "禁止冒用的 QQ 号"})
    protected_names: list[str] = Field(default_factory=list, description="禁止显示为说话人的名称，也检查其他号码手填的同名昵称。",
                                       json_schema_extra={"label": "禁止冒用的显示名"})

    @field_validator("whitelist", "blacklist", "protected_users", mode="before")
    @classmethod
    def validate_qq_list(cls, value):
        return qq_list(value)

    @property
    def restricts_callers(self) -> bool:
        return self.whitelist_enabled or bool(self.blacklist)

    def permits(self, qq: str) -> bool:
        if not self.restricts_callers:
            return True
        return bool(QQ.fullmatch(qq)) and qq not in self.blacklist and (
            not self.whitelist_enabled or qq in self.whitelist
        )

    def check_nodes(self, nodes: list[dict]) -> None:
        blocked_names = {normalized_name(n) for n in self.protected_names if n.strip()}
        for index, node in enumerate(nodes, 1):
            if node["user_id"] in self.protected_users or normalized_name(node["nickname"]) in blocked_names:
                raise ForwardPermissionError(f"第 {index} 条使用了受保护的说话人，整张卡片已拦截。")


class Settings(PluginConfigBase):
    plugin: PluginSettings = Field(default_factory=PluginSettings)
    access: AccessSettings = Field(default_factory=AccessSettings)
    repeater: RepeaterSettings = Field(default_factory=RepeaterSettings)
    connection: ConnectionSettings = Field(default_factory=ConnectionSettings)


class DialogueForwardPlugin(MaiBotPlugin):
    config_model = Settings

    def __init__(self):
        super().__init__()
        self.incoming_pictures = IncomingPictures()
        self.group_interactions = GroupInteractions(self)

    async def on_load(self) -> None:
        self.group_interactions.boot()

    async def on_unload(self) -> None:
        self.incoming_pictures.clear()
        await self.group_interactions.close()

    async def on_config_update(self, scope: str, config_data: dict, version: str) -> None:
        self.group_interactions.settings_changed()

    @HookHandler("chat.receive.before_process", name="qq_group_interactions", order=HookOrder.EARLY,
                 description="在模型收到消息前处理复读机和原生表情回应")
    async def process_group_input(self, message=None, **kwargs):
        if self.group_interactions.intercept(message):
            return {"action": "abort"}

    @Tool(
        "react_to_qq_message", platforms=["qq"], visibility="visible",
        description="在当前 QQ 群中给具体一条消息贴原生表情回应，如点赞、笑哭或捂脸。目标可以是文字或图片消息。",
        parameters={
            "type": "object", "additionalProperties": False, "required": ["message_id", "emoji"],
            "properties": {
                "message_id": {"type": "string", "description": "当前上下文中目标群消息的编号。"},
                "emoji": {"type": "string", "description": "QQ 表情 ID 或名称，如 赞、吃瓜、捂脸、笑哭、爱心。"},
                "remove": {"type": "boolean", "description": "传 true 取消麦麦自己贴的该表情。默认为 false。"},
            },
        },
    )
    @use_current_connection
    async def react_to_message(self, message_id="", emoji="", remove=False, platform="", stream_id="", group_id="", **kwargs):
        if platform != "qq" or not stream_id or not group_id or type(remove) is not bool:
            return {"success": False, "error": "需要有效的 QQ 群会话和表情操作。"}
        session = self.group_interactions.session
        if session and session.stream == stream_id:
            return {"success": False, "error": "本群复读中。", "stop_after_execution": True}
        mid = str(message_id).strip()
        try:
            if connection(self).mode != "auto":
                stream = await verified_stream(self, stream_id)
                if str(stream.get("group_id") or "") != str(group_id):
                    raise ValueError("目标群与当前会话不符。")
            if re.fullmatch(r"m[a-z2-7]{6}", mid):
                recent = await self.ctx.message.get_recent(stream_id, limit=80)
                ids = set()
                for msg in recent if isinstance(recent, list) else ():
                    if msg.get("session_id") == stream_id and msg.get("platform") == "qq":
                        original = str(msg.get("message_id") or "")
                        alias = base64.b32encode(hashlib.sha1(original.encode()).digest()).decode().lower()[:6]
                        if len(original) > 12 and "m" + alias == mid:
                            ids.add(original)
                if len(ids) != 1:
                    raise ValueError("该消息编号在本群上下文中无法唯一定位。")
                mid = ids.pop()
            await self.group_interactions.react(str(group_id), mid, emoji, not remove)
        except Exception as exc:
            return {"success": False, "error": f"表情回应未成功：{exc}"}
        return {"success": True, "content": "已取消表情回应。" if remove else "已贴到目标消息下方。"}

    @HookHandler("chat.command.before_execute", name="dialogue_forward_pictures",
                 description="为当前模拟转发命令暂存原生图片")
    async def capture_pictures(self, plugin_id="", command_name="", message=None, **kwargs):
        if plugin_id != "local.qq-dialogue-forward" or command_name != "dialogue_forward":
            return
        if isinstance(message, dict) and message.get("platform") == "qq":
            user = (message.get("message_info") or {}).get("user_info") or {}
            if self.config.access.permits(str(user.get("user_id") or "")):
                self.incoming_pictures.remember(message)

    async def lookup_name(self, qq: str, group_id: str) -> str:
        # 昵称查询是可选的。对端超时仍可用号码发送。
        try:
            async with asyncio.timeout(3):
                if group_id:
                    result = await qq_api(
                        self, "group.get_group_member_info",
                        group_id=group_id, user_id=qq, no_cache=False,
                    )
                    if isinstance(result, dict) and (name := result.get("card") or result.get("nickname")):
                        return str(name)
                result = await qq_api(self, "account.get_stranger_info", user_id=qq)
                if isinstance(result, dict) and result.get("nickname"):
                    return str(result["nickname"])
        except Exception:
            LOG.debug("未能取得 QQ 昵称，使用号码显示", exc_info=True)
        return qq

    async def make_nodes(
        self, lines: list, names: dict, group_id: str, peer_id: str,
        bot_id: str = "",
    ) -> list[dict]:
        resolved = {}
        members = None
        for speaker, _, _ in lines:
            if speaker in resolved:
                continue
            name = ""
            if QQ.fullmatch(speaker):
                qq = speaker
            elif speaker == "对方":
                qq = peer_id
                if not QQ.fullmatch(qq):
                    raise ValueError("群聊里请提供对方刚说的原话 anchor_text，或直接填写对方的群名片。")
            elif speaker == "麦麦":
                qq = bot_id
                if not QQ.fullmatch(qq):
                    login = await qq_api(self, "system.get_login_info")
                    if isinstance(login, dict):
                        qq, name = str(login.get("user_id") or ""), login.get("nickname") or ""
                if not QQ.fullmatch(qq):
                    raise ValueError("未能识别麦麦登录的 QQ 号，请检查 SnowLuma 连接。")
            elif group_id:
                if members is None:
                    members = await qq_api(self, "group.get_group_member_list", group_id=group_id)
                    if not isinstance(members, list):
                        raise ValueError("读取当前群的成员列表失败，请改用原生 @ 或 QQ 号。")
                qq, name = member_for_name(speaker, members)
            elif peer_id:
                name = names.get(peer_id) or await self.lookup_name(peer_id, "")
                if normalized_name(speaker.removeprefix("@")) != normalized_name(name):
                    raise ValueError("该昵称与当前私聊对象不匹配。请用「对方」「麦麦」或 QQ 号。")
                qq = peer_id
            else:
                raise ValueError("私聊请用「对方」「麦麦」或 QQ 号指定说话人。")
            resolved[speaker] = qq
            if name:
                names.setdefault(qq, name)

        missing = list(dict.fromkeys(resolved[s] for s, name, _ in lines if not name and resolved[s] not in names))
        names.update(zip(missing, await asyncio.gather(*(self.lookup_name(qq, group_id) for qq in missing))))
        return [
            {"user_id": resolved[s], "nickname": name or names[resolved[s]], "segments": [{"type": "text", "data": line}]}
            for s, name, line in lines
        ]

    async def check_tool_caller(self, access: AccessSettings, stream_id: str, group_id: str, user_id: str) -> None:
        if not access.restricts_callers:
            return
        if access.whitelist_enabled and not access.whitelist:
            raise ForwardPermissionError("当前白名单为空，已禁止发起转发。")
        # 只使用宿主记录的真实会话。模型选择的台词、引用和说话人不能用于授权。
        streams = await self.ctx.chat.get_all_streams(platform="qq")
        if not isinstance(streams, list):
            raise ForwardPermissionError("无法读取当前 QQ 会话，已拦截自动转发。")
        stream = next((
            s for s in streams
            if isinstance(s, dict) and s.get("stream_id") == stream_id and s.get("platform") == "qq"
        ), None)
        if not stream or str(stream.get("group_id") or "") != group_id:
            raise ForwardPermissionError("无法核实当前会话的发起人，已拦截自动转发。")
        if not group_id:
            peer = str(stream.get("user_id") or "")
            if peer != user_id or not access.permits(peer):
                raise ForwardPermissionError("当前用户没有发起转发的权限。")
            return

        # 1.3.14 的群工具调用没有可靠的个人发起人。所有群成员均有权使用时，
        # 无需认定某一位成员为发起人；混合权限的群改走有真实发送者的命令入口。
        roster = await qq_api(self, "group.get_group_member_list", group_id=group_id, no_cache=True)
        if not isinstance(roster, list) or not roster:
            raise ForwardPermissionError("无法核实群成员权限。请由有权限的群友发送 /模拟转发 命令。")
        bot_id = str(stream.get("account_id") or "")
        for member in roster:
            qq = str(member.get("user_id") or "") if isinstance(member, dict) else ""
            if not QQ.fullmatch(qq) or (qq != bot_id and not access.permits(qq)):
                raise ForwardPermissionError("当前群无法确认是哪位有权限的成员触发了自动转发。请使用 /模拟转发 命令。")

    async def send_card(self, nodes: list, stream_id: str, access: AccessSettings) -> bool:
        if access != self.config.access:
            raise ForwardPermissionError("处理期间权限设置已更新，请重新发起。")
        access.check_nodes(nodes)
        payload_size = sum(
            len(part.get("binary_data_base64", "")) + len(part.get("data", "").encode("utf-8"))
            for node in nodes for part in node["segments"]
        )
        if payload_size > MAX_MEDIA_PAYLOAD:
            raise ValueError("这张卡片超过麦麦插件传输大小限制，请缩小图片或分成多张卡片。")
        settings = connection(self)
        if settings != self.config.connection:
            raise ForwardPermissionError("QQ 接口设置已更新，请重新发起。")
        if settings.mode == "onebot_http":
            stream = await verified_stream(self, stream_id)
            group = stream.get("group_id")
            target = str(group or stream.get("user_id") or "")
            if not QQ.fullmatch(target):
                raise ValueError("无法确定当前 QQ 会话的目标号码。")
            if settings != self.config.connection or access != self.config.access:
                raise ForwardPermissionError("接口或权限设置已更新，请重新发起。")
            action = "send_group_forward_msg" if group else "send_private_forward_msg"
            params = {"group_id" if group else "user_id": int(target), "messages": forward_messages(nodes)}
            try:
                result = await asyncio.to_thread(post_action, settings, action, params)
                data = result.get("data")
                if not isinstance(data, dict) or not data.get("message_id"):
                    raise RuntimeError("OneBot 已受理请求，但没有返回消息 ID")
                return True
            except RuntimeError as exc:
                raise ValueError(str(exc) + "。请先查看聊天记录，再决定是否重发。") from exc
        try:
            return bool(await self.ctx.send.forward(nodes, stream_id))
        except Exception:
            LOG.exception("发送 QQ 合并转发时出现异常")
            return False

    @Tool(
        "send_playful_forward",
        description=(
            "用一张虚构的 QQ 聊天记录接梗，直接向当前会话发送原生合并转发。"
            "例如对方说「我喜欢你」，你可以先回「你之前说过你不喜欢我」；等对方反问「怎么可能」，"
            "再调用这个工具发一张里头写着「我才不喜欢你呢」的卡片。类似的玩笑也可以自由发挥。"
            "用对方当下真实说过的话定位账号，自编的台词写在 lines 里。"
        ),
        platforms=["qq"], visibility="visible",
        parameters={
            "type": "object", "additionalProperties": False, "required": ["lines"],
            "properties": {
                "lines": {
                    "type": "array", "minItems": 1,
                    "description": "卡片中按顺序显示的台词，一条也可以。",
                    "items": {
                        "type": "object", "additionalProperties": False, "required": ["speaker"],
                        "properties": {
                            "speaker": {"type": "string", "description": "填 对方、麦麦、准确的群名片或昵称；无需编造 QQ 号。"},
                            "text": {"type": "string", "description": "台词；只发图片时可省略。"},
                            "images": {
                                "type": "array", "description": "接在台词后面的当前聊天上下文图片，按数组顺序发送。",
                                "items": {
                                    "type": "object", "additionalProperties": False, "required": ["source_id"],
                                    "properties": {
                                        "source_id": {"type": "string", "description": "上下文里带图片的消息编号，或工具返回的媒体索引。"},
                                        "index": {"type": "integer", "minimum": 0, "description": "消息内的图片序号，第一张为 0。"},
                                    },
                                },
                            },
                        },
                    },
                },
                "anchor_text": {"type": "string", "description": "群里用「对方」时，复制对方最近一条真实消息的完整正文，例如 怎么可能。私聊可省略。"},
            },
        },
    )
    @use_current_connection
    async def playful_forward(self, lines=None, anchor_text="", stream_id="", platform="", group_id="", user_id="", **kwargs):
        if platform != "qq" or not stream_id:
            return {"success": False, "error": "需要当前 QQ 会话。"}
        try:
            access = self.config.access
            await self.check_tool_caller(access, stream_id, str(group_id or ""), str(user_id or ""))
            if not isinstance(lines, list) or not lines or not isinstance(anchor_text, str):
                raise ValueError("请提供非空的 lines 数组和文本形式的 anchor_text。")
            rows = []
            image_sources = []
            for item in lines:
                if not isinstance(item, dict) or not isinstance(item.get("speaker"), str) or not item["speaker"].strip():
                    raise ValueError("每条消息都需要指定 speaker。")
                line = item.get("text", "")
                images = item.get("images", [])
                if not isinstance(line, str) or not isinstance(images, list) or not (line.strip() or images):
                    raise ValueError("每条消息至少需要一段文字或一张图片。")
                refs = []
                for image in images:
                    if not isinstance(image, dict) or not isinstance(image.get("source_id"), str) or not image["source_id"].strip():
                        raise ValueError("图片缺少当前会话的 source_id。")
                    index = image.get("index", 0)
                    if type(index) is not int or index < 0:
                        raise ValueError("图片 index 必须是从 0 开始的整数。")
                    refs.append((image["source_id"].strip(), index))
                rows.append((item["speaker"].strip(), "", line.strip()))
                image_sources.append(refs)
            # 群会话的 user_id 不保证就是模型此刻回复的人。身份以当前会话的消息为准。
            speakers = {speaker for speaker, _, _ in rows}
            peer = "" if group_id else str(user_id or "")
            names = {}
            bot_id = ""
            if "麦麦" in speakers or "对方" in speakers or not group_id:
                try:
                    history = await self.ctx.message.get_recent(stream_id, limit=40)
                except Exception:
                    LOG.debug("当前会话历史不可用，改用 QQ 身份查询", exc_info=True)
                    history = []
                history = [
                    msg for msg in (history if isinstance(history, list) else [])
                    if isinstance(msg, dict) and msg.get("platform") == "qq" and msg.get("session_id") == stream_id
                ]
                account_ids = {str(msg.get("account_id")) for msg in history if QQ.fullmatch(str(msg.get("account_id")))}
                if len(account_ids) == 1:
                    bot_id = account_ids.pop()
                if group_id and "对方" in speakers:
                    if not anchor_text.strip():
                        raise ValueError("群里使用「对方」时请复制对方刚说的完整原话到 anchor_text，或填写唯一的群名片。")
                    peer, name = speaker_from_quote(history, anchor_text)
                    if name:
                        names[peer] = name
                for msg in reversed(history):
                    sender = (msg.get("message_info") or {}).get("user_info") or {}
                    qq = str(sender.get("user_id") or "")
                    name = sender.get("user_cardname") or sender.get("user_nickname")
                    if qq in (peer, bot_id) and name:
                        names.setdefault(qq, name)
            nodes = await self.make_nodes(rows, names, group_id, peer, bot_id)
            access.check_nodes(nodes)
            await fill_tool_pictures(self.ctx, nodes, image_sources, stream_id)
            sent = await self.send_card(nodes, stream_id, access)
        except ForwardPermissionError as exc:
            return {"success": False, "error": str(exc), "stop_after_execution": True}
        except ValueError as exc:
            return {"success": False, "error": str(exc)}
        except Exception:
            LOG.exception("读取转发消息的身份或素材失败")
            return {"success": False, "error": "读取当前会话的 QQ 资料或图片失败。"}
        if not sent:
            return {"success": False, "error": "没有成功回执，先查看会话，避免重复发送。", "stop_after_execution": True}
        return {"success": True, "content": "玩笑卡片已发送到当前 QQ 会话。", "stop_after_execution": True}

    @Command("dialogue_forward", description="按指定说话人发送 QQ 合并转发", pattern=COMMAND.pattern)
    @use_current_connection
    async def forward_dialogue(
        self, stream_id: str = "", platform: str = "", group_id: str = "",
        message: dict | None = None, text: str = "", user_id: str = "", **kwargs,
    ):
        if platform != "qq" or not stream_id:
            return False, "此命令需要 QQ 聊天会话", False
        try:
            access = self.config.access
            message = message or {}
            captured = self.incoming_pictures.take(self.incoming_pictures.key(message))
            sender = (message.get("message_info") or {}).get("user_info") or {}
            peer_id = str(sender.get("user_id") or user_id or "")
            if not access.permits(peer_id):
                raise ForwardPermissionError("你没有发起转发的权限。")
            body, names = command_input(message, text)
            if body in ("", "帮助", "help"):
                await self.ctx.send.text(HELP, stream_id)
                return True, None, True
            lines = parse_dialogue(body)
            peer_name = sender.get("user_cardname") or sender.get("user_nickname")
            if peer_id and peer_name:
                names.setdefault(peer_id, peer_name)
            nodes = await self.make_nodes(lines, names, group_id, peer_id, str(message.get("account_id") or ""))
            access.check_nodes(nodes)
            attached = pictures_in(message)
            if captured and [(p["type"], p.get("hash")) for p in captured] == [(p["type"], p.get("hash")) for p in attached]:
                attached = captured
            await fill_command_pictures(self.ctx, nodes, attached, stream_id, peer_id, message.get("message_id"))
            sent = await self.send_card(nodes, stream_id, access)
        except ValueError as exc:
            await self.ctx.send.text(str(exc), stream_id)
            return False, str(exc), True
        except Exception:
            LOG.exception("读取转发消息的身份或素材失败")
            error = "读取 QQ 资料或图片失败，请检查麦麦和 SnowLuma 日志。"
            await self.ctx.send.text(error, stream_id)
            return False, error, True
        if sent:
            return True, None, True
        error = "未收到合并转发的成功回执。请先查看当前会话，再检查 QQ 适配器的连接和发送日志。"
        await self.ctx.send.text(error, stream_id)
        return False, error, True


def create_plugin() -> DialogueForwardPlugin:
    return DialogueForwardPlugin()
