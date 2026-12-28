"""🟦 通用异步 Factory Boy 基类（任何项目直接用）

为什么要写这个基类？
  Factory Boy 3.3.0 自带的 `SQLAlchemyModelFactory` 默认是「同步 session + 同步 commit」，
  而现代 FastAPI + SQLAlchemy 2.x 项目基本都是 AsyncSession。
  直接用原生 SQLAlchemyModelFactory 会炸：
    - session.commit() / session.flush() 是同步调用，AsyncSession 上返回的是没 await 的协程
    - add / flush / commit 都要 await

所以这个基类做了这几件事：
  1. `acreate()` 把 Factory Boy 的同步 create() 放进 `session.run_sync(...)` 里跑：
     在 run_sync 里拿到的是同步 Session 代理，Factory Boy 自带的「add + flush」原样可用
  2. 级联的 SubFactory 是「先建父对象并 flush、再建子对象」—— 子对象构造时父对象的 id 已经有了。
     （以前的实现把 flush 推迟到 acreate() 最后，子对象的 LazyAttribute 读到的是父对象还没生成的 id=None，
       外键列直接插 NULL，被 NOT NULL 约束拒绝；而错误又被 try/except 吞掉，用例拿到一个没进库的对象照样「通过」）
  3. 插入失败不吞异常：先回滚让会话恢复可用，再把异常抛给用例
  4. 两个可选钩子：`_resolve()`（把调用方传的参数换成真实对象，例如按名字查角色）、
     `_get_or_create()`（按业务唯一键查找，找不到再新建；默认每次都新建）

用法（任何项目通用）：
  ```python
  from factories.base_factory import BaseAsyncFactory

  class UserFactory(BaseAsyncFactory):
      class Meta:
          model = User
      username = Faker("user_name")
      email = Faker("email")

  # 测试里：
  async def test_xxx(db_session):
      user = await UserFactory.acreate(db_session, username="alice")
      assert user.id is not None
  ```

### 坑点记录（为什么不直接用 factory.alchemy 自带的 async 支持）
  Factory Boy 3.3 的 SQLAlchemyModelFactory 其实有部分 async 支持，但有两个问题：
  1. 它要求 session 是全局可获取的（通过 _meta.sqlalchemy_session），fixture 里每个 test
     都有独立 db_session，传进去很绕。
  2. 它的 `create()` 会隐式调用 `session.commit()`，而我们的 db_session fixture 是
     「每 test 结束后清空业务表」—— 默认只 flush 不 commit，由外层 fixture 统一管理数据。
  所以我们的策略是：**默认 acreate() 只 flush 不 commit**（id 已经拿到了）。
  要真 commit，传 commit=True。
"""

from __future__ import annotations

import contextvars

from typing import Any, Dict, Optional, TypeVar

from factory.alchemy import SQLAlchemyModelFactory
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import Session


M = TypeVar("M")

# acreate() 正在用的同步会话 (run_sync 传进来的 Session 代理)。
# Meta 选项在工厂类定义时就复制到了各个子类上, 事后改基类的 _meta 对子类不起作用;
# 所以用「工厂函数」这条官方途径: 每个工厂在 _create() 时都来问一次当前会话。
_current_session: contextvars.ContextVar[Optional[Session]] = contextvars.ContextVar(
    "base_async_factory_session", default=None
)


def _current_sync_session() -> Optional[Session]:
    return _current_session.get()


class BaseAsyncFactory(SQLAlchemyModelFactory):
    """通用异步 Factory 基类

    子类只需要声明：
      - class Meta: model = YourEntity（不用写 sqlalchemy_session，acreate 里显式传）
      - 各个字段的 LazyAttribute / SubFactory / Faker 声明

    子类可以按需覆盖两个 classmethod 钩子 (都是 async):
      - `_resolve(db_session, kwargs) -> kwargs`  建对象之前整理参数
      - `_get_or_create(db_session, kwargs) -> obj` 决定「查找已有行」还是「新建」
    """

    class Meta:
        abstract = True
        # 故意不写 sqlalchemy_session = ...，因为我们在 acreate 里显式传独立 session
        # persistence = flush: 每个对象 add 之后立刻 flush, 级联的 SubFactory 先拿到 id
        sqlalchemy_session_persistence = "flush"
        # 由 acreate() 在 run_sync 里提供的同步会话代理; 不在 acreate 里直接调 create() 会得到 "No session provided."
        sqlalchemy_session_factory = _current_sync_session

    # ============================================================
    #  钩子（子类按需覆盖）
    # ============================================================

    @classmethod
    async def _resolve(cls, db_session: AsyncSession, kwargs: Dict[str, Any]) -> Dict[str, Any]:
        """建对象之前整理参数。默认原样返回。"""
        return kwargs

    @classmethod
    async def _get_or_create(cls, db_session: AsyncSession, kwargs: Dict[str, Any]) -> M:
        """决定这个工厂是「查找已有行」还是「新建」。默认每次都新建。"""
        return await cls._new(db_session, kwargs)

    # ============================================================
    #  公开 API（async 世界里应该用的方法）
    # ============================================================

    @classmethod
    async def acreate(
        cls,
        db_session: AsyncSession,
        commit: bool = False,
        **kwargs: Any,
    ) -> M:
        """异步创建并持久化 1 条记录。

        Args:
            db_session: 当前 test 的 AsyncSession（fixture 注入的）
            commit: 默认 False = 只 flush（id 已生成，test 结束 fixture 统一清表）
                    True = 真 commit（极少用）
            **kwargs: 覆盖默认字段的值

        Raises:
            sqlalchemy.exc.IntegrityError 等数据库错误原样抛出：插入失败不能悄悄变成一个没进库的对象
        """
        kwargs = await cls._resolve(db_session, dict(kwargs))
        instance = await cls._get_or_create(db_session, kwargs)
        # post_generation 里追加的关联 (多对多) 是在 create() 之后才挂到对象上的, 这里统一写库
        await db_session.flush()
        if commit:
            await db_session.commit()
        return instance

    @classmethod
    async def abatch(
        cls,
        db_session: AsyncSession,
        size: int,
        commit: bool = False,
        **kwargs: Any,
    ) -> list:
        """批量创建 size 条记录（带 Faker 多样性，每条字段不同）。"""
        result = []
        for _ in range(size):
            item = await cls.acreate(db_session, commit=False, **kwargs)
            result.append(item)
        if commit:
            await db_session.commit()
        return result

    @classmethod
    def abuild(cls, **kwargs: Any) -> M:
        """只构造内存对象，不写数据库（同步就行，不涉及 IO；级联的 SubFactory 也只在内存里）。"""
        return cls.build(**kwargs)

    # ============================================================
    #  内部：新建一行
    # ============================================================

    @classmethod
    async def _new(cls, db_session: AsyncSession, kwargs: Dict[str, Any]) -> M:
        """跑 Factory Boy 的同步 create()，通过 run_sync 把「add + flush」落到异步会话上"""

        def _build(sync_session) -> M:
            # Factory Boy 自带的 _create() 每建一个对象都会调 Meta.sqlalchemy_session_factory 取会话,
            # 然后 session.add(obj) + session.flush()。级联出来的 SubFactory 走的是同一套逻辑,
            # 所以这里只负责把「当前会话」放进去, 父对象先建先 flush, 子对象构造时读到的父 id 是真实的。
            token = _current_session.set(sync_session)
            try:
                return cls.create(**kwargs)
            finally:
                _current_session.reset(token)  # 清理，防止串到其他 test

        try:
            return await db_session.run_sync(_build)
        except Exception:
            # flush 失败后这个会话必须先 rollback 才能继续用; 错误本身交给用例处理
            await db_session.rollback()
            raise
