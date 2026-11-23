"""F09: screenshot -> option contracts via Claude Vision (legacy app.py:190-267). Behavior copied."""
import json

import anthropic

SNAPSHOT_PROMPT = """You are an expert at reading brokerage OPTIONS positions from screenshots.
Analyze this screenshot of a brokerage account (Schwab / TDAmeritrade / Fidelity / Robinhood / etc.).

Extract EVERY *options* contract visible (ignore plain stock/ETF share positions).
For each option contract return:
- symbol: underlying ticker (uppercase)
- option_type: "call" or "put"
- strike: strike price as a number
- expiration: expiration date as "YYYY-MM-DD"
- quantity: number of contracts, SIGNED — positive if long/bought, NEGATIVE if
  short/sold/written. Infer the sign from a leading "-", "Short", "Sell to Open",
  a red quantity, or a negative market value. If direction is unclear, use +1.

Return ONLY a valid JSON array, e.g.:
[{"symbol":"AAPL","option_type":"call","strike":200,"expiration":"2026-08-15","quantity":2},
 {"symbol":"AAPL","option_type":"call","strike":220,"expiration":"2026-08-15","quantity":-2}]

If no options are visible, return an empty array []."""


class ImportError_(Exception):
    def __init__(self, payload, status):
        self.payload, self.status = payload, status


def parse_image(image_data):
    """Return (b64, media_type) from a data URL or bare base64 (assumed PNG)."""
    if image_data.startswith("data:"):
        header, b64 = image_data.split(",", 1)
        return b64, header.split(":")[1].split(";")[0]
    return image_data, "image/png"


def extract_contracts(cfg, image_data, client=None):
    """Raises ImportError_(payload, status) for the legacy error cases."""
    if not cfg.anthropic_api_key:
        raise ImportError_({"error": "ANTHROPIC_API_KEY not set"}, 500)
    if not image_data:
        raise ImportError_({"error": "No image data provided"}, 400)
    b64, media_type = parse_image(image_data)
    if len(b64) > 14_000_000:  # message says ~10MB, matches legacy (PLAN flaw 5: keep)
        raise ImportError_({"error": "Image too large (max ~10MB)"}, 400)

    text = ""
    try:
        client = client or anthropic.Anthropic(api_key=cfg.anthropic_api_key)
        resp = client.messages.create(
            model=cfg.anthropic_model,
            max_tokens=2000,
            messages=[{"role": "user", "content": [
                {"type": "image", "source": {"type": "base64", "media_type": media_type, "data": b64}},
                {"type": "text", "text": SNAPSHOT_PROMPT},
            ]}],
        )
        for block in resp.content:
            if hasattr(block, "text"):
                text += block.text
        text = text.strip()
        if text.startswith("```"):
            text = text.split("```")[1]
            if text.startswith("json"):
                text = text[4:]
        text = text.strip()
        try:
            contracts = json.loads(text)
        except json.JSONDecodeError:
            start, end = text.find("["), text.rfind("]")
            if start == -1 or end <= start:
                return []  # no options found
            contracts = json.loads(text[start:end + 1])
        return contracts if isinstance(contracts, list) else []
    except json.JSONDecodeError:
        raise ImportError_({"error": "Could not parse contracts from screenshot", "raw": text}, 422)
    except ImportError_:
        raise
    except Exception as e:
        raise ImportError_({"error": str(e)}, 500)
