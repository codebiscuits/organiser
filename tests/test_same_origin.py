"""Changes started by another site's page are refused (VulnLLM flags, 2026-12-12)."""


def test_cross_site_form_post_is_refused(client):
    r = client.post(
        "/admin/tags",
        data={"name": "evil", "color": "#ff0000", "icon": "tag"},
        headers={"Origin": "http://evil.example", "Sec-Fetch-Site": "cross-site"},
    )
    assert r.status_code == 403


def test_foreign_origin_without_fetch_metadata_is_refused(client):
    r = client.post("/admin/tags", data={"name": "evil"}, headers={"Origin": "http://evil.example"})
    assert r.status_code == 403


def test_same_site_other_port_is_refused(client):
    r = client.delete("/admin/tags/1", headers={"Sec-Fetch-Site": "same-site"})
    assert r.status_code == 403


def test_same_origin_browser_post_is_allowed(client):
    r = client.post(
        "/admin/tags",
        data={"name": "home", "color": "#00ff00", "icon": "house"},
        headers={"Origin": "http://testserver", "Sec-Fetch-Site": "same-origin"},
        follow_redirects=False,
    )
    assert r.status_code != 403


def test_script_without_origin_is_allowed(client):
    r = client.post("/tasks/", json={"title": "From a script", "type": "one_off", "estimated_duration": 10})
    assert r.status_code != 403


def test_cross_site_get_is_allowed(client):
    r = client.get("/", headers={"Origin": "http://evil.example", "Sec-Fetch-Site": "cross-site"})
    assert r.status_code == 200
