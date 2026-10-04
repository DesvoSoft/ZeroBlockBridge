import pytest
import hashlib
import tarfile
from pathlib import Path
from unittest.mock import MagicMock, patch
from app.services.java_installer import (
    JdkManager,
    JdkManagerInstance,
    JdkDownloadError,
    JdkIntegrityError,
    _platform_os,
    _platform_arch,
    _java_exe_name,
    _verify_checksum,
    _find_java_binary,
    _jdk_cache_dir,
    _get_common_prefix,
    _fetch_asset_info,
    get_release_label,
    MAX_RETRIES,
)


def _fake_extract(_archive, dest_dir):
    """Stand-in for a real extraction: what makes a folder a usable JDK."""
    bin_dir = Path(dest_dir) / "bin"
    bin_dir.mkdir(parents=True, exist_ok=True)
    (bin_dir / _java_exe_name()).write_bytes(b"java")


class TestHelpers:
    @pytest.mark.parametrize("platform, expected", [
        ("win32", "windows"),
        ("linux", "linux"),
        ("darwin", "mac"),
        ("cygwin", "linux"),
        ("unknown", "linux"),
    ])
    def test_platform_os(self, platform, expected):
        import sys as real_sys
        with patch.object(real_sys, "platform", platform):
            assert _platform_os() == expected

    @pytest.mark.parametrize("machine, expected", [
        ("AMD64", "x64"),
        ("x86_64", "x64"),
        ("arm64", "arm64"),
        ("aarch64", "arm64"),
        ("ARMv7", "x64"),
        ("unknown", "x64"),
    ])
    def test_platform_arch(self, machine, expected):
        with patch("platform.machine", return_value=machine):
            assert _platform_arch() == expected

    @pytest.mark.parametrize("platform, expected", [
        ("win32", "java.exe"),
        ("linux", "java"),
        ("darwin", "java"),
    ])
    def test_java_exe_name(self, platform, expected):
        import sys as real_sys
        with patch.object(real_sys, "platform", platform):
            assert _java_exe_name() == expected

    def test_verify_checksum_match(self, tmp_path):
        f = tmp_path / "test.bin"
        data = b"hello world"
        f.write_bytes(data)
        expected = hashlib.sha256(data).hexdigest()
        assert _verify_checksum(f, expected) is True

    def test_verify_checksum_mismatch(self, tmp_path):
        f = tmp_path / "test.bin"
        f.write_bytes(b"hello world")
        assert _verify_checksum(f, "0" * 64) is False

    def test_find_java_binary_found(self, tmp_path):
        java_dir = tmp_path / "jdk17" / "bin"
        java_dir.mkdir(parents=True)
        exe = java_dir / _java_exe_name()
        exe.write_text("")
        result = _find_java_binary(tmp_path / "jdk17")
        assert result == exe

    def test_find_java_binary_not_found(self, tmp_path):
        assert _find_java_binary(tmp_path) is None

    def test_get_common_prefix(self):
        paths = ["jdk-17.0.1/bin/java", "jdk-17.0.1/bin/javac", "jdk-17.0.1/lib/"]
        assert _get_common_prefix(paths) == "jdk-17.0.1/"

    def test_get_common_prefix_empty(self):
        assert _get_common_prefix([]) == ""

    def test_get_common_prefix_no_common(self):
        paths = ["foo/bar", "baz/qux"]
        assert _get_common_prefix(paths) == ""

    def test_jdk_cache_dir(self):
        d = _jdk_cache_dir(17)
        assert d.name == "jdk17"


class TestJdkManager:
    def test_get_java_path_no_cache(self, tmp_path):
        with patch("app.services.java_installer._JDK_CACHE_DIR", tmp_path):
            mgr = JdkManager()
            assert mgr.get_java_path(17) is None

    def test_get_java_path_with_cache(self, tmp_path):
        cache_dir = tmp_path / "jdks" / "jdk17"
        bin_dir = cache_dir / "bin"
        bin_dir.mkdir(parents=True)
        exe = bin_dir / _java_exe_name()
        exe.write_text("")

        with patch("app.services.java_installer._JDK_CACHE_DIR", tmp_path / "jdks"):
            mgr = JdkManager()
            result = mgr.get_java_path(17)
            assert result == str(exe)

    def test_get_java_path_cache_no_binary_cleans_up(self, tmp_path):
        cache_dir = tmp_path / "jdks" / "jdk17"
        cache_dir.mkdir(parents=True)
        (cache_dir / "some_file.txt").write_text("")

        with patch("app.services.java_installer._JDK_CACHE_DIR", tmp_path / "jdks"):
            mgr = JdkManager()
            assert mgr.get_java_path(17) is None
            assert not cache_dir.exists()

    def test_ensure_java_uses_cache(self, tmp_path):
        cache_dir = tmp_path / "jdks" / "jdk17"
        bin_dir = cache_dir / "bin"
        bin_dir.mkdir(parents=True)
        exe = bin_dir / _java_exe_name()
        exe.write_text("")

        with patch("app.services.java_installer._JDK_CACHE_DIR", tmp_path / "jdks"):
            mgr = JdkManager()
            result = mgr.ensure_java(17)
            assert result == str(exe)

    @patch("app.services.java_installer._fetch_asset_info")
    @patch("app.services.java_installer.JdkManager._download_and_install")
    def test_ensure_java_downloads(self, mock_dl, mock_fetch, tmp_path):
        cache_dir = tmp_path / "jdks"
        jdk_dir = cache_dir / "jdk17"

        def fake_download(version):
            bin_dir = jdk_dir / "bin"
            bin_dir.mkdir(parents=True)
            (bin_dir / _java_exe_name()).write_text("")
            return str(jdk_dir)

        mock_dl.side_effect = fake_download

        with patch("app.services.java_installer._JDK_CACHE_DIR", cache_dir):
            mgr = JdkManager()
            result = mgr.ensure_java(17)
            mock_dl.assert_called_once_with(17)
            assert result == str(jdk_dir / "bin" / _java_exe_name())

    @patch("app.services.java_installer._fetch_asset_info")
    @patch("app.services.java_installer.JdkManager._download_file")
    @patch("app.services.java_installer._verify_checksum", return_value=True)
    def test_download_and_install_success(self, mock_verify, mock_dl, mock_fetch, tmp_path):
        mock_fetch.return_value = {
            "url": "https://example.com/jdk.zip",
            "checksum": "ABC123",
            "version": "17.0.1",
        }
        cache_dir = tmp_path / "jdks"

        with patch("app.services.java_installer._JDK_CACHE_DIR", cache_dir), \
             patch("app.services.java_installer.JdkManager._extract_zip",
                   side_effect=_fake_extract) as mock_extract:

            mgr = JdkManager()
            result = mgr._download_and_install(17)
            assert "jdk17" in result
            mock_dl.assert_called_once()
            mock_verify.assert_called_once()
            mock_extract.assert_called_once()
            # Extracted aside, then moved into place complete; no leftovers.
            assert (cache_dir / "jdk17" / "bin").is_dir()
            assert not (cache_dir / "jdk17.tmp").exists()

    @patch("app.services.java_installer._fetch_asset_info")
    @patch("app.services.java_installer.JdkManager._download_file")
    @patch("app.services.java_installer._verify_checksum", return_value=True)
    def test_interrupted_extraction_never_looks_like_a_valid_jdk(self, mock_verify, mock_dl, mock_fetch, tmp_path):
        mock_fetch.return_value = {"url": "https://example.com/jdk.zip", "checksum": "ABC123", "version": "17.0.1"}
        cache_dir = tmp_path / "jdks"

        def dies_midway(_archive, dest):
            _fake_extract(_archive, dest)  # bin/java already written...
            raise OSError("disk full")     # ...when the extraction fails

        with patch("app.services.java_installer._JDK_CACHE_DIR", cache_dir), \
             patch("app.services.java_installer.JdkManager._extract_zip", side_effect=dies_midway), \
             patch("time.sleep"):
            mgr = JdkManager()
            with pytest.raises(JdkDownloadError):
                mgr._download_and_install(17)
            assert mgr.get_java_path(17) is None
        assert not (cache_dir / "jdk17").exists() and not (cache_dir / "jdk17.tmp").exists()

    @patch("app.services.java_installer._fetch_asset_info")
    @patch("app.services.java_installer._verify_checksum", return_value=True)
    def test_dropped_download_is_retried(self, mock_verify, mock_fetch, tmp_path):
        mock_fetch.return_value = {"url": "https://example.com/jdk.zip", "checksum": "ABC123", "version": "17.0.1"}
        cache_dir = tmp_path / "jdks"
        attempts = []

        def flaky(self_, url, dest):
            attempts.append(dest)
            if len(attempts) == 1:
                raise JdkDownloadError("No internet connection during JDK download")

        with patch("app.services.java_installer._JDK_CACHE_DIR", cache_dir), \
             patch("app.services.java_installer.JdkManager._download_file", flaky), \
             patch("app.services.java_installer.JdkManager._extract_zip", side_effect=_fake_extract), \
             patch("time.sleep"):
            assert "jdk17" in JdkManager()._download_and_install(17)
        assert len(attempts) == 2

    @patch("app.services.java_installer._fetch_asset_info")
    def test_download_and_install_checksum_mismatch(self, mock_fetch, tmp_path):
        mock_fetch.return_value = {
            "url": "https://example.com/jdk.zip",
            "checksum": "A" * 64,
            "version": "17.0.1",
        }
        cache_dir = tmp_path / "jdks"

        with patch("app.services.java_installer._JDK_CACHE_DIR", cache_dir), \
             patch("app.services.java_installer.JdkManager._download_file"), \
             patch("app.services.java_installer._verify_checksum", return_value=False):

            mgr = JdkManager()
            with pytest.raises(JdkIntegrityError):
                mgr._download_and_install(17)

    def test_download_file_connection_error(self, tmp_path):
        mgr = JdkManager()
        dest = tmp_path / "jdk.zip"
        with patch("requests.get", side_effect=__import__("requests").ConnectionError):
            with pytest.raises(JdkDownloadError, match="No internet connection"):
                mgr._download_file("https://example.com/jdk.zip", dest)

    def test_download_file_timeout(self, tmp_path):
        mgr = JdkManager()
        dest = tmp_path / "jdk.zip"
        with patch("requests.get", side_effect=__import__("requests").Timeout):
            with pytest.raises(JdkDownloadError, match="timed out"):
                mgr._download_file("https://example.com/jdk.zip", dest)

    def test_download_file_request_error(self, tmp_path):
        mgr = JdkManager()
        dest = tmp_path / "jdk.zip"
        with patch("requests.get", side_effect=__import__("requests").RequestException("500")):
            with pytest.raises(JdkDownloadError, match="JDK download failed"):
                mgr._download_file("https://example.com/jdk.zip", dest)

    def test_purge_cache_single_version(self, tmp_path):
        cache_dir = tmp_path / "jdks" / "jdk17"
        cache_dir.mkdir(parents=True)
        (cache_dir / "bin" / _java_exe_name()).parent.mkdir(parents=True)
        (cache_dir / "bin" / _java_exe_name()).write_text("")

        with patch("app.services.java_installer._JDK_CACHE_DIR", tmp_path / "jdks"):
            mgr = JdkManager()
            mgr.purge_cache(17)
            assert not cache_dir.exists()

    @patch("app.services.java_installer.shutil.rmtree")
    def test_purge_cache_all(self, mock_rmtree, tmp_path):
        with patch("app.services.java_installer._JDK_CACHE_DIR", tmp_path):
            mgr = JdkManager()
            mgr.purge_cache()
            mock_rmtree.assert_called_once_with(tmp_path, ignore_errors=True)


class TestFetchAssetInfo:
    @patch("app.services.java_installer.requests.get")
    def test_fetch_success(self, mock_get):
        mock_get.return_value.status_code = 200
        mock_get.return_value.json.return_value = [{
            "binary": {
                "package": {
                    "link": "https://example.com/jdk.zip",
                    "checksum": "abc123",
                }
            },
            "version_data": {"semver": "17.0.1"},
        }]
        mock_get.return_value.raise_for_status = MagicMock()

        result = _fetch_asset_info(17)
        assert result["url"] == "https://example.com/jdk.zip"
        assert result["checksum"] == "ABC123"

    @patch("app.services.java_installer.requests.get")
    def test_fetch_empty_assets(self, mock_get):
        mock_get.return_value.status_code = 200
        mock_get.return_value.json.return_value = []
        mock_get.return_value.raise_for_status = MagicMock()

        with pytest.raises(JdkDownloadError, match="No JDK 17 asset"):
            _fetch_asset_info(17)

    @patch("app.services.java_installer.requests.get")
    def test_fetch_no_link(self, mock_get):
        mock_get.return_value.status_code = 200
        mock_get.return_value.json.return_value = [{
            "binary": {"package": {}},
        }]
        mock_get.return_value.raise_for_status = MagicMock()

        with pytest.raises(JdkDownloadError, match="missing package link"):
            _fetch_asset_info(17)

    @patch("app.services.java_installer.requests.get")
    def test_fetch_connection_error(self, mock_get):
        mock_get.side_effect = __import__("requests").ConnectionError()
        with pytest.raises(JdkDownloadError, match="No internet connection"):
            _fetch_asset_info(17)

    @patch("app.services.java_installer.requests.get")
    def test_fetch_timeout(self, mock_get):
        mock_get.side_effect = __import__("requests").Timeout()
        with pytest.raises(JdkDownloadError, match="timed out"):
            _fetch_asset_info(17)

    @patch("app.services.java_installer.requests.get")
    def test_fetch_request_exception(self, mock_get):
        mock_get.side_effect = __import__("requests").RequestException("bad")
        with pytest.raises(JdkDownloadError, match="Adoptium API request failed"):
            _fetch_asset_info(17)


class TestGetReleaseLabel:
    @patch("app.services.java_installer._fetch_asset_info")
    def test_returns_temurin_label(self, mock_fetch):
        mock_fetch.return_value = {"version": "17.0.9+9", "url": "x", "checksum": "", "image_type": "jre"}
        assert get_release_label(17) == "Temurin 17.0.9+9"

    @patch("app.services.java_installer._fetch_asset_info")
    def test_returns_none_on_failure(self, mock_fetch):
        # Cosmetic-only helper: any failure (offline, no matching asset) must
        # degrade to None, never raise and block the actual install flow.
        mock_fetch.side_effect = JdkDownloadError("no asset")
        assert get_release_label(17) is None


class TestListInstalled:
    def test_lists_versions_with_sizes(self, tmp_path):
        (tmp_path / "jdk17" / "bin").mkdir(parents=True)
        (tmp_path / "jdk17" / "bin" / "java.exe").write_bytes(b"x" * 100)
        (tmp_path / "jdk21").mkdir()
        (tmp_path / "jdk21" / "release").write_bytes(b"y" * 50)
        with patch("app.services.java_installer._JDK_CACHE_DIR", tmp_path):
            result = JdkManagerInstance.list_installed()
        assert [r["version"] for r in result] == [17, 21]
        by_ver = {r["version"]: r for r in result}
        assert by_ver[17]["size_bytes"] == 100
        assert by_ver[21]["size_bytes"] == 50
        assert by_ver[17]["path"] == tmp_path / "jdk17"

    def test_ignores_non_jdk_entries(self, tmp_path):
        (tmp_path / "jdkfoo").mkdir()
        (tmp_path / "random").mkdir()
        (tmp_path / "jdk17.tmp").mkdir()
        (tmp_path / "notes.txt").write_text("hi", encoding="utf-8")
        with patch("app.services.java_installer._JDK_CACHE_DIR", tmp_path):
            assert JdkManagerInstance.list_installed() == []

    def test_missing_cache_dir_returns_empty(self, tmp_path):
        with patch("app.services.java_installer._JDK_CACHE_DIR", tmp_path / "nope"):
            assert JdkManagerInstance.list_installed() == []


class TestJreFallback:
    """F13.2 — prefer JRE image, fall back to full JDK when absent."""

    @staticmethod
    def _resp(assets, status=200):
        resp = MagicMock()
        resp.status_code = status
        resp.json.return_value = assets
        resp.raise_for_status = MagicMock()
        return resp

    _JRE_ASSET = [{
        "binary": {"package": {"link": "https://example.com/jre.zip", "checksum": "abc"}},
        "version_data": {"semver": "17.0.1"},
    }]
    _JDK_ASSET = [{
        "binary": {"package": {"link": "https://example.com/jdk.zip", "checksum": "def"}},
        "version_data": {"semver": "16.0.2"},
    }]

    @patch("app.services.java_installer.requests.get")
    def test_jre_preferred(self, mock_get):
        mock_get.return_value = self._resp(self._JRE_ASSET)
        result = _fetch_asset_info(17)
        assert result["url"] == "https://example.com/jre.zip"
        assert result["image_type"] == "jre"
        assert mock_get.call_count == 1
        assert mock_get.call_args.kwargs["params"]["image_type"] == "jre"

    @patch("app.services.java_installer.requests.get")
    def test_falls_back_to_jdk_on_empty_jre(self, mock_get):
        mock_get.side_effect = [self._resp([]), self._resp(self._JDK_ASSET)]
        result = _fetch_asset_info(16)
        assert result["url"] == "https://example.com/jdk.zip"
        assert result["image_type"] == "jdk"
        assert mock_get.call_count == 2

    @patch("app.services.java_installer.requests.get")
    def test_falls_back_to_jdk_on_404(self, mock_get):
        mock_get.side_effect = [self._resp([], status=404), self._resp(self._JDK_ASSET)]
        result = _fetch_asset_info(16)
        assert result["image_type"] == "jdk"

    @patch("app.services.java_installer.requests.get")
    def test_raises_when_neither_exists(self, mock_get):
        mock_get.return_value = self._resp([])
        with pytest.raises(JdkDownloadError, match="No JDK 99 asset"):
            _fetch_asset_info(99)
        assert mock_get.call_count == 2

    @patch("app.services.java_installer.requests.get")
    def test_network_error_does_not_fall_back(self, mock_get):
        mock_get.side_effect = __import__("requests").ConnectionError()
        with pytest.raises(JdkDownloadError, match="No internet connection"):
            _fetch_asset_info(17)
        assert mock_get.call_count == 1


class TestExtractArchive:
    """Real extraction (no mocks) covering the .tar.gz branch added for
    Linux/mac Adoptium assets, tar-slip rejection, and the zip regression."""

    def _make_targz(self, tmp_path: Path, entries: dict, prefix: str = "jdk-17.0.1/") -> Path:
        archive_path = tmp_path / "jdk.tar.gz"
        with tarfile.open(archive_path, "w:gz") as tf:
            for rel_name, content in entries.items():
                data = content.encode() if isinstance(content, str) else content
                name = f"{prefix}{rel_name}" if prefix else rel_name
                info = tarfile.TarInfo(name=name)
                info.size = len(data)
                import io
                tf.addfile(info, io.BytesIO(data))
        return archive_path

    def test_extract_tar_gz_strips_common_prefix(self, tmp_path):
        archive = self._make_targz(tmp_path, {
            "bin/java": "fake-binary",
            "release": "JAVA_VERSION=17",
        })
        dest = tmp_path / "dest"
        JdkManager()._extract_archive(archive, dest)

        assert (dest / "bin" / "java").read_text() == "fake-binary"
        assert (dest / "release").read_text() == "JAVA_VERSION=17"

    def test_extract_tar_gz_no_common_prefix(self, tmp_path):
        archive = self._make_targz(tmp_path, {"bin/java": "x", "release": "y"}, prefix="")
        dest = tmp_path / "dest"
        JdkManager()._extract_archive(archive, dest)

        assert (dest / "bin" / "java").read_text() == "x"
        assert (dest / "release").read_text() == "y"

    def test_extract_tar_gz_rejects_path_traversal(self, tmp_path):
        archive_path = tmp_path / "evil.tar.gz"
        with tarfile.open(archive_path, "w:gz") as tf:
            import io
            for name, payload in (
                ("jdk-17/bin/java", b"legit"),
                ("jdk-17/../../evil.sh", b"pwned"),
            ):
                info = tarfile.TarInfo(name=name)
                info.size = len(payload)
                tf.addfile(info, io.BytesIO(payload))

        dest = tmp_path / "dest"
        with pytest.raises((JdkIntegrityError, tarfile.TarError, Exception)):
            JdkManager()._extract_archive(archive_path, dest)

        assert not (tmp_path / "evil.sh").exists()

    def test_extract_zip_still_works(self, tmp_path):
        import zipfile
        archive = tmp_path / "jdk.zip"
        with zipfile.ZipFile(archive, "w") as zf:
            zf.writestr("jdk-17.0.1/bin/java", "fake-binary")
            zf.writestr("jdk-17.0.1/release", "JAVA_VERSION=17")

        dest = tmp_path / "dest"
        JdkManager()._extract_archive(archive, dest)

        assert (dest / "bin" / "java").read_text() == "fake-binary"

    def test_download_and_install_picks_targz_extension(self, tmp_path, monkeypatch):
        from app.services import java_installer as mod

        monkeypatch.setattr(mod, "_JDK_CACHE_DIR", tmp_path)
        mgr = JdkManager()
        info = {"url": "https://example.com/jdk.tar.gz", "checksum": ""}
        with patch.object(mod, "_fetch_asset_info", return_value=info), \
             patch.object(JdkManager, "_download_file") as mock_download, \
             patch.object(JdkManager, "_extract_archive", side_effect=_fake_extract) as mock_extract:
            mgr._download_and_install(17)
            archive_arg = mock_download.call_args[0][1]
            assert str(archive_arg).endswith(".tar.gz")
            mock_extract.assert_called_once()


class TestJavaVersionBanner:
    def test_java_options_banner_is_not_the_version(self):
        from app.services.java_detector import parse_java_version
        out = 'Picked up _JAVA_OPTIONS: -Xmx512M\nopenjdk version "21.0.4" 2024-07-16 LTS\nOpenJDK Runtime Environment'
        assert parse_java_version(out) == (21, 0, 4)

    def test_tool_options_banner_is_not_the_version(self):
        from app.services.java_detector import parse_java_version
        out = 'Picked up JAVA_TOOL_OPTIONS: -Dfile.encoding=UTF8\njava version "1.8.0_381"'
        assert parse_java_version(out)[0] == 8

    def test_required_java_tolerates_missing_version(self):
        from app.services.java_detector import get_required_java
        assert get_required_java(None) == 17
        assert get_required_java("") == 17
