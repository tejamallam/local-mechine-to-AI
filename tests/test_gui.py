"""Screen tools: the parts that can be tested without touching the real mouse, keyboard or screen."""

import sys

import pytest

pytestmark = pytest.mark.skipif(sys.platform != "win32", reason="Windows only")


def test_key_combinations_parse():
    from localmcp.gui import MODIFIERS, VK, parse_keys

    assert parse_keys("enter") == ([], VK["enter"], "enter")
    mods, key, normalized = parse_keys("Ctrl + Shift + K")
    assert mods == [MODIFIERS["ctrl"], MODIFIERS["shift"]] and key == ord("K") and normalized == "ctrl+shift+k"
    assert parse_keys("win")[1] == MODIFIERS["win"]
    assert parse_keys("f5")[1] == 0x74
    assert parse_keys("ctrl+plus")[2] == "ctrl++"


@pytest.mark.parametrize("bad", ["", "ctrl+banana", "enter+ctrl", "a+b+c+d+e", "shift+", "+a", "ctrl++"])
def test_bad_key_combinations_are_refused(bad):
    from localmcp.files import ToolError
    from localmcp.gui import parse_keys

    with pytest.raises(ToolError):
        parse_keys(bad)


def test_ctrl_alt_delete_cannot_be_sent():
    from localmcp.files import ToolError
    from localmcp.gui import press_keys

    with pytest.raises(ToolError):
        press_keys("ctrl+alt+delete")


@pytest.mark.parametrize("label,refused", [
    ("Delete chat", True), ("Delete for everyone", True), ("Clear chat", True), ("Remove member", True),
    ("Move to Recycle Bin", True), ("Empty trash", True), ("Uninstall", True),
    ("Send", False), ("Search", False), ("Mute notifications", False), ("Deleted messages archive", False),
])
def test_delete_controls_are_recognized(label, refused):
    from localmcp.gui import _is_delete_label

    assert bool(_is_delete_label([label])) is refused


def test_window_and_screen_helpers_answer():
    from localmcp.gui import desktop_state, list_windows, virtual_screen

    left, top, width, height = virtual_screen()
    assert width > 0 and height > 0
    assert desktop_state() is None or isinstance(desktop_state(), str)
    assert isinstance(list_windows(), list)


def test_screen_tools_follow_the_config_switch(tmp_path):
    from localmcp.config import init_config, load_settings
    from localmcp.server import GUI_TOOLS, build_server

    init_config(home=tmp_path / "on")
    on, _ = build_server(load_settings(tmp_path / "on"))
    path, _ = init_config(home=tmp_path / "off")
    path.write_text(path.read_text(encoding="utf-8").replace("gui_tools = true", "gui_tools = false"),
                    encoding="utf-8")
    off, _ = build_server(load_settings(tmp_path / "off"))

    import anyio

    async def names(server):
        return {t.name for t in await server.list_tools()}

    assert GUI_TOOLS <= anyio.run(names, on)
    assert not (GUI_TOOLS & anyio.run(names, off))
