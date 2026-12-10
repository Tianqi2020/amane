"""迁移链只有一个头 (多条线同时加迁移时, 合入顺序决定链; 出现分叉应在合入前改 ``down_revision``)."""

from alembic.config import Config
from alembic.script import ScriptDirectory

from amane.db import migrations


def test_migrations_have_a_single_head() -> None:
    config = Config()
    config.set_main_option("script_location", str(next(iter(migrations.__path__))))
    heads = ScriptDirectory.from_config(config).get_heads()
    assert len(heads) == 1, f"迁移分叉: {heads}"
