"""Pure logic behind the properties editor's Save, and server.properties IO."""

import pytest

from app.services.server_properties import load_server_properties, save_server_properties
from app.ui.server_properties_editor import TAB_LAYOUTS, VANILLA_DEFAULTS, changed_properties, validate_port


class TestChangedProperties:
    def test_untouched_widgets_write_nothing(self):
        shown = {"spawn-monsters": "true", "level-name": "world", "gamemode": "survival"}
        assert changed_properties(shown, dict(shown)) == {}

    def test_only_the_edited_key_is_written(self):
        shown = {"spawn-monsters": "true", "level-name": "world"}
        assert changed_properties(shown, {"spawn-monsters": "false", "level-name": "world"}) == {
            "spawn-monsters": "false"}

    def test_widget_without_a_recorded_initial_value_is_written(self):
        assert changed_properties({}, {"motd": "hi"}) == {"motd": "hi"}


@pytest.mark.parametrize("raw,ok", [
    ("25565", True), ("1", True), ("65535", True),
    ("0", False), ("65536", False), ("99999", False), ("", False), ("abc", False), ("-1", False),
])
def test_validate_port(raw, ok):
    assert validate_port(raw) is ok


def test_every_layout_key_has_a_vanilla_default():
    # A key missing here would render as off/empty for a server that has
    # never run, which is how "generate-structures=false" used to get saved.
    layout_keys = {key for sections in TAB_LAYOUTS.values() for keys in sections.values() for key in keys}
    assert layout_keys - set(VANILLA_DEFAULTS) == set()


class TestServerPropertiesFile:
    def test_ansi_file_loads_instead_of_raising(self, tmp_path):
        (tmp_path / "server.properties").write_bytes("motd=Caf\xe9 del se\xf1or\nserver-port=25570\n".encode("latin-1"))
        props = load_server_properties(server_dir=str(tmp_path))
        assert props == {"motd": "Café del señor", "server-port": "25570"}

    def test_bom_does_not_corrupt_the_first_key(self, tmp_path):
        (tmp_path / "server.properties").write_bytes(b"\xef\xbb\xbfserver-port=25570\n")
        assert load_server_properties(server_dir=str(tmp_path)) == {"server-port": "25570"}

    def test_save_keeps_comments_order_and_unknown_keys(self, tmp_path):
        path = tmp_path / "server.properties"
        path.write_text("#Minecraft server properties\nmotd=old\ncustom-plugin-key=1\npvp=true\n", encoding="utf-8")
        save_server_properties(server_dir=str(tmp_path), new_properties={"motd": "§anew"})
        assert path.read_text(encoding="utf-8") == (
            "#Minecraft server properties\nmotd=§anew\ncustom-plugin-key=1\npvp=true\n")
