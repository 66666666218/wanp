"""安全回归：路径穿越、SSRF、预览 XSS、公网绑定保护。"""
from __future__ import annotations

import sys
from pathlib import Path

import pytest
from fastapi import HTTPException

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from config.settings import settings
from core.file_safety import UnsafePath, safe_file
from core.net_safety import UnsafeUrl, validate_url


def test_safe_file_confines_to_root(tmp_path):
    root = tmp_path / "outputs"
    root.mkdir()
    inside = root / "a.html"
    inside.write_text("ok", encoding="utf-8")
    assert safe_file(inside, root) == inside.resolve()

    outside = tmp_path / "secret.txt"
    outside.write_text("secret", encoding="utf-8")
    for bad in (outside, root / ".." / "secret.txt", root / "nope.html"):
        with pytest.raises(UnsafePath):
            safe_file(bad, root)


def test_safe_file_rejects_symlink_escape(tmp_path):
    root = tmp_path / "outputs"
    root.mkdir()
    secret = tmp_path / "secret.txt"
    secret.write_text("secret", encoding="utf-8")
    link = root / "link.html"
    try:
        link.symlink_to(secret)
    except OSError:
        pytest.skip("当前系统不允许创建符号链接")
    with pytest.raises(UnsafePath):
        safe_file(link, root)


def test_validate_url_blocks_ssrf_targets():
    bad = [
        "file:///etc/passwd",
        "ftp://example.com/a",
        "http://127.0.0.1/",
        "http://localhost/",
        "http://10.0.0.1/",
        "http://192.168.1.1/",
        "http://169.254.169.254/latest/meta-data/",
        "http://[::1]/",
        "http://[::ffff:127.0.0.1]/",
        "http://user:pass@example.com/",
    ]
    for url in bad:
        with pytest.raises(UnsafeUrl):
            validate_url(url)


def test_validate_url_allows_public_ip():
    assert validate_url("https://1.1.1.1/") == "https://1.1.1.1/"


def test_preview_sets_sandbox_csp(tmp_path, monkeypatch):
    from server.routers import tasks

    root = tmp_path / "outputs"
    root.mkdir()
    html = root / "a.html"
    html.write_text("<script>alert(1)</script>", encoding="utf-8")
    monkeypatch.setattr(settings, "output_dir", str(root))
    monkeypatch.setattr(tasks.db, "get_task",
                        lambda aid, variant: {"html_path": str(html)})
    resp = tasks.preview(1, 1)
    csp = resp.headers["content-security-policy"]
    assert "sandbox" in csp and "script-src" not in csp
    assert resp.headers["x-content-type-options"] == "nosniff"


def test_preview_rejects_html_outside_output(tmp_path, monkeypatch):
    from server.routers import tasks

    root = tmp_path / "outputs"
    root.mkdir()
    outside = tmp_path / "secret.html"
    outside.write_text("secret", encoding="utf-8")
    monkeypatch.setattr(settings, "output_dir", str(root))
    monkeypatch.setattr(tasks.db, "get_task",
                        lambda aid, variant: {"html_path": str(outside)})
    with pytest.raises(HTTPException) as exc:
        tasks.preview(1, 1)
    assert exc.value.status_code == 403


def test_public_binding_without_auth_is_refused(monkeypatch):
    from server import main as server_main

    monkeypatch.setattr(settings, "api_host", "0.0.0.0")
    monkeypatch.setattr(settings, "api_token", "")
    monkeypatch.setattr(settings, "allow_insecure_public", False)
    monkeypatch.setattr("core.team.count_users", lambda: 0)
    with pytest.raises(RuntimeError):
        server_main._assert_safe_binding()


def test_public_binding_with_token_is_allowed(monkeypatch):
    from server import main as server_main

    monkeypatch.setattr(settings, "api_host", "0.0.0.0")
    monkeypatch.setattr(settings, "api_token", "x" * 32)
    server_main._assert_safe_binding()
