from logging.config import fileConfig

from sqlalchemy import engine_from_config
from sqlalchemy import pool

from alembic import context

# Import your Base and models.
#
# This list must stay in sync with the one in app/main.py. Anything missing here is
# absent from Base.metadata, so `alembic revision --autogenerate` sees its table in
# the database, finds no model to match, and emits a drop_table() for it. Always read
# a generated revision before applying it.
from app.db.database import Base, engine
from app.models import (
    project,
    allocation,
    leave,
    employee,
    parent_project,
    user,
    sub_project,
    guideline,
    side_project,
    skill,
    notification,
    wfh,
    signup_request,
    referral,
    payroll,
    performance_review,
    perf_eval,
    onboarding,
    company_settings,
    wifi_network,
    chat,
    encord_analytics,
    encord_activity,
    vendor,
    audit_log,
    daily_checkin,
    email_otp,
    employee_badge,
    employee_note,
    onboarding_pipeline,
    weekly_compensation,
    cluster,
    assignment,
    assessment,
    internship,
)





# this is the Alembic Config object, which provides
# access to the values within the .ini file in use.
config = context.config

# Interpret the config file for Python logging.
# This line sets up loggers basically.
if config.config_file_name is not None:
    fileConfig(config.config_file_name)

# add your model's MetaData object here
# for 'autogenerate' support
target_metadata = Base.metadata

# other values from the config, defined by the needs of env.py,
# can be acquired:
# my_important_option = config.get_main_option("my_important_option")
# ... etc.


def run_migrations_offline() -> None:
    """Run migrations in 'offline' mode.

    This configures the context with just a URL
    and not an Engine, though an Engine is acceptable
    here as well.  By skipping the Engine creation
    we don't even need a DBAPI to be available.

    Calls to context.execute() here emit the given string to the
    script output.

    """
    url = engine.url.render_as_string(hide_password=False)
    context.configure(
        url=url,
        target_metadata=target_metadata,
        literal_binds=True,
        dialect_opts={"paramstyle": "named"},
    )

    with context.begin_transaction():
        context.run_migrations()


def run_migrations_online() -> None:
    """Run migrations in 'online' mode.

    In this scenario we need to create an Engine
    and associate a connection with the context.

    """
    # Use your app's engine directly instead of creating a new one
    with engine.connect() as connection:
        context.configure(
            connection=connection, 
            target_metadata=target_metadata
        )

        with context.begin_transaction():
            context.run_migrations()


if context.is_offline_mode():
    run_migrations_offline()
else:
    run_migrations_online()