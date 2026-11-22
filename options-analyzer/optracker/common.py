import json

from flask import Response


def json_response(payload, status=200):
    # default=str on purpose: Decimal -> "1.5" string, datetime -> "YYYY-MM-DD HH:MM:SS+00:00" (legacy format).
    return Response(json.dumps(payload, default=str), status=status, mimetype="application/json")
