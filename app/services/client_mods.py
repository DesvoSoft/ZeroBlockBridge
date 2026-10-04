"""Which of a server's mods players also need on their own game, and a zip
of those mods to hand out.

A modded server rejects clients that lack the mods adding blocks, items or
other registry content ("This server requires ... on your client"), and it
does not say which jars those are. Modrinth knows, per project:

    client_side: "required" | "optional" | "unsupported"

Each jar is identified by its SHA-1 through Modrinth; a jar Modrinth does
not know falls back to the `environment` field of its own fabric.mod.json.
"""

import json
import logging
import os
import zipfile
from dataclasses import dataclass
from typing import Optional

from app.core.constants import SERVERS_DIR
from app.services.modrinth import ModrinthException, file_sha1

logger = logging.getLogger(__name__)

REQUIRED = "required"     # players must install it
OPTIONAL = "optional"     # works without it; nicer with it (e.g. recipe viewers)
SERVER_ONLY = "server"    # does nothing on a client
UNKNOWN = "unknown"       # could not be determined: shared, to be safe

SIDE_LABELS = {
    REQUIRED: "Needed by players",
    OPTIONAL: "Optional for players",
    SERVER_ONLY: "Server only",
    UNKNOWN: "Unknown",
}
_PART_SUFFIX = ".part"


@dataclass(frozen=True)
class ClientMod:
    filename: str
    name: str
    side: str
    source: str   # "modrinth" | "jar" | ""


def _mods_dir(server_name: str) -> str:
    return os.path.join(SERVERS_DIR, server_name, "mods")


def _jar_info(path: str) -> tuple[Optional[str], Optional[str]]:
    """(name, side) from the jar's own fabric.mod.json; (None, None) when it
    has none or cannot be read. Only "server" and "client" are conclusive:
    "*" says where the mod can load, not whether a client must have it."""
    try:
        with zipfile.ZipFile(path) as jar:
            with jar.open("fabric.mod.json") as fh:
                # strict=False: mod authors put raw line breaks in descriptions.
                meta = json.loads(fh.read().decode("utf-8-sig"), strict=False)
    except (OSError, KeyError, ValueError, zipfile.BadZipFile) as e:
        logger.debug("No readable fabric.mod.json in %s: %s", os.path.basename(path), e)
        return None, None
    if not isinstance(meta, dict):
        return None, None
    environment = str(meta.get("environment", "*")).lower()
    side = SERVER_ONLY if environment == "server" else REQUIRED if environment == "client" else None
    name = meta.get("name") if isinstance(meta.get("name"), str) else None
    return name, side


def _modrinth_sides(client, hashes: dict) -> dict:
    """filename -> (title, side) for every jar Modrinth recognises."""
    versions = client._request("POST", "version_files", json_body={"hashes": list(hashes), "algorithm": "sha1"})
    if not isinstance(versions, dict):
        return {}
    project_of = {digest: version.get("project_id") for digest, version in versions.items()
                  if isinstance(version, dict) and version.get("project_id")}
    projects = {p.get("id"): p for p in client.get_projects(sorted(set(project_of.values()))) if isinstance(p, dict)}
    result = {}
    file_of_project = {}
    for digest, project_id in project_of.items():
        project = projects.get(project_id)
        if not project or digest not in hashes:
            continue
        side = {"required": REQUIRED, "optional": OPTIONAL, "unsupported": SERVER_ONLY}.get(
            project.get("client_side"), UNKNOWN)
        result[hashes[digest]] = (project.get("title") or hashes[digest], side)
        file_of_project[project_id] = hashes[digest]

    # A mod players must have drags its required dependencies along: a
    # library marked "optional" on its own (Fabric API, Balm) is not optional
    # for a client that has to load a mod built on it.
    requires = {}
    for digest, version in versions.items():
        filename = hashes.get(digest)
        if filename in result and isinstance(version, dict):
            requires[filename] = [
                file_of_project[dep.get("project_id")] for dep in version.get("dependencies") or []
                if isinstance(dep, dict) and dep.get("dependency_type") == "required"
                and dep.get("project_id") in file_of_project]
    pending = [name for name, (_title, side) in result.items() if side == REQUIRED]
    while pending:
        for dependency in requires.get(pending.pop(), []):
            title, side = result[dependency]
            if side != REQUIRED:
                result[dependency] = (title, REQUIRED)
                pending.append(dependency)
    return result


def classify_mods(server_name: str, client=None) -> list[ClientMod]:
    """Every jar in the server's mods folder with the side it is needed on,
    players' mods first. Blocking (hashes files, calls Modrinth): run it off
    the UI thread. Works offline, with less certainty."""
    mods_dir = _mods_dir(server_name)
    try:
        filenames = sorted(f for f in os.listdir(mods_dir) if f.lower().endswith(".jar"))
    except OSError:
        return []

    hashes = {}
    for filename in filenames:
        try:
            hashes[file_sha1(os.path.join(mods_dir, filename))] = filename
        except OSError as e:
            logger.warning("Could not hash %s: %s", filename, e)

    known = {}
    if client is not None and hashes:
        try:
            known = _modrinth_sides(client, hashes)
        except (ModrinthException, OSError, ValueError) as e:
            logger.warning("Modrinth lookup of client-side mods failed: %s", e)

    mods = []
    for filename in filenames:
        jar_name, jar_side = _jar_info(os.path.join(mods_dir, filename))
        if filename in known:
            title, side = known[filename]
            if side == UNKNOWN and jar_side:
                side = jar_side
            mods.append(ClientMod(filename, title, side, "modrinth"))
        elif jar_side:
            mods.append(ClientMod(filename, jar_name or filename, jar_side, "jar"))
        else:
            mods.append(ClientMod(filename, jar_name or filename, UNKNOWN, ""))
    order = {REQUIRED: 0, UNKNOWN: 1, OPTIONAL: 2, SERVER_ONLY: 3}
    return sorted(mods, key=lambda m: (order[m.side], m.name.lower()))


def mods_for_players(mods: list, include_optional: bool = True) -> list:
    """The jars to hand to players: required and unknown ones, plus the
    optional ones when asked."""
    wanted = {REQUIRED, UNKNOWN} | ({OPTIONAL} if include_optional else set())
    return [m for m in mods if m.side in wanted]


def readme_text(server_name: str, mc_version: str, loader: str, mods: list, address: str = "") -> str:
    loader_name = (loader or "").title() or "the same mod loader"
    lines = [
        f"Mods to join the Minecraft server '{server_name}'",
        "",
        f"Minecraft version: {mc_version}",
        f"Mod loader:        {loader_name}",
    ]
    if address:
        lines.append(f"Server address:    {address}")
    lines += [
        "",
        "How to install",
        f"1. Install {loader_name} for Minecraft {mc_version} (or use a launcher that does it for you).",
        "2. Copy every .jar from the 'mods' folder of this zip into your game's 'mods' folder",
        "   (on Windows: %appdata%\\.minecraft\\mods).",
        f"3. Start the game with the {loader_name} {mc_version} profile and join the server.",
        "",
        "Included mods",
    ]
    for mod in mods:
        note = {OPTIONAL: " (optional)", UNKNOWN: " (included to be safe)"}.get(mod.side, "")
        lines.append(f"- {mod.name}{note}  [{mod.filename}]")
    return "\r\n".join(lines) + "\r\n"


def build_client_pack(server_name: str, mods: list, dest_path: str, mc_version: str, loader: str,
                      address: str = "") -> str:
    """Write a zip with the given mods under mods/ and a README. Raises OSError."""
    mods_dir = _mods_dir(server_name)
    part_path = f"{dest_path}{_PART_SUFFIX}"
    try:
        with zipfile.ZipFile(part_path, "w", zipfile.ZIP_DEFLATED) as pack:
            pack.writestr("README.txt", readme_text(server_name, mc_version, loader, mods, address))
            for mod in mods:
                pack.write(os.path.join(mods_dir, mod.filename), arcname=f"mods/{mod.filename}")
        os.replace(part_path, dest_path)
    except BaseException:
        try:
            os.remove(part_path)
        except OSError:
            pass
        raise
    return dest_path
