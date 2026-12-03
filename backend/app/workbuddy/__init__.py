"""WorkBuddy 账号授权接入（转发 workbuddy2api-panel 的设备授权流）。

模块边界：

- ``client`` 面板 ``/internal/v1/oauth/*`` 的 HTTP 客户端（无 FastAPI 依赖）

凭证本体不在这里：token 由 panel 向 CodeBuddy 换取并落进它的 ``auths/`` 账号池。
本模块只负责「发起授权 / 轮询完成」，不保存任何状态。
"""

from __future__ import annotations

__all__ = ["client"]
