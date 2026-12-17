from app.service import _safe_result_url


def test_result_urls_must_be_same_teamx_https_origin():
    base = "https://teamx.example.com"
    assert _safe_result_url("https://teamx.example.com/files/a.zip", teamx_base_url=base)
    assert _safe_result_url("https://teamx.example.com:443/files/a.zip", teamx_base_url=base)
    for url in (
        "http://teamx.example.com/files/a.zip",
        "https://169.254.169.254/latest/meta-data/",
        "https://127.0.0.1/files/a.zip",
        "https://evil.example.com/teamx.example.com/files/a.zip",
        "https://teamx.example.com.evil.example/files/a.zip",
        "https://teamx.example.com:8443/files/a.zip",
        "https://user:pass@teamx.example.com/files/a.zip",
        "file:///etc/passwd",
        "https://2130706433/files/a.zip",
    ):
        assert not _safe_result_url(url, teamx_base_url=base), url
    assert not _safe_result_url("https://teamx.example.com/files/a.zip")
