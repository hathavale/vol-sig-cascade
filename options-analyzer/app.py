"""Entrypoint: `gunicorn app:app`. Config + migrations run at import (fail fast)."""
from dotenv import load_dotenv

from optracker.factory import create_app

load_dotenv()
app = create_app()

if __name__ == "__main__":
    app.run(port=5000, debug=True)
