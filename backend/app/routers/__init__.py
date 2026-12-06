"""业务路由汇总：补核专用路由先注册，避免被通用动态资源路径抢先匹配。"""
from __future__ import annotations

from app.routers import ocsp, resource

ROUTERS = [ocsp, resource]
