from flask import Flask

from optracker.config import load_config
from optracker.db.migrations import migrate
from optracker.db.pool import make_pool
from optracker.health.routes import bp as health_bp


def create_app(cfg=None, pool=None) -> Flask:
    cfg = cfg or load_config()
    app = Flask(__name__)
    app.secret_key = cfg.secret_key
    app.config["CFG"] = cfg
    app.config["POOL"] = pool or make_pool(cfg)
    migrate(app.config["POOL"], cfg.schema)  # runs at start (Render start command)
    app.register_blueprint(health_bp)
    return app
