"""Pydantic v1/v2 兼容层

项目 requirements.txt 声明 pydantic>=1.10,<2.0，但部分运行环境安装的是 v2。
本模块提供统一兼容入口，避免在 v2 下同时出现 class Config + model_config
（会触发 PydanticUserError: config-both），并统一字段校验装饰器。
"""

from __future__ import annotations

from pydantic import BaseModel, Field  # noqa: F401


try:
    from pydantic import ConfigDict  # pydantic v2+
    from pydantic import field_validator as _field_validator

    PYDANTIC_V2 = True
except ImportError:  # pydantic v1
    from pydantic import validator as _field_validator

    PYDANTIC_V2 = False

    def ConfigDict(**kwargs):  # type: ignore
        return kwargs


# 兼容 v1/v2 的字段校验装饰器
field_validator = _field_validator


class ORMBaseModel(BaseModel):
    """启用 ORM 模式（响应模型 from_orm / from_attributes）的基类

    - v1: class Config.orm_mode = True
    - v2: model_config = ConfigDict(from_attributes=True)
    """

    if PYDANTIC_V2:
        model_config = ConfigDict(from_attributes=True)
    else:

        class Config:
            orm_mode = True


__all__ = [
    "BaseModel",
    "Field",
    "ConfigDict",
    "PYDANTIC_V2",
    "field_validator",
    "ORMBaseModel",
]
