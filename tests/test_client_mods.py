"""Client-side mod classification and the shareable pack (services/client_mods.py)."""

import json
import zipfile
from unittest.mock import MagicMock, patch

import pytest

from app.services import client_mods
from app.services.client_mods import (
    OPTIONAL, REQUIRED, SERVER_ONLY, UNKNOWN, build_client_pack, classify_mods, mods_for_players, readme_text,
)
from app.services.modrinth import ModrinthException, file_sha1


def _jar(folder, name, fabric_json=None):
    path = folder / name
    with zipfile.ZipFile(path, "w") as jar:
        jar.writestr("content.txt", name)  # distinct bytes -> distinct hash
        if fabric_json is not None:
            jar.writestr("fabric.mod.json", json.dumps(fabric_json))
    return path


@pytest.fixture
def server(tmp_path):
    mods = tmp_path / "srv" / "mods"
    mods.mkdir(parents=True)
    with patch.object(client_mods, "SERVERS_DIR", str(tmp_path)):
        yield mods


def _modrinth(sides: dict, mods_dir, requires: dict = None):
    """A fake ModrinthClient that knows `sides`: filename -> (title, client_side).
    `requires`: filename -> filenames it lists as required dependencies."""
    client = MagicMock()
    hashes = {file_sha1(str(mods_dir / name)): name for name in sides}

    def request(method, path, json_body=None, **_kw):
        assert (method, path) == ("POST", "version_files")
        return {digest: {
            "project_id": f"id-{hashes[digest]}",
            "dependencies": [{"project_id": f"id-{dep}", "dependency_type": "required"}
                             for dep in (requires or {}).get(hashes[digest], [])] + [
                                 {"project_id": "id-not-installed", "dependency_type": "required"},
                                 {"project_id": f"id-{hashes[digest]}", "dependency_type": "optional"}],
        } for digest in json_body["hashes"] if digest in hashes}
    client._request.side_effect = request
    client.get_projects.side_effect = lambda ids: [
        {"id": f"id-{name}", "title": title, "client_side": side} for name, (title, side) in sides.items()
        if f"id-{name}" in ids]
    return client


class TestClassify:
    def test_modrinth_sides(self, server):
        for name in ("waystones.jar", "jei.jar", "lithium.jar"):
            _jar(server, name)
        client = _modrinth({"waystones.jar": ("Waystones", "required"), "jei.jar": ("JEI", "optional"),
                            "lithium.jar": ("Lithium", "unsupported")}, server)
        mods = classify_mods("srv", client)
        assert [(m.name, m.side) for m in mods] == [
            ("Waystones", REQUIRED), ("JEI", OPTIONAL), ("Lithium", SERVER_ONLY)]
        assert all(m.source == "modrinth" for m in mods)

    def test_dependencies_of_a_required_mod_become_required(self, server):
        # The real case: Waystones needs Balm, which needs Fabric API. Both
        # libraries are "optional" on their own; the server still demands them.
        for name in ("waystones.jar", "balm.jar", "fabric-api.jar", "lithium.jar"):
            _jar(server, name)
        client = _modrinth(
            {"waystones.jar": ("Waystones", "required"), "balm.jar": ("Balm", "optional"),
             "fabric-api.jar": ("Fabric API", "optional"), "lithium.jar": ("Lithium", "optional")},
            server, requires={"waystones.jar": ["balm.jar"], "balm.jar": ["fabric-api.jar"],
                              "lithium.jar": ["fabric-api.jar"]})
        sides = {m.name: m.side for m in classify_mods("srv", client)}
        assert sides == {"Waystones": REQUIRED, "Balm": REQUIRED, "Fabric API": REQUIRED, "Lithium": OPTIONAL}

    def test_jar_unknown_to_modrinth_uses_its_own_metadata(self, server):
        _jar(server, "serveronly.jar", {"name": "Server Thing", "environment": "server"})
        _jar(server, "private.jar", {"name": "Private Mod", "environment": "*"})
        _jar(server, "noinfo.jar")
        mods = {m.filename: m for m in classify_mods("srv", _modrinth({}, server))}
        assert (mods["serveronly.jar"].side, mods["serveronly.jar"].source) == (SERVER_ONLY, "jar")
        # "*" only says it can load on both sides: shared to be safe.
        assert (mods["private.jar"].side, mods["private.jar"].name) == (UNKNOWN, "Private Mod")
        assert mods["noinfo.jar"].side == UNKNOWN

    def test_works_offline(self, server):
        _jar(server, "a.jar", {"name": "A", "environment": "server"})
        _jar(server, "b.jar")
        client = MagicMock()
        client._request.side_effect = ModrinthException("no network")
        assert {m.filename: m.side for m in classify_mods("srv", client)} == {"a.jar": SERVER_ONLY, "b.jar": UNKNOWN}
        assert len(classify_mods("srv", None)) == 2

    def test_broken_jar_and_non_jars_do_not_break_the_scan(self, server):
        (server / "broken.jar").write_bytes(b"not a zip")
        (server / "notes.txt").write_text("x")
        (server / "old.jar.disabled").write_text("x")
        mods = classify_mods("srv", None)
        assert [(m.filename, m.side) for m in mods] == [("broken.jar", UNKNOWN)]

    def test_missing_mods_folder(self, tmp_path):
        with patch.object(client_mods, "SERVERS_DIR", str(tmp_path)):
            assert classify_mods("ghost", None) == []


def _mod(name, side):
    return client_mods.ClientMod(f"{name}.jar", name, side, "modrinth")


def test_mods_for_players():
    mods = [_mod("a", REQUIRED), _mod("b", OPTIONAL), _mod("c", SERVER_ONLY), _mod("d", UNKNOWN)]
    assert [m.name for m in mods_for_players(mods)] == ["a", "b", "d"]
    assert [m.name for m in mods_for_players(mods, include_optional=False)] == ["a", "d"]


class TestPack:
    def test_zip_holds_the_mods_and_a_readme(self, server, tmp_path):
        _jar(server, "waystones.jar")
        _jar(server, "jei.jar")
        mods = [client_mods.ClientMod("waystones.jar", "Waystones", REQUIRED, "modrinth"),
                client_mods.ClientMod("jei.jar", "JEI", OPTIONAL, "modrinth")]
        dest = tmp_path / "out.zip"
        build_client_pack("srv", mods, str(dest), "26.2", "fabric", address="abc.ply.gg:25565")
        with zipfile.ZipFile(dest) as pack:
            assert sorted(pack.namelist()) == ["README.txt", "mods/jei.jar", "mods/waystones.jar"]
            readme = pack.read("README.txt").decode("utf-8")
        assert "Minecraft version: 26.2" in readme and "Fabric" in readme
        assert "abc.ply.gg:25565" in readme and "JEI (optional)" in readme
        assert not (tmp_path / "out.zip.part").exists()

    def test_failed_pack_leaves_no_file(self, server, tmp_path):
        mods = [client_mods.ClientMod("missing.jar", "Missing", REQUIRED, "")]
        dest = tmp_path / "out.zip"
        with pytest.raises(OSError):
            build_client_pack("srv", mods, str(dest), "26.2", "fabric")
        assert list(tmp_path.glob("out.zip*")) == []

    def test_readme_without_address(self):
        text = readme_text("My Server", "1.21.1", "forge", [_mod("x", UNKNOWN)])
        assert "Server address" not in text and "x (included to be safe)" in text and "Forge" in text
