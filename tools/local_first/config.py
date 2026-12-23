"""fhc-local's config file. Everything is checked when it is read: an unknown key or a wrong type is refused, so a
typo cannot silently change what runs."""
import json
import os
import re
from urllib.parse import urlsplit


class ConfigError(Exception):
    pass


TIER_DEFAULTS = {"tries": 2, "max_tokens": 8000, "max_tools": 150, "wall": 1800, "start_timeout": 300,
                 "temperature": None, "top_p": None, "top_k": None, "start": None, "stop": None}
NUMBER = (int, float)
TIER_TYPES = {"name": str, "url": str, "ctx": int, "tries": int, "max_tokens": int, "max_tools": int, "wall": NUMBER,
              "start_timeout": NUMBER, "temperature": NUMBER, "top_p": NUMBER, "top_k": int, "start": str, "stop": str}
REPO_TYPES = {"path": str, "ro_binds": list, "path_dirs": list, "env": dict, "init": str}
POSITIVE = ("ctx", "tries", "max_tokens", "max_tools", "wall", "start_timeout")


def config_path(env):
    return env.get("FHC_LOCAL_CONFIG") or os.path.join(env.get("HOME") or os.path.expanduser("~"),
                                                       ".config", "fhc-delegate", "local.json")


def _object(value, types, where):
    if not isinstance(value, dict):
        raise ConfigError(f"{where} must be an object")
    for key, v in value.items():
        if key not in types:
            raise ConfigError(f"{where}: unknown key {key!r}")
        if not isinstance(v, types[key]) or isinstance(v, bool):
            want = "a number" if types[key] is NUMBER else f"of type {types[key].__name__}"
            raise ConfigError(f"{where}: {key!r} must be {want}")
    return value


def _tier(raw, i):
    where = f"tiers[{i}]"
    _object(raw, TIER_TYPES, where)
    for key in ("name", "url", "ctx"):
        if key not in raw:
            raise ConfigError(f"{where}: {key!r} is required")
    tier = dict(TIER_DEFAULTS, **raw)
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]*", tier["name"]):
        raise ConfigError(f"{where}: name may hold letters, digits, '.', '_' and '-' only")
    if not re.match(r"https?://[^/\s]+", tier["url"]):
        raise ConfigError(f"{where}: url must be http://HOST:PORT")
    try:
        urlsplit(tier["url"]).port
    except ValueError as e:
        raise ConfigError(f"{where}: url: {e}")
    tier["url"] = tier["url"].rstrip("/")
    for key in POSITIVE:
        if not tier[key] > 0:
            raise ConfigError(f"{where}: {key!r} must be greater than 0")
    if tier["max_tokens"] >= tier["ctx"]:
        raise ConfigError(f"{where}: max_tokens must be smaller than ctx")
    return tier


def _repo(raw, i):
    where = f"repos[{i}]"
    _object(raw, REPO_TYPES, where)
    if not raw.get("path"):
        raise ConfigError(f"{where}: 'path' is required")
    repo = dict({"ro_binds": [], "path_dirs": [], "env": {}, "init": ""}, **raw)
    repo["path"] = os.path.expanduser(repo["path"])
    for key in ("ro_binds", "path_dirs"):
        if not all(isinstance(p, str) and os.path.isabs(os.path.expanduser(p)) for p in repo[key]):
            raise ConfigError(f"{where}: {key!r} must be a list of absolute (or ~) paths")
        repo[key] = [os.path.expanduser(p) for p in repo[key]]
    if not all(isinstance(v, str) and re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", k) for k, v in repo["env"].items()):
        raise ConfigError(f"{where}: 'env' must map variable names to strings")
    return repo


def load(env):
    """(config or None when there is no file, path). Raises ConfigError."""
    path = config_path(env)
    try:
        with open(path, encoding="utf-8") as f:
            raw = json.load(f)
    except FileNotFoundError:
        return None, path
    except (OSError, ValueError) as e:
        raise ConfigError(f"cannot read {path}: {e}")
    if not isinstance(raw, dict):
        raise ConfigError(f"{path}: the top level must be an object")
    for key in raw:
        if key not in ("enabled", "tiers", "repos", "gate", "gate_timeout"):
            raise ConfigError(f"{path}: unknown key {key!r}")
    if not isinstance(raw.get("enabled", False), bool):
        raise ConfigError(f"{path}: 'enabled' must be true or false")
    for key in ("tiers", "repos"):
        if not isinstance(raw.get(key, []), list):
            raise ConfigError(f"{path}: {key!r} must be a list")
    gate, gate_timeout = raw.get("gate"), raw.get("gate_timeout", 20)
    if "gate" in raw and not (isinstance(gate, str) and gate.strip()):
        raise ConfigError(f"{path}: 'gate' must be a command")
    if not isinstance(gate_timeout, NUMBER) or isinstance(gate_timeout, bool):
        raise ConfigError(f"{path}: 'gate_timeout' must be a number")
    if not 0 < gate_timeout <= 3600:          # also refuses Infinity and NaN, which json.load accepts
        raise ConfigError(f"{path}: 'gate_timeout' must be greater than 0 and at most 3600 (seconds)")
    tiers = [_tier(t, i) for i, t in enumerate(raw.get("tiers", []))]
    names = [t["name"] for t in tiers]
    if len(set(names)) != len(names):
        raise ConfigError(f"{path}: two tiers have the same name")
    return {"enabled": raw.get("enabled", False), "tiers": tiers, "gate": gate, "gate_timeout": gate_timeout,
            "repos": [_repo(r, i) for i, r in enumerate(raw.get("repos", []))]}, path


def state(env):
    """(on, reason, config). FHC_LOCAL=1 / 0 overrides "enabled" for one run; 1 still needs a config file."""
    override = env.get("FHC_LOCAL", "")
    if override not in ("", "0", "1"):
        raise ConfigError(f"FHC_LOCAL must be 0 or 1, not {override!r}")
    if override == "0":              # off is off, even when the config cannot be read
        try:
            return False, "FHC_LOCAL=0", load(env)[0]
        except ConfigError:
            return False, "FHC_LOCAL=0", None
    cfg, path = load(env)
    if cfg is None:
        return False, f"no config file at {path}", None
    if override != "1" and not cfg["enabled"]:
        return False, f'"enabled" is not true in {path}', cfg
    if not cfg["tiers"]:
        raise ConfigError(f"{path}: turned on but no tiers are configured")
    return True, "FHC_LOCAL=1" if override == "1" else f"enabled in {path}", cfg
