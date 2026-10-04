import json
import os
import pytest

import app.services.migration as migration


def _make_server(servers_dir, name, with_jar=True, with_logs=True):
    server_dir = os.path.join(servers_dir, name)
    os.makedirs(os.path.join(server_dir, "world"), exist_ok=True)
    with open(os.path.join(server_dir, "world", "level.dat"), "w", encoding="utf-8") as f:
        f.write("worlddata")
    with open(os.path.join(server_dir, "server.properties"), "w", encoding="utf-8") as f:
        f.write("level-name=world\n")
    with open(os.path.join(server_dir, "metadata.json"), "w", encoding="utf-8") as f:
        json.dump({"type": "Paper", "version": "1.21.1"}, f)
    if with_jar:
        with open(os.path.join(server_dir, "server.jar"), "wb") as f:
            f.write(b"fakejar")
    if with_logs:
        os.makedirs(os.path.join(server_dir, "logs"), exist_ok=True)
        with open(os.path.join(server_dir, "logs", "latest.log"), "w", encoding="utf-8") as f:
            f.write("log line\n")
    return server_dir


def test_export_server_missing_raises(tmp_path, monkeypatch):
    monkeypatch.setattr(migration, "SERVERS_DIR", str(tmp_path))
    with pytest.raises(migration.MigrationError):
        migration.export_server("nonexistent", str(tmp_path / "out.zbbpack"))


def test_export_excludes_jar_and_logs(tmp_path, monkeypatch):
    monkeypatch.setattr(migration, "SERVERS_DIR", str(tmp_path))
    monkeypatch.setattr(migration, "get_server_meta", lambda name: {"type": "Paper", "version": "1.21.1"})
    _make_server(tmp_path, "myserver")

    dest = str(tmp_path / "myserver.zbbpack")
    migration.export_server("myserver", dest)

    import zipfile
    with zipfile.ZipFile(dest) as zf:
        names = zf.namelist()
        assert "world/level.dat" in names
        assert "server.properties" in names
        assert "metadata.json" in names
        assert not any(n.endswith(".jar") for n in names)
        assert not any(n.startswith("logs/") for n in names)


def test_export_import_round_trip(tmp_path, monkeypatch):
    monkeypatch.setattr(migration, "SERVERS_DIR", str(tmp_path))
    monkeypatch.setattr(migration, "get_server_meta", lambda name: {"type": "Paper", "version": "1.21.1"})
    _make_server(tmp_path, "myserver")

    dest = str(tmp_path / "myserver.zbbpack")
    migration.export_server("myserver", dest)
    meta = migration.import_server(dest, "imported-server")

    assert meta["type"] == "Paper"
    imported_dir = os.path.join(tmp_path, "imported-server")
    assert os.path.exists(os.path.join(imported_dir, "world", "level.dat"))
    assert os.path.exists(os.path.join(imported_dir, "server.properties"))
    assert not os.path.exists(os.path.join(imported_dir, "server.jar"))


def test_import_existing_server_raises(tmp_path, monkeypatch):
    monkeypatch.setattr(migration, "SERVERS_DIR", str(tmp_path))
    monkeypatch.setattr(migration, "get_server_meta", lambda name: {"type": "Paper"})
    _make_server(tmp_path, "myserver")
    dest = str(tmp_path / "myserver.zbbpack")
    migration.export_server("myserver", dest)

    with pytest.raises(migration.MigrationError):
        migration.import_server(dest, "myserver")


def test_import_invalid_zip_raises(tmp_path, monkeypatch):
    monkeypatch.setattr(migration, "SERVERS_DIR", str(tmp_path))
    bad_file = tmp_path / "notazip.zbbpack"
    bad_file.write_text("not a zip")
    with pytest.raises(migration.MigrationError):
        migration.import_server(str(bad_file), "newserver")


def test_export_strips_machine_specific_metadata(tmp_path, monkeypatch):
    monkeypatch.setattr(migration, "SERVERS_DIR", str(tmp_path))
    monkeypatch.setattr(migration, "get_server_meta", lambda name: {
        "type": "Paper", "version": "1.21.1",
        "crash_history": [{"time": "now"}], "required_java": 21,
        "jdk_source": "adoptium", "port": 25565,
    })
    _make_server(tmp_path, "myserver")

    dest = str(tmp_path / "myserver.zbbpack")
    migration.export_server("myserver", dest)

    import zipfile
    with zipfile.ZipFile(dest) as zf:
        meta = json.loads(zf.read("metadata.json").decode("utf-8"))
        assert "crash_history" not in meta
        assert "required_java" not in meta
        assert "jdk_source" not in meta
        assert "port" not in meta
        assert meta["type"] == "Paper"


def test_export_progress_callback_invoked(tmp_path, monkeypatch):
    monkeypatch.setattr(migration, "SERVERS_DIR", str(tmp_path))
    monkeypatch.setattr(migration, "get_server_meta", lambda name: {"type": "Paper"})
    _make_server(tmp_path, "myserver")

    messages = []
    dest = str(tmp_path / "myserver.zbbpack")
    migration.export_server("myserver", dest, progress_callback=messages.append)

    assert len(messages) > 0


def test_import_cleans_up_on_partial_failure(tmp_path, monkeypatch):
    monkeypatch.setattr(migration, "SERVERS_DIR", str(tmp_path))
    monkeypatch.setattr(migration, "get_server_meta", lambda name: {"type": "Paper"})
    _make_server(tmp_path, "myserver")

    dest = str(tmp_path / "myserver.zbbpack")
    migration.export_server("myserver", dest)

    import zipfile
    original_extract = zipfile.ZipFile.extract
    call_count = {"n": 0}

    def flaky_extract(self, member, path):
        call_count["n"] += 1
        if call_count["n"] == 2:
            raise OSError("simulated disk failure")
        return original_extract(self, member, path)

    monkeypatch.setattr(zipfile.ZipFile, "extract", flaky_extract)

    with pytest.raises(OSError):
        migration.import_server(dest, "imported-server")

    assert not os.path.exists(os.path.join(tmp_path, "imported-server"))


def test_import_insufficient_disk_space_raises(tmp_path, monkeypatch):
    monkeypatch.setattr(migration, "SERVERS_DIR", str(tmp_path))
    monkeypatch.setattr(migration, "get_server_meta", lambda name: {"type": "Paper"})
    monkeypatch.setattr(migration, "check_disk_space", lambda min_gb, target_dir: False)
    _make_server(tmp_path, "myserver")

    dest = str(tmp_path / "myserver.zbbpack")
    migration.export_server("myserver", dest)

    with pytest.raises(migration.MigrationError):
        migration.import_server(dest, "imported-server")

    assert not os.path.exists(os.path.join(tmp_path, "imported-server"))


def test_export_keeps_mod_and_plugin_jars(tmp_path, monkeypatch):
    monkeypatch.setattr(migration, "SERVERS_DIR", str(tmp_path))
    monkeypatch.setattr(migration, "get_server_meta", lambda name: {"type": "Fabric", "version": "1.21.1"})
    server_dir = _make_server(tmp_path, "modded")
    for rel in ("mods/lithium.jar", "plugins/luckperms.jar", "world/datapacks/pack.jar",
                "libraries/net/fabricmc/loader.jar", "versions/1.21.1/server-1.21.1.jar", "fabric-server-launch.jar"):
        path = os.path.join(server_dir, *rel.split("/"))
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "wb") as f:
            f.write(b"jar")

    dest = str(tmp_path / "modded.zbbpack")
    migration.export_server("modded", dest)

    import zipfile
    with zipfile.ZipFile(dest) as zf:
        names = {n.replace("\\", "/") for n in zf.namelist()}
    # The server's content travels with it...
    assert {"mods/lithium.jar", "plugins/luckperms.jar", "world/datapacks/pack.jar"} <= names
    # ...the engine is reinstalled on the other side.
    assert not names & {"server.jar", "fabric-server-launch.jar", "libraries/net/fabricmc/loader.jar",
                        "versions/1.21.1/server-1.21.1.jar"}


def test_failed_export_leaves_no_pack_behind(tmp_path, monkeypatch):
    monkeypatch.setattr(migration, "SERVERS_DIR", str(tmp_path))
    monkeypatch.setattr(migration, "get_server_meta", lambda name: {})
    _make_server(tmp_path, "myserver")
    out = tmp_path / "out"
    out.mkdir()
    dest = out / "myserver.zbbpack"

    import zipfile
    with pytest.raises(OSError):
        with monkeypatch.context() as m:
            m.setattr(zipfile.ZipFile, "write", lambda *a, **k: (_ for _ in ()).throw(OSError("disk full")))
            migration.export_server("myserver", str(dest))
    assert list(out.iterdir()) == []


def test_locked_file_is_skipped_not_fatal(tmp_path, monkeypatch):
    monkeypatch.setattr(migration, "SERVERS_DIR", str(tmp_path))
    monkeypatch.setattr(migration, "get_server_meta", lambda name: {})
    server_dir = _make_server(tmp_path, "running")
    with open(os.path.join(server_dir, "world", "session.lock"), "w", encoding="utf-8") as f:
        f.write("x")

    import zipfile
    real_write = zipfile.ZipFile.write

    def write(self, filename, arcname=None, *a, **k):
        if str(filename).endswith("session.lock"):
            raise PermissionError("locked")
        return real_write(self, filename, arcname, *a, **k)
    monkeypatch.setattr(zipfile.ZipFile, "write", write)

    dest = str(tmp_path / "running.zbbpack")
    migration.export_server("running", dest)
    with zipfile.ZipFile(dest) as zf:
        names = {n.replace("\\", "/") for n in zf.namelist()}
    assert "world/level.dat" in names and "world/session.lock" not in names


def test_import_rejects_non_object_metadata(tmp_path, monkeypatch):
    monkeypatch.setattr(migration, "SERVERS_DIR", str(tmp_path))
    import zipfile
    pack = tmp_path / "bad.zbbpack"
    with zipfile.ZipFile(pack, "w") as zf:
        zf.writestr("metadata.json", "[]")
    with pytest.raises(migration.MigrationError):
        migration.import_server(str(pack), "newserver")
    assert not (tmp_path / "newserver").exists()
