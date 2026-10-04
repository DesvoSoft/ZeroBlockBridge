"""Unit tests for the .mrpack modpack installer (app/services/mrpack_installer.py)."""

import json
import zipfile

import pytest

from app.services.mrpack_installer import (
    MrpackCompatibilityError,
    _check_compatibility,
    _safe_dest,
    _validate_manifest,
    install_mrpack,
)


def _make_mrpack(path, manifest, overrides=None):
    with zipfile.ZipFile(path, "w") as zf:
        zf.writestr("modrinth.index.json", json.dumps(manifest))
        for rel, content in (overrides or {}).items():
            zf.writestr(f"overrides/{rel}", content)


def _fabric_manifest(mc_version="1.20.1", files=None):
    return {
        "formatVersion": 1,
        "game": "minecraft",
        "dependencies": {"minecraft": mc_version, "fabric-loader": "0.15.0"},
        "files": files if files is not None else [],
    }


class TestValidateManifest:
    def test_rejects_wrong_format_version(self):
        with pytest.raises(ValueError, match="format version"):
            _validate_manifest({"formatVersion": 2, "files": []})

    def test_rejects_missing_files_key(self):
        with pytest.raises(ValueError, match="files"):
            _validate_manifest({"formatVersion": 1})

    def test_accepts_valid_manifest(self):
        _validate_manifest({"formatVersion": 1, "files": []})


class TestCheckCompatibility:
    def test_matching_loader_and_version_passes(self):
        manifest = _fabric_manifest()
        _check_compatibility(manifest, server_type="Fabric", mc_version="1.20.1")

    def test_wrong_loader_raises(self):
        manifest = _fabric_manifest()
        with pytest.raises(MrpackCompatibilityError, match="Fabric server"):
            _check_compatibility(manifest, server_type="Paper", mc_version="1.20.1")

    def test_wrong_mc_version_raises(self):
        manifest = _fabric_manifest(mc_version="1.20.1")
        with pytest.raises(MrpackCompatibilityError, match="Minecraft"):
            _check_compatibility(manifest, server_type="Fabric", mc_version="1.19.4")

    def test_unsupported_engine_raises(self):
        manifest = {
            "formatVersion": 1,
            "dependencies": {"minecraft": "1.20.1", "quilt-loader": "0.20.0"},
            "files": [],
        }
        with pytest.raises(MrpackCompatibilityError, match="Quilt"):
            _check_compatibility(manifest, server_type="Quilt", mc_version="1.20.1")

    def test_no_server_type_skips_loader_check(self):
        manifest = _fabric_manifest()
        _check_compatibility(manifest, server_type=None, mc_version="1.20.1")

    def test_no_loader_dependency_skips_check(self):
        manifest = {"formatVersion": 1, "dependencies": {"minecraft": "1.20.1"}, "files": []}
        _check_compatibility(manifest, server_type="Paper", mc_version="1.20.1")


class TestSafeDest:
    def test_rejects_path_traversal(self, tmp_path):
        with pytest.raises(ValueError, match="Unsafe path"):
            _safe_dest(str(tmp_path), "../../evil.jar")

    def test_allows_nested_path(self, tmp_path):
        dest = _safe_dest(str(tmp_path), "mods/sub/ok.jar")
        assert dest.startswith(str(tmp_path))


class TestInstallMrpack:
    def test_raises_for_missing_server_dir(self, tmp_path, monkeypatch):
        monkeypatch.setattr("app.services.mrpack_installer.SERVERS_DIR", str(tmp_path))
        pack_path = tmp_path / "pack.mrpack"
        _make_mrpack(str(pack_path), _fabric_manifest())
        with pytest.raises(ValueError, match="does not exist"):
            install_mrpack(str(pack_path), "nosuchserver")

    def test_raises_compatibility_error_before_download(self, tmp_path, monkeypatch):
        monkeypatch.setattr("app.services.mrpack_installer.SERVERS_DIR", str(tmp_path))
        server_dir = tmp_path / "myserver"
        server_dir.mkdir()
        pack_path = tmp_path / "pack.mrpack"
        _make_mrpack(str(pack_path), _fabric_manifest(files=[
            {"path": "mods/foo.jar", "downloads": ["https://example.invalid/foo.jar"],
             "hashes": {"sha1": "x"}, "env": {"server": "required"}},
        ]))
        with pytest.raises(MrpackCompatibilityError):
            install_mrpack(str(pack_path), "myserver", server_type="Paper", mc_version="1.20.1")
        assert not (server_dir / "mods").exists()

    def test_skips_client_only_files(self, tmp_path, monkeypatch):
        monkeypatch.setattr("app.services.mrpack_installer.SERVERS_DIR", str(tmp_path))
        server_dir = tmp_path / "myserver"
        server_dir.mkdir()
        pack_path = tmp_path / "pack.mrpack"
        _make_mrpack(str(pack_path), _fabric_manifest(files=[
            {"path": "mods/client-only.jar", "downloads": [], "hashes": {},
             "env": {"server": "unsupported"}},
        ]))
        summary = install_mrpack(str(pack_path), "myserver", server_type="Fabric", mc_version="1.20.1")
        assert summary == {"installed": 0, "skipped_client": 1, "failed": 0}

    def test_copies_overrides(self, tmp_path, monkeypatch):
        monkeypatch.setattr("app.services.mrpack_installer.SERVERS_DIR", str(tmp_path))
        server_dir = tmp_path / "myserver"
        server_dir.mkdir()
        pack_path = tmp_path / "pack.mrpack"
        _make_mrpack(
            str(pack_path), _fabric_manifest(),
            overrides={"config/mod.toml": "setting=1"},
        )
        install_mrpack(str(pack_path), "myserver", server_type="Fabric", mc_version="1.20.1")
        copied = server_dir / "config" / "mod.toml"
        assert copied.exists()
        assert copied.read_text(encoding="utf-8") == "setting=1"

    def test_rejects_non_zip_file(self, tmp_path, monkeypatch):
        monkeypatch.setattr("app.services.mrpack_installer.SERVERS_DIR", str(tmp_path))
        server_dir = tmp_path / "myserver"
        server_dir.mkdir()
        bad_path = tmp_path / "notazip.mrpack"
        bad_path.write_text("not a zip", encoding="utf-8")
        with pytest.raises(ValueError, match="Not a valid ZIP"):
            install_mrpack(str(bad_path), "myserver")


class TestUntrustedPack:
    """A .mrpack is untrusted input."""

    def _install(self, tmp_path, monkeypatch, manifest, extra=None):
        import app.services.mrpack_installer as mod
        servers = tmp_path / "servers"
        (servers / "srv").mkdir(parents=True)
        monkeypatch.setattr(mod, "SERVERS_DIR", str(servers))
        pack = tmp_path / "pack.mrpack"
        with zipfile.ZipFile(pack, "w") as zf:
            zf.writestr("modrinth.index.json", json.dumps(manifest))
            for name, content in (extra or {}).items():
                zf.writestr(name, content)
        calls = []

        def fake_download(url, dest, expected_sha1=None):
            calls.append(url)
            with open(dest, "wb") as f:
                f.write(b"jar")
            return True, dest, None
        monkeypatch.setattr(mod, "download_with_verification", fake_download)
        return install_mrpack(str(pack), "srv"), calls, servers / "srv"

    def test_only_spec_hosts_over_https_are_downloaded(self, tmp_path, monkeypatch):
        files = [
            {"path": "mods/ok.jar", "downloads": ["https://cdn.modrinth.com/data/x/ok.jar"], "hashes": {"sha1": "a" * 40}},
            {"path": "mods/evil.jar", "downloads": ["https://evil.example/x.jar"], "hashes": {"sha1": "a" * 40}},
            {"path": "mods/plain.jar", "downloads": ["http://cdn.modrinth.com/x.jar"], "hashes": {"sha1": "a" * 40}},
            {"path": "mods/local.jar", "downloads": ["file:///C:/Windows/win.ini"], "hashes": {"sha1": "a" * 40}},
        ]
        summary, calls, server = self._install(tmp_path, monkeypatch, _fabric_manifest(files=files))
        assert calls == ["https://cdn.modrinth.com/data/x/ok.jar"]
        assert summary["installed"] == 1 and summary["failed"] == 3
        assert sorted(p.name for p in (server / "mods").iterdir()) == ["ok.jar"]

    def test_entry_without_hash_is_not_installed(self, tmp_path, monkeypatch):
        files = [{"path": "mods/nohash.jar", "downloads": ["https://cdn.modrinth.com/x.jar"]}]
        summary, calls, _server = self._install(tmp_path, monkeypatch, _fabric_manifest(files=files))
        assert calls == [] and summary["failed"] == 1

    def test_null_env_and_junk_entries_do_not_abort_the_install(self, tmp_path, monkeypatch):
        files = [
            {"path": "mods/a.jar", "downloads": ["https://cdn.modrinth.com/a.jar"], "hashes": {"sha1": "a" * 40},
             "env": None},
            "junk",
        ]
        summary, _calls, _server = self._install(tmp_path, monkeypatch, _fabric_manifest(files=files))
        assert summary == {"installed": 1, "skipped_client": 0, "failed": 1}

    def test_server_overrides_win_over_overrides(self, tmp_path, monkeypatch):
        extra = {
            "overrides/config/a.toml": "general",
            "server-overrides/config/a.toml": "server",
            "server-overrides/config/b.toml": "server-only",
            "client-overrides/options.txt": "client",
        }
        _summary, _calls, server = self._install(tmp_path, monkeypatch, _fabric_manifest(), extra)
        assert (server / "config" / "a.toml").read_text() == "server"
        assert (server / "config" / "b.toml").read_text() == "server-only"
        assert not (server / "options.txt").exists()

    def test_non_list_files_is_rejected(self):
        with pytest.raises(ValueError, match="not a list"):
            _validate_manifest({"formatVersion": 1, "files": {}})
