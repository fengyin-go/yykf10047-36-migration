"""业务路由汇总：所有模块共用一套资源路由，由领域服务完成分派。

版本报表路由必须排在通用资源路由之前：它包含 ``/api/conclusion/report``
这类两段路径，若先注册 ``/{module}/{entry_id}`` 会被整数路径参数校验抢先拦截。
"""
from __future__ import annotations

from app.routers import conclusion_report, resource

ROUTERS = [conclusion_report, resource]
