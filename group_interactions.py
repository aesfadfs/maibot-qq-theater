"""QQ 原生消息回应，以及先备份账号资料再工作的群复读机。"""

import asyncio
import base64
import binascii
from collections import deque
from dataclasses import dataclass, field
import hashlib
import json
import logging
import os
from pathlib import Path
import re
import tempfile
from urllib.request import urlopen


LOG = logging.getLogger(__name__)
ADAPTER = "maibot-team.snowluma-adapter.adapter.napcat"
QQ_ID = re.compile(r"[1-9][0-9]{4,11}")
MESSAGE_ID = re.compile(r"-?[1-9][0-9]*")
FACES = {"赞": 76, "👍": 76, "笑哭": 182, "😂": 182, "微笑": 14, "😊": 14,
         "流泪": 5, "😭": 5, "爱心": 66, "❤": 66, "抱抱": 222, "吃瓜": 271,
         "捂脸": 264, "大笑": 193, "比心": 319, "呲牙": 13, "憨笑": 28}
CONTROL = re.compile(r"^/(复读机|贴表情|取消贴表情)(?:\s+([\s\S]*))?$")
REPEAT_HELP = "用法：/复读机 开启 @成员（或 QQ 号、全群）、/复读机 关闭、/复读机 状态"


def face_id(value):
    text = str(value).strip().strip("[]").replace("\ufe0f", "")
    if text in FACES:
        return FACES[text]
    if re.fullmatch(r"[1-9][0-9]{0,8}", text):
        return int(text)
    raise ValueError("请填写 QQ 表情 ID，或使用 赞、笑哭、捂脸、吃瓜、爱心 等名称。")


def control_input(message):
    """只从发送者自己写的文字取命令，引用段仅提供原消息 ID。"""
    parts, reply = [], ""
    for seg in message.get("raw_message") or []:
        kind, data = seg.get("type"), seg.get("data")
        if kind == "reply" and isinstance(data, dict):
            reply = str(data.get("target_message_id") or "")
        elif kind == "at" and isinstance(data, dict):
            if any(s.strip() for s in parts):
                parts.append(" @" + str(data.get("target_user_id") or "") + " ")
        elif kind == "text" and isinstance(data, str):
            parts.append(data)
        else:
            return None, "", ""
    match = CONTROL.fullmatch("".join(parts).strip())
    return (match[1], (match[2] or "").strip(), reply) if match else (None, "", "")


def avatar_bytes(qq):
    """从 QQ 的用户头像资源读取实际字节，避免恢复时指向已经改变的头像 URL。"""
    if not QQ_ID.fullmatch(qq):
        raise ValueError("无效的头像账号")
    with urlopen(f"https://q1.qlogo.cn/g?b=qq&nk={qq}&s=640", timeout=10) as response:
        data = response.read(5 * 1024 * 1024 + 1)
    jpeg = data.startswith(b"\xff\xd8\xff") and data.endswith(b"\xff\xd9")
    png = data.startswith(b"\x89PNG\r\n\x1a\n") and data[-8:-4] == b"IEND"
    gif = data[:6] in (b"GIF87a", b"GIF89a") and data.endswith(b";")
    webp = data[:4] == b"RIFF" and data[8:12] == b"WEBP" and int.from_bytes(data[4:8], "little") + 8 == len(data)
    if len(data) > 5 * 1024 * 1024 or not (jpeg or png or gif or webp):
        raise ValueError("QQ 返回的头像文件无效或过大")
    return data


def sync_directory(folder):
    if os.name == "posix":
        fd = os.open(folder, os.O_RDONLY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)


def save_snapshot(path, data):
    """首次写入并独占文件；恢复进度另存，整个会话期间都不重写唯一的原头像。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("x", encoding="utf-8") as out:
        json.dump(data, out, ensure_ascii=False)
        out.flush()
        os.fsync(out.fileno())
    sync_directory(path.parent)


def mark_pending(path, field_name):
    with path.with_suffix("." + field_name + ".pending").open("xb") as marker:
        marker.flush()
        os.fsync(marker.fileno())
    sync_directory(path.parent)


def load_snapshot(path):
    with path.open(encoding="utf-8") as source:
        data = json.load(source)
    valid = (isinstance(data, dict) and data.get("version") == 1
             and all(isinstance(data.get(k), str) and QQ_ID.fullmatch(data[k]) for k in ("bot", "group"))
             and isinstance(data.get("card"), str) and isinstance(data.get("stream"), str))
    if not valid:
        raise ValueError("备份格式不正确")
    binary = base64.b64decode(data["avatar"], validate=True)
    if not binary or hashlib.sha256(binary).hexdigest() != data.get("sha256"):
        raise ValueError("备份头像校验失败")
    data["remaining"] = [f for f in ("avatar", "card") if path.with_suffix("." + f + ".pending").exists()]
    return data


@dataclass
class Session:
    bot: str
    group: str
    stream: str
    target: str
    stopping: bool = False
    avatar_owner: str = ""
    current_card: str | None = None
    dirty: set[str] = field(default_factory=set)
    owns_backup: bool = False
    started_by: str = ""
    recovery_notice_sent: bool = False


class GroupInteractions:
    def __init__(self, plugin):
        self.plugin = plugin
        self.session = None
        self.jobs = deque()
        self.worker = None
        self.retry = None
        self.closing = False
        self.seen = {}
        self.damaged_backup = False

    @property
    def path(self):
        return self.plugin.ctx.paths.data_dir / "repeater-profile.json"

    async def api(self, name, **kwargs):
        return await self.plugin.ctx.api.call(f"{ADAPTER}.{name}", **kwargs)

    async def action(self, name, **kwargs):
        result = await self.api(name, **kwargs)
        if not isinstance(result, dict) or result.get("status") != "ok" or result.get("retcode", 0) != 0:
            detail = (result.get("error") or result.get("wording") or result.get("message")) if isinstance(result, dict) else None
            detail = re.sub(r"base64://\S+", "<图片>", str(detail or ""))[:200]
            raise RuntimeError(f"SnowLuma 未确认 {name} {detail}".rstrip())
        return result

    async def login(self, bot):
        result = await self.api("system.get_login_info")
        if not isinstance(result, dict) or str(result.get("user_id")) != bot:
            raise RuntimeError("SnowLuma 登录账号与本次操作不符")
        return result

    async def member(self, group, user):
        item = await self.api("group.get_group_member_info", group_id=group, user_id=user, no_cache=True)
        if not isinstance(item, dict) or str(item.get("user_id")) != user or str(item.get("group_id", group)) != group:
            raise ValueError("无法确认该 QQ 号在本群的成员资料。")
        return item

    async def react(self, group, msg_id, face, add=True):
        msg_id = str(msg_id).strip()
        if not group or not MESSAGE_ID.fullmatch(msg_id):
            raise ValueError("请在群内回复原消息，或提供本群的 QQ 消息 ID。")
        emoji = face_id(face)
        info = await self.api("message.get_msg", message_id=msg_id)
        if (not isinstance(info, dict) or str(info.get("group_id")) != group
                or str(info.get("message_id", msg_id)) != msg_id):
            raise ValueError("没有找到本群的这条消息。")
        await self.action("message.set_msg_emoji_like", message_id=int(msg_id), emoji_id=emoji, set=add)

    def enqueue(self, kind, *args):
        self.jobs.append((kind, args))
        if self.worker is None or self.worker.done():
            self.worker = asyncio.create_task(self.run())

    def boot(self):
        self.closing = False
        if not self.path.exists():
            self.damaged_backup = any(self.path.with_suffix("." + f + ".pending").exists() for f in ("avatar", "card"))
            if self.damaged_backup:
                LOG.error("复读机存在恢复标记，但原资料备份遗失：%s", self.path)
            return
        try:
            data = load_snapshot(self.path)
        except (OSError, ValueError, KeyError, TypeError, binascii.Error):
            self.damaged_backup = True
            LOG.exception("复读机的资料备份无法校验，已禁止新的资料修改：%s", self.path)
            return
        self.session = Session(data["bot"], data["group"], data["stream"], "", stopping=True, owns_backup=True)
        self.enqueue("restore", self.session)

    async def close(self):
        self.closing = True
        if self.retry:
            self.retry.cancel()
            self.retry = None
        self.jobs.clear()
        if self.session:
            self.session.stopping = True
            self.enqueue("restore", self.session)
        if self.worker:
            await self.worker

    def settings_changed(self):
        s = self.session
        if not s or s.stopping:
            return
        must_stop = s.started_by not in self.plugin.config.repeater.admin_qq
        try:
            self.plugin.config.access.check_nodes([{"user_id": s.target, "nickname": ""},
                                                  {"user_id": s.avatar_owner, "nickname": s.current_card or ""}])
        except ValueError:
            must_stop = True
        if must_stop:
            s.stopping = True
            self.enqueue("restore", s)

    def intercept(self, message):
        """同步决定是否中止，不让网络请求造成 Hook 超时后消息流向模型。"""
        if not isinstance(message, dict) or message.get("platform") != "qq":
            return False
        info = message.get("message_info") or {}
        group = str((info.get("group_info") or {}).get("group_id") or "")
        bot = str(message.get("account_id") or "")
        if not QQ_ID.fullmatch(group) or not QQ_ID.fullmatch(bot):
            return False
        sender = info.get("user_info") or {}
        user = str(sender.get("user_id") or "")
        s = self.session
        active = bool(s and (s.group, s.bot) == (group, bot))
        if self.closing:
            return active
        if user == bot or message.get("is_notify") or not QQ_ID.fullmatch(user):
            return active
        cmd, args, reply = control_input(message)
        if not active and cmd is None:
            return False
        stream = str(message.get("session_id") or "")
        mid = str(message.get("message_id") or "")
        if mid:
            key = bot, group, mid
            if key in self.seen:
                return True
            self.seen[key] = None
            if len(self.seen) > 2048:
                del self.seen[next(iter(self.seen))]
        if cmd == "复读机":
            if user not in self.plugin.config.repeater.admin_qq:
                self.enqueue("notice", bot, group, "只有后台「复读机管理员 QQ」中的用户可以操作。")
            elif args in ("关闭", "结束", "停止"):
                if active:
                    s.stopping = True
                    s.recovery_notice_sent = False
                    self.enqueue("restore", s)
                else:
                    self.enqueue("notice", bot, group, "本群没有开启复读机。")
            elif args == "状态":
                status = ("正在恢复原资料" if s.stopping else f"复读目标：{s.target}") if active else "未开启"
                if self.damaged_backup:
                    status = "备份校验失败，已锁定资料修改，请查看后台日志"
                self.enqueue("notice", bot, group, f"本群复读机：{status}。")
            else:
                start = re.fullmatch(r"开启\s+(全群|@?[1-9][0-9]{4,11})", args)
                if not start:
                    self.enqueue("notice", bot, group, REPEAT_HELP)
                elif s or self.damaged_backup or self.path.exists():
                    self.enqueue("notice", bot, group, "账号正在复读或有待恢复的资料备份，请先在原群关闭复读机。")
                else:
                    target = start[1].lstrip("@")
                    if target == bot or target in self.plugin.config.access.protected_users:
                        self.enqueue("notice", bot, group, "不能选择机器人自己或受保护的账号。")
                    else:
                        self.session = Session(bot, group, stream, target, started_by=user)
                        self.enqueue("start", self.session, user)
            return True
        if cmd in ("贴表情", "取消贴表情"):
            words = args.split()
            if not reply and len(words) == 2:
                reply = words.pop(0)
            if reply and len(words) == 1:
                self.enqueue("reaction", bot, group, stream, reply, words[0], cmd == "贴表情")
            else:
                self.enqueue("notice", bot, group, "请回复目标消息并发送 /贴表情 赞，或发送 /贴表情 消息ID 赞。")
            return True
        if active and not s.stopping and s.target in ("全群", user):
            if MESSAGE_ID.fullmatch(mid):
                name = sender.get("user_cardname") or sender.get("user_nickname") or ""
                self.enqueue("echo", s, user, name, mid)
            else:
                LOG.warning("复读消息缺少可用的 QQ 消息 ID，已跳过本条")
        return active

    async def notice(self, bot, group, text):
        try:
            # 首条群消息可能尚未在 Host 建立聊天流。状态反馈直接走已验证的 QQ 群。
            await self.login(bot)
            await self.action("message.send_msg", params={"message_type": "group", "group_id": int(group),
                              "message": [{"type": "text", "data": {"text": text}}]})
        except Exception:
            LOG.exception("复读机或表情回应的状态通知发送失败")

    async def run(self):
        while self.jobs:
            kind, args = self.jobs.popleft()
            try:
                if kind == "notice":
                    await self.notice(*args)
                elif kind == "reaction":
                    bot, group, stream, msg, face, add = args
                    await self.login(bot)
                    await self.react(group, msg, face, add)
                elif args[0] is self.session:
                    if kind == "restore":
                        await self.restore(args[0])
                    elif not args[0].stopping:
                        if kind == "start":
                            await self.start(*args)
                        else:
                            await self.echo(*args)
            except Exception as exc:
                LOG.exception("QQ 群互动操作失败：%s", kind)
                if kind == "reaction":
                    await self.notice(args[0], args[1], f"贴表情失败：{exc}")
                elif kind in ("start", "echo"):
                    s = args[0]
                    s.stopping = True
                    self.enqueue("restore", s)
                    await self.notice(s.bot, s.group, f"复读机已停止，正在检查原资料。原因：{exc}")
                elif kind == "restore":
                    s = args[0]
                    if self.retry is None and not self.closing:
                        self.retry = asyncio.get_running_loop().call_later(60, self.retry_restore, s)
                    if not s.recovery_notice_sent and not self.closing:
                        s.recovery_notice_sent = True
                        await self.notice(s.bot, s.group, "原资料尚未完全恢复，备份已保留；可用 /复读机 关闭 重试。")

    def retry_restore(self, s):
        self.retry = None
        if s is self.session and not self.closing:
            self.enqueue("restore", s)

    async def start(self, s, admin):
        if admin not in self.plugin.config.repeater.admin_qq:
            raise ValueError("管理权限已变更")
        login = await self.login(s.bot)
        own = await self.member(s.group, s.bot)
        if not isinstance(own.get("card"), str):
            raise ValueError("未读到机器人原群名片，无法可靠备份。")
        target_name = ""
        if s.target != "全群":
            member = await self.member(s.group, s.target)
            target_name = member.get("card") or member.get("nickname") or ""
            self.plugin.config.access.check_nodes([{"user_id": s.target, "nickname": target_name}])
            if not target_name:
                raise ValueError("没有读到目标群名片或昵称。")
        original = await asyncio.to_thread(avatar_bytes, s.bot)
        if s.stopping:
            return
        snapshot = {"version": 1, "group": s.group, "bot": s.bot, "stream": s.stream,
                    "card": own["card"], "nickname": login.get("nickname", ""),
                    "avatar": base64.b64encode(original).decode("ascii"),
                    "sha256": hashlib.sha256(original).hexdigest()}
        await asyncio.to_thread(save_snapshot, self.path, snapshot)
        s.owns_backup = True
        s.avatar_owner, s.current_card = s.bot, own["card"]
        if s.target != "全群" and not s.stopping:
            await self.apply_profile(s, s.target, target_name)
        if not s.stopping:
            await self.notice(s.bot, s.group, f"复读机已开启，目标：{s.target}。本群新消息暂停送给模型。")

    async def apply_profile(self, s, user, name):
        if s.avatar_owner != user:
            data = await asyncio.to_thread(avatar_bytes, user)
            if s.stopping:
                return
            self.plugin.config.access.check_nodes([{"user_id": user, "nickname": name}])
            await self.mark_dirty(s, "avatar")
            if s.stopping:
                return
            await self.set_avatar(base64.b64encode(data).decode("ascii"))
            s.avatar_owner = user
        if s.current_card != name and not s.stopping:
            self.plugin.config.access.check_nodes([{"user_id": user, "nickname": name}])
            await self.mark_dirty(s, "card")
            if s.stopping:
                return
            await self.set_card(s, name)
            s.current_card = name

    async def mark_dirty(self, s, field_name):
        if field_name not in s.dirty:
            data = await asyncio.to_thread(load_snapshot, self.path)
            if (data["bot"], data["group"]) != (s.bot, s.group):
                raise RuntimeError("原资料备份归属发生变化，已停止修改")
            if field_name not in data["remaining"]:
                await asyncio.to_thread(mark_pending, self.path, field_name)
            s.dirty.add(field_name)

    async def set_avatar(self, encoded):
        settings = self.plugin.config.repeater
        if not settings.avatar_shared_dir:
            try:
                await self.action("account.set_qq_avatar", params={"file": "base64://" + encoded})
                return
            except Exception as exc:
                if not any(v in str(exc).lower() for v in ("avatar file is empty", "unsupported file", "不支持的文件格式")):
                    raise
        folder = Path(settings.avatar_shared_dir) if settings.avatar_shared_dir else self.path.parent
        folder.mkdir(parents=True, exist_ok=True)
        data = base64.b64decode(encoded, validate=True)
        suffix = ".png" if data.startswith(b"\x89PNG") else ".gif" if data.startswith(b"GIF") else ".webp" if data.startswith(b"RIFF") else ".jpg"
        fd, filename = tempfile.mkstemp(prefix="qq-avatar-", suffix=suffix, dir=folder)
        file = Path(filename)
        try:
            with os.fdopen(fd, "wb") as handle:
                handle.write(data)
            peer_dir = settings.avatar_peer_dir.rstrip("/\\")
            peer_path = f"{peer_dir}/{file.name}" if peer_dir else str(file.resolve())
            await self.action("account.set_qq_avatar", params={"file": peer_path})
        finally:
            file.unlink(missing_ok=True)

    async def set_card(self, s, name):
        await self.action("group.set_group_card", params={"group_id": int(s.group), "user_id": int(s.bot), "card": name})

    async def echo(self, s, user, name, mid):
        access = self.plugin.config.access
        if user in access.protected_users:
            return
        if not name:
            member = await self.member(s.group, user)
            name = member.get("card") or member.get("nickname")
        if not name:
            raise ValueError("未读到发言人的群名片或昵称")
        try:
            access.check_nodes([{"user_id": user, "nickname": name}])
        except ValueError:
            return
        await self.login(s.bot)
        if s.stopping or access != self.plugin.config.access:
            return
        await self.apply_profile(s, user, name)
        if not s.stopping and access == self.plugin.config.access:
            try:
                await self.action("message.forward_group_single_msg", params={"group_id": int(s.group), "message_id": int(mid)})
            except Exception:
                LOG.exception("SnowLuma 未确认复读消息 %s，不自动重发", mid)
                await self.notice(s.bot, s.group, "这条消息的复读未获确认，后续消息继续复读。")

    async def restore(self, s):
        if s.owns_backup:
            data = await asyncio.to_thread(load_snapshot, self.path)
            if (data["bot"], data["group"]) != (s.bot, s.group):
                raise ValueError("恢复备份的账号或群不一致")
            if data["remaining"]:
                await self.login(s.bot)
            errors = []
            for field in list(data["remaining"]):
                try:
                    if field == "avatar":
                        await self.set_avatar(data["avatar"])
                    else:
                        await self.set_card(s, data["card"])
                except Exception as exc:
                    errors.append(str(exc))
                    continue
                self.path.with_suffix("." + field + ".pending").unlink()
                sync_directory(self.path.parent)
            if errors:
                raise RuntimeError("；".join(errors))
            self.path.unlink()
            sync_directory(self.path.parent)
        if self.retry:
            self.retry.cancel()
            self.retry = None
        self.session = None
        if not self.closing:
            await self.notice(s.bot, s.group, "复读机已关闭，本群恢复正常聊天。")
