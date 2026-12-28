from logging.config import fileConfig

from sqlalchemy import engine_from_config, pool

from alembic import context


# this is the Alembic Config object
config = context.config

# Interpret the config file for Python logging.
if config.config_file_name is not None:
    fileConfig(config.config_file_name)

# 导入项目的 Base 和 settings
import os  # noqa: E402  # 需先插入 sys.path 再导入 app
import sys  # noqa: E402  # 需先插入 sys.path 再导入 app


sys.path.insert(0, os.path.dirname(os.path.dirname(__file__)))

from app.core.config import settings  # noqa: E402  # 需先插入 sys.path 再导入 app
from app.models.database import Base  # noqa: E402  # 需先插入 sys.path 再导入 app


# 从 .env 获取同步数据库 URL。调用方可以在 Config.attributes 里给 sqlalchemy_url_override
# 把迁移指到别的库 (测试在临时库上跑迁移时用); 正常命令行调用不走这条。
_url = config.attributes.get("sqlalchemy_url_override") or settings.database_url_sync
config.set_main_option("sqlalchemy.url", _url.replace("%", "%%"))

# 导入所有实体模型，确保 Alembic 能检测到
import app.models.entities  # noqa: F401, E402  # 需先插入 sys.path 再导入 app


target_metadata = Base.metadata


def run_migrations_offline() -> None:
    """Run migrations in 'offline' mode."""
    url = config.get_main_option("sqlalchemy.url")
    context.configure(
        url=url,
        target_metadata=target_metadata,
        literal_binds=True,
        dialect_opts={"paramstyle": "named"},
        compare_type=True,
    )

    with context.begin_transaction():
        context.run_migrations()


def run_migrations_online() -> None:
    """Run migrations in 'online' mode."""
    connectable = engine_from_config(
        config.get_section(config.config_ini_section, {}),
        prefix="sqlalchemy.",
        poolclass=pool.NullPool,
    )

    with connectable.connect() as connection:
        context.configure(
            connection=connection,
            target_metadata=target_metadata,
            compare_type=True,
        )

        with context.begin_transaction():
            context.run_migrations()


if context.is_offline_mode():
    run_migrations_offline()
else:
    run_migrations_online()
