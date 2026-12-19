import time

import pytest

from localmcp import files
from localmcp.approvals import ApprovalStore
from localmcp.config import ConfigError, init_config, load_settings, new_secret, set_public_host
from localmcp.shell import clean_stderr, truncate


def test_approval_is_single_use_and_bound_to_the_action():
    store = ApprovalStore(ttl_seconds=60)
    aid = store.request("run_command", {"command": "winget install x"}, "install")
    assert not store.consume(aid, "run_command", {"command": "winget install y"})
    assert store.consume(aid, "run_command", {"command": "winget install x"})
    assert not store.consume(aid, "run_command", {"command": "winget install x"})
    assert not store.consume(None, "run_command", {"command": "winget install x"})


def test_same_action_gets_same_id_and_ids_expire():
    store = ApprovalStore(ttl_seconds=1)
    a = store.request("t", {"x": 1}, "s")
    assert store.request("t", {"x": 1}, "s") == a
    time.sleep(1.2)
    assert not store.consume(a, "t", {"x": 1})


def test_truncate_keeps_start_and_end():
    text = "START" + "x" * 50_000 + "END"
    out = truncate(text, 1000)
    assert out.startswith("START") and out.endswith("END") and "bytes cut" in out
    assert truncate("short", 1000) == "short"


def test_clixml_becomes_text():
    raw = '#< CLIXML\r\n<Objs><S S="Error">Oops_x000D__x000A_</S></Objs>'
    assert clean_stderr(raw).strip() == "Oops"


def test_config_roundtrip(tmp_path):
    path, created = init_config(home=tmp_path)
    assert created and path.exists()
    assert init_config(home=tmp_path) == (path, False)
    set_public_host("https://my-name.ngrok-free.app/", home=tmp_path)
    settings = load_settings(tmp_path)
    assert settings.public_host == "my-name.ngrok-free.app"
    assert settings.public_url.startswith("https://my-name.ngrok-free.app/") and settings.public_url.endswith("/mcp")
    assert len(settings.secret) >= 32


def test_new_secret_replaces_only_the_secret(tmp_path):
    init_config("my-name.ngrok-free.app", home=tmp_path)
    before = load_settings(tmp_path)
    new_secret(tmp_path)
    after = load_settings(tmp_path)
    assert after.secret != before.secret and after.public_host == before.public_host


def test_config_rejects_weak_secret_and_unknown_keys(tmp_path):
    (tmp_path / "config.toml").write_text('secret = "short"\n', encoding="utf-8")
    with pytest.raises(ConfigError):
        load_settings(tmp_path)
    (tmp_path / "config.toml").write_text('secret = "' + "a" * 40 + '"\nmystery = 1\n', encoding="utf-8")
    with pytest.raises(ConfigError):
        load_settings(tmp_path)


def test_write_file_backs_up_and_protects(tmp_path):
    backups, guard = tmp_path / "backups", tmp_path / "home"
    guard.mkdir()
    target = tmp_path / "docs" / "a.txt"
    files.write_file(str(target), "one", "create", backups, [guard])
    with pytest.raises(files.ToolError):
        files.write_file(str(target), "two", "create", backups, [guard])
    result = files.write_file(str(target), "two", "overwrite", backups, [guard])
    assert target.read_text(encoding="utf-8") == "two"
    assert open(result["backup"], encoding="utf-8").read() == "one"
    files.write_file(str(target), "+", "append", backups, [guard])
    assert target.read_text(encoding="utf-8") == "two+"
    with pytest.raises(files.ToolError):
        files.write_file(str(guard / "config.toml"), "x", "overwrite", backups, [guard])


def test_ps1_with_non_ascii_gets_bom(tmp_path):
    target = tmp_path / "hi.ps1"
    files.write_file(str(target), "'héllo'", "create", tmp_path / "b", [])
    assert target.read_bytes().startswith(b"\xef\xbb\xbf")


def test_read_file_in_parts_and_binary(tmp_path):
    text_file = tmp_path / "big.txt"
    text_file.write_text("a" * 30, encoding="utf-8")
    first = files.read_file(str(text_file), max_bytes=10)
    assert first["content"] == "a" * 10 and first["next_offset"] == 10
    last = files.read_file(str(text_file), offset=20, max_bytes=50)
    assert last["next_offset"] is None
    binary = tmp_path / "x.bin"
    binary.write_bytes(b"\x00\x01\x02")
    with pytest.raises(files.ToolError):
        files.read_file(str(binary))


def test_search_by_name_and_text(tmp_path):
    (tmp_path / "a.txt").write_text("hello world", encoding="utf-8")
    (tmp_path / "b.log").write_text("hello", encoding="utf-8")
    (tmp_path / "node_modules").mkdir()
    (tmp_path / "node_modules" / "c.txt").write_text("hello", encoding="utf-8")
    found = files.search_files(str(tmp_path), "*.txt", "world")
    assert [m["path"] for m in found["matches"]] == [str(tmp_path / "a.txt")]
