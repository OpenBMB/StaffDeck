"""WorkBuddy 账号授权接入（转发 workbuddy2api-panel 的设备授权流）。

模块边界：

- ``client`` 面板 ``/internal/v1/*`` 的 HTTP 客户端（无 FastAPI 依赖）
- ``store``  「AIStaff 用户 ↔ WorkBuddy uid」绑定记录（Redis，不过期）

凭证本体不在这里：token 由 panel 向 CodeBuddy 换取并落进它的 ``auths/`` 账号池。
这里只负责「发起授权 / 轮询完成 / 记归属 / 解绑时让面板删号」。
"""

from __future__ import annotations

__all__ = ["client", "store"]
