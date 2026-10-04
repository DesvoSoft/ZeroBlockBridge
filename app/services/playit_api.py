import requests
import os
import time
import platform
import uuid
import logging
from typing import Dict, List, Optional
from app.core.app_config import AppConfig
from app.core.constants import CONFIG_DIR

logger = logging.getLogger(__name__)

class PlayitApiException(Exception):
    """Exception raised for API errors from Playit.gg.

    `status_code` is the HTTP status when the API answered (None for network
    or local errors), so callers branch on it instead of parsing the message.
    """

    def __init__(self, message: str, status_code: Optional[int] = None):
        super().__init__(message)
        self.status_code = status_code

    @property
    def is_auth_error(self) -> bool:
        return self.status_code in (401, 403)

class PlayitApiClient:
    def __init__(self):
        self.api_base = "https://api.playit.gg"
        self.session = requests.Session()
        self.session.headers["User-Agent"] = AppConfig.USER_AGENT
        self._secret_key = None
        self._agent_id = None
        self._proto_key = None
        self.is_read_only = False
        self.toml_path = os.path.join(CONFIG_DIR, "playit.toml")
        self.client_id = str(uuid.uuid4())
        # Consecutive 401/403 responses — reset on any success or new key.
        # Consumers (PlayitManager) use this to detect a dead secret and stop retrying.
        self.consecutive_auth_failures = 0

    def load_secret_key(self) -> bool:
        """Loads secret key from playit.toml. Returns True if successful."""
        if not os.path.exists(self.toml_path):
            return self._secret_key is not None
            
        mtime = os.path.getmtime(self.toml_path)
        if getattr(self, '_last_mtime', None) == mtime and self._secret_key:
            return True
            
        try:
            with open(self.toml_path, "r", encoding="utf-8") as f:
                content = f.read()
            import re
            match = re.search(r'secret_key\s*=\s*[\'"]?([a-zA-Z0-9_-]+)[\'"]?', content)
            if match:
                self._secret_key = match.group(1)
                self.session.headers["Authorization"] = f"agent-key {self._secret_key}"
                self._last_mtime = mtime
                # Reset identity so it fetches again
                self._agent_id = None
                self._proto_key = None
                self.consecutive_auth_failures = 0
                return True
        except Exception as e:
            logger.error("Failed to read playit.toml: %s", e)
        return False

    def _request(self, endpoint: str, json_data: dict = None, method: str = "POST") -> dict:
        """Helper to send requests to Playit API with error handling."""
        self.load_secret_key()
        if not self._secret_key:
            raise PlayitApiException("No secret key loaded. Cannot authenticate.")
            
        url = f"{self.api_base}/{endpoint.strip('/')}"
        headers = {
            "Authorization": f"agent-key {self._secret_key}",
            "User-Agent": AppConfig.USER_AGENT
        }
        try:
            response = self.session.request(method, url, json=json_data, headers=headers, timeout=10)
        except requests.RequestException as e:
            raise PlayitApiException(f"Network error communicating with Playit API: {e}")

        status = response.status_code
        try:
            data = response.json()
        except ValueError:
            data = None

        if status >= 400:
            # Count auth failures before anything else: a 401 with an HTML or
            # empty body used to fail JSON parsing first and never counted.
            if status in (401, 403):
                self.consecutive_auth_failures += 1
            if "AgentDisabledOverLimit" in response.text:
                raise PlayitApiException(
                    "AgentDisabledOverLimit: Agent limit reached. Delete old agents at playit.gg/dashboard", status)
            if "NotAllowedWithReadOnly" in response.text:
                self.is_read_only = True
                raise PlayitApiException(
                    "NotAllowedWithReadOnly: Account is in Guest mode (Read-Only). Use CLI for tunnel management.", status)
            body = data if isinstance(data, dict) else {}
            error_detail = body.get("error") or body.get("message") or body.get("detail") or response.text or "Unknown API error"
            raise PlayitApiException(f"Playit API returned HTTP {status}: {error_detail}", status)

        if not isinstance(data, dict):
            raise PlayitApiException(f"Invalid JSON response from Playit API (HTTP {status})", status)
        self.consecutive_auth_failures = 0
        return data

    def secret_rejected(self) -> bool:
        """True only when the API definitively rejects the stored secret (401/403).
        Network errors are inconclusive and return False so offline launches aren't blocked."""
        if not self._secret_key:
            self.load_secret_key()
        if not self._secret_key:
            return False
        try:
            resp = self.session.get(
                f"{self.api_base}/agents/rundata",
                headers={"Authorization": f"agent-key {self._secret_key}"},
                timeout=5,
            )
            return resp.status_code in (401, 403)
        except requests.RequestException as e:
            logger.debug("Secret validity check inconclusive: %s", e)
            return False

    def _get_platform_variant(self) -> str:
        """Agent platform variant reported at registration
        (windows-x86_64, linux-amd64, linux-aarch64, macos-*)."""
        machine = platform.machine().lower()
        sys_name = platform.system().lower()

        if sys_name == "windows":
            return "windows-x86_64"
        elif sys_name == "linux":
            if "arm64" in machine or "aarch64" in machine:
                return "linux-aarch64"
            return "linux-amd64"
        elif sys_name == "darwin":
            if "arm64" in machine or "aarch64" in machine:
                return "macos-aarch64"
            return "macos-amd64"

        return f"{sys_name}-{machine}"

    # --- Account Linking ---
    def link_account(self, setup_code: str, agent_name: str = "ZeroBlockBridge") -> bool:
        """Link to a playit account using a setup code from the third-party web flow.
        Returns True if linking succeeded and playit.toml was written.
        """
        os_name = platform.system().lower()
        if os_name == "darwin":
            os_name = "macos"

        payload = {
            "account_setup_code": setup_code,
            "agent_name": agent_name,
            "platform": os_name,
            "version_major": 0,
            "version_minor": 17,
            "version_patch": 1,
        }

        from app.core.app_config import AppConfig
        try:
            response = requests.post(
                AppConfig.PLAYIT_BRIDGE_URL,
                json=payload,
                timeout=20,
            )
            data = response.json()
        except requests.RequestException as e:
            raise PlayitApiException(f"Failed to connect to bridge: {e}")
        except ValueError:
            raise PlayitApiException(f"Invalid JSON from bridge (HTTP {response.status_code}): {response.text[:500]}", response.status_code)

        if response.status_code >= 400 or data.get("status") == "fail":
            logger.error("Bridge returned HTTP %d: %s", response.status_code, response.text)
            raise PlayitApiException(f"Bridge exchange failed (HTTP {response.status_code}): {response.text[:500]}", response.status_code)

        # Extract credentials
        result = data.get("data", data)
        secret_key = result.get("agent_secret_key") or result.get("secret_key")
        agent_id = result.get("agent_id")

        if not secret_key:
            logger.error("Bridge response body: %s", data)
            raise PlayitApiException(f"Bridge did not return a secret key: {data}")

        # Write playit.toml — critical persistence of the secret_key
        try:
            os.makedirs(os.path.dirname(self.toml_path), exist_ok=True)
            with open(self.toml_path, "w", encoding="utf-8") as f:
                f.write(f'secret_key = "{secret_key}"\n')
            if platform.system() != "Windows":
                os.chmod(self.toml_path, 0o600)
        except OSError as e:
            raise PlayitApiException(
                f"Linked successfully but could not write {self.toml_path}: {e}. "
                "Close any program using this file and try again."
            )

        self._secret_key = secret_key
        self._agent_id = agent_id
        self.session.headers["Authorization"] = f"agent-key {secret_key}"
        self.consecutive_auth_failures = 0
        logger.info("Successfully linked playit account (Agent ID: %s)", agent_id)
        return True

    # --- Agent Info ---
    def get_agent_id(self) -> Optional[str]:
        """Retrieves and caches the agent_id. Returns None if unavailable."""
        if self._agent_id:
            return self._agent_id
            
        try:
            data = self._request("agents/rundata")
            if data.get("status") == "success":
                self._agent_id = data.get("data", {}).get("agent_id")
                return self._agent_id
        except PlayitApiException as e:
            logger.warning("Failed to get agent id via rundata: %s", e)
            
        # Fallback: try tunnels/list to see if we can find the agent_id there
        try:
            data = self._request("tunnels/list", json_data={"agent_id": None})
            if data.get("status") == "success":
                tunnels = data.get("data", {}).get("tunnels", [])
                if tunnels:
                    self._agent_id = tunnels[0].get("origin", {}).get("data", {}).get("agent_id")
                    if self._agent_id:
                        return self._agent_id
        except Exception as e:
            logger.warning("Fallback agent_id detection failed: %s", e)
        return None

    def get_agent_rundata(self) -> dict:
        """Returns full agent rundata including agent_id."""
        data = self._request("agents/rundata")
        if data.get("status") == "success":
            self._agent_id = data["data"]["agent_id"]
            agent_type = data["data"].get("agent_type")
            logger.info("Agent type from rundata: %s", agent_type)
            return data["data"]
        raise PlayitApiException(f"Failed to get agent rundata: {data}")

    def proto_register(self) -> Optional[str]:
        """Register client protocol version with the playit server."""
        os_name = platform.system().lower()
        if os_name == "darwin":
            os_name = "macos"

        proto_data = {
            "agent_version": {
                "official": True,
                "details_website": None,
                "variant": self._get_platform_variant(),
                "version": {
                    "platform": os_name,
                    "version": "1.0.4",
                },
            },
            "client_addr": "0.0.0.0:0",
            "tunnel_addr": "0.0.0.0:0",
        }

        data = self._request("proto/register", json_data=proto_data)
        if data.get("status") == "success":
            self._proto_key = data.get("data", {}).get("key")
            return self._proto_key
        return None

    def initialize(self) -> bool:
        """Load secret and get agent ID for API session.
        Returns True if the API session is ready."""
        if not self.load_secret_key():
            return False

        try:
            self.get_agent_rundata()
            return True
        except PlayitApiException as e:
            if self.is_read_only:
                logger.info("Playit API initialized in Guest mode (Read-Only).")
                return True
            logger.error("Playit API initialization failed: %s", e)
            return False

    # --- Tunnel Management ---
    def list_account_tunnels(self) -> List[Dict]:
        """Returns all tunnels on the account, including ones owned by other
        (possibly dead) agents. agent_id=None makes the API return the full list."""
        data = self._request("tunnels/list", json_data={"agent_id": None})
        if data.get("status") == "success":
            return data.get("data", {}).get("tunnels", [])
        return []

    def list_tunnels(self) -> List[Dict]:
        """Returns a list of all tunnels for the agent."""
        agent_id = self.get_agent_id()
        if not agent_id:
            return []
        data = self._request("tunnels/list", json_data={"agent_id": agent_id})
        if data.get("status") == "success":
            return data.get("data", {}).get("tunnels", [])
        return []

    def get_tunnel_address(self, tunnel_data: dict) -> Optional[str]:
        """Extract the full connectable address from tunnel API data.
        Soporta: assigned_domain directo (AgentTunnel), connect_addresses (v1 web),
        y alloc.* (legacy).
        Returns 'domain:port' string or None."""

        # AgentTunnel format: assigned_domain + port
        domain = tunnel_data.get("assigned_domain")
        if domain:
            local_port = tunnel_data.get("local_port")
            if local_port:
                return f"{domain}:{local_port}"
            return domain

        # Web API format: connect_addresses
        connect_addrs = tunnel_data.get("connect_addresses", [])
        if connect_addrs:
            for entry in connect_addrs:
                addr = entry.get("value", {}).get("address")
                port = entry.get("value", {}).get("default_port")
                if addr:
                    return f"{addr}:{port}" if port else addr

        # Legacy format: alloc.data
        alloc = tunnel_data.get("alloc", {})
        if alloc.get("status") == "pending":
            return None
        alloc_data = alloc.get("data", {})

        public_dns = alloc_data.get("address", {}).get("public_dns") if isinstance(alloc_data.get("address"), dict) else None
        if public_dns:
            if ":" in public_dns:
                return public_dns
            port_start = alloc_data.get("port_start")
            if port_start:
                return f"{public_dns}:{port_start}"
            return public_dns

        domain = alloc_data.get("assigned_domain")
        if not domain:
            return None
        port_start = alloc_data.get("port_start")
        if port_start:
            return f"{domain}:{port_start}"
        return domain
    def tunnel_address_for_port(self, local_port: int) -> Optional[str]:
        """Public address of the tunnel that forwards to `local_port`, or
        None when no tunnel reports that port (or the API call fails)."""
        try:
            tunnels = self.list_tunnels()
        except PlayitApiException:
            return None
        for tunnel in tunnels:
            if not isinstance(tunnel, dict):
                continue
            origin = (tunnel.get("origin") or {}).get("data") or {}
            port = tunnel.get("local_port") or origin.get("local_port")
            try:
                matches = int(port) == int(local_port)
            except (TypeError, ValueError):
                matches = False
            if matches:
                address = self.get_tunnel_address(tunnel)
                if address:
                    return address
        return None

    def get_tunnels(self) -> List[str]:
        """Public addresses of all assigned tunnels as 'domain:port' strings;
        empty when none are assigned or the API call fails."""
        try:
            tunnels = self.list_tunnels()
            addresses = []
            for t in tunnels:
                addr = self.get_tunnel_address(t)
                if addr:
                    addresses.append(addr)
            return addresses
        except PlayitApiException:
            return []

    def create_tunnel(self, port: int = 25565, tunnel_type: str = "minecraft-java", proxy_protocol: bool = False) -> Dict:
        agent_id = self.get_agent_id()
        if not agent_id:
            raise PlayitApiException("Cannot create tunnel: no agent_id available. Ensure playit is linked.")
        import random
        import string
        suffix = ''.join(random.choices(string.ascii_lowercase + string.digits, k=4))

        tunnel_data = {
            "name": f"{tunnel_type}_{suffix}",
            "tunnel_type": tunnel_type,
            "port_type": "tcp",
            "port_count": 1,
            "enabled": True,
            "origin": {
                "type": "agent",
                "data": {
                    "agent_id": agent_id,
                    "local_ip": "127.0.0.1",
                    "local_port": port,
                },
            },
            "alloc": {
                "type": "region",
                "details": {"region": "global"},
            },
            "proxy_protocol": None,
            "firewall_id": None,
        }

        data = self._request("tunnels/create", json_data=tunnel_data)
        if data.get("status") != "success":
            raise PlayitApiException(f"Failed to create tunnel: {data}")

        tunnel = data.get("data", {})
        tunnel_id = tunnel.get("id")
        if not tunnel_id:
            raise PlayitApiException("Tunnel creation returned success but no ID.")

        # Try address directly from create response
        address = self.get_tunnel_address(tunnel)
        if address:
            logger.info("Tunnel %s assigned to %s", tunnel_id, address)
            return tunnel

        # Poll until assigned (typically takes 5-10s)
        logger.info("Tunnel %s pending, polling...", tunnel_id)
        for _ in range(15):
            time.sleep(1)
            tunnels = self.list_tunnels()
            for t in tunnels:
                if t.get("id") == tunnel_id:
                    address = self.get_tunnel_address(t)
                    if address:
                        logger.info("Tunnel %s assigned to %s", tunnel_id, address)
                        return t

        logger.warning("Tunnel %s remained pending after 15s.", tunnel_id)
        return tunnel

    def delete_tunnel(self, tunnel_id: str) -> bool:
        """Deletes a tunnel by ID using v2 API."""
        try:
            data = self._request("tunnels/delete", json_data={"tunnel_id": tunnel_id})
            if data.get("status") == "success":
                return True
            return False
        except PlayitApiException as e:
            if e.status_code == 401:
                logger.warning("Tunnel %s already inaccessible (401).", tunnel_id)
                return True
            raise

    def delete_agent(self) -> bool:
        """Deletes the current agent from the account using v2 API."""
        try:
            agent_id = self._agent_id
            if not agent_id:
                try:
                    agent_id = self.get_agent_id()
                except PlayitApiException as e:
                    logger.warning("Could not fetch agent_id for deletion: %s", e)

            if not agent_id:
                logger.warning("Cannot delete agent: No agent_id found.")
                return False

            data = self._request("agents/delete", json_data={"agent_id": agent_id})
            if data.get("status") == "success":
                return True
            return False
        except PlayitApiException as e:
            if e.status_code == 401:
                logger.warning("Agent deletion failed with 401. Your key might be read-only or revoked.")
                return False
            logger.error("Error during agent deletion: %s", e)
            return False
        except Exception as e:
            logger.error("Unexpected error during agent deletion: %s", e)
            return False



