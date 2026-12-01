import importlib.util
from pathlib import Path

import pytest

spec = importlib.util.spec_from_file_location('feishu_egress', Path(__file__).resolve().parents[1] / 'deployment/feishu/egress.py')
eg = importlib.util.module_from_spec(spec)
spec.loader.exec_module(eg)


@pytest.mark.parametrize('host,allowed', [
    ('open.feishu.cn', True), ('msg-frontier.feishu.cn', True), ('example.feishu.cn', False),
    ('a.feishu.cn.evil.example', False), ('feishu.cn@evil.example', False),
    ('evil.example', False), ('127.0.0.1', False), ('open.feishu.cn.', False),
    ('-bad.feishu.cn', False), ('OPEN.FEISHU.CN', False),
])
def test_host_allowlist(host, allowed):
    assert eg.allowed_host(host) is allowed


@pytest.mark.parametrize('address,allowed', [
    ('8.8.8.8', True), ('2001:4860:4860::8888', True),
    ('127.0.0.1', False), ('10.0.0.1', False), ('169.254.169.254', False),
    ('100.64.0.1', False), ('::1', False), ('fc00::1', False), ('224.0.0.1', False),
])
def test_rejects_nonpublic_addresses(address, allowed):
    assert eg.public_address(address) is allowed


@pytest.mark.parametrize('directory_uid,file_uid,directory_mode,file_mode,allowed', [
    (0,0,0o40700,0o100600,True), (10000,0,0o40700,0o100600,False),
    (0,10000,0o40700,0o100600,False), (0,0,0o40750,0o100600,False),
    (0,0,0o40700,0o120600,False), (0,0,0o40700,0o100644,False),
])
def test_egress_needs_private_host_registration(monkeypatch, directory_uid, file_uid, directory_mode, file_mode, allowed):
    from types import SimpleNamespace
    class Registration:
        def lstat(self): return SimpleNamespace(st_uid=file_uid, st_mode=file_mode)
    class Directory:
        def lstat(self): return SimpleNamespace(st_uid=directory_uid, st_mode=directory_mode)
        def __truediv__(self, uid): return Registration()
    monkeypatch.setattr(eg, 'AUTHORIZED', Directory())
    assert eg.Egress.authorized('fixture') is allowed
