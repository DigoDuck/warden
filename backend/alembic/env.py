import asyncio
from logging.config import fileConfig

from sqlalchemy import pool
from sqlalchemy.engine import Connection
from sqlalchemy.ext.asyncio import async_engine_from_config

from alembic import context
from warden.config import get_settings
from warden.models import Base
from warden.telemetry.logs import is_configured

config = context.config

# Precedence: a URL already injected into the config (used by the tests) wins
# over the environment.
config.set_main_option(
    "sqlalchemy.url",
    config.get_main_option("sqlalchemy.url") or get_settings().database_url,
)

if config.config_file_name is not None and not is_configured():
    # Migrations also run in process (the eval runner, the tests), after the application's
    # loggers exist. The default (True) would silence all of them: it hid the pricing fallback
    # WARNING and the OTLP exporter's errors.
    # A process that installed the JSON pipeline is left alone altogether: fileConfig would
    # replace its redacting handler with alembic.ini's plain-text one and raise the level.
    fileConfig(config.config_file_name, disable_existing_loggers=False)

target_metadata = Base.metadata


def run_migrations_offline() -> None:
    context.configure(
        url=config.get_main_option("sqlalchemy.url"),
        target_metadata=target_metadata,
        literal_binds=True,
        dialect_opts={"paramstyle": "named"},
    )
    with context.begin_transaction():
        context.run_migrations()


def do_run_migrations(connection: Connection) -> None:
    context.configure(connection=connection, target_metadata=target_metadata)
    with context.begin_transaction():
        context.run_migrations()


async def run_migrations_online() -> None:
    engine = async_engine_from_config(
        config.get_section(config.config_ini_section, {}),
        prefix="sqlalchemy.",
        poolclass=pool.NullPool,
    )
    async with engine.connect() as connection:
        await connection.run_sync(do_run_migrations)
    await engine.dispose()


if context.is_offline_mode():
    run_migrations_offline()
else:
    asyncio.run(run_migrations_online())
