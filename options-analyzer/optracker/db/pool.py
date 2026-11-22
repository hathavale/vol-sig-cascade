"""Connection pool (max 5) pinned to the optracker schema."""
from psycopg_pool import ConnectionPool


def make_pool(cfg) -> ConnectionPool:
    # search_path set at connect time so no code needs schema-qualified names.
    return ConnectionPool(
        cfg.database_url,
        min_size=1,
        max_size=cfg.pool_max,
        kwargs={"options": f"-c search_path={cfg.schema}"},
        open=True,
    )
