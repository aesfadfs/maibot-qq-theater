"""MaiBot QQ 适配器公共 API 和 OneBot v11 正向 HTTP。"""

import asyncio
import json
import os
from contextlib import contextmanager
from contextvars import ContextVar
from functools import wraps
from typing import Literal
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit
from urllib.request import build_opener, HTTPRedirectHandler, Request

from maibot_sdk import Field, PluginConfigBase
from pydantic import field_validator


class ConnectionSettings(PluginConfigBase):
    __ui_label__ = "QQ 接口"
    mode: Literal["auto", "snowluma", "napcat", "onebot_http"] = Field(
        default="auto", description="auto 使用当前唯一的公共 QQ API；同时安装两个适配器时选其一。onebot_http 连接已有的 OneBot HTTP 服务。")
    http_url: str = Field(default="http://127.0.0.1:3000", description="OneBot 正向 HTTP 服务地址，仅 HTTP 模式使用。")
    token_env: str = Field(default="MAIBOT_THEATER_ONEBOT_TOKEN", description="存放 HTTP Access Token 的环境变量名，未设置时不附带令牌。")

    @field_validator("http_url")
    @classmethod
    def validate_url(cls, value):
        url = urlsplit(value.strip())
        if url.scheme not in {"http", "https"} or not url.hostname or url.username is not None or url.password is not None or url.query or url.fragment:
            raise ValueError("请填写 HTTP(S) 服务地址；令牌通过环境变量配置。")
        if url.port == 0:
            raise ValueError("HTTP 服务端口必须大于 0。")
        return value.strip().rstrip("/")


NAMESPACES = {
    "auto": "adapter.napcat",
    "snowluma": "maibot-team.snowluma-adapter.adapter.napcat",
    "napcat": "maibot-team.napcat-adapter.adapter.napcat",
}
DATA_ACTIONS = {"get_login_info", "get_group_member_info", "get_stranger_info", "get_group_member_list", "get_msg"}
_current_settings = ContextVar("qq_theater_connection", default=None)


def connection(plugin):
    return _current_settings.get() or plugin.config.connection


@contextmanager
def connection_scope(plugin):
    token = _current_settings.set(plugin.config.connection)
    try:
        yield
    finally:
        _current_settings.reset(token)


def use_current_connection(handler):
    @wraps(handler)
    async def invoke(plugin, *args, **kwargs):
        with connection_scope(plugin):
            return await handler(plugin, *args, **kwargs)
    return invoke


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def post_action(settings, action, params):
    headers = {"Content-Type": "application/json; charset=utf-8"}
    token = os.getenv(settings.token_env, "") if settings.token_env else ""
    if token:
        headers["Authorization"] = "Bearer " + token
    request = Request(f"{settings.http_url}/{action}", headers=headers,
                      data=json.dumps(params, ensure_ascii=False).encode("utf-8"), method="POST")
    try:
        with build_opener(NoRedirect).open(request, timeout=12) as response:
            raw = response.read(16 * 1024 * 1024 + 1)
            if len(raw) > 16 * 1024 * 1024:
                raise ValueError("响应超过 16 MiB")
            result = json.loads(raw)
    except HTTPError as exc:
        raise RuntimeError(f"OneBot 动作 {action} 返回 HTTP {exc.code}") from None
    except (URLError, OSError, ValueError) as exc:
        raise RuntimeError(f"OneBot 动作 {action} 未获得有效 JSON 回执（{type(exc).__name__}）") from None
    if not isinstance(result, dict) or result.get("status") != "ok" or result.get("retcode") != 0:
        detail = result.get("retcode") if isinstance(result, dict) else None
        if action == "set_qq_avatar" and isinstance(result, dict):
            reason = str(result.get("wording") or result.get("message") or "").lower()
            if any(s in reason for s in ("avatar file is empty", "unsupported file", "不支持的文件格式")):
                raise RuntimeError("OneBot set_qq_avatar: unsupported file")
        raise RuntimeError(f"OneBot 动作 {action} 未获成功回执，retcode={detail}")
    return result


async def qq_api(plugin, name, **kwargs):
    settings = connection(plugin)
    if settings.mode != "onebot_http":
        result = await plugin.ctx.api.call(f"{NAMESPACES[settings.mode]}.{name}", **kwargs)
        if isinstance(result, dict) and result.get("success") is False:
            raise RuntimeError(str(result.get("error") or f"QQ 接口 {name} 不可用"))
        return result
    action = name.rsplit(".", 1)[-1]
    params = dict(kwargs["params"] if "params" in kwargs else kwargs)
    for key in ("group_id", "user_id", "message_id"):
        if key in params:
            params[key] = int(params[key])
    if action == "set_msg_emoji_like":
        params["emoji_id"] = str(params["emoji_id"])
    result = await asyncio.to_thread(post_action, settings, action, params)
    return result.get("data") if action in DATA_ACTIONS else result


def forward_messages(nodes):
    messages = []
    for node in nodes:
        content = []
        for part in node["segments"]:
            if part["type"] == "text":
                content.append({"type": "text", "data": {"text": part["data"]}})
            elif part["type"] in ("image", "emoji"):
                content.append({"type": "image", "data": {
                    "file": "base64://" + part["binary_data_base64"], "sub_type": int(part["type"] == "emoji")}})
            else:
                raise ValueError("不支持的 OneBot 转发消息类型")
        messages.append({"type": "node", "data": {"user_id": node["user_id"], "nickname": node["nickname"],
                         "uin": node["user_id"], "name": node["nickname"], "content": content}})
    return messages


async def verified_stream(plugin, stream_id):
    streams = await plugin.ctx.chat.get_all_streams(platform="qq")
    if not isinstance(streams, list):
        raise ValueError("无法读取当前 QQ 会话。")
    stream = next((s for s in streams if isinstance(s, dict) and s.get("platform") == "qq"
                   and s.get("stream_id") == stream_id), None)
    if not stream:
        raise ValueError("无法确认当前 QQ 会话，已取消发送。")
    login = await qq_api(plugin, "system.get_login_info")
    account = str(stream.get("account_id") or "")
    if not isinstance(login, dict) or not account.isdecimal() or str(login.get("user_id")) != account:
        raise ValueError("接口登录的 QQ 与当前麦麦会话不一致。")
    return stream
