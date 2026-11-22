"""F08: Tracker page serves the legacy markup, static assets bypass auth, timers preserved."""


def test_F08_page_has_legacy_elements(authed):
    html = authed.get("/").get_data(as_text=True)
    for el in ("Add contract", "Tracked contracts", "range-seg", "holiday-rows", "paste-zone", "scan-now",
               "import-modal", "every 5 min", "chart.js@4.4.0"):
        assert el in html


def test_F08_timers_30s_status_60s_contracts(authed):
    js = authed.get("/static/tracker.js").get_data(as_text=True)
    assert "setInterval(refreshStatus, 30000)" in js and "}, 60000)" in js and "loadContracts()" in js


def test_F08_static_bypasses_auth_but_page_requires_login(client):
    assert client.get("/static/app.css").status_code == 200
    r = client.get("/")
    assert r.status_code == 302 and "/login" in r.headers["Location"]
