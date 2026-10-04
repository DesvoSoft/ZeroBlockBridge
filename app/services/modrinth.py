"""
Modrinth API v2 Client for ZeroBlockBridge.

Provides search, version listing, download, and update-checking for mods/plugins
hosted on Modrinth. All read operations are unauthenticated.

API Reference: https://docs.modrinth.com/api/
Rate Limit: 300 requests/minute per IP.
"""

import hashlib
import json
import logging
import os
import threading
import time
from typing import Dict, List, Optional

import requests

from app.core.app_config import AppConfig
from app.core.constants import SERVERS_DIR
from app.services import mod_id_resolver, mod_install_tracker
from app.services.sha1_validator import download_with_verification

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------
MODRINTH_API = "https://api.modrinth.com/v2"
USER_AGENT = AppConfig.USER_AGENT
REQUEST_TIMEOUT = 12  # seconds


class ModrinthException(Exception):
    """Raised on non-recoverable Modrinth API errors."""
    pass


class ModrinthClient:
    """
    Stateless REST client for the Modrinth API v2.

    All methods are synchronous and intended to be called from worker threads
    to avoid blocking the UI.
    """

    def __init__(self):
        self.session = requests.Session()
        self.session.headers.update({"User-Agent": USER_AGENT})
        self._rate_reset: float = 0.0

    # ------------------------------------------------------------------
    # Internal helpers
    # ------------------------------------------------------------------
    def _request(self, method: str, path: str, params: dict = None, json_body: dict = None) -> dict | list:
        """
        Execute an HTTP request against the Modrinth API.

        Handles rate-limiting (429) with a single automatic retry, and
        converts >= 400 responses into ModrinthException.
        """
        url = f"{MODRINTH_API}/{path.lstrip('/')}"
        try:
            resp = self.session.request(method, url, params=params, json=json_body, timeout=REQUEST_TIMEOUT)
        except requests.RequestException as exc:
            raise ModrinthException(f"Network error: {exc}") from exc

        # Rate-limit handling
        if resp.status_code == 429:
            wait = int(resp.headers.get("X-Ratelimit-Reset", 5))
            logger.warning("Modrinth rate-limited. Waiting %ds…", wait)
            time.sleep(min(wait, 30))
            try:
                resp = self.session.request(method, url, params=params, json=json_body, timeout=REQUEST_TIMEOUT)
            except requests.RequestException as exc:
                raise ModrinthException(f"Network error on retry: {exc}") from exc

        if resp.status_code >= 400:
            raise ModrinthException(
                f"Modrinth API {resp.status_code}: {resp.text[:200]}"
            )

        try:
            return resp.json()
        except ValueError:
            raise ModrinthException("Invalid JSON from Modrinth API")

    # ------------------------------------------------------------------
    # Public API — Search
    # ------------------------------------------------------------------
    def search(
        self,
        query: str,
        mc_version: str = None,
        loader: str = None,
        project_type: str = "mod",
        limit: int = 20,
        offset: int = 0,
        index: str = "relevance",
    ) -> Dict:
        """
        Search for projects on Modrinth.

        Args:
            query: Search terms.
            mc_version: Minecraft version filter (e.g. "1.20.1").
            loader: Mod loader filter (e.g. "fabric", "forge", "paper").
            project_type: One of "mod", "modpack", "resourcepack", "shader", "plugin".
            limit: Max results per page (1-100).
            offset: Pagination offset.
            index: Sort order — "relevance", "downloads", "follows", "newest", "updated".

        Returns:
            dict with keys: hits (list), total_hits, offset, limit.
        """
        facets = []
        if project_type:
            facets.append(f'["project_type:{project_type}"]')
        if mc_version:
            facets.append(f'["versions:{mc_version}"]')
        if loader:
            facets.append(f'["categories:{loader}"]')
        if project_type in ("mod", "plugin"):
            # Exclude client-only projects — mods that are also server-side
            # (server_side "optional" or "required") are unaffected.
            facets.append('["server_side!=unsupported"]')

        params = {
            "query": query,
            "limit": min(limit, 100),
            "offset": offset,
            "index": index,
        }
        if facets:
            params["facets"] = f"[{','.join(facets)}]"

        return self._request("GET", "/search", params=params)

    # ------------------------------------------------------------------
    # Public API — Project detail
    # ------------------------------------------------------------------
    def get_project(self, id_or_slug: str) -> Dict:
        """Fetch full project details by ID or slug."""
        return self._request("GET", f"/project/{id_or_slug}")

    def get_projects(self, ids: List[str]) -> List[Dict]:
        """Fetch several projects in one request. Unknown IDs are silently
        omitted by the API, so the result may be shorter than *ids*."""
        if not ids:
            return []
        return self._request("GET", "/projects", params={"ids": json.dumps(list(ids))})

    # ------------------------------------------------------------------
    # Public API — Version listing
    # ------------------------------------------------------------------
    def get_versions(
        self,
        project_id: str,
        mc_version: str = None,
        loader: str = None,
    ) -> List[Dict]:
        """
        List versions for a project, optionally filtered.

        Args:
            project_id: Project ID or slug.
            mc_version: Filter by game version.
            loader: Filter by loader.

        Returns:
            List of version objects sorted newest-first.
        """
        params = {}
        if mc_version:
            params["game_versions"] = json.dumps([mc_version])
        if loader:
            params["loaders"] = json.dumps([loader])

        return self._request("GET", f"/project/{project_id}/version", params=params)

    def get_versions_by_ids(self, ids: List[str]) -> List[Dict]:
        """Fetch several versions by ID in one request (unknown IDs omitted)."""
        if not ids:
            return []
        return self._request("GET", "/versions", params={"ids": json.dumps(list(ids))})

    # ------------------------------------------------------------------
    # Public API — Dependency resolution
    # ------------------------------------------------------------------
    def get_required_dependencies(
        self,
        version: dict,
        mc_version: str,
        loader: str,
        installed_slugs: set,
    ) -> Dict[str, List[Dict]]:
        """
        Resolve a version's dependencies into installable/warnable groups.

        Optional/embedded dependencies are ignored — embedded deps ship
        inside the mod's own jar, optional ones are user choices we don't
        prompt for.

        Returns {"required": [...], "incompatible": [...]}.
        "required" entries are {"project": <project dict>, "version": <version dict>},
        ready to install (already-installed slugs and versions with no
        compatible build for mc_version/loader are skipped).
        "incompatible" entries are {"project": <project dict>} only — surfaced
        as a warning, not something we auto-resolve a version for.

        Projects and pinned versions are fetched in bulk (one request each);
        only unpinned required deps need a per-project version lookup, since
        the API has no bulk filtered-version endpoint.
        """
        required_deps, incompatible_ids = self._collect_dependency_ids(version)
        all_ids = list(required_deps) + [p for p in incompatible_ids if p not in required_deps]
        if not all_ids:
            return {"required": [], "incompatible": []}
        try:
            projects = self._fetch_projects_indexed(all_ids)
        except ModrinthException as exc:
            logger.warning("Could not resolve dependencies %s: %s", all_ids, exc)
            return {"required": [], "incompatible": []}

        incompatible = [{"project": projects[pid]} for pid in incompatible_ids if pid in projects]

        pending = {}  # project_id -> project, not installed yet
        for pid in required_deps:
            project = projects.get(pid)
            if project is None:
                logger.warning("Dependency %s not found on Modrinth", pid)
            elif project.get("slug") not in installed_slugs:
                pending[pid] = project

        resolved = self._resolve_dependency_versions(pending, required_deps, mc_version, loader)
        return {"required": resolved, "incompatible": incompatible}

    @staticmethod
    def _collect_dependency_ids(version: dict) -> tuple[dict, list]:
        """({required project_id: pinned version_id or None}, [incompatible
        project_ids]), deduplicated and in declaration order."""
        required_deps = {}
        incompatible_ids = []
        for dep in version.get("dependencies", []):
            project_id = dep.get("project_id")
            if not project_id:
                continue
            dep_type = dep.get("dependency_type")
            if dep_type == "required" and project_id not in required_deps:
                required_deps[project_id] = dep.get("version_id")
            elif dep_type == "incompatible" and project_id not in incompatible_ids:
                incompatible_ids.append(project_id)
        return required_deps, incompatible_ids

    def _fetch_projects_indexed(self, ids: List[str]) -> Dict[str, Dict]:
        """Bulk-fetch projects, indexed by both id and slug (the endpoint
        accepts either, so a dependency may reference a slug)."""
        projects = {}
        for p in self.get_projects(ids):
            projects[p.get("id")] = p
            projects[p.get("slug")] = p
        return projects

    def _resolve_dependency_versions(self, pending: Dict[str, Dict], required_deps: Dict[str, Optional[str]],
                                     mc_version: str, loader: str) -> List[Dict]:
        pinned_ids = [required_deps[pid] for pid in pending if required_deps[pid]]
        pinned_versions = {}
        if pinned_ids:
            try:
                pinned_versions = {v.get("id"): v for v in self.get_versions_by_ids(pinned_ids)}
            except ModrinthException as exc:
                logger.warning("Could not fetch pinned dependency versions %s: %s", pinned_ids, exc)

        resolved = []
        for pid, project in pending.items():
            pinned_id = required_deps[pid]
            if pinned_id:
                dep_version = pinned_versions.get(pinned_id)
            else:
                try:
                    versions = self.get_versions(pid, mc_version=mc_version, loader=loader)
                except ModrinthException as exc:
                    logger.warning("Could not fetch dependency version for %s: %s", pid, exc)
                    continue
                dep_version = versions[0] if versions else None
            if dep_version:
                resolved.append({"project": project, "version": dep_version})
        return resolved

    # ------------------------------------------------------------------
    # Public API — Download + Install
    # ------------------------------------------------------------------
    def _download_file(self, download_url, filename, expected_sha1, dest_dir, progress_callback=None):
        dest_path = os.path.join(dest_dir, filename)
        success, path, error = download_with_verification(
            download_url, dest_path, expected_sha1, progress_callback
        )
        if success:
            return path
        else:
            logger.error("Download failed for %s: %s", filename, error)
            return None

    def _resolve_version_file(self, version):
        primary_file = None
        for f in version.get("files", []):
            if f.get("primary", False):
                primary_file = f
                break
        if not primary_file and version.get("files"):
            primary_file = version["files"][0]
        return primary_file

    def download_mod(
        self,
        project_id: str,
        server_name: str,
        mc_version: str,
        loader: str,
        progress_callback=None,
    ) -> Optional[str]:
        """
        Download the latest compatible version of a mod into the server's
        mods/ (or plugins/) directory.

        Returns the path to the downloaded file, or None on failure.
        """
        versions = self.get_versions(project_id, mc_version=mc_version, loader=loader)
        if not versions:
            logger.warning("No compatible version found for %s (MC %s, %s)", project_id, mc_version, loader)
            return None

        version = versions[0]
        primary_file = self._resolve_version_file(version)
        if not primary_file:
            logger.error("Version %s has no downloadable files", version.get("id"))
            return None

        target_dir = "plugins" if loader in ("paper", "purpur", "spigot", "bukkit") else "mods"
        dest_dir = os.path.join(SERVERS_DIR, server_name, target_dir)
        os.makedirs(dest_dir, exist_ok=True)

        return self._download_file(
            primary_file["url"], primary_file["filename"],
            primary_file.get("hashes", {}).get("sha1"), dest_dir, progress_callback,
        )

    def download_version(
        self,
        version: dict,
        server_name: str,
        loader: str,
        progress_callback=None,
    ) -> Optional[str]:
        """
        Download a specific version of a mod.

        Args:
            version: A version dict from get_versions()
            server_name: Target server
            loader: Mod loader (determines mods/ vs plugins/)
            progress_callback: Optional progress callback

        Returns path to the downloaded file, or None on failure.
        """
        primary_file = self._resolve_version_file(version)
        if not primary_file:
            logger.error("Version %s has no downloadable files", version.get("id"))
            return None

        target_dir = "plugins" if loader in ("paper", "purpur", "spigot", "bukkit") else "mods"
        dest_dir = os.path.join(SERVERS_DIR, server_name, target_dir)
        os.makedirs(dest_dir, exist_ok=True)

        return self._download_file(
            primary_file["url"], primary_file["filename"],
            primary_file.get("hashes", {}).get("sha1"), dest_dir, progress_callback,
        )

    def download_version_to(
        self,
        version: dict,
        dest_dir: str,
        progress_callback=None,
    ) -> Optional[str]:
        """
        Download a version's primary file to an arbitrary directory, without
        assuming a mods/plugins layout. Used for archive-type downloads
        (e.g. modpack .mrpack files) that don't belong under SERVERS_DIR/<name>/mods.

        Returns path to the downloaded file, or None on failure.
        """
        primary_file = self._resolve_version_file(version)
        if not primary_file:
            logger.error("Version %s has no downloadable files", version.get("id"))
            return None

        os.makedirs(dest_dir, exist_ok=True)
        return self._download_file(
            primary_file["url"], primary_file["filename"],
            primary_file.get("hashes", {}).get("sha1"), dest_dir, progress_callback,
        )

    # ------------------------------------------------------------------
    # Public API — Update checking
    # ------------------------------------------------------------------
    def check_updates(
        self,
        server_name: str,
        mc_version: str,
        loader: str,
    ) -> List[Dict]:
        """
        Scan the server's mods/plugins directory for installed Modrinth mods
        and check if newer versions are available.

        Returns a list of dicts:
            {"filename", "project_id", "installed_version", "latest_version", "update_url"}
        """
        target_dir = "plugins" if loader in ("paper", "purpur", "spigot", "bukkit") else "mods"
        mods_dir = os.path.join(SERVERS_DIR, server_name, target_dir)

        if not os.path.isdir(mods_dir):
            return []

        # Collect SHA1 hashes of installed files. A jar can be locked by a
        # currently-running server (the common case when checking for updates)
        # — skip it instead of crashing the whole scan.
        hashes = {}
        for fname in os.listdir(mods_dir):
            fpath = os.path.join(mods_dir, fname)
            if not os.path.isfile(fpath) or not fname.endswith(".jar"):
                continue
            try:
                digest = file_sha1(fpath)
            except OSError as e:
                logger.warning("Skipping %s (could not read for hashing): %s", fname, e)
                continue
            hashes[digest] = fname

        if not hashes:
            return []

        # Batch lookup via version-files endpoint
        try:
            results = self._request(
                "POST",
                "version_files/update",
                json_body={
                    "hashes": list(hashes.keys()),
                    "algorithm": "sha1",
                    "loaders": [loader],
                    "game_versions": [mc_version],
                },
            )
        except ModrinthException as exc:
            logger.error("Update check failed: %s", exc)
            return []

        updates = []
        for old_hash, new_version in results.items():
            if old_hash not in hashes:
                continue
            primary = self._resolve_version_file(new_version)
            if primary and primary.get("hashes", {}).get("sha1") != old_hash:
                updates.append({
                    "filename": hashes[old_hash],
                    "project_id": new_version.get("project_id"),
                    "installed_hash": old_hash,
                    "latest_version": new_version.get("version_number"),
                    "update_url": primary.get("url"),
                    "update_filename": primary.get("filename"),
                    "update_sha1": primary.get("hashes", {}).get("sha1"),
                })

        return updates

    def apply_update(self, update: Dict, server_name: str, loader: str) -> bool:
        """
        Download an update's replacement file and remove the old one.

        `update` is one entry from check_updates(). Returns True on success.
        """
        target_dir = "plugins" if loader in ("paper", "purpur", "spigot", "bukkit") else "mods"
        dir_path = os.path.join(SERVERS_DIR, server_name, target_dir)
        old_path = os.path.join(dir_path, update["filename"])

        downloaded = self._download_file(
            update["update_url"], update["update_filename"],
            update.get("update_sha1"), dir_path,
        )
        if not downloaded:
            return False

        if os.path.exists(old_path) and os.path.abspath(old_path) != os.path.abspath(downloaded):
            try:
                os.remove(old_path)
            except OSError as exc:
                logger.warning("Could not remove old file %s: %s", old_path, exc)

        return True


def _normalize_id(value: str) -> str:
    return str(value).strip().lower().replace("_", "-")


# path -> (size, mtime_ns, sha1). Jars rarely change between update checks,
# and re-hashing a whole mods folder on every check is the slow part.
_sha1_cache: dict = {}
_sha1_cache_lock = threading.Lock()


def file_sha1(path: str) -> str:
    """SHA1 of a file, cached until its size or modification time changes."""
    stat = os.stat(path)
    key = (stat.st_size, stat.st_mtime_ns)
    with _sha1_cache_lock:
        cached = _sha1_cache.get(path)
    if cached and cached[0] == key:
        return cached[1]
    sha1 = hashlib.sha1()
    with open(path, "rb") as fp:
        for chunk in iter(lambda: fp.read(1024 * 1024), b""):
            sha1.update(chunk)
    digest = sha1.hexdigest()
    with _sha1_cache_lock:
        if len(_sha1_cache) > 2000:
            _sha1_cache.clear()
        _sha1_cache[path] = (key, digest)
    return digest


def install_missing_mods(
    client: "ModrinthClient",
    missing_mod_ids: List[str],
    server_name: str,
    mc_version: str,
    loader: str,
) -> Dict[str, List[str]]:
    """
    Resolve Fabric/Forge internal mod-ids (as extracted from a crash log) to
    real Modrinth projects and install them. Ids not covered by the static
    mod_id_resolver map are looked up via search() as a fallback.
    """
    result = {"installed": [], "failed": [], "unresolved": []}
    seen_slugs = set()

    for mod_id in missing_mod_ids:
        slug = mod_id_resolver.resolve_slug(mod_id)
        if not slug:
            try:
                hits = client.search(mod_id, mc_version=mc_version, loader=loader, limit=5).get("hits", [])
            except ModrinthException as exc:
                logger.warning("Search fallback failed for %s: %s", mod_id, exc)
                hits = []
            # Only an exact slug match: taking the first search hit dropped
            # an unrelated jar into mods/ whenever the id was not a slug.
            wanted = _normalize_id(mod_id)
            slug = next((hit["slug"] for hit in hits
                         if isinstance(hit, dict) and _normalize_id(hit.get("slug", "")) == wanted), None)

        if not slug:
            result["unresolved"].append(mod_id)
            continue
        if slug in seen_slugs:
            continue
        seen_slugs.add(slug)

        try:
            versions = client.get_versions(slug, mc_version=mc_version, loader=loader)
            if not versions:
                result["failed"].append(mod_id)
                continue
            path = client.download_mod(slug, server_name, mc_version, loader)
            if not path:
                result["failed"].append(mod_id)
                continue
            filename = os.path.basename(path)
            mod_install_tracker.record_install(server_name, slug, filename)
            result["installed"].append(f"{mod_id} -> {filename}")
        except ModrinthException as exc:
            logger.error("Failed installing resolved mod %s (%s): %s", mod_id, slug, exc)
            result["failed"].append(mod_id)

    return result
