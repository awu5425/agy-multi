"""
agy_multi.manager
ProfileManager handles lifecycle, authentication status, and execution of isolated agy profiles.
"""

import re
import os
import sys
import math
import json
import time
import signal
import shutil
import sqlite3
import subprocess
import logging
import threading
import urllib.parse
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Dict, Any, Optional, List, Tuple

from .utils import (
    sync_profile_environment,
    inherit_profile_config,
    inspect_token_file,
    evaluate_token_expiry,
    get_profile_active_pids,
    extract_cid_from_args,
    inspect_agy_process_conversations,
    detect_real_home,
    detect_project_name,
    resolve_herdr_context,
    find_process_running_conversation,
    format_terminal_title,
    set_terminal_pane_title,
    file_lock,
    is_process_alive,
    interrupt_process,
    build_profile_env,
    find_orca_binary,
    find_agy_binary,
    restore_terminal,
    secure_write_json,
    secure_write_bytes,
    BOLD, GREEN, YELLOW, RED, CYAN, RESET
)

logger = logging.getLogger("agy_multi.manager")

_REGISTRY_LOCKS_GUARD = threading.Lock()
_REGISTRY_THREAD_LOCKS: Dict[str, threading.Lock] = {}


def _get_registry_thread_lock(registry_path: Path) -> threading.Lock:
    key = str(registry_path.resolve())
    with _REGISTRY_LOCKS_GUARD:
        lock = _REGISTRY_THREAD_LOCKS.get(key)
        if lock is None:
            lock = threading.Lock()
            _REGISTRY_THREAD_LOCKS[key] = lock
        return lock


class ProfileManager:
    ALLOWED_CONFIG_KEYS = {
        "min_buffer_pct": (int, float),
        "on_no_target": str,
        "auto_relay": bool,
    }
    VALID_ON_NO_TARGET = {"pause", "burn_buffer"}

    def __init__(self, base_dir: Optional[Path] = None, real_home: Optional[Path] = None):
        self.real_home = real_home or self._detect_real_home()
        self.base_dir = base_dir or (self.real_home / ".gemini-profiles")
        self.registry_file = self.base_dir / "accounts.json"
        self._ensure_initialized()

    @staticmethod
    def _detect_real_home() -> Path:
        return detect_real_home()

    def _ensure_profile_links(self, profile_dir: Path) -> None:
        """Ensures profile environment links and configs are synchronized (NTFS junction & symlink safe)."""
        sync_profile_environment(profile_dir, self.real_home)


    def _ensure_initialized(self) -> None:
        self.base_dir.mkdir(parents=True, exist_ok=True)
        try:
            self.base_dir.chmod(0o700)
        except OSError:
            pass
        if not self.registry_file.exists():
            self._save_registry({"profiles": []})

    @contextmanager
    def _registry_lock(self):
        """Serialize registry read-modify-write across both threads and OS processes."""
        tlock = _get_registry_thread_lock(self.registry_file)
        lock_file = self.base_dir / "accounts.lock"
        with tlock:
            with file_lock(lock_file, timeout=10.0):
                yield

    def _load_registry(self, strict: bool = False) -> Dict[str, Any]:
        if not self.registry_file.exists():
            return {"profiles": []}
        try:
            with open(self.registry_file, "r", encoding="utf-8") as f:
                data = json.load(f)
            if not isinstance(data, dict):
                raise ValueError(f"Expected JSON object in {self.registry_file}, got {type(data).__name__}")
            return data
        except Exception as exc:
            logger.error("Failed to load profile registry %s: %s", self.registry_file, exc)
            if strict:
                raise RuntimeError(
                    f"Refusing to overwrite unreadable registry {self.registry_file}: {exc}"
                ) from exc
            return {"profiles": []}

    def _save_registry(self, data: Dict[str, Any]) -> None:
        secure_write_json(self.registry_file, data, mode=0o600)

    def get_config(self) -> Dict[str, Any]:
        registry = self._load_registry()
        defaults = {
            "min_buffer_pct": 0.0,
            "on_no_target": "pause",
            "auto_relay": True,
        }
        cfg = registry.get("config", {})
        defaults.update(cfg)
        return defaults

    def update_config(self, **kwargs) -> Dict[str, Any]:
        schema_hint = (
            "Allowed keys: min_buffer_pct (number 0..100), "
            "on_no_target ('pause' | 'burn_buffer'), auto_relay (bool)."
        )
        if not kwargs:
            raise ValueError(f"At least one configuration key is required. {schema_hint}")

        validated: Dict[str, Any] = {}
        for k, v in kwargs.items():
            if k not in self.ALLOWED_CONFIG_KEYS:
                raise ValueError(f"Unknown or unauthorized configuration key: '{k}'. {schema_hint}")
            if v is None:
                raise ValueError(f"Configuration key '{k}' cannot be null. {schema_hint}")

            if k == "min_buffer_pct":
                if isinstance(v, bool):
                    raise ValueError(f"Invalid type for 'min_buffer_pct': expected number (0..100), got bool ({v}).")
                if isinstance(v, (int, float, str)):
                    try:
                        v = float(v)
                    except (ValueError, TypeError):
                        raise ValueError(f"Invalid numeric value for 'min_buffer_pct': {v!r}. Expected 0.0..100.0.")
                else:
                    raise ValueError(f"Invalid type for 'min_buffer_pct': expected number, got {type(v).__name__}.")
                if math.isnan(v) or math.isinf(v) or not (0.0 <= v <= 100.0):
                    raise ValueError(f"min_buffer_pct must be between 0.0 and 100.0 (finite number), got {v}.")
            elif k == "auto_relay":
                if isinstance(v, bool):
                    pass
                elif isinstance(v, str) and v.strip().lower() in ("true", "1", "yes", "false", "0", "no"):
                    v = v.strip().lower() in ("true", "1", "yes")
                else:
                    raise ValueError(
                        f"Invalid value for 'auto_relay': {v!r}. Expected boolean (true/false)."
                    )
            elif k == "on_no_target":
                if not isinstance(v, str) or v not in self.VALID_ON_NO_TARGET:
                    raise ValueError(
                        f"on_no_target must be one of {sorted(self.VALID_ON_NO_TARGET)}, got {v!r}."
                    )
            validated[k] = v

        with self._registry_lock():
            registry = self._load_registry(strict=True)
            cfg = registry.get("config", {})
            cfg.update(validated)
            registry["config"] = cfg
            self._save_registry(registry)
        return self.get_config()

    _PEER_ID_RE = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9_-]{0,39}$")

    @classmethod
    def validate_peer_id(cls, peer_id: str) -> str:
        pid = str(peer_id or "").strip()
        if not cls._PEER_ID_RE.match(pid):
            raise ValueError(
                f"Invalid peer ID '{peer_id}': must be 1-40 chars of letters, digits, '-' or '_' starting with alphanumeric."
            )
        return pid

    @staticmethod
    def normalize_peer_url(url: str) -> str:
        raw = str(url or "").strip()
        if not raw:
            raise ValueError("Peer URL is required.")
        if "://" not in raw:
            raw = "http://" + raw
        parsed = urllib.parse.urlsplit(raw)
        if parsed.scheme not in ("http", "https") or not parsed.netloc:
            raise ValueError(f"Invalid peer URL '{url}': only http:// and https:// with a valid host are allowed.")
        path = parsed.path.rstrip("/")
        if path.endswith("/api/usage/export"):
            path = path[: -len("/api/usage/export")]
        elif path.endswith("/api/peers/push"):
            path = path[: -len("/api/peers/push")]
        return urllib.parse.urlunsplit((parsed.scheme, parsed.netloc, path, "", ""))

    def get_remote_cache_dir(self) -> Path:
        cache_dir = self.base_dir / "remote_usage_cache"
        cache_dir.mkdir(parents=True, exist_ok=True)
        try:
            cache_dir.chmod(0o700)
        except OSError:
            pass
        return cache_dir

    def list_remote_peers(self, include_tokens: bool = False) -> List[Dict[str, Any]]:
        registry = self._load_registry()
        raw_peers = registry.get("remote_peers", [])
        if not isinstance(raw_peers, list):
            return []
        peers: List[Dict[str, Any]] = []
        for entry in raw_peers:
            if not isinstance(entry, dict) or not entry.get("id") or not entry.get("url"):
                continue
            item = {
                "id": str(entry["id"]),
                "label": str(entry.get("label") or entry["id"]),
                "url": str(entry["url"]),
                "enabled": bool(entry.get("enabled", True)),
                "timeout": float(entry.get("timeout", 3.0)),
                "has_token": bool(entry.get("token")),
                "default_account": str(entry.get("default_account") or ""),
            }
            if include_tokens:
                item["token"] = entry.get("token") or ""
            peers.append(item)
        return peers

    def add_remote_peer(
        self,
        peer_id: str,
        url: str,
        label: Optional[str] = None,
        token: Optional[str] = None,
        enabled: bool = True,
        timeout: float = 3.0,
        default_account: Optional[str] = None,
    ) -> Dict[str, Any]:
        pid = self.validate_peer_id(peer_id)
        norm_url = self.normalize_peer_url(url)
        try:
            timeout_val = float(timeout)
        except (ValueError, TypeError):
            raise ValueError(f"Invalid timeout: {timeout}")
        if not (0.5 <= timeout_val <= 30.0):
            raise ValueError(f"Peer timeout must be between 0.5 and 30.0 seconds, got {timeout_val}")

        with self._registry_lock():
            registry = self._load_registry(strict=True)
            raw_peers = registry.get("remote_peers", [])
            if not isinstance(raw_peers, list):
                raw_peers = []

            existing = next((p for p in raw_peers if isinstance(p, dict) and p.get("id") == pid), None)
            entry = {
                "id": pid,
                "label": (label or (existing.get("label") if existing else None) or pid).strip(),
                "url": norm_url,
                "enabled": bool(enabled),
                "timeout": timeout_val,
            }
            if token is not None:
                if token.strip():
                    entry["token"] = token.strip()
            elif existing and existing.get("token"):
                entry["token"] = existing["token"]

            if default_account is not None:
                if default_account.strip():
                    entry["default_account"] = default_account.strip()
            elif existing and existing.get("default_account"):
                entry["default_account"] = existing["default_account"]

            if existing is not None:
                raw_peers = [entry if (isinstance(p, dict) and p.get("id") == pid) else p for p in raw_peers]
            else:
                raw_peers.append(entry)

            registry["remote_peers"] = raw_peers
            self._save_registry(registry)
        return {
            "id": entry["id"],
            "label": entry["label"],
            "url": entry["url"],
            "enabled": entry["enabled"],
            "timeout": entry["timeout"],
            "has_token": bool(entry.get("token")),
            "default_account": entry.get("default_account", ""),
        }

    def remove_remote_peer(self, peer_id: str, purge_cache: bool = True) -> bool:
        pid = self.validate_peer_id(peer_id)
        with self._registry_lock():
            registry = self._load_registry(strict=True)
            raw_peers = registry.get("remote_peers", [])
            if not isinstance(raw_peers, list):
                return False
            new_peers = [p for p in raw_peers if not (isinstance(p, dict) and p.get("id") == pid)]
            if len(new_peers) == len(raw_peers):
                return False
            registry["remote_peers"] = new_peers
            self._save_registry(registry)
        if purge_cache:
            cache_file = self.base_dir / "remote_usage_cache" / f"{pid}.json"
            try:
                cache_file.unlink(missing_ok=True)
            except OSError:
                pass
        return True

    def ensure_push_peer(
        self,
        peer_id: str,
        label: Optional[str] = None,
        default_account: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Register or preserve a remote peer entry receiving push snapshots."""
        pid = self.validate_peer_id(peer_id)
        with self._registry_lock():
            registry = self._load_registry(strict=True)
            raw_peers = registry.get("remote_peers", [])
            if not isinstance(raw_peers, list):
                raw_peers = []

            existing = next((p for p in raw_peers if isinstance(p, dict) and p.get("id") == pid), None)
            if existing is not None:
                entry = dict(existing)
                if not entry.get("label") and label:
                    entry["label"] = label.strip()
                if default_account is not None:
                    if default_account.strip():
                        entry["default_account"] = default_account.strip()
                    else:
                        entry.pop("default_account", None)
                raw_peers = [entry if (isinstance(p, dict) and p.get("id") == pid) else p for p in raw_peers]
            else:
                entry = {
                    "id": pid,
                    "label": (label or pid).strip(),
                    "url": f"push://{pid}",
                    "enabled": True,
                    "timeout": 3.0,
                }
                if default_account is not None and default_account.strip():
                    entry["default_account"] = default_account.strip()
                raw_peers.append(entry)

            registry["remote_peers"] = raw_peers
            self._save_registry(registry)

        return {
            "id": str(entry["id"]),
            "label": str(entry.get("label") or entry["id"]),
            "url": str(entry["url"]),
            "enabled": bool(entry.get("enabled", True)),
            "timeout": float(entry.get("timeout", 3.0)),
            "has_token": bool(entry.get("token")),
            "default_account": str(entry.get("default_account") or ""),
        }

    def save_push_target(
        self,
        hub_url: str,
        peer_id: str,
        label: Optional[str] = None,
        token: Optional[str] = None,
        timeout: float = 10.0,
    ) -> Dict[str, Any]:
        """Persist outbound push destination with 0600 permissions so schedules need no CLI secrets."""
        pid = self.validate_peer_id(peer_id)
        norm_url = self.normalize_peer_url(hub_url)
        try:
            timeout_val = float(timeout)
        except (ValueError, TypeError):
            raise ValueError(f"Invalid timeout: {timeout}")
        if not (0.5 <= timeout_val <= 60.0):
            raise ValueError(f"Push timeout must be between 0.5 and 60.0 seconds, got {timeout_val}")

        existing = self.load_push_target() or {}
        entry: Dict[str, Any] = {
            "hub_url": norm_url,
            "peer_id": pid,
            "label": (label or existing.get("label") or pid).strip(),
            "timeout": timeout_val,
        }
        if token is not None:
            if token.strip():
                entry["token"] = token.strip()
        elif existing.get("token"):
            entry["token"] = existing["token"]

        target_file = self.base_dir / "push_target.json"
        self.base_dir.mkdir(parents=True, exist_ok=True)
        secure_write_json(target_file, entry, mode=0o600)
        return {
            "hub_url": entry["hub_url"],
            "peer_id": entry["peer_id"],
            "label": entry["label"],
            "timeout": entry["timeout"],
            "has_token": bool(entry.get("token")),
        }

    def load_push_target(self) -> Optional[Dict[str, Any]]:
        """Load persisted outbound push target configuration, if present."""
        target_file = self.base_dir / "push_target.json"
        if not target_file.is_file():
            return None
        try:
            with open(target_file, "r", encoding="utf-8") as f:
                data = json.load(f)
            if isinstance(data, dict) and data.get("hub_url") and data.get("peer_id"):
                return data
        except Exception:
            pass
        return None

    def get_profile_dir(self, profile_name: str) -> Path:
        return self.base_dir / profile_name

    def get_token_path(self, profile_name: str) -> Path:
        return self.get_profile_dir(profile_name) / ".gemini" / "antigravity-cli" / "antigravity-oauth-token"

    @staticmethod
    def _profile_sort_key(profile: Dict[str, Any]) -> tuple:
        """Sort numeric profile IDs numerically ahead of non-numeric custom IDs."""
        pid = str(profile.get("id", ""))
        if pid.isdigit():
            return (0, int(pid), "")
        return (1, 0, pid)

    def list_profiles(self) -> List[Dict[str, Any]]:
        registry = self._load_registry()
        results = []
        raw_profiles = registry.get("profiles", [])
        try:
            sorted_profiles = sorted(raw_profiles, key=self._profile_sort_key)
        except Exception:
            sorted_profiles = raw_profiles
        for p in sorted_profiles:
            name = p.get("name")
            pdir = self.get_profile_dir(name)
            token_file = self.get_token_path(name)
            auth_info = inspect_token_file(token_file)
            pids = get_profile_active_pids(pdir)

            item = dict(p)
            item["profile_dir"] = str(pdir)
            item["auth"] = auth_info
            item["active_pids"] = pids
            results.append(item)
        return results

    def find_profile(self, identifier: str) -> Optional[Dict[str, Any]]:
        identifier = str(identifier).strip().lower()
        profiles = self.list_profiles()
        for p in profiles:
            if str(p.get("id")).lower() == identifier:
                return p
            if p.get("name", "").lower() == identifier:
                return p
            if p.get("email", "").lower() == identifier:
                return p
        return None

    def add_profile(
        self,
        name: str,
        email: str,
        description: str = "",
        custom_id: Optional[str] = None,
        inherit_from: Optional[str] = None,
        inherit_mcp: bool = True,
        inherit_skills: bool = True,
        inherit_plugins: bool = True,
        inherit_settings: bool = True,
        inherit_hooks: bool = True,
        copy_mode: bool = False,
    ) -> Dict[str, Any]:
        with self._registry_lock():
            registry = self._load_registry(strict=True)
            profiles = registry.get("profiles", [])

            # Validate unique name
            for p in profiles:
                if p.get("name") == name:
                    raise ValueError(f"Profile with name '{name}' already exists.")

            # Determine ID
            if custom_id is not None:
                new_id = str(custom_id)
            else:
                existing_ids = [int(p["id"]) for p in profiles if str(p.get("id", "")).isdigit()]
                new_id = str(max(existing_ids, default=0) + 1)

            new_profile = {
                "id": new_id,
                "name": name,
                "email": email.strip(),
                "description": description.strip(),
                "created_at": datetime.now().isoformat(),
            }

            # Initialize profile directory & symlinks
            pdir = self.get_profile_dir(name)
            self._ensure_profile_links(pdir)

            # Handle configuration inheritance if requested
            if inherit_from:
                if inherit_from.lower() == "host":
                    src_gemini = self.real_home / ".gemini"
                else:
                    src_p = self.find_profile(inherit_from)
                    if not src_p:
                        raise ValueError(f"Source profile '{inherit_from}' for inheritance not found.")
                    src_gemini = self.get_profile_dir(src_p["name"]) / ".gemini"

                if src_gemini.is_dir():
                    inherit_report = inherit_profile_config(
                        pdir,
                        src_gemini,
                        inherit_mcp=inherit_mcp,
                        inherit_skills=inherit_skills,
                        inherit_plugins=inherit_plugins,
                        inherit_settings=inherit_settings,
                        inherit_hooks=inherit_hooks,
                        copy_mode=copy_mode,
                    )
                    new_profile["inherited_from"] = inherit_from
                    new_profile["inheritance_report"] = inherit_report

            profiles.append(new_profile)
            try:
                profiles = sorted(profiles, key=self._profile_sort_key)
            except Exception:
                pass
            registry["profiles"] = profiles
            self._save_registry(registry)
        return new_profile

    def inherit_profile_config(
        self,
        target_name_or_id: str,
        source: str = "host",
        inherit_mcp: bool = True,
        inherit_skills: bool = True,
        inherit_plugins: bool = True,
        inherit_settings: bool = True,
        inherit_hooks: bool = True,
        copy_mode: bool = False,
    ) -> Dict[str, Any]:
        """Inherits or syncs non-credential configuration from source (host or profile) to target."""
        target = self.find_profile(target_name_or_id)
        if not target:
            raise ValueError(f"Target profile '{target_name_or_id}' not found.")
        tgt_dir = self.get_profile_dir(target["name"])

        if source.lower() == "host":
            src_gemini = self.real_home / ".gemini"
        else:
            src_p = self.find_profile(source)
            if not src_p:
                raise ValueError(f"Source profile '{source}' not found.")
            src_gemini = self.get_profile_dir(src_p["name"]) / ".gemini"

        if not src_gemini.is_dir():
            raise ValueError(f"Source configuration directory does not exist: {src_gemini}")

        report = inherit_profile_config(
            tgt_dir,
            src_gemini,
            inherit_mcp=inherit_mcp,
            inherit_skills=inherit_skills,
            inherit_plugins=inherit_plugins,
            inherit_settings=inherit_settings,
            inherit_hooks=inherit_hooks,
            copy_mode=copy_mode,
        )

        # Update registry with inheritance metadata
        with self._registry_lock():
            registry = self._load_registry(strict=True)
            for p in registry.get("profiles", []):
                if str(p.get("id")) == str(target["id"]):
                    p["inherited_from"] = source
                    break
            self._save_registry(registry)

        return report

    def clone_profile(
        self,
        source_identifier: str,
        new_name: str,
        new_email: str,
        description: str = "",
        custom_id: Optional[str] = None,
        inherit_mcp: bool = True,
        inherit_skills: bool = True,
        inherit_plugins: bool = True,
        inherit_settings: bool = True,
        inherit_hooks: bool = True,
        copy_mode: bool = True,
    ) -> Dict[str, Any]:
        """Clones non-credential configs, skills, plugins, and MCP from an existing profile into a new profile."""
        src_p = self.find_profile(source_identifier)
        if not src_p:
            raise ValueError(f"Source profile '{source_identifier}' not found.")

        desc = description or f"Cloned from [{src_p['id']}] {src_p['name']}"
        new_profile = self.add_profile(
            name=new_name,
            email=new_email,
            description=desc,
            custom_id=custom_id,
            inherit_from=src_p["name"],
            inherit_mcp=inherit_mcp,
            inherit_skills=inherit_skills,
            inherit_plugins=inherit_plugins,
            inherit_settings=inherit_settings,
            inherit_hooks=inherit_hooks,
            copy_mode=copy_mode,
        )
        return new_profile

    def update_profile(
        self,
        identifier: str,
        new_name: Optional[str] = None,
        new_email: Optional[str] = None,
        new_description: Optional[str] = None,
        region_restricted: Optional[bool] = None
    ) -> Dict[str, Any]:
        registry = self._load_registry()
        profiles = registry.get("profiles", [])
        target = None
        target_idx = -1

        identifier = str(identifier).strip().lower()
        for idx, p in enumerate(profiles):
            if str(p.get("id")).lower() == identifier or p.get("name", "").lower() == identifier:
                target = p
                target_idx = idx
                break

        if target is None:
            raise ValueError(f"Profile '{identifier}' not found.")

        old_name = target["name"]

        if new_name and new_name != old_name:
            # Check unique
            for p in profiles:
                if p != target and p.get("name") == new_name:
                    raise ValueError(f"Profile with name '{new_name}' already exists.")
            old_dir = self.get_profile_dir(old_name)
            new_dir = self.get_profile_dir(new_name)
            if old_dir.exists():
                old_dir.rename(new_dir)
            target["name"] = new_name
            # re-sync environment for new dir
            sync_profile_environment(new_dir, self.real_home)

        if new_email is not None:
            target["email"] = new_email.strip()

        if new_description is not None:
            target["description"] = new_description.strip()

        if region_restricted is not None:
            target["region_restricted"] = bool(region_restricted)

        profiles[target_idx] = target
        try:
            profiles = sorted(profiles, key=self._profile_sort_key)
        except Exception:
            pass
        registry["profiles"] = profiles
        self._save_registry(registry)
        return target

    def _set_profile_bool_flag(self, identifier: str, field: str, value: bool) -> Dict[str, Any]:
        with self._registry_lock():
            registry = self._load_registry(strict=True)
            profiles = registry.get("profiles", [])
            norm = str(identifier).strip().lower()
            for idx, p in enumerate(profiles):
                if str(p.get("id")).lower() == norm or p.get("name", "").lower() == norm:
                    p[field] = bool(value)
                    profiles[idx] = p
                    registry["profiles"] = profiles
                    self._save_registry(registry)
                    return p
            raise ValueError(f"Profile '{identifier}' not found.")

    def set_quota_status(self, identifier: str, weekly_exhausted: bool = True) -> Dict[str, Any]:
        """Sets the weekly quota exhausted flag for a profile."""
        return self._set_profile_bool_flag(identifier, "weekly_quota_exhausted", weekly_exhausted)

    def set_show_on_dashboard(self, identifier: str, shown: bool) -> Dict[str, Any]:
        """Remember whether this profile's quota is drawn on the dashboard."""
        return self._set_profile_bool_flag(identifier, "show_on_dashboard", shown)

    def remove_profile(self, identifier: str, delete_data: bool = False) -> Dict[str, Any]:
        """
        Removes a profile from the registry (refusing if active processes are running).
        Keeps the on-disk profile directory intact unless delete_data=True.
        """
        with self._registry_lock():
            registry = self._load_registry(strict=True)
            profiles = registry.get("profiles", [])
            norm = str(identifier).strip().lower()
            target_idx = None
            for idx, p in enumerate(profiles):
                if str(p.get("id")).lower() == norm or p.get("name", "").lower() == norm:
                    target_idx = idx
                    break
            if target_idx is None:
                raise ValueError(f"Profile '{identifier}' not found.")

            target = profiles[target_idx]
            pdir = self.get_profile_dir(target["name"])
            active_pids = get_profile_active_pids(pdir)
            if active_pids:
                raise ValueError(
                    f"Profile '{target['name']}' (ID: {target['id']}) has active processes "
                    f"({', '.join(map(str, active_pids))}). Stop them before removing."
                )

            removed = profiles.pop(target_idx)
            registry["profiles"] = profiles
            self._save_registry(registry)

        data_deleted = False
        if delete_data and pdir.exists():
            resolved_base = self.base_dir.resolve()
            resolved_pdir = pdir.resolve()
            if resolved_pdir.parent == resolved_base and resolved_pdir != resolved_base:
                shutil.rmtree(resolved_pdir)
                data_deleted = True

        result = dict(removed)
        result["profile_dir"] = str(pdir)
        result["data_deleted"] = data_deleted
        return result


    def import_existing_token(self, profile_identifier: str) -> bool:
        """Imports host's active token into the specified profile if valid."""
        p = self.find_profile(profile_identifier)
        if not p:
            raise ValueError(f"Profile '{profile_identifier}' not found.")

        host_token_file = self.real_home / ".gemini" / "antigravity-cli" / "antigravity-oauth-token"
        if not host_token_file.is_file():
            return False

        host_auth = inspect_token_file(host_token_file)
        if not host_auth["is_valid"]:
            return False

        target_token_file = self.get_token_path(p["name"])
        target_token_file.parent.mkdir(parents=True, exist_ok=True)
        try:
            # Tighten oauth token directory tree (profile + .gemini + antigravity-cli)
            pdir = self.get_profile_dir(p["name"])
            pdir.mkdir(parents=True, exist_ok=True)
            pdir.chmod(0o700)
            for d in (target_token_file.parent, target_token_file.parent.parent):
                if d.exists():
                    d.chmod(0o700)
        except OSError:
            pass
        secure_write_bytes(target_token_file, host_token_file.read_bytes(), mode=0o600)
        return True

    def refresh_profile_token(self, identifier: str, force: bool = False) -> Dict[str, Any]:
        """Refreshes the OAuth access token for a profile if expired or expiring soon (< 5m)."""
        p = self.find_profile(identifier)
        if not p:
            return {"refreshed": False, "success": False, "error": f"Profile '{identifier}' not found"}

        token_file = self.get_token_path(p["name"])
        if not token_file.is_file():
            return {"refreshed": False, "success": False, "error": "Token file not found"}

        try:
            with open(token_file, "r", encoding="utf-8") as f:
                auth_data = json.load(f)
        except Exception as e:
            return {"refreshed": False, "success": False, "error": str(e)}

        token_obj = auth_data.get("token", {})
        refresh_tok = token_obj.get("refresh_token")
        if not refresh_tok:
            return {"refreshed": False, "success": False, "error": "No refresh_token found"}

        if not force:
            expiry = token_obj.get("expiry")
            exp_info = evaluate_token_expiry(expiry, has_refresh_token=True)
            rem_secs = exp_info.get("expires_in_seconds")
            # If token is still valid for > 5 minutes, no need to refresh
            if rem_secs is not None and rem_secs > 300:
                return {"refreshed": False, "success": True, "email": auth_data.get("email")}

        import urllib.request
        import urllib.parse
        from .usage import get_oauth_client_credentials
        client_id, client_secret = get_oauth_client_credentials()
        if not client_id or not client_secret:
            from .cli import extract_credentials_from_binary
            _, bin_cid, bin_sec = extract_credentials_from_binary()
            if bin_cid and bin_sec:
                client_id, client_secret = bin_cid, bin_sec
                os.environ["AGY_OAUTH_CLIENT_ID"] = bin_cid
                os.environ["AGY_OAUTH_CLIENT_SECRET"] = bin_sec

        if not client_id or not client_secret:
            return {"refreshed": False, "success": False, "error": "Missing OAuth client credentials"}

        post_data = urllib.parse.urlencode({
            "client_id": client_id,
            "client_secret": client_secret,
            "refresh_token": refresh_tok,
            "grant_type": "refresh_token",
        }).encode("utf-8")
        req = urllib.request.Request("https://oauth2.googleapis.com/token", data=post_data)
        try:
            with urllib.request.urlopen(req, timeout=10) as resp:
                new_info = json.loads(resp.read().decode("utf-8"))
                new_access_token = new_info.get("access_token")
                if new_access_token:
                    token_obj["access_token"] = new_access_token
                    if "expires_in" in new_info:
                        token_obj["expiry"] = datetime.fromtimestamp(
                            time.time() + new_info["expires_in"], tz=timezone.utc
                        ).isoformat()
                    auth_data["token"] = token_obj
                    secure_write_json(token_file, auth_data, mode=0o600)
                    return {"refreshed": True, "success": True, "email": auth_data.get("email")}
        except urllib.error.HTTPError as e:
            err_body = ""
            try:
                err_body = e.read().decode("utf-8")
            except Exception:
                pass
            return {"refreshed": False, "success": False, "error": f"HTTP {e.code}: {err_body}"}
        except Exception as e:
            return {"refreshed": False, "success": False, "error": str(e)}

        return {"refreshed": False, "success": False, "error": "Unknown refresh failure"}

    def run_profile(self, identifier: str, agy_args: List[str], exec_replace: bool = True) -> int:
        """Runs agy with the given profile's isolated environment."""
        p = self.find_profile(identifier)
        if not p:
            raise ValueError(f"Profile '{identifier}' not found. Use `agy-multi list` to view profiles.")

        # Proactively refresh token if expired or expiring soon (< 5m)
        try:
            self.refresh_profile_token(p["name"])
        except Exception:
            pass

        pdir = self.get_profile_dir(p["name"])
        # Fast sync symlinks in case new tools/configs were added to real_home
        self._ensure_profile_links(pdir)

        env = build_profile_env(p, pdir, self.real_home)

        agy_binary = find_agy_binary(self.real_home)
        cmd = [agy_binary] + agy_args

        if exec_replace and hasattr(os, "execvpe"):
            # Replaces the current process (standard for interactive TUI on Unix)
            sys.stdout.flush()
            sys.stderr.flush()
            os.execvpe(agy_binary, cmd, env)
            return 0
        else:
            try:
                proc = subprocess.run(cmd, env=env)
                return proc.returncode
            finally:
                restore_terminal()

    def login_profile(self, identifier: str) -> bool:
        """Starts agy in interactive login mode for the specified profile."""
        p = self.find_profile(identifier)
        if not p:
            raise ValueError(f"Profile '{identifier}' not found.")

        pdir = self.get_profile_dir(p["name"])
        self._ensure_profile_links(pdir)

        set_terminal_pane_title(
            format_terminal_title(p["name"], p["id"], suffix="(authenticating)", real_home=self.real_home)
        )

        token_file = self.get_token_path(p["name"])
        candidate_tokens = [
            token_file,
            token_file.parent / "jetski-standalone-oauth-token",
            token_file.parent.parent / "jetski-standalone-oauth-token",
        ]
        has_existing = any(f.is_file() for f in candidate_tokens)
        if has_existing:
            auth = inspect_token_file(token_file)
            print(f"{YELLOW}Warning: Profile '{p['name']}' already has credentials (Email: {auth.get('email')}).{RESET}")
            ans = input(f"Do you want to re-authenticate with {p['email']}? [y/N]: ").strip().lower()
            if ans != "y":
                print("Login cancelled.")
                set_terminal_pane_title(
                    format_terminal_title(p["name"], p["id"], real_home=self.real_home)
                )
                return False
            # Remove all candidate token files to force fresh OAuth prompt
            for f in candidate_tokens:
                if f.is_file():
                    try:
                        f.unlink()
                    except OSError:
                        pass

        print(f"\n{CYAN}{BOLD}=== Initiating Google OAuth Login for [{p['name']}] ==={RESET}")
        print(f"Target Account Email: {BOLD}{p['email']}{RESET}\n")
        print("Launching interactive Antigravity CLI session to complete authentication.")
        print("Please follow the on-screen prompts to log in with your Google account.")
        print(f"(Once authenticated, exit the session by typing {CYAN}/exit{RESET} or pressing {CYAN}Ctrl+D{RESET})\n")

        env = build_profile_env(p, pdir, self.real_home)
        agy_binary = find_agy_binary(self.real_home)

        # Launch agy in interactive mode (NOT print mode with -p)
        cmd = [agy_binary]
        try:
            subprocess.run(cmd, env=env)
        finally:
            restore_terminal()

        # Post-check token across all candidate locations
        auth_after = inspect_token_file(token_file)
        if auth_after["is_valid"]:
            logged_email = auth_after.get("email")
            print(f"\n{GREEN}{BOLD}✓ Authentication Successful!{RESET}")
            print(f"Logged-in Email: {BOLD}{logged_email}{RESET}")
            if logged_email and p["email"] and logged_email.lower() != p["email"].lower():
                print(f"{YELLOW}Note: Logged-in email ({logged_email}) differs from registered target ({p['email']}).{RESET}")
            set_terminal_pane_title(
                format_terminal_title(p["name"], p["id"], real_home=self.real_home)
            )
            return True
        else:
            print(f"\n{RED}✗ Authentication was not completed or failed.{RESET}")
            set_terminal_pane_title(
                format_terminal_title(p["name"], p["id"], suffix="[unauth]", real_home=self.real_home)
            )
            return False

    @staticmethod
    def _normalize_workspace_path(path_or_uri: Any) -> str:
        text = str(path_or_uri or "").strip()
        if text.startswith("file://"):
            text = urllib.parse.unquote(text[7:])
            if len(text) >= 3 and text[0] == "/" and text[2] == ":":
                text = text[1:]
        if not text:
            return ""
        try:
            norm = os.path.normpath(text)
            if os.path.exists(norm):
                norm = os.path.realpath(norm)
            return os.path.normcase(norm)
        except Exception:
            return text.rstrip("/\\")

    @classmethod
    def _parse_workspace_uris(cls, workspace_uris_raw: Any) -> List[str]:
        if not workspace_uris_raw:
            return []
        uris: List[str] = []
        if isinstance(workspace_uris_raw, str):
            raw_str = workspace_uris_raw.strip()
            if raw_str.startswith("["):
                try:
                    parsed = json.loads(raw_str)
                    if isinstance(parsed, list):
                        uris = [str(u) for u in parsed if u]
                except Exception:
                    uris = [raw_str]
            elif raw_str:
                uris = [raw_str]
        elif isinstance(workspace_uris_raw, (list, tuple, set)):
            uris = [str(u) for u in workspace_uris_raw if u]
        out: List[str] = []
        for u in uris:
            norm = cls._normalize_workspace_path(u)
            if norm and norm not in out:
                out.append(norm)
        return out

    @classmethod
    def _workspace_uris_match(
        cls,
        workspace_uris_raw: Any,
        workspace_path: str,
        *,
        allow_subdir: bool = True,
        real_home: Optional[Path] = None,
    ) -> bool:
        target = cls._normalize_workspace_path(workspace_path)
        if not target:
            return False
        uris = cls._parse_workspace_uris(workspace_uris_raw)
        if not uris:
            return False
        if any(u == target for u in uris):
            return True
        if not allow_subdir:
            return False
        home_norm = cls._normalize_workspace_path(real_home) if real_home else ""
        if os.path.dirname(target) == target or (home_norm and target == home_norm):
            return False
        sep = os.sep
        for u in uris:
            if os.path.dirname(u) == u or (home_norm and u == home_norm):
                continue
            if target.startswith(u.rstrip(sep) + sep) or u.startswith(target.rstrip(sep) + sep):
                return True
        return False

    def _load_conversation_summary_rows(
        self, profile_name: str
    ) -> Tuple[List[Dict[str, Any]], Dict[str, Dict[str, Any]], Dict[str, str]]:
        """
        Loads conversation_summaries rows ordered by last_modified_time DESC,
        along with an id->row map and child->parent relationship map.
        """
        pdir = self.get_profile_dir(profile_name)
        summaries_db = pdir / ".gemini" / "antigravity-cli" / "conversation_summaries.db"
        ordered_rows: List[Dict[str, Any]] = []
        by_id: Dict[str, Dict[str, Any]] = {}
        parents_map: Dict[str, str] = {}

        if not summaries_db.is_file():
            return ordered_rows, by_id, parents_map

        conn = None
        try:
            conn = sqlite3.connect(f"file:{summaries_db.resolve()}?mode=ro", uri=True, timeout=5.0)
            conn.row_factory = sqlite3.Row
            cur = conn.cursor()

            cols = {r[1] for r in cur.execute("PRAGMA table_info(conversation_summaries);").fetchall()}
            has_parent_col = "parent_conversation_id" in cols
            has_depth_col = "nesting_depth" in cols
            has_agent_col = "agent_name" in cols

            select_cols = ["conversation_id", "title", "last_modified_time", "workspace_uris"]
            if has_parent_col:
                select_cols.append("parent_conversation_id")
            if has_depth_col:
                select_cols.append("nesting_depth")
            if has_agent_col:
                select_cols.append("agent_name")

            cur.execute(
                f"SELECT {', '.join(select_cols)} FROM conversation_summaries "
                "WHERE conversation_id IS NOT NULL AND conversation_id != '' "
                "ORDER BY last_modified_time DESC;"
            )
            for row in cur.fetchall():
                cid = str(row["conversation_id"]).strip()
                if not cid:
                    continue
                parent_id = str(row["parent_conversation_id"] or "").strip() if has_parent_col else ""
                try:
                    depth = int(row["nesting_depth"] or 0) if has_depth_col else 0
                except (TypeError, ValueError):
                    depth = 0
                agent_name = str(row["agent_name"] or "").strip() if has_agent_col else ""
                info = {
                    "id": cid,
                    "title": row["title"] or f"Conversation {cid[:8]}",
                    "last_modified": row["last_modified_time"],
                    "workspace_uris": row["workspace_uris"],
                    "parent_conversation_id": parent_id,
                    "nesting_depth": depth,
                    "agent_name": agent_name,
                    "is_subagent": bool(parent_id or depth > 0),
                }
                ordered_rows.append(info)
                by_id[cid] = info
                if parent_id:
                    parents_map[cid] = parent_id

            cur.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name='conversation_parents';"
            )
            if cur.fetchone():
                for prow in cur.execute("SELECT conversation_id, parent_id FROM conversation_parents;").fetchall():
                    c_id = str(prow[0] or "").strip()
                    p_id = str(prow[1] or "").strip()
                    if c_id and p_id:
                        parents_map.setdefault(c_id, p_id)
                        if c_id in by_id and not by_id[c_id]["parent_conversation_id"]:
                            by_id[c_id]["parent_conversation_id"] = p_id
                            by_id[c_id]["is_subagent"] = True
        except Exception:
            pass
        finally:
            if conn is not None:
                try:
                    conn.close()
                except Exception:
                    pass

        return ordered_rows, by_id, parents_map

    def resolve_root_conversation(
        self,
        profile_name: str,
        conversation_id: str,
        _summary_cache: Optional[Tuple[List[Dict[str, Any]], Dict[str, Dict[str, Any]], Dict[str, str]]] = None,
    ) -> Dict[str, Any]:
        """
        Resolves a conversation_id to its top-level (non-subagent) root conversation
        within profile_name by walking parent_conversation_id / conversation_parents.
        """
        cid = str(conversation_id or "").strip()
        pdir = self.get_profile_dir(profile_name)
        convos_dir = pdir / ".gemini" / "antigravity-cli" / "conversations"

        if _summary_cache is not None:
            _, by_id, parents_map = _summary_cache
        else:
            _, by_id, parents_map = self._load_conversation_summary_rows(profile_name)

        meta = by_id.get(cid)
        is_subagent = bool(
            (meta and meta.get("is_subagent"))
            or (cid in parents_map)
        )
        agent_name = meta.get("agent_name", "") if meta else ""

        if not is_subagent:
            return {
                "id": cid,
                "is_subagent": False,
                "root_db_exists": bool(cid and (convos_dir / f"{cid}.db").is_file()),
                "root_in_summaries": cid in by_id,
                "agent_name": agent_name,
                "title": meta["title"] if meta else f"Conversation {cid[:8]}",
            }

        visited = set()
        curr = cid
        cycle_detected = False
        while curr:
            if curr in visited:
                cycle_detected = True
                break
            visited.add(curr)
            curr_meta = by_id.get(curr)
            parent_id = (
                (curr_meta.get("parent_conversation_id") if curr_meta else "")
                or parents_map.get(curr, "")
            )
            if parent_id:
                curr = parent_id
            else:
                break

        if cycle_detected or not curr or curr == cid:
            return {
                "id": "",
                "is_subagent": True,
                "root_db_exists": False,
                "root_in_summaries": False,
                "agent_name": agent_name,
                "title": "",
            }

        root_meta = by_id.get(curr)
        if root_meta and root_meta.get("is_subagent"):
            return {
                "id": "",
                "is_subagent": True,
                "root_db_exists": False,
                "root_in_summaries": False,
                "agent_name": agent_name,
                "title": "",
            }

        root_db_exists = (convos_dir / f"{curr}.db").is_file()
        root_in_summaries = curr in by_id
        return {
            "id": curr,
            "is_subagent": True,
            "root_db_exists": root_db_exists,
            "root_in_summaries": root_in_summaries,
            "agent_name": agent_name,
            "title": root_meta["title"] if root_meta else f"Conversation {curr[:8]}",
        }

    def get_most_recent_conversation(
        self,
        profile_name: str,
        workspace_path: Optional[str] = None,
    ) -> Optional[Dict[str, Any]]:
        """
        Retrieves the most recently active top-level (non-subagent) conversation in the profile.
        If the most recently modified entry is a subagent conversation, resolves it up to its
        root parent conversation so relay never resumes inside a read-only subagent.
        """
        pdir = self.get_profile_dir(profile_name)
        cli_dir = pdir / ".gemini" / "antigravity-cli"
        convos_dir = cli_dir / "conversations"

        summary_cache = self._load_conversation_summary_rows(profile_name)
        ordered_rows, by_id, _ = summary_cache
        has_any_convo_db = convos_dir.is_dir() and any(convos_dir.glob("*.db"))

        candidates: List[Dict[str, Any]] = []
        seen_roots = set()

        # 1. Resolve from conversation_summaries.db in recency order
        if ordered_rows:
            for row in ordered_rows:
                if row["is_subagent"]:
                    resolved = self.resolve_root_conversation(
                        profile_name, row["id"], _summary_cache=summary_cache
                    )
                    root_id = resolved["id"]
                    if not root_id:
                        continue
                    if has_any_convo_db:
                        if not resolved["root_db_exists"]:
                            continue
                    elif not resolved["root_in_summaries"]:
                        continue
                    root_meta = by_id.get(root_id)
                    root_last_mod = str(root_meta.get("last_modified") or "") if root_meta else ""
                    row_last_mod = str(row.get("last_modified") or "")
                    eff_mod = max(root_last_mod, row_last_mod)
                    if root_id in seen_roots:
                        for existing in candidates:
                            if existing["id"] == root_id and eff_mod > str(existing.get("last_modified") or ""):
                                existing["last_modified"] = eff_mod
                        continue
                    seen_roots.add(root_id)
                    candidates.append({
                        "id": root_id,
                        "title": root_meta["title"] if root_meta else f"Conversation {root_id[:8]}",
                        "last_modified": eff_mod,
                        "workspace_uris": root_meta["workspace_uris"] if root_meta else row.get("workspace_uris", ""),
                    })
                else:
                    cid = row["id"]
                    if has_any_convo_db and not (convos_dir / f"{cid}.db").is_file():
                        continue
                    if cid in seen_roots:
                        continue
                    seen_roots.add(cid)
                    candidates.append({
                        "id": cid,
                        "title": row["title"],
                        "last_modified": row["last_modified"],
                        "workspace_uris": row["workspace_uris"],
                    })

        # 2. Include any on-disk conversations/*.db not yet present in summaries (skipping orphaned subagents)
        if convos_dir.is_dir():
            db_files = sorted(convos_dir.glob("*.db"), key=lambda f: f.stat().st_mtime, reverse=True)
            for target_file in db_files:
                cid = target_file.stem
                resolved = self.resolve_root_conversation(
                    profile_name, cid, _summary_cache=summary_cache
                )
                if resolved["is_subagent"]:
                    if not (resolved["root_db_exists"] and resolved["id"]):
                        continue
                    root_id = resolved["id"]
                    if root_id in seen_roots:
                        continue
                    seen_roots.add(root_id)
                    root_file = convos_dir / f"{root_id}.db"
                    root_meta = by_id.get(root_id)
                    mtime_ts = max(target_file.stat().st_mtime, root_file.stat().st_mtime)
                    mtime_str = datetime.fromtimestamp(mtime_ts, tz=timezone.utc).strftime("%Y-%m-%d %H:%M:%S+00:00")
                    candidates.append({
                        "id": root_id,
                        "title": root_meta["title"] if root_meta else f"Conversation {root_id[:8]}",
                        "last_modified": mtime_str,
                        "workspace_uris": root_meta["workspace_uris"] if root_meta else "",
                    })
                else:
                    if cid in seen_roots:
                        continue
                    seen_roots.add(cid)
                    mtime_str = datetime.fromtimestamp(target_file.stat().st_mtime, tz=timezone.utc).strftime("%Y-%m-%d %H:%M:%S+00:00")
                    candidates.append({
                        "id": cid,
                        "title": f"Conversation {cid[:8]}",
                        "last_modified": mtime_str,
                        "workspace_uris": "",
                    })

        if not candidates:
            return None

        candidates.sort(key=lambda c: str(c.get("last_modified") or ""), reverse=True)

        if workspace_path:
            # Priority 1: Exact workspace match
            for cand in candidates:
                if self._workspace_uris_match(
                    cand.get("workspace_uris"), workspace_path, allow_subdir=False, real_home=self.real_home
                ):
                    return cand
            # Priority 2: Subdirectory / parent project match (excluding $HOME and /)
            for cand in candidates:
                if self._workspace_uris_match(
                    cand.get("workspace_uris"), workspace_path, allow_subdir=True, real_home=self.real_home
                ):
                    return cand
            # Priority 3: Conversation with unrecorded workspace_uris (never return a different project's conversation!)
            for cand in candidates:
                if not self._parse_workspace_uris(cand.get("workspace_uris")):
                    return cand
            return None

        return candidates[0]

    def get_active_or_recent_profile(self, workspace_path: Optional[str] = None) -> Optional[Dict[str, Any]]:
        """Finds the currently running or most recently active profile, scoped to current pane/workspace when available."""
        profiles = self.list_profiles()
        if not profiles:
            return None

        # 1. Check environment variable
        env_profile = os.environ.get("AGY_PROFILE_NAME")
        if env_profile:
            p = self.find_profile(env_profile)
            if p:
                return p

        # 2. Match current terminal pane or workspace against active sessions first
        curr_herdr_pane, _ = resolve_herdr_context()
        curr_hc_term = (os.environ.get("HC_TERMINAL_ID") or "").strip()
        curr_tmux_pane = (os.environ.get("TMUX_PANE") or "").strip()
        curr_orca_handle = (os.environ.get("ORCA_TERMINAL_HANDLE") or "").strip()
        has_pane_hint = bool(curr_herdr_pane or curr_hc_term or curr_tmux_pane or curr_orca_handle)

        active_sessions_by_profile: List[Tuple[Dict[str, Any], List[Dict[str, Any]]]] = []
        for p in profiles:
            if p.get("active_pids"):
                active_sessions_by_profile.append((p, self.get_active_profile_sessions(p["name"])))

        if has_pane_hint:
            for p, sessions in active_sessions_by_profile:
                for s in sessions:
                    pinfo = s.get("pane_info") or {}
                    if (
                        (curr_herdr_pane and pinfo.get("herdr_pane_id") == curr_herdr_pane)
                        or (curr_hc_term and pinfo.get("hc_terminal_id") == curr_hc_term)
                        or (curr_tmux_pane and pinfo.get("tmux_pane") == curr_tmux_pane)
                        or (curr_orca_handle and pinfo.get("orca_terminal_handle") == curr_orca_handle)
                    ):
                        return p

        if workspace_path:
            # Prefer a profile actively running inside workspace_path
            for p, sessions in active_sessions_by_profile:
                for s in sessions:
                    if s.get("cwd") and self._workspace_uris_match(
                        [s["cwd"]], workspace_path, allow_subdir=True, real_home=self.real_home
                    ):
                        return p
            # Otherwise check which profile owns the most recent conversation in workspace_path
            # (e.g. its agy process already exited on 5H quota while another pane runs a different project)
            best_ws_p = None
            latest_ws_mtime = ""
            for p in profiles:
                convo = self.get_most_recent_conversation(p["name"], workspace_path=workspace_path)
                if convo and str(convo.get("last_modified", "")) > latest_ws_mtime:
                    latest_ws_mtime = str(convo["last_modified"])
                    best_ws_p = p
            if best_ws_p:
                return best_ws_p

        # 3. Check active PIDs globally
        for p in profiles:
            if p.get("active_pids"):
                return p

        # 4. Check most recent conversation across all profiles
        best_p = None
        latest_mtime = ""
        for p in profiles:
            convo = self.get_most_recent_conversation(p["name"])
            if convo and str(convo.get("last_modified", "")) > latest_mtime:
                latest_mtime = str(convo["last_modified"])
                best_p = p

        return best_p or profiles[0]

    def get_best_relay_target(
        self,
        exclude_identifier: Optional[str] = None,
        min_buffer_pct: Optional[float] = None,
        require_idle: bool = False,
        require_visible_on_dashboard: bool = True
    ) -> Optional[Dict[str, Any]]:
        """
        Intelligently finds the best target profile to relay a conversation to:
        1. Must be authenticated (valid token).
        2. Must not be weekly exhausted.
        3. Excludes exclude_identifier (source profile).
        4. Excludes profiles where 5H quota <= min_buffer_pct (reserve quota threshold).
        5. If require_idle=True, excludes profiles with active_pids > 0.
        6. By default (require_visible_on_dashboard=True), excludes profiles hidden from dashboard.
        7. Prioritizes profiles with READY status and lowest active load / highest quota.
        """
        if min_buffer_pct is None:
            min_buffer_pct = float(self.get_config().get("min_buffer_pct", 0.0))

        profiles = self.list_profiles()
        exclude_p = self.find_profile(exclude_identifier) if exclude_identifier else None
        exclude_name = exclude_p["name"] if exclude_p else None

        from .usage import bucket_is_depleted, get_profile_usage, profile_on_dashboard

        candidates = []
        for p in profiles:
            if exclude_name and p["name"] == exclude_name:
                continue
            if require_visible_on_dashboard and not profile_on_dashboard(p):
                continue
            if not p.get("auth", {}).get("is_valid", False):
                continue

            # Check active PIDs if require_idle is set
            active_pids_count = len(p.get("active_pids", []))
            if require_idle and active_pids_count > 0:
                continue

            usage = get_profile_usage(p, min_buffer_pct=min_buffer_pct)
            usability = usage.get("usability", {})
            u_code = usability.get("code", "")
            is_usable = usability.get("is_usable", True)
            is_target_eligible = usability.get("is_target_eligible", True)

            if not is_usable or not is_target_eligible:
                continue

            # Check if 5H quota meets minimum reserve buffer
            oq = usage.get("official_quota", {})
            gemini_q = oq.get("groups", {}).get("gemini", {}).get("buckets", {})
            g_5h = gemini_q.get("gemini-5h")
            g_wk = gemini_q.get("gemini-weekly")
            if (g_5h and g_5h.get("disabled")) or bucket_is_depleted(g_wk):
                continue
            g_5h_rem = float(g_5h.get("remainingPct", 100)) if g_5h else 100.0
            if g_5h_rem <= min_buffer_pct:
                continue

            score = 1000
            if u_code == "READY":
                score += 500
            elif u_code == "LOW_WEEKLY":
                score += 350
            elif u_code == "COOLDOWN_5H":
                score -= 600

            # Bonus for idle profile (no active processes)
            if active_pids_count == 0:
                score += 100
            else:
                score -= (active_pids_count * 50)

            # Bonus for remaining weekly quota (heavier weight, as weekly quota is true global budget)
            if g_wk and not g_wk.get("disabled"):
                score += int(g_wk.get("remainingPct", 100)) * 2

            # Bonus for remaining 5h quota
            if g_5h and not g_5h.get("disabled"):
                score += int(g_5h.get("remainingPct", 100))

            candidates.append((score, p, usage))

        if not candidates:
            return None

        candidates.sort(key=lambda x: x[0], reverse=True)
        best_candidate = candidates[0][1]
        best_candidate["relay_usage"] = candidates[0][2]
        return best_candidate

    find_best_relay_candidate = get_best_relay_target

    def get_earliest_cooldown_reset(self, require_visible_on_dashboard: bool = True) -> Optional[Dict[str, Any]]:
        """
        Finds the profile that will reset its 5H quota earliest in the future.
        Returns dict with profile name, id, reset_ts, and remaining_seconds.
        """
        from .usage import get_profile_usage, profile_on_dashboard
        profiles = self.list_profiles()
        now = time.time()
        earliest = None
        for p in profiles:
            if require_visible_on_dashboard and not profile_on_dashboard(p):
                continue
            usage = get_profile_usage(p)
            oq = usage.get("official_quota", {})
            gemini_q = oq.get("groups", {}).get("gemini", {}).get("buckets", {})
            g_5h = gemini_q.get("gemini-5h")
            if g_5h and g_5h.get("resetTs") and g_5h["resetTs"] > now:
                reset_ts = float(g_5h["resetTs"])
                diff = reset_ts - now
                if earliest is None or diff < earliest["remaining_seconds"]:
                    earliest = {
                        "name": p["name"],
                        "id": p["id"],
                        "reset_ts": reset_ts,
                        "remaining_seconds": int(diff),
                    }
        return earliest

    def relay_conversation(
        self,
        from_identifier: str,
        to_identifier: str,
        conversation_id: Optional[str] = None,
        sync_brain: bool = True,
        workspace_path: Optional[str] = None,
    ) -> Dict[str, Any]:
        """
        Transfers an active conversation from one profile to another:
        1. Uses SQLite Online Backup API for atomic, WAL-safe copy of conversations/<cid>.db.
        2. Syncs conversation_summaries.db row.
        3. Optionally syncs brain/<cid> directory (artifacts, scratch files).
        4. Protected by flock to prevent concurrent relay race conditions.
        """
        src_profile = self.find_profile(from_identifier)
        if not src_profile:
            raise ValueError(f"Source profile '{from_identifier}' not found.")

        dst_profile = self.find_profile(to_identifier)
        if not dst_profile:
            raise ValueError(f"Target profile '{to_identifier}' not found.")

        if src_profile["name"] == dst_profile["name"]:
            raise ValueError("Source and target profiles must be different.")

        src_cli = Path(src_profile["profile_dir"]) / ".gemini" / "antigravity-cli"
        dst_cli = Path(dst_profile["profile_dir"]) / ".gemini" / "antigravity-cli"

        # 1. Determine conversation ID (preferring live active sessions over stale DB history)
        if not conversation_id:
            active_sessions = [
                s for s in self.get_active_profile_sessions(src_profile["name"])
                if s.get("conversation_id")
            ]
            if workspace_path:
                ws_sessions = [
                    s for s in active_sessions
                    if s.get("cwd") and self._workspace_uris_match(
                        [s["cwd"]], workspace_path, allow_subdir=True, real_home=self.real_home
                    )
                ]
                if ws_sessions:
                    conversation_id = ws_sessions[0]["conversation_id"]
                    convo_title = ws_sessions[0].get("title") or f"Conversation {conversation_id[:8]}"
            elif active_sessions:
                distinct_cids = []
                for s in active_sessions:
                    if s["conversation_id"] not in distinct_cids:
                        distinct_cids.append(s["conversation_id"])
                if len(distinct_cids) > 1:
                    desc = ", ".join(
                        f"[{s.get('project') or 'session'}] {s['conversation_id'][:8]}"
                        for s in active_sessions
                    )
                    raise ValueError(
                        f"Source profile [{src_profile['name']}] has multiple active conversations ({desc}). "
                        "Specify 'conversation_id' explicitly to avoid switching the wrong project."
                    )
                conversation_id = active_sessions[0]["conversation_id"]
                convo_title = active_sessions[0].get("title") or f"Conversation {conversation_id[:8]}"

            if not conversation_id:
                recent = self.get_most_recent_conversation(
                    src_profile["name"], workspace_path=workspace_path
                )
                if not recent:
                    ws_note = f" for workspace '{workspace_path}'" if workspace_path else ""
                    raise ValueError(f"No conversation found in source profile [{src_profile['name']}]{ws_note}.")
                conversation_id = recent["id"]
                convo_title = recent.get("title", f"Conversation {conversation_id[:8]}")
        else:
            convo_title = f"Conversation {conversation_id[:8]}"

        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{0,127}", str(conversation_id)):
            raise ValueError("Invalid conversation_id.")

        # Ensure we never relay a subagent conversation directly: resolve to its root conversation.
        resolved_from_subagent: Optional[str] = None
        resolved = self.resolve_root_conversation(src_profile["name"], str(conversation_id))
        if resolved["is_subagent"]:
            root_id = resolved["id"]
            if root_id and resolved["root_db_exists"]:
                if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{0,127}", str(root_id)):
                    raise ValueError("Invalid resolved root conversation_id.")
                resolved_from_subagent = str(conversation_id)
                conversation_id = root_id
                convo_title = resolved.get("title") or f"Conversation {conversation_id[:8]}"
                logger.info(
                    "Resolved subagent conversation %s (%s) to root conversation %s in profile %s",
                    resolved_from_subagent,
                    resolved.get("agent_name") or "subagent",
                    conversation_id,
                    src_profile["name"],
                )
            elif root_id:
                raise ValueError(
                    f"Conversation '{conversation_id}' is a subagent conversation "
                    f"(parent: '{root_id}'), and its parent conversation was not found in "
                    f"profile '{src_profile['name']}'. Relay root conversation '{root_id}' "
                    f"from its original profile instead."
                )
            else:
                raise ValueError(
                    f"Conversation '{conversation_id}' is a subagent conversation and cannot "
                    f"be relayed directly without a root parent conversation."
                )

        src_convo_db = src_cli / "conversations" / f"{conversation_id}.db"
        if not src_convo_db.is_file():
            raise FileNotFoundError(f"Conversation database not found: {src_convo_db}")

        # 2. Ensure destination directories exist
        dst_convos_dir = dst_cli / "conversations"
        dst_convos_dir.mkdir(parents=True, exist_ok=True)
        dst_convo_db = dst_convos_dir / f"{conversation_id}.db"

        # Acquire lock to prevent parallel relays from racing
        lock_file = self.base_dir / "relay.lock"
        with file_lock(lock_file):
            # 3. Copy conversation database safely using SQLite Backup API with fallback
            try:
                src_conn = sqlite3.connect(f"file:{src_convo_db.resolve()}?mode=ro", uri=True, timeout=10.0)
                dst_conn = sqlite3.connect(dst_convo_db, timeout=10.0)
                src_conn.backup(dst_conn)
                src_conn.close()
                dst_conn.close()
            except Exception as e:
                logger.debug("SQLite online backup failed, falling back to copy2: %s", e)
                shutil.copy2(src_convo_db, dst_convo_db)

            # 4. Sync conversation_summaries.db metadata
            src_summaries_db = src_cli / "conversation_summaries.db"
            dst_summaries_db = dst_cli / "conversation_summaries.db"
            if src_summaries_db.is_file():
                try:
                    src_conn = sqlite3.connect(f"file:{src_summaries_db.resolve()}?mode=ro", uri=True, timeout=5.0)
                    src_conn.row_factory = sqlite3.Row
                    src_cur = src_conn.cursor()
                    src_cur.execute("SELECT * FROM conversation_summaries WHERE conversation_id = ?;", (conversation_id,))
                    row = src_cur.fetchone()
                    src_conn.close()

                    if row:
                        row_dict = dict(row)
                        if row_dict.get("title"):
                            convo_title = row_dict["title"]

                        dst_conn = sqlite3.connect(dst_summaries_db, timeout=10.0)
                        dst_cur = dst_conn.cursor()
                        dst_cur.execute("SELECT name FROM sqlite_master WHERE type='table' AND name='conversation_summaries';")
                        if not dst_cur.fetchone():
                            # Create schema from source
                            src_conn2 = sqlite3.connect(f"file:{src_summaries_db.resolve()}?mode=ro", uri=True, timeout=5.0)
                            cur2 = src_conn2.cursor()
                            cur2.execute("SELECT sql FROM sqlite_master WHERE type='table' AND name='conversation_summaries';")
                            create_sql = cur2.fetchone()[0]
                            src_conn2.close()
                            dst_cur.execute(create_sql)

                        cols = list(row_dict.keys())
                        placeholders = ", ".join(["?"] * len(cols))
                        col_names = ", ".join([f"`{c}`" for c in cols])
                        values = [row_dict[c] for c in cols]
                        dst_cur.execute(f"INSERT OR REPLACE INTO conversation_summaries ({col_names}) VALUES ({placeholders});", values)
                        dst_conn.commit()
                        dst_conn.close()
                except Exception:
                    pass

            # 5. Sync brain/<cid> artifacts and scratch files
            if sync_brain:
                src_brain = src_cli / "brain" / conversation_id
                dst_brain = dst_cli / "brain" / conversation_id
                if src_brain.is_dir():
                    dst_brain.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copytree(src_brain, dst_brain, dirs_exist_ok=True)

        # Record relay event in registry directory for supervisor coordination
        try:
            relay_record = {
                "conversation_id": conversation_id,
                "from_profile": src_profile["name"],
                "to_profile": dst_profile["name"],
                "timestamp": time.time(),
            }
            relay_file = self.base_dir / "last_relay.json"
            secure_write_json(relay_file, relay_record)
        except Exception as e:
            logger.warning("Failed to save last_relay.json: %s", e)

        result_payload: Dict[str, Any] = {
            "success": True,
            "conversation_id": conversation_id,
            "title": convo_title,
            "from_profile": src_profile["name"],
            "from_id": src_profile["id"],
            "to_profile": dst_profile["name"],
            "to_id": dst_profile["id"],
            "resume_command": f"agy --conversation {conversation_id}",
            "shortcut_command": f"agy-{dst_profile['id']} --conversation {conversation_id}",
        }
        if resolved_from_subagent:
            result_payload["resolved_from_subagent"] = resolved_from_subagent
        return result_payload

    def get_last_relay_info(self, conversation_id: Optional[str] = None) -> Optional[Dict[str, Any]]:
        """Returns the most recent relay event info, optionally filtered by conversation_id."""
        relay_file = self.base_dir / "last_relay.json"
        if not relay_file.is_file():
            return None
        try:
            with open(relay_file, "r", encoding="utf-8") as rf:
                data = json.load(rf)
            if conversation_id:
                if str(data.get("conversation_id")) != str(conversation_id):
                    return None
            return data
        except Exception:
            return None

    def run_relay(
        self,
        from_identifier: Optional[str] = None,
        to_identifier: Optional[str] = None,
        conversation_id: Optional[str] = None,
        agy_args: Optional[List[str]] = None,
        exec_replace: bool = True,
        min_buffer_pct: Optional[float] = None
    ) -> int:
        """Executes conversation handover and launches agy in target profile."""
        try:
            ws_cwd = os.getcwd()
        except Exception:
            ws_cwd = None

        # 1. Resolve source profile
        if from_identifier:
            src_profile = self.find_profile(from_identifier)
            if not src_profile:
                raise ValueError(f"Source profile '{from_identifier}' not found.")
        else:
            src_profile = self.get_active_or_recent_profile(workspace_path=ws_cwd)
            if not src_profile:
                raise ValueError("No active or configured profile found.")

        # 2. Resolve target profile
        if to_identifier:
            dst_profile = self.find_profile(to_identifier)
            if not dst_profile:
                raise ValueError(f"Target profile '{to_identifier}' not found.")
        else:
            dst_profile = self.find_best_relay_candidate(src_profile["name"], min_buffer_pct=min_buffer_pct)
            if not dst_profile:
                raise ValueError("No eligible target profile available with ready quota.")

        # 3. Perform relay
        info = self.relay_conversation(
            src_profile["name"], dst_profile["name"], conversation_id, workspace_path=ws_cwd
        )

        # 4. Launch in target profile
        args = ["--conversation", info["conversation_id"]] + (agy_args or [])
        return self.run_profile(dst_profile["name"], args, exec_replace=exec_replace)

    # ---------------------------------------------------------
    # Active Supervisor Session Tracking & In-Place Relay IPC
    # ---------------------------------------------------------

    def _get_supervisors_file(self) -> Path:
        return self.base_dir / "active_supervisors.json"

    def register_active_supervisor(
        self,
        pid: int,
        profile_name: str,
        profile_id: Any,
        conversation_id: Optional[str] = None,
        pane_info: Optional[Dict[str, Any]] = None,
        cwd: Optional[str] = None,
        child_pid: Optional[int] = None,
    ) -> None:
        """Registers or updates a running SessionRunner supervisor session."""
        sup_file = self._get_supervisors_file()
        lock_file = self.base_dir / "supervisors.lock"
        resolved_cwd = cwd
        if resolved_cwd is None:
            try:
                resolved_cwd = os.getcwd()
            except Exception:
                resolved_cwd = ""
        with file_lock(lock_file):
            data = {}
            if sup_file.is_file():
                try:
                    data = json.loads(sup_file.read_text(encoding="utf-8"))
                except Exception:
                    data = {}

            # Prune stale PIDs safely without killing on Windows
            active_data = {}
            for spid_str, info in data.items():
                try:
                    spid = int(spid_str)
                    if is_process_alive(spid):
                        active_data[spid_str] = info
                except (OSError, ValueError):
                    pass

            prev = active_data.get(str(pid), {})
            active_data[str(pid)] = {
                "pid": pid,
                "profile_name": profile_name,
                "profile_id": profile_id,
                "conversation_id": conversation_id or "",
                "cwd": resolved_cwd or prev.get("cwd", ""),
                "child_pid": child_pid,
                "started_at": prev.get("started_at") or time.time(),
                "pane_info": pane_info if pane_info is not None else prev.get("pane_info", {}),
            }

            tmp_file = sup_file.with_suffix(".tmp")
            tmp_file.write_text(json.dumps(active_data, indent=2, ensure_ascii=False), encoding="utf-8")
            tmp_file.replace(sup_file)

    def unregister_active_supervisor(self, pid: int) -> None:
        """Removes a SessionRunner supervisor session upon termination."""
        sup_file = self._get_supervisors_file()
        lock_file = self.base_dir / "supervisors.lock"
        with file_lock(lock_file):
            if sup_file.is_file():
                try:
                    data = json.loads(sup_file.read_text(encoding="utf-8"))
                    if str(pid) in data:
                        del data[str(pid)]
                        tmp_file = sup_file.with_suffix(".tmp")
                        tmp_file.write_text(json.dumps(data, indent=2, ensure_ascii=False), encoding="utf-8")
                        tmp_file.replace(sup_file)
                except Exception:
                    pass
            # Also clean any leftover relay command file for this pid
            cmd_file = self.base_dir / f"relay_cmd_{pid}.json"
            if cmd_file.is_file():
                try:
                    cmd_file.unlink(missing_ok=True)
                except Exception:
                    pass

    @staticmethod
    def _read_proc_cwd(pid: Optional[int]) -> str:
        if not pid or pid <= 0:
            return ""
        try:
            cwd_link = Path(f"/proc/{pid}/cwd")
            if cwd_link.is_symlink():
                return os.readlink(cwd_link)
        except OSError:
            pass
        return ""

    @staticmethod
    def _read_proc_ppid(pid: Optional[int]) -> Optional[int]:
        if not pid or pid <= 0:
            return None
        try:
            stat_text = Path(f"/proc/{pid}/stat").read_text(encoding="utf-8", errors="ignore")
            rparen = stat_text.rfind(")")
            if rparen != -1:
                fields = stat_text[rparen + 2 :].split()
                if len(fields) >= 2 and fields[1].isdigit():
                    return int(fields[1])
        except Exception:
            pass
        return None

    @staticmethod
    def _read_proc_cmdline_args(pid: Optional[int]) -> List[str]:
        if not pid or pid <= 0:
            return []
        try:
            raw = Path(f"/proc/{pid}/cmdline").read_bytes()
            return [p.decode("utf-8", errors="ignore") for p in raw.split(b"\x00") if p]
        except Exception:
            return []

    def _resolve_process_root_cid(
        self,
        profile_name: str,
        pid: int,
        cwd: str,
        summary_cache: Tuple[List[Dict[str, Any]], Dict[str, Dict[str, Any]], Dict[str, str]],
    ) -> Tuple[str, bool]:
        """
        Returns (root_cid, fd_dir_available) for a live agy process.
        Prefers open /conversations/*.db FDs; only falls back to cmdline if no other DB is open.
        """
        _, by_id, _ = summary_cache
        fd_available = Path(f"/proc/{pid}/fd").is_dir()
        open_cids = inspect_agy_process_conversations(pid)
        if open_cids:
            roots: List[str] = []
            for cid in open_cids:
                info = self.resolve_root_conversation(profile_name, cid, _summary_cache=summary_cache)
                rid = cid if not info["is_subagent"] else (
                    info["id"] if (info["root_db_exists"] and info["id"]) else ""
                )
                if rid and rid not in roots:
                    roots.append(rid)
            if len(roots) > 1 and cwd:
                for rid in roots:
                    meta = by_id.get(rid)
                    if meta and self._workspace_uris_match(
                        meta.get("workspace_uris"), cwd, allow_subdir=True, real_home=self.real_home
                    ):
                        return rid, fd_available
            if roots:
                return roots[0], fd_available
            return "", fd_available

        # No open conversation DB in /proc/<pid>/fd (e.g. startup window or non-Linux): check cmdline
        cmd_cid = extract_cid_from_args(self._read_proc_cmdline_args(pid))
        if cmd_cid:
            info = self.resolve_root_conversation(profile_name, cmd_cid, _summary_cache=summary_cache)
            rid = cmd_cid if not info["is_subagent"] else (
                info["id"] if (info["root_db_exists"] and info["id"]) else ""
            )
            return rid, fd_available
        return "", fd_available

    def get_active_profile_sessions(self, profile_identifier: str) -> List[Dict[str, Any]]:
        """
        Discovers live running sessions (supervisors + agy processes) for a profile,
        binding each live session to its true open conversation_id and workspace/project.
        """
        registry = self._load_registry()
        norm = str(profile_identifier or "").strip().lower()
        target_p = None
        for p in registry.get("profiles", []):
            if (
                str(p.get("id", "")).lower() == norm
                or str(p.get("name", "")).lower() == norm
                or str(p.get("email", "")).lower() == norm
            ):
                target_p = p
                break
        if not target_p:
            return []

        pname = target_p["name"]
        pdir = self.get_profile_dir(pname)
        summary_cache = self._load_conversation_summary_rows(pname)
        _, by_id, _ = summary_cache

        # 1. Collect alive supervisors registered for this profile
        sups_by_pid: Dict[int, Dict[str, Any]] = {}
        sup_file = self._get_supervisors_file()
        if sup_file.is_file():
            try:
                raw_sups = json.loads(sup_file.read_text(encoding="utf-8"))
                for spid_str, info in raw_sups.items():
                    try:
                        spid = int(spid_str)
                        if (
                            isinstance(info, dict)
                            and info.get("profile_name") == pname
                            and is_process_alive(spid)
                        ):
                            sups_by_pid[spid] = info
                    except (ValueError, OSError):
                        pass
            except Exception:
                pass

        # 2. Collect live agy OS processes for this profile (excluding supervisor Python PIDs)
        all_pids = get_profile_active_pids(pdir)
        agy_pids = [pid for pid in all_pids if pid not in sups_by_pid and is_process_alive(pid)]

        paired_agy_by_sup: Dict[int, int] = {}
        claimed_agy: set = set()
        for spid, sinfo in sups_by_pid.items():
            cpid = sinfo.get("child_pid")
            if isinstance(cpid, int) and cpid > 0 and is_process_alive(cpid):
                paired_agy_by_sup[spid] = cpid
                claimed_agy.add(cpid)

        for apid in agy_pids:
            if apid in claimed_agy:
                continue
            ppid = self._read_proc_ppid(apid)
            if ppid and ppid in sups_by_pid and ppid not in paired_agy_by_sup:
                paired_agy_by_sup[ppid] = apid
                claimed_agy.add(apid)

        sessions: List[Dict[str, Any]] = []
        seen_keys: set = set()

        def _project_from_meta_or_cwd(cid_val: str, cwd_val: str) -> str:
            if cwd_val:
                proj = detect_project_name(Path(cwd_val), real_home=self.real_home)
                if proj:
                    return proj
            meta = by_id.get(cid_val) if cid_val else None
            if meta:
                uris = self._parse_workspace_uris(meta.get("workspace_uris"))
                if uris:
                    return detect_project_name(Path(uris[0]), real_home=self.real_home) or Path(uris[0]).name
            return ""

        def _append_session(
            cid_val: str,
            cwd_val: str,
            pid_val: int,
            sup_pid_val: Optional[int],
            pane_info_val: Dict[str, Any],
        ) -> None:
            pane_id = (
                pane_info_val.get("herdr_pane_id")
                or pane_info_val.get("tmux_pane")
                or pane_info_val.get("orca_terminal_handle")
                or ""
            )
            dedup_key = (cid_val, pane_id or self._normalize_workspace_path(cwd_val) or str(pid_val))
            if dedup_key in seen_keys:
                return
            seen_keys.add(dedup_key)
            meta = by_id.get(cid_val) if cid_val else None
            title = (
                meta["title"]
                if meta and meta.get("title")
                else (f"Conversation {cid_val[:8]}" if cid_val else "")
            )
            sessions.append({
                "conversation_id": cid_val,
                "title": title,
                "cwd": cwd_val,
                "project": _project_from_meta_or_cwd(cid_val, cwd_val),
                "pane_id": pane_id,
                "pane_info": pane_info_val,
                "pid": pid_val,
                "supervisor_pid": sup_pid_val,
            })

        # 3. Build sessions for registered supervisors
        for spid, sinfo in sups_by_pid.items():
            apid = paired_agy_by_sup.get(spid)
            scwd = (
                sinfo.get("cwd")
                or (self._read_proc_cwd(apid) if apid else "")
                or self._read_proc_cwd(spid)
            )
            pinfo = sinfo.get("pane_info") or {}
            live_cid = ""
            fd_checked = False
            if apid:
                live_cid, fd_checked = self._resolve_process_root_cid(pname, apid, scwd, summary_cache)

            if not live_cid and not fd_checked:
                reg_cid = str(sinfo.get("conversation_id") or "").strip()
                if reg_cid:
                    rinfo = self.resolve_root_conversation(pname, reg_cid, _summary_cache=summary_cache)
                    live_cid = reg_cid if not rinfo["is_subagent"] else (
                        rinfo["id"] if (rinfo["root_db_exists"] and rinfo["id"]) else ""
                    )

            # When paused between runs (no live child agy process) and conversation_id wasn't recorded,
            # infer strictly within this supervisor's own workspace (never crossing projects!)
            if not live_cid and not apid and scwd:
                recent_ws = self.get_most_recent_conversation(pname, workspace_path=scwd)
                if recent_ws:
                    live_cid = recent_ws["id"]

            _append_session(live_cid, scwd, apid or spid, spid, pinfo)

        # 4. Build sessions for standalone agy processes (e.g. --direct mode or legacy supervisor)
        for apid in agy_pids:
            if apid in claimed_agy:
                continue
            acwd = self._read_proc_cwd(apid)
            env_vars = self._read_proc_environ(apid)
            pinfo = {
                "herdr_pane_id": env_vars.get("HERDR_PANE_ID"),
                "hc_terminal_id": env_vars.get("HC_TERMINAL_ID"),
                "tmux_pane": env_vars.get("TMUX_PANE"),
                "orca_terminal_handle": env_vars.get("ORCA_TERMINAL_HANDLE"),
            }
            live_cid, fd_checked = self._resolve_process_root_cid(pname, apid, acwd, summary_cache)
            if not live_cid and not fd_checked and acwd:
                recent_ws = self.get_most_recent_conversation(pname, workspace_path=acwd)
                if recent_ws:
                    live_cid = recent_ws["id"]
            _append_session(live_cid, acwd, apid, None, pinfo)

        sessions.sort(key=lambda s: (0 if s.get("conversation_id") else 1))
        return sessions

    def find_active_supervisor(
        self,
        profile_identifier: Optional[str] = None,
        conversation_id: Optional[str] = None,
        workspace_path: Optional[str] = None,
    ) -> Optional[Dict[str, Any]]:
        """
        Locates an active supervisor process matching conversation_id or profile.
        Strictly refuses to hijack a supervisor running a different conversation or different workspace.
        """
        sup_file = self._get_supervisors_file()
        if not sup_file.is_file():
            return None

        lock_file = self.base_dir / "supervisors.lock"
        with file_lock(lock_file):
            try:
                data = json.loads(sup_file.read_text(encoding="utf-8"))
            except Exception:
                return None

            target_p = self.find_profile(profile_identifier) if profile_identifier else None
            target_p_name = target_p["name"] if target_p else (str(profile_identifier) if profile_identifier else None)

            convo_workspaces = (
                self.get_conversation_workspace_paths(conversation_id, fallback_cwd=False)
                if conversation_id
                else []
            )
            if workspace_path and not convo_workspaces:
                convo_workspaces = [workspace_path]

            active_data: Dict[str, Any] = {}
            exact_match: Optional[Dict[str, Any]] = None
            workspace_fallbacks: List[Dict[str, Any]] = []
            unscoped_fallbacks: List[Dict[str, Any]] = []

            # Map child agy processes by ppid in case legacy supervisor lacks child_pid
            agy_by_ppid: Dict[int, int] = {}
            if target_p_name:
                pdir = self.get_profile_dir(target_p_name)
                for apid in get_profile_active_pids(pdir):
                    if str(apid) not in data:
                        ppid = self._read_proc_ppid(apid)
                        if ppid:
                            agy_by_ppid[ppid] = apid

            summary_caches: Dict[str, Any] = {}

            for spid_str, info in data.items():
                try:
                    spid = int(spid_str)
                    if not is_process_alive(spid):
                        continue
                    active_data[spid_str] = info

                    pname = str(info.get("profile_name") or "")
                    sup_cwd = str(info.get("cwd") or "") or self._read_proc_cwd(spid)
                    cpid = info.get("child_pid")
                    if not (isinstance(cpid, int) and cpid > 0 and is_process_alive(cpid)):
                        cpid = agy_by_ppid.get(spid)

                    live_cid = ""
                    fd_checked = False
                    if cpid and pname:
                        scache = summary_caches.setdefault(pname, self._load_conversation_summary_rows(pname))
                        live_cid, fd_checked = self._resolve_process_root_cid(pname, cpid, sup_cwd, scache)

                    reg_cid = str(info.get("conversation_id") or "").strip()
                    effective_cid = live_cid or ("" if fd_checked else reg_cid)

                    # 1. Exact conversation_id match
                    if conversation_id and (
                        effective_cid == conversation_id
                        or (not live_cid and not fd_checked and reg_cid == conversation_id)
                    ):
                        exact_match = info
                        continue

                    # 2. Profile match (with strict cross-conversation and cross-workspace guards)
                    profile_matches = bool(
                        target_p_name
                        and (
                            pname == target_p_name
                            or str(info.get("profile_id")) == str(profile_identifier)
                        )
                    )
                    if not profile_matches:
                        continue

                    if not conversation_id:
                        if convo_workspaces and sup_cwd:
                            if self._workspace_uris_match(
                                convo_workspaces, sup_cwd, allow_subdir=True, real_home=self.real_home
                            ):
                                workspace_fallbacks.append(info)
                        else:
                            unscoped_fallbacks.append(info)
                        continue

                    # Never hijack a supervisor actively running a different conversation!
                    if effective_cid and effective_cid != conversation_id:
                        continue

                    # Never hijack a supervisor running in a different project workspace!
                    if convo_workspaces and sup_cwd:
                        if self._workspace_uris_match(
                            convo_workspaces, sup_cwd, allow_subdir=True, real_home=self.real_home
                        ):
                            workspace_fallbacks.append(info)
                        continue

                    unscoped_fallbacks.append(info)
                except (OSError, ValueError):
                    pass

            # If pruning removed any entries, save cleaned active_data
            if len(active_data) != len(data):
                try:
                    tmp_file = sup_file.with_suffix(".tmp")
                    tmp_file.write_text(json.dumps(active_data, indent=2, ensure_ascii=False), encoding="utf-8")
                    tmp_file.replace(sup_file)
                except Exception:
                    pass

            if exact_match:
                return exact_match
            if len(workspace_fallbacks) == 1:
                return workspace_fallbacks[0]
            if workspace_fallbacks and not conversation_id:
                return workspace_fallbacks[0]
            if not conversation_id and unscoped_fallbacks:
                return unscoped_fallbacks[0]
            if conversation_id and not convo_workspaces and len(unscoped_fallbacks) == 1:
                return unscoped_fallbacks[0]
            return None

    def dispatch_relay_to_supervisor(
        self,
        target_pid: int,
        target_profile: str,
        conversation_id: str
    ) -> bool:
        """Dispatches an in-place relay command to an active SessionRunner supervisor via Sentinel file / SIGUSR1."""
        if not is_process_alive(target_pid):
            return False

        cmd_file = self.base_dir / f"relay_cmd_{target_pid}.json"
        try:
            cmd_data = {
                "target_profile": target_profile,
                "conversation_id": conversation_id,
                "timestamp": time.time()
            }
            tmp_cmd = cmd_file.with_suffix(".tmp")
            tmp_cmd.write_text(json.dumps(cmd_data, ensure_ascii=False), encoding="utf-8")
            tmp_cmd.replace(cmd_file)

            if hasattr(signal, "SIGUSR1"):
                try:
                    os.kill(target_pid, signal.SIGUSR1)
                except Exception:
                    pass
            return True
        except Exception:
            try:
                cmd_file.unlink(missing_ok=True)
            except Exception:
                pass
            return False

    @staticmethod
    def _read_proc_environ(pid: int) -> Dict[str, str]:
        """Safely reads environment variables of a process from /proc/<pid>/environ."""
        env = {}
        try:
            env_file = Path(f"/proc/{pid}/environ")
            if env_file.is_file():
                raw = env_file.read_bytes()
                for part in raw.split(b"\x00"):
                    if b"=" in part:
                        k, v = part.split(b"=", 1)
                        env[k.decode("utf-8", errors="ignore")] = v.decode("utf-8", errors="ignore")
        except Exception:
            pass
        return env

    def get_conversation_workspace_paths(
        self,
        conversation_id: str,
        *,
        fallback_cwd: bool = False,
    ) -> List[str]:
        """Finds workspace directories recorded for conversation_id (without polluting server's os.getcwd())."""
        paths: List[str] = []
        if not conversation_id:
            return []

        registry = self._load_registry()
        for p in registry.get("profiles", []):
            pdir = self.get_profile_dir(p["name"])
            sum_db = pdir / ".gemini" / "antigravity-cli" / "conversation_summaries.db"
            if sum_db.is_file():
                try:
                    conn = sqlite3.connect(f"file:{sum_db.resolve()}?mode=ro", uri=True, timeout=2.0)
                    cur = conn.cursor()
                    cur.execute(
                        "SELECT workspace_uris FROM conversation_summaries WHERE conversation_id = ? LIMIT 1;",
                        (conversation_id,)
                    )
                    row = cur.fetchone()
                    conn.close()
                    if row and row[0]:
                        for norm_u in self._parse_workspace_uris(row[0]):
                            if norm_u not in paths:
                                paths.append(norm_u)
                except Exception:
                    pass

        if fallback_cwd and not paths:
            try:
                cwd = self._normalize_workspace_path(os.getcwd())
                if cwd:
                    paths.append(cwd)
            except Exception:
                pass

        return paths

    def dispatch_relay_to_multiplexer(
        self,
        from_identifier: Optional[str],
        target_profile: str,
        conversation_id: str
    ) -> Optional[Dict[str, Any]]:
        """
        Tier 2 Fallback: Injects relay command directly into active Herdr or Tmux terminal pane.
        Used when no SessionRunner supervisor is registered for the conversation.
        """
        if not conversation_id:
            return None

        target_p = self.find_profile(target_profile)
        target_name = target_p["name"] if target_p else str(target_profile)
        target_id = str(target_p["id"]) if target_p else ""

        from_p = self.find_profile(from_identifier) if from_identifier else None
        from_name = from_p["name"] if from_p else (str(from_identifier) if from_identifier else "")
        from_id = str(from_p["id"]) if from_p else ""

        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{0,127}", str(conversation_id or "")):
            return {"success": False, "error": "Invalid conversation_id."}
        # Determine shortcut or multi command string
        if target_id and shutil.which(f"agy-{target_id}"):
            cmd_str = f"agy-{target_id} --conversation {conversation_id}"
        elif target_name and shutil.which(f"agy-{target_name}"):
            cmd_str = f"agy-{target_name} --conversation {conversation_id}"
        else:
            cmd_str = f"agy-multi run {target_id or target_name} --conversation {conversation_id}"

        candidate_paths = self.get_conversation_workspace_paths(conversation_id, fallback_cwd=False)
        pane_cwd = Path(candidate_paths[0]) if candidate_paths else None
        pane_title = format_terminal_title(
            target_name,
            target_id,
            suffix=f"• {conversation_id[:8]}",
            cwd=pane_cwd,
            real_home=self.real_home,
        )

        def _cwd_matches_convo(reported_cwd: Optional[str]) -> bool:
            if not reported_cwd or not candidate_paths:
                return False
            return self._workspace_uris_match(
                candidate_paths, reported_cwd, allow_subdir=True, real_home=self.real_home
            )

        def _cwd_conflicts_with_convo(reported_cwd: Optional[str]) -> bool:
            if not reported_cwd or not candidate_paths:
                return False
            return not _cwd_matches_convo(reported_cwd)

        # 1. Scan for any running OS process or active supervisor associated with this conversation
        running_proc = find_process_running_conversation(conversation_id)
        running_herdr_pane = None
        running_hc_terminal = None
        running_tmux_pane = None
        running_orca_handle = None

        active_sup = self.find_active_supervisor(conversation_id=conversation_id)
        if active_sup and active_sup.get("pane_info"):
            running_herdr_pane = active_sup["pane_info"].get("herdr_pane_id")
            running_hc_terminal = active_sup["pane_info"].get("hc_terminal_id")
            running_tmux_pane = active_sup["pane_info"].get("tmux_pane")
            running_orca_handle = active_sup["pane_info"].get("orca_terminal_handle")

        if running_proc:
            pid = running_proc.get("pid")
            if pid:
                env_vars = self._read_proc_environ(pid)
                running_herdr_pane = running_herdr_pane or env_vars.get("HERDR_PANE_ID")
                running_hc_terminal = running_hc_terminal or env_vars.get("HC_TERMINAL_ID")
                running_tmux_pane = running_tmux_pane or env_vars.get("TMUX_PANE")
                running_orca_handle = running_orca_handle or env_vars.get("ORCA_TERMINAL_HANDLE")

        # 2. Check Herdr
        if shutil.which("herdr"):
            try:
                res = subprocess.run(
                    ["herdr", "pane", "list"],
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    timeout=3
                )
                if res.returncode == 0 and res.stdout.strip():
                    data = json.loads(res.stdout)
                    panes = data.get("result", {}).get("panes", [])
                    scored_panes = []
                    for p in panes:
                        pid_val = p.get("pane_id")
                        if not pid_val:
                            continue
                        score = 0
                        # Priority 1: Exact PID environment match (HERDR_PANE_ID or HC_TERMINAL_ID -> tokens.hc_addr)
                        tokens = p.get("tokens")
                        hc_addr = str(tokens.get("hc_addr") or "").strip() if isinstance(tokens, dict) else ""
                        if (running_herdr_pane and pid_val == running_herdr_pane) or (
                            running_hc_terminal and hc_addr == running_hc_terminal
                        ):
                            score += 1000
                        # Priority 2: Herdr agent_session exact value
                        agent_sess = p.get("agent_session")
                        if isinstance(agent_sess, dict) and agent_sess.get("value") == conversation_id:
                            score += 500
                        # Priority 3: Label or terminal_title contains conversation id prefix
                        lbl = str(p.get("label", ""))
                        title = str(p.get("terminal_title", ""))
                        if conversation_id[:8] in lbl or conversation_id[:8] in title:
                            score += 200
                        # Priority 4: From profile in label/title
                        cwd = p.get("cwd") or p.get("foreground_cwd")
                        # Never hijack a pane belonging to a different project workspace unless explicitly bound to this conversation
                        if score < 200 and _cwd_conflicts_with_convo(cwd):
                            continue
                        if from_name and (from_name in lbl or from_name in title):
                            score += 100
                        if from_id and f"[P{from_id}]" in lbl:
                            score += 100
                        # Priority 5: CWD matches conversation workspace
                        if _cwd_matches_convo(cwd):
                            score += 50
                        # Priority 6: Focused pane bonus
                        if p.get("focused") is True:
                            score += 20

                        if score >= 50:
                            scored_panes.append((score, pid_val))

                    if scored_panes:
                        scored_panes.sort(key=lambda x: x[0], reverse=True)
                        target_pane_id = scored_panes[0][1]

                        # Gracefully terminate old running process if any to unlock SQLite WAL
                        if running_proc and running_proc.get("pid"):
                            interrupt_process(running_proc["pid"])

                        # Send C-c to clear prompt
                        subprocess.run(["herdr", "pane", "send-keys", target_pane_id, "C-c"], capture_output=True, timeout=3)
                        time.sleep(0.3)
                        # Inject command and press enter (avoids bracketed paste issue)
                        subprocess.run(["herdr", "pane", "send-text", target_pane_id, cmd_str], capture_output=True, timeout=3)
                        subprocess.run(["herdr", "pane", "send-keys", target_pane_id, "enter"], capture_output=True, timeout=3)
                        # Rename pane and tab
                        subprocess.run(["herdr", "pane", "rename", target_pane_id, pane_title], capture_output=True, timeout=3)
                        target_tab_id = next((p.get("tab_id") for p in panes if p.get("pane_id") == target_pane_id), None)
                        if target_tab_id:
                            subprocess.run(["herdr", "tab", "rename", target_tab_id, pane_title], capture_output=True, timeout=3)

                        return {
                            "multiplexer": "herdr",
                            "pane_id": target_pane_id,
                            "command": cmd_str,
                            "title": pane_title
                        }
            except Exception:
                pass

        # 3. Check Tmux
        if shutil.which("tmux"):
            try:
                res = subprocess.run(
                    ["tmux", "list-panes", "-a", "-F", "#{pane_id}\t#{session_name}:#{window_index}.#{pane_index}\t#{pane_current_path}\t#{pane_title}\t#{pane_active}"],
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    timeout=3
                )
                if res.returncode == 0 and res.stdout.strip():
                    scored_panes = []
                    for line in res.stdout.splitlines():
                        parts = line.strip().split("\t")
                        if len(parts) < 5:
                            continue
                        tpane_id, ttarget, tpath, ttitle, tact = parts[0], parts[1], parts[2], parts[3], parts[4]
                        score = 0
                        if running_tmux_pane and (tpane_id == running_tmux_pane or ttarget == running_tmux_pane):
                            score += 1000
                        if conversation_id[:8] in ttitle:
                            score += 200
                        if score < 200 and _cwd_conflicts_with_convo(tpath):
                            continue
                        if from_name and from_name in ttitle:
                            score += 100
                        if from_id and f"[P{from_id}]" in ttitle:
                            score += 100
                        if _cwd_matches_convo(tpath):
                            score += 50
                        if tact == "1":
                            score += 20

                        if score >= 50:
                            scored_panes.append((score, tpane_id))

                    if scored_panes:
                        scored_panes.sort(key=lambda x: x[0], reverse=True)
                        target_pane_id = scored_panes[0][1]

                        if running_proc and running_proc.get("pid"):
                            interrupt_process(running_proc["pid"])

                        subprocess.run(["tmux", "send-keys", "-t", target_pane_id, "C-c"], capture_output=True, timeout=3)
                        time.sleep(0.3)
                        subprocess.run(["tmux", "send-keys", "-t", target_pane_id, cmd_str, "Enter"], capture_output=True, timeout=3)
                        subprocess.run(["tmux", "select-pane", "-t", target_pane_id, "-T", pane_title], capture_output=True, timeout=3)

                        return {
                            "multiplexer": "tmux",
                            "pane_id": target_pane_id,
                            "command": cmd_str,
                            "title": pane_title
                        }
            except Exception:
                pass

        # 4. Check Orca client
        orca_bin = find_orca_binary()
        if orca_bin:
            try:
                extra_kwargs = {}
                if sys.platform == "win32":
                    extra_kwargs["creationflags"] = subprocess.CREATE_NO_WINDOW
                res = subprocess.run(
                    [orca_bin, "terminal", "list", "--json"],
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    timeout=3,
                    **extra_kwargs
                )
                if res.returncode == 0 and res.stdout.strip():
                    data = json.loads(res.stdout)
                    terminals = data.get("result", {}).get("terminals", [])
                    scored_terms = []
                    curr_handle = os.environ.get("ORCA_TERMINAL_HANDLE")
                    for t in terminals:
                        thandle = t.get("handle")
                        if not thandle or not t.get("connected"):
                            continue
                        score = 0
                        if running_orca_handle and thandle == running_orca_handle:
                            score += 1000
                        elif curr_handle and thandle == curr_handle:
                            score += 800
                        ttitle = str(t.get("title") or "")
                        if conversation_id[:8] in ttitle:
                            score += 200
                        tpath = t.get("worktreePath")
                        if score < 200 and _cwd_conflicts_with_convo(tpath):
                            continue
                        if from_name and from_name in ttitle:
                            score += 100
                        if from_id and f"[P{from_id}]" in ttitle:
                            score += 100
                        if _cwd_matches_convo(tpath):
                            score += 50
                        
                        if score >= 50:
                            scored_terms.append((score, thandle))

                    if scored_terms:
                        scored_terms.sort(key=lambda x: x[0], reverse=True)
                        target_handle = scored_terms[0][1]

                        if running_proc and running_proc.get("pid"):
                            interrupt_process(running_proc["pid"])

                        subprocess.run([orca_bin, "terminal", "send", "--terminal", target_handle, "--interrupt"], capture_output=True, timeout=3, **extra_kwargs)
                        time.sleep(0.3)
                        subprocess.run([orca_bin, "terminal", "send", "--terminal", target_handle, "--text", cmd_str, "--enter"], capture_output=True, timeout=3, **extra_kwargs)
                        subprocess.run([orca_bin, "terminal", "rename", "--terminal", target_handle, "--title", pane_title], capture_output=True, timeout=3, **extra_kwargs)

                        return {
                            "multiplexer": "orca",
                            "pane_id": target_handle,
                            "command": cmd_str,
                            "title": pane_title
                        }
            except Exception:
                pass

        return None



