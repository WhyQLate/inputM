"""_is_safe_url SSRF 防护测试。

确保 _prefetch_urls 不会访问内网/localhost/非 http(s) 协议。
"""
from __future__ import annotations

import pytest

from evomap.adapters.openhuman_adapter import _is_safe_url


# ── 应被拒绝的 URL（返回 False） ──

@pytest.mark.parametrize("url", [
    "http://localhost/admin",
    "http://127.0.0.1/admin",
    "http://127.0.0.1:8080/",
    "http://0.0.0.0/",
    "http://[::1]/",  # IPv6 loopback
    "http://10.0.0.1/",
    "http://10.255.255.255/",
    "http://172.16.0.1/",
    "http://172.31.255.255/",
    "http://192.168.1.1/",
    "http://192.168.0.0/",
    "http://169.254.169.254/",  # AWS 元数据端点（link-local）
    "http://192.0.2.1/",  # reserved
    "https://example.internal/",
    "https://service.local/",
    "file:///etc/passwd",
    "ftp://example.com/file",
    "javascript:alert(1)",
    "data:text/html,<script>",
    "",
    "not-a-url",
    "http://",  # 无 hostname
])
def test_unsafe_urls_rejected(url):
    """不安全的 URL 应被拒绝。"""
    assert _is_safe_url(url) is False


# ── 应被允许的 URL（返回 True） ──

@pytest.mark.parametrize("url", [
    "https://example.com/",
    "http://example.com/path?q=1",
    "https://api.github.com/repos/foo/bar",
    "https://www.baidu.com/s?wd=test",
    "http://8.8.8.8/",  # 公网 IP
    "https://1.1.1.1/dns-query",
])
def test_safe_urls_allowed(url):
    """安全的公网 URL 应被允许。"""
    assert _is_safe_url(url) is True


def test_case_insensitive_scheme():
    """协议名大小写不应影响判断。"""
    assert _is_safe_url("HTTPS://example.com/") is True
    assert _is_safe_url("Http://example.com/") is True


def test_ipv4_loopback_variants():
    """127.x.x.x 段都应被拒绝。"""
    for last in [1, 50, 100, 200, 254]:
        assert _is_safe_url(f"http://127.0.0.{last}/") is False
