"""从当前会话取图，按原位把图片或图片型表情包放入转发节点。"""

import asyncio
import re


PICTURE_TYPES = {"image", "emoji"}
# 用户输入中的 NUL 在解析前会被拒绝，仅供原生图片段标记位置。
PICTURE_SLOT = re.compile(r"\x00(\d+)\x00|\[上图([0-9]*)\]")
MAX_MEDIA_PAYLOAD = 16 * 1024 * 1024 - 65536  # MaiBot 1.3.14 RPC 单帧为 16 MiB


def pictures_in(message: dict) -> list:
    return [part for part in message.get("raw_message") or [] if part.get("type") in PICTURE_TYPES]


class IncomingPictures:
    """命令执行前的 Hook 有原图，随后的命令 RPC 只有哈希。按会话、消息和发送者一次性交接。"""

    def __init__(self):
        self.pending = {}

    @staticmethod
    def key(message):
        sender = (message.get("message_info") or {}).get("user_info") or {}
        return message.get("session_id"), message.get("message_id"), sender.get("user_id")

    def take(self, key):
        entry = self.pending.pop(key, None)
        if entry is None:
            return []
        images, timer = entry
        timer.cancel()
        return images

    def remember(self, message):
        key = self.key(message)
        images = pictures_in(message)
        if not all(key) or not images:
            return
        self.take(key)
        if len(self.pending) >= 8:
            self.take(next(iter(self.pending)))
        timer = asyncio.get_running_loop().call_later(30, self.take, key)
        self.pending[key] = images, timer

    def clear(self):
        for key in list(self.pending):
            self.take(key)


def image_segment(images: list, index: int) -> dict:
    if not 0 <= index < len(images):
        raise ValueError(f"找不到第 {index + 1} 张图，这条消息有 {len(images)} 张图片或表情包。")
    part = images[index]
    encoded = part.get("binary_data_base64")
    if not isinstance(encoded, str) or not encoded:
        raise ValueError(f"第 {index + 1} 张原图不可读取。请在当前会话重发图片，再用 [上图1]。")
    return {"type": part["type"], "binary_data_base64": encoded}


async def previous_pictures(ctx, stream_id, user_id, current_id):
    recent = await ctx.message.get_recent(stream_id, limit=40)
    for msg in reversed(recent if isinstance(recent, list) else []):
        if not isinstance(msg, dict) or msg.get("session_id") != stream_id or msg.get("platform") != "qq":
            continue
        sender = (msg.get("message_info") or {}).get("user_info") or {}
        source = msg.get("message_id")
        if (not source or source == current_id or msg.get("is_command") or not user_id
                or str(sender.get("user_id") or "") != user_id or not pictures_in(msg)):
            continue
        full = await ctx.message.get_by_id(source, stream_id=stream_id, include_binary_data=True)
        if (isinstance(full, dict) and full.get("session_id") == stream_id and full.get("message_id") == source
                and full.get("platform") == "qq"
                and str(((full.get("message_info") or {}).get("user_info") or {}).get("user_id") or "") == user_id):
            return pictures_in(full)
        raise ValueError("上一条图片消息已无法读取，请在当前会话重发。")
    raise ValueError("最近 40 条消息中找不到你发的图片。请先单独发图，再发带 [上图1] 的命令。")


async def fill_command_pictures(ctx, nodes, incoming, stream_id, user_id, current_id):
    previous = None
    for node in nodes:
        text = node["segments"][0]["data"]
        segments = []
        end = 0
        for slot in PICTURE_SLOT.finditer(text):
            if slot.start() > end:
                segments.append({"type": "text", "data": text[end:slot.start()]})
            if slot[1] is not None:
                image = image_segment(incoming, int(slot[1]))
            else:
                if previous is None:
                    previous = await previous_pictures(ctx, stream_id, user_id, current_id)
                image = image_segment(previous, int(slot[2] or "1") - 1)
            segments.append(image)
            end = slot.end()
        if segments:
            if end < len(text):
                segments.append({"type": "text", "data": text[end:]})
            node["segments"] = segments


async def fill_tool_pictures(ctx, nodes, sources, stream_id):
    cache = {}
    encoded_size = 0
    for node, refs in zip(nodes, sources):
        if not refs:
            continue
        segments = [p for p in node["segments"] if p["data"]]
        for source_id, index in refs:
            key = source_id, index
            if key not in cache:
                result = await ctx.maisaka.context.resolve_image(stream_id, source_id, index)
                image = result.get("image") if isinstance(result, dict) and result.get("success") else None
                encoded = image.get("binary_data_base64") if isinstance(image, dict) else None
                if not isinstance(encoded, str) or not encoded:
                    raise ValueError(f"无法读取当前会话 {source_id} 的第 {index + 1} 张图片。")
                cache[key] = {"type": "image", "binary_data_base64": encoded}
            encoded_size += len(cache[key]["binary_data_base64"])
            if encoded_size > MAX_MEDIA_PAYLOAD:
                raise ValueError("图片合计超过麦麦插件传输大小限制，请缩小图片或分开发送。")
            segments.append(cache[key])
        node["segments"] = segments
