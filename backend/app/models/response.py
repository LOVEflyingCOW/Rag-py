from __future__ import annotations

from datetime import datetime
from typing import Generic, Optional, TypeVar

from pydantic import BaseModel, Field

from app.core.clock import utcnow


T = TypeVar("T")


class ApiResponse(BaseModel, Generic[T]):
    """统一的 API 响应格式"""

    success: bool = True
    code: int = 200
    message: str = "OK"
    data: Optional[T] = None
    timestamp: datetime = Field(default_factory=utcnow)

    # 不要给这个基类加 model_config = ConfigDict(...): pydantic v1 下兼容层的 ConfigDict 返回一个普通 dict,
    # 会被当成一个叫 model_config 的字段, 出现在每一个接口的响应里 (2026-12-28 实跑冒烟时发现)。
    # ApiResponse 只用关键字参数构造, 不需要 from_attributes。
