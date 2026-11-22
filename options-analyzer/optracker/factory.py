from flask import Flask

from optracker.auth import routes as auth
from optracker.config import load_config
from optracker.contracts.routes import bp as contracts_bp
from optracker.db.migrations import migrate
from optracker.db.pool import make_pool
from optracker.health.routes import bp as health_bp
from optracker.market.holidays import bp as holidays_bp
from optracker.market.holidays import seed_holidays


def create_app(cfg=None, pool=None) -> Flask:
    cfg = cfg or load_config()
    app = Flask(__name__)
    app.secret_key = cfg.secret_key
    app.config["CFG"] = cfg
    app.config["POOL"] = pool or make_pool(cfg)
    migrate(app.config["POOL"], cfg.schema)  # runs at start (Render start command)
    seed_holidays(app.config["POOL"])
    app.before_request(auth.require_auth)
    for bp in (health_bp, auth.bp, holidays_bp, contracts_bp):
        app.register_blueprint(bp)

    @app.get("/")
    def index():  # placeholder until the Tracker UI (F08, Stage 3)
        return "Options Tracker (rebuild): Tracker UI arrives in Stage 3.", 200

    return app
