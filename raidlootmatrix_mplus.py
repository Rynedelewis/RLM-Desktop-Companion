#!/usr/bin/env python3
"""
raidlootmatrix_mplus.py — Mythic+ Weekly Run Import Script
=================================================
Reads active roster from RaidLootMatrix SavedVariables, fetches each player's
M+ runs for the current/last reset week from Raider.IO, and writes raw
run data into RaidLootMatrixMplusImport for in-game EP calculation.

EP is calculated IN-GAME by the addon using Settings -> Mythic+ values.
This script only fetches and stores raw run data (level, timed, dungeon,
roster extras, timestamp).

Usage:
  python raidlootmatrix_mplus.py                     # current week
  python raidlootmatrix_mplus.py --week last         # last completed week
  python raidlootmatrix_mplus.py --week both         # both last + current
  python raidlootmatrix_mplus.py --dry-run           # print results, don't write
  python raidlootmatrix_mplus.py --sv <path>         # override SavedVariables path
  python raidlootmatrix_mplus.py --account <NAME>    # override account name

Requires: pip install requests
"""

import argparse
import datetime
import json
import math
import os
import pathlib
import platform
import re
import sys
import time
import unicodedata

# Force UTF-8 output on Windows to avoid charmap errors
if sys.platform == "win32" and sys.stdout is not None:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")

try:
    import requests
except ImportError:
    print("ERROR: 'requests' library not found. Run:  pip install requests")
    sys.exit(1)

def is_wow_running():
    try:
        import subprocess
        system = platform.system()
        if system == "Windows":
            result = subprocess.run(["tasklist", "/FI", "IMAGENAME eq Wow.exe", "/NH"],
                                    capture_output=True, text=True, check=False,
                                    creationflags=0x08000000)
            return "Wow.exe" in result.stdout
        elif system == "Darwin":
            result = subprocess.run(["pgrep", "-f", "World of Warcraft"],
                                    capture_output=True, text=True, check=False)
            return bool(result.stdout.strip())
    except Exception:
        pass
    return False

# ─────────────────────────────────────────────────────────────────────────────
# Configuration
# ─────────────────────────────────────────────────────────────────────────────
# Default fallback configuration constants
DEFAULT_ACCOUNT      = ""
DEFAULT_REGION       = ""
DEFAULT_SEASON       = "season-midnight-1"
DEFAULT_RIO_DELAY    = 0.35
MAX_RUNS_PER_PLAYER  = 200    # Raider.IO supports up to ~250; grab as much history as possible

# Load dynamic configurations if config JSON exists
if getattr(sys, 'frozen', False):
    addon_dir = pathlib.Path(sys.executable).parent
else:
    addon_dir = pathlib.Path(__file__).parent
config_path = addon_dir / "rlm_importer_config.json"
config_data = {}
if config_path.exists():
    try:
        with open(config_path, encoding="utf-8") as f:
            config_data = json.load(f)
    except Exception as e:
        print(f"[WARNING] Failed to load config from {config_path}: {e}")

ACCOUNT = config_data.get("account", DEFAULT_ACCOUNT)
REGION = config_data.get("region", DEFAULT_REGION)
SEASON = config_data.get("season", DEFAULT_SEASON)
RIO_DELAY = float(config_data.get("rio_delay", DEFAULT_RIO_DELAY))
SEASON_START_DATE = config_data.get("season_start_date", "")
SEASON_START_TS = 0
if SEASON_START_DATE:
    try:
        dt_start = datetime.datetime.strptime(SEASON_START_DATE, "%Y-%m-%d").replace(tzinfo=datetime.timezone.utc)
        SEASON_START_TS = int(dt_start.timestamp())
    except Exception as e:
        print(f"[WARNING] Invalid season_start_date format '{SEASON_START_DATE}' in config. Expected YYYY-MM-DD. Error: {e}")


# Realm slug mapping: WoW format → Raider.IO slug
REALM_SLUGS = {
    "Illidan":            "illidan",
    "Area52":             "area-52",
    "Whisperwind":        "whisperwind",
    "Tichondrius":        "tichondrius",
    "Magtheridon":        "magtheridon",
    "Sargeras":           "sargeras",
    "Proudmoore":         "proudmoore",
    "Dentarg":            "dentarg",
    "Deathwing":          "deathwing",
    "Stormrage":          "stormrage",
    "Hyjal":              "hyjal",
    "Dragonmaw":          "dragonmaw",
    "pozzodelleternita":  "pozzo-delleternità",
    "pozzodelleternità":  "pozzo-delleternità",
    "pozzo-delleternita": "pozzo-delleternità",
}

# ─────────────────────────────────────────────────────────────────────────────
# Paths
# ─────────────────────────────────────────────────────────────────────────────
def get_sv_path(account=None, override=None):
    if override:
        return pathlib.Path(override)
    
    # Try dynamic configuration path from config_data first
    custom_path = config_data.get("wow_path")
    if custom_path:
        p = pathlib.Path(custom_path)
        for fname in ["RaidLootMatrixDB.lua", "RaidLootMatrixMplusImport.lua", "RaidLootMatrix.lua"]:
            if (p / fname).exists():
                return p
            if (p / "SavedVariables" / fname).exists():
                return p / "SavedVariables"
        if p.name == "SavedVariables":
            return p
        return p / "SavedVariables"

    acct = account or ACCOUNT
    system = platform.system()
    if system == "Windows":
        base = pathlib.Path(r"C:\Program Files (x86)\World of Warcraft\_retail_\WTF\Account")
    elif system == "Darwin":
        base = pathlib.Path.home() / "Library/Application Support/World of Warcraft/_retail_/WTF/Account"
    else:
        raise RuntimeError(f"Unsupported OS: {system}. Use --sv to specify path manually.")
    return base / acct / "SavedVariables"

# ─────────────────────────────────────────────────────────────────────────────
# Week calculation (dynamic based on Raider.IO region)
# ─────────────────────────────────────────────────────────────────────────────
_reg_lower = str(REGION).lower()
if _reg_lower == "eu":
    RESET_WEEKDAY  = 2   # Wednesday (Monday=0)
    RESET_HOUR_UTC = 7   # 07:00 UTC (08:00 CET)
elif _reg_lower in ["tw", "kr", "cn"]:
    RESET_WEEKDAY  = 2   # Wednesday (Monday=0)
    RESET_HOUR_UTC = 23  # Wednesday 23:00 UTC (Thursday 07:00/08:00 local time)
else:
    RESET_WEEKDAY  = 1   # Tuesday (Monday=0)
    RESET_HOUR_UTC = 15  # 15:00 UTC

def last_reset_utc():
    """Return the UTC datetime of the most recently completed reset."""
    now = datetime.datetime.now(datetime.timezone.utc)
    days_since = (now.weekday() - RESET_WEEKDAY) % 7
    candidate = (now - datetime.timedelta(days=days_since)).replace(
        hour=RESET_HOUR_UTC, minute=0, second=0, microsecond=0)
    if candidate > now:
        candidate -= datetime.timedelta(weeks=1)
    return candidate

def current_reset_utc():
    """Return the start of the currently active M+ week."""
    return last_reset_utc()

def prev_reset_utc():
    """Return the start of the week BEFORE the current one."""
    return last_reset_utc() - datetime.timedelta(weeks=1)

def next_reset_utc(reset_start):
    return reset_start + datetime.timedelta(weeks=1)

def get_week_start(ts):
    """Return the M+ reset Tuesday datetime for the week containing a unix timestamp."""
    dt = datetime.datetime.fromtimestamp(ts, tz=datetime.timezone.utc)
    days_since_reset = (dt.weekday() - RESET_WEEKDAY) % 7
    candidate = (dt - datetime.timedelta(days=days_since_reset)).replace(
        hour=RESET_HOUR_UTC, minute=0, second=0, microsecond=0)
    if candidate > dt:
        candidate -= datetime.timedelta(weeks=1)
    return candidate

# ─────────────────────────────────────────────────────────────────────────────
# Lua SavedVariables parser
# ─────────────────────────────────────────────────────────────────────────────
def _is_forever_sv_path(path_val):
    try:
        return "_forever_" in [pt.lower() for pt in pathlib.Path(path_val).parts]
    except Exception:
        return "_forever_" in str(path_val).lower()


def parse_sv(sv_path):
    """
    Extract active Retail roster and mplus config from RaidLootMatrix.lua.
    WoW: Forever directories and realmless '::Profile' blocks are explicitly skipped (Forever has no Mythic+).
    Returns: (roster: list of "Name-Realm", config: dict)
    Config is used for terminal EP preview only — EP is calculated in-game.
    """
    if _is_forever_sv_path(sv_path):
        return [], {}

    lua_file = None
    for candidate in ["RaidLootMatrixDB.lua", "RaidLootMatrix.lua"]:
        p = sv_path / candidate
        if p.exists():
            lua_file = p
            break
    if not lua_file:
        lua_file = sv_path / "RaidLootMatrixDB.lua"
    if not lua_file.exists():
        raise FileNotFoundError(f"SavedVariables file not found at: {lua_file}")

    with open(lua_file, encoding="utf-8", errors="replace") as f:
        text = f.read()

    # ── Active Retail roster (non-deleted entries with ep/gp inside Retail Realm::Profile blocks) ──
    roster = []
    entry_pattern = re.compile(
        r'\["([^"]+-[^"]+)"\]\s*=\s*\{([^{}]*?)\},',
        re.DOTALL
    )
    # Strip any realmless Forever profile blocks (["::..."]) if present so hyphenated Forever names never hit Raider.IO
    retail_scan_text = text
    try:
        import rlm_wowaudit_sync
        for fm in re.finditer(r'\["(::[^"]+)"\]\s*=\s*\{', retail_scan_text):
            f_tbl = rlm_wowaudit_sync.extract_lua_table(retail_scan_text, fm.start())
            if f_tbl:
                retail_scan_text = retail_scan_text.replace(f_tbl, "{}")
    except Exception:
        pass

    for m in entry_pattern.finditer(retail_scan_text):
        name, body = m.group(1), m.group(2)
        if '"deleted"' in body:
            continue
        if '["ep"]' in body or '["gp"]' in body:
            roster.append(name)

    # ── M+ config (for terminal preview only) ─────────────────────────────
    mplus_block_m = re.search(r'\["mplus"\]\s*=\s*\{([^{}]*?)\}', text, re.DOTALL)
    mplus_text = mplus_block_m.group(1) if mplus_block_m else ""

    def mp_num(key, default):
        m = re.search(r'\["' + re.escape(key) + r'"\]\s*=\s*([0-9.]+)', mplus_text)
        return float(m.group(1)) if m else default

    def mp_bool(key, default):
        m = re.search(r'\["' + re.escape(key) + r'"\]\s*=\s*(true|false)', mplus_text)
        if not m: return default
        return m.group(1) == "true"

    def mp_str(key, default):
        m = re.search(r'\["' + re.escape(key) + r'"\]\s*=\s*"([^"]*)"', mplus_text)
        return m.group(1) if m else default

    config = {
        "enabled":        mp_bool("enabled",        False),
        "baseEP":         int(mp_num("baseEP",       100)),
        "perLevel":       int(mp_num("perLevel",     5)),
        "minLevel":       int(mp_num("minLevel",     2)),
        "maxLevel":       int(mp_num("maxLevel",     12)),
        "untimedEnabled": mp_bool("untimedEnabled",  True),
        "untimedPct":     int(mp_num("untimedPct",   100)),
        "weeklyCap":      int(mp_num("weeklyCap",    0)),
        "rosterBonus1":   mp_str("rosterBonus1",     "0%"),
        "rosterBonus2":   mp_str("rosterBonus2",     "0%"),
        "rosterBonus3":   mp_str("rosterBonus3",     "0%"),
        "rosterBonus4":   mp_str("rosterBonus4",     "0%"),
    }

    return roster, config

# ─────────────────────────────────────────────────────────────────────────────
# EP preview calculation (terminal display only — NOT written to file)
# ─────────────────────────────────────────────────────────────────────────────
def parse_bonus(bonus_str, subtotal):
    s = str(bonus_str).strip()
    if "%" in s:
        pct = float(re.sub(r"[^0-9.]", "", s) or "0")
        return math.floor(subtotal * (pct / 100))
    return math.floor(float(s or "0"))

def calc_ep_preview(level, timed, roster_extras, config):
    """Calculate EP for terminal preview. Not written to Lua."""
    if level < config["minLevel"]:
        return 0
    clamped  = min(level, config["maxLevel"])
    subtotal = config["baseEP"] + clamped * config["perLevel"]
    extras   = max(0, min(roster_extras, 4))
    if extras > 0:
        bonus_ep = parse_bonus(config.get(f"rosterBonus{extras}", "0"), subtotal)
        subtotal += bonus_ep
    if not timed:
        if not config["untimedEnabled"]:
            return 0
        subtotal = math.floor(subtotal * (config["untimedPct"] / 100))
    return int(subtotal)

# ─────────────────────────────────────────────────────────────────────────────
# Raider.IO API
# ─────────────────────────────────────────────────────────────────────────────
def fetch_seasons_for_expansion(expansion_id):
    """Fetch Mythic+ seasons list for a specific expansion from Raider.IO static-data API."""
    url = "https://raider.io/api/v1/mythic-plus/static-data"
    params = {"expansion_id": expansion_id}
    try:
        import requests
        r = requests.get(url, params=params, timeout=15)
        if r.status_code == 200:
            data = r.json()
            return data.get("seasons") or []
    except Exception as e:
        print(f"[WARNING] Failed to fetch seasons for expansion {expansion_id}: {e}")
    return []

def realm_to_slug(realm):
    if realm in REALM_SLUGS:
        return REALM_SLUGS[realm]
    norm = re.sub(r"[^a-z0-9àáâäæãåāèéêëēîïíīôöòóœøōûüùúū]", "", realm.lower())
    if norm in REALM_SLUGS:
        return REALM_SLUGS[norm]
    clean = realm.lower().strip()
    return clean.replace("'", "").replace(" ", "-")

def fetch_runs_with_score(name, realm, max_recent=MAX_RUNS_PER_PLAYER):
    """Fetch M+ runs and score via Raider.IO profile endpoint. Retries up to 3 times on error with multi-region and 3-tier realm resolution."""
    slug = realm_to_slug(realm)
    url  = "https://raider.io/api/v1/characters/profile"
    params = {
        "region": REGION or "us",
        "realm":  slug,
        "name":   name,
        "fields": "mythic_plus_scores_by_season:current,mythic_plus_recent_runs,mythic_plus_weekly_highest_level_runs,mythic_plus_best_runs,mythic_plus_alternate_runs,mythic_plus_highest_level_runs",
    }
    score_val = 0.0
    data = None
    for attempt in range(3):
        try:
            r = requests.get(url, params=params, timeout=15)
            if r.status_code in (400, 404):
                # Tier 1.5: Automatic Region Fallback (e.g. US -> EU or EU -> US)
                alt_region = "eu" if params["region"].lower() == "us" else "us"
                params_alt = dict(params)
                params_alt["region"] = alt_region
                r_alt = requests.get(url, params=params_alt, timeout=10)
                if r_alt.status_code == 200:
                    data = r_alt.json()
                    break

                # Tier 2: NFKD De-accented slug fallback
                nfkd = unicodedata.normalize('NFKD', realm)
                deaccent_slug = re.sub(r"[^a-z0-9\s-]", "", nfkd.lower()).strip().replace("'", "").replace(" ", "-")
                if deaccent_slug != slug:
                    params["realm"] = deaccent_slug
                    r2 = requests.get(url, params=params, timeout=10)
                    if r2.status_code == 200:
                        data = r2.json()
                        break
                    params_alt["realm"] = deaccent_slug
                    r2_alt = requests.get(url, params=params_alt, timeout=10)
                    if r2_alt.status_code == 200:
                        data = r2_alt.json()
                        break

                # Tier 3: Raider.IO Search API Lookup fallback
                try:
                    search_url = "https://raider.io/api/search"
                    r_search = requests.get(search_url, params={"term": name}, timeout=5)
                    if r_search.status_code == 200:
                        matches = r_search.json().get("matches", [])
                        for m in matches:
                            if m.get("type") == "character":
                                cdata = m.get("data", {})
                                cname = cdata.get("name", "")
                                crealm_info = cdata.get("realm", {})
                                crealm_slug = crealm_info.get("slug") if isinstance(crealm_info, dict) else None
                                cregion = crealm_info.get("region", {}).get("short_name") if isinstance(crealm_info, dict) else None
                                if cname.lower() == name.lower() and crealm_slug:
                                    params["realm"] = crealm_slug
                                    if cregion:
                                        params["region"] = cregion
                                    r3 = requests.get(url, params=params, timeout=10)
                                    if r3.status_code == 200:
                                        data = r3.json()
                                        break
                        if data:
                            break
                except Exception:
                    pass

                return [], 0.0
            r.raise_for_status()
            data = r.json()
            break
        except Exception as e:
            if attempt < 2:
                wait = 2 ** attempt
                print(f"  [retry {attempt+1}/3 after {e}]", end=" ")
                time.sleep(wait)
            else:
                print(f"  [API error after 3 attempts: {e}]", end=" ")
                return [], 0.0
    else:
        return [], 0.0

    if not data:
        return [], 0.0

    season_slug = None
    try:
        scores_list = data.get("mythic_plus_scores_by_season", [])
        if scores_list and len(scores_list) > 0:
            score_val = float(scores_list[0].get("scores", {}).get("all", 0.0))
            season_slug = scores_list[0].get("season")
    except Exception:
        score_val = 0.0

    seen, runs = set(), []

    def add_runs(run_list):
        for run in (run_list or []):
            dungeon_raw  = run.get("dungeon", {})
            dungeon_id   = dungeon_raw.get("id", 0) if isinstance(dungeon_raw, dict) else 0
            dungeon_name = (dungeon_raw.get("name") or dungeon_raw.get("short_name") or "Unknown") \
                           if isinstance(dungeon_raw, dict) else str(dungeon_raw)
            completed_str = run.get("completed_at", "")
            if not completed_str:
                continue
            try:
                dt = datetime.datetime.fromisoformat(completed_str.replace("Z", "+00:00"))
                ts = dt.timestamp()
            except Exception:
                continue
            if SEASON_START_TS > 0 and ts < SEASON_START_TS:
                continue
            
            # Robust deduplication by (ts rounded to 60s, dungeon_name, mythic_level)
            ts_rounded = round(ts / 60) * 60
            norm_dname = dungeon_name.lower().strip()
            level_val = int(run.get("mythic_level") or run.get("keystone_level") or 0)

            key = (ts_rounded, norm_dname, level_val)
            if key in seen:
                continue
            seen.add(key)
            run["_dungeon_name"] = dungeon_name
            run["_ts"]           = ts
            runs.append(run)

    add_runs(data.get("mythic_plus_recent_runs") or [])
    add_runs(data.get("mythic_plus_weekly_highest_level_runs") or [])
    add_runs(data.get("mythic_plus_best_runs") or [])
    add_runs(data.get("mythic_plus_alternate_runs") or [])
    add_runs(data.get("mythic_plus_highest_level_runs") or [])

    # Fetch full run history via search API + internal mythic-plus-runs per-dungeon API
    if season_slug:
        try:
            search_url = "https://raider.io/api/search"
            r_search = requests.get(search_url, params={"term": f"{name}-{slug}"}, timeout=5)
            if r_search.status_code == 200:
                matches = r_search.json().get("matches", [])
                char_id = None
                if matches and isinstance(matches, list):
                    char_id = matches[0].get("data", {}).get("id")
                
                if char_id:
                    # 1. Query overall runs for active season
                    r_int = requests.get("https://raider.io/api/characters/mythic-plus-runs", params={"season": season_slug, "characterId": char_id}, timeout=5)
                    if r_int.status_code == 200:
                        raw_runs = [item.get("summary", {}) for item in r_int.json().get("runs", []) if isinstance(item, dict)]
                        add_runs(raw_runs)
                    
                    # 2. Query per-dungeon runs for active season
                    static_r = requests.get("https://raider.io/api/v1/mythic-plus/static-data", params={"expansion_id": 11}, timeout=5)
                    if static_r.status_code == 200:
                        dungeons = static_r.json().get("dungeons", [])
                        for d in dungeons:
                            did = d.get("id")
                            if did:
                                d_r = requests.get("https://raider.io/api/characters/mythic-plus-runs", params={"season": season_slug, "characterId": char_id, "dungeonId": did}, timeout=5)
                                if d_r.status_code == 200:
                                    raw_d_runs = [item.get("summary", {}) for item in d_r.json().get("runs", []) if isinstance(item, dict)]
                                    add_runs(raw_d_runs)
        except Exception as e:
            pass

    return runs, score_val

def fetch_runs(name, realm, max_recent=MAX_RUNS_PER_PLAYER):
    runs, _ = fetch_runs_with_score(name, realm, max_recent)
    return runs

def norm_key(key):
    """
    Normalize 'Name-Realm' for cross-referencing.
    Strips spaces/hyphens/apostrophes from the realm part so that
    Raider.IO's 'Area 52' matches WoW's 'Area52', etc.
    Decomposes unicode accents (e.g. à -> a) to ensure exact matching across APIs.
    """
    parts = key.split("-", 1)
    if len(parts) == 2:
        name = parts[0].lower()
        realm = parts[1].lower()
        realm_ascii = unicodedata.normalize('NFKD', realm).encode('ASCII', 'ignore').decode('utf-8')
        clean_realm = re.sub(r"[^a-z0-9]", "", realm_ascii)
        return f"{name}-{clean_realm}"
    return key.lower()

_RUN_ROSTER_CACHE = {}

def fetch_run_roster(keystone_run_id, season_slug="season-mn-1"):
    """Fetch 5-player group roster for a specific keystone run ID from Raider.IO run-details API."""
    if not keystone_run_id:
        return set()
    if keystone_run_id in _RUN_ROSTER_CACHE:
        return _RUN_ROSTER_CACHE[keystone_run_id]
    url = "https://raider.io/api/v1/mythic-plus/run-details"
    params = {"season": season_slug, "id": keystone_run_id}
    try:
        r = requests.get(url, params=params, timeout=10)
        if r.status_code == 200:
            data = r.json()
            roster_names = set()
            for member in data.get("roster", []) or []:
                char = member.get("character", {})
                cname = char.get("name", "")
                realm_info = char.get("realm", {})
                crealm = realm_info.get("name", "") if isinstance(realm_info, dict) else str(realm_info)
                if cname and crealm:
                    roster_names.add(norm_key(f"{cname}-{crealm}"))
            _RUN_ROSTER_CACHE[keystone_run_id] = roster_names
            return roster_names
    except Exception:
        pass
    return set()

def parse_rio_run(rio_run):
    """Extract raw fields from a Raider.IO run entry."""
    roster_raw   = rio_run.get("roster", []) or []
    roster_names = set()
    for member in roster_raw:
        char       = member.get("character", {})
        char_name  = char.get("name", "")
        realm_info = char.get("realm", {})
        char_realm = realm_info.get("name", "") if isinstance(realm_info, dict) else str(realm_info)
        if char_name and char_realm:
            roster_names.add(norm_key(f"{char_name}-{char_realm}"))

    # If roster array was missing on summary object, fetch via run-details API!
    if not roster_names and rio_run.get("keystone_run_id"):
        roster_names = fetch_run_roster(rio_run.get("keystone_run_id"))

    dungeon_name = rio_run.get("_dungeon_name") or "Unknown"
    return {
        "dungeon": dungeon_name,
        "level":   rio_run.get("mythic_level") or 0,
        "timed":   (rio_run.get("num_keystone_upgrades") or 0) > 0,
        "roster":  roster_names,  # normalized keys
        "ts":      int(rio_run.get("_ts", 0)),
    }

# ─────────────────────────────────────────────────────────────────────────────
# Lua writer
# ─────────────────────────────────────────────────────────────────────────────
def lua_str(s):
    return '"' + str(s).replace('"', '\\"') + '"'

def load_history(sv_path):
    """Load existing week history from JSON sidecar."""
    json_path = sv_path / "RaidLootMatrixMplusHistory.json"
    if json_path.exists():
        try:
            with open(json_path, encoding="utf-8", errors="replace") as f:
                return json.load(f)
        except Exception:
            pass
    return {}

def read_applied_flags(sv_path):
    """Read applied=true flags to preserve them on re-import."""
    flags = {}
    
    # 1. Preserve existing applied flags from JSON sidecar history
    history = load_history(sv_path)
    for wk_str, wk_data in history.items():
        if isinstance(wk_data, dict) and wk_data.get("applied"):
            flags[wk_str] = True

    # 2. Inspect SavedVariables files (RaidLootMatrixMplusImport.lua, RaidLootMatrixDB.lua, etc.)
    for fname in ["RaidLootMatrixMplusImport.lua", "RaidLootMatrixDB.lua", "RaidLootMatrix.lua"]:
        rc_path = sv_path / fname
        if not rc_path.exists():
            continue
        try:
            text = rc_path.read_text(encoding="utf-8", errors="replace")
            # Scan for week keys like ["2026-09-08"] followed by applied = true
            for m in re.finditer(r'\["(\d{4}-\d{2}-\d{2})"\]\s*=\s*\{', text):
                wk = m.group(1)
                chunk = text[m.start():m.start()+350]
                if re.search(r'\[?"?applied"\]?\s*=\s*true', chunk):
                    flags[wk] = True
            # Also scan for historical M+ Week log entries in RaidLootMatrixDB
            for m in re.finditer(r'M\+\s+Week\s+(\d{4}-\d{2}-\d{2})', text):
                flags[m.group(1)] = True
        except Exception:
            pass
    return flags

def read_cleared_weeks(sv_path):
    """
    Read cleared/deleted week flags from RaidLootMatrixMplusImport or profiles.
    Returns: (wipe_all: bool, cleared_weeks_set: set)
    """
    wipe_all = False
    cleared_weeks = set()
    for fname in ["RaidLootMatrixMplusImport.lua", "RaidLootMatrixDB.lua", "RaidLootMatrix.lua"]:
        rc_path = sv_path / fname
        if not rc_path.exists():
            continue
        try:
            text = rc_path.read_text(encoding="utf-8", errors="replace")
            idx = text.rfind("RaidLootMatrixMplusImport")
            block = text[idx:] if idx != -1 else text
            if ("wipe_all = true" in block) or ('["_ALL_"] = true' in block):
                wipe_all = True
            for m in re.finditer(r'\["(\d{4}-\d{2}-\d{2})"\]\s*=\s*true', block):
                cleared_weeks.add(m.group(1))
        except Exception:
            pass
    return wipe_all, cleared_weeks

def write_sidecar(sv_path, week_start, awards, lock=False):
    """
    Write raw run data to RaidLootMatrixMplusImport in RaidLootMatrix.lua.
    awards = list of {player, highest, details: [{dungeon, level, timed, rosterExtras, ts}]}
    EP values are NOT written — the addon calculates EP in-game from Settings.
    Past weeks are locked on first write and never overwritten on subsequent runs.
    """
    week_str  = week_start.strftime("%Y-%m-%d")
    json_path = sv_path / "RaidLootMatrixMplusHistory.json"

    history       = load_history(sv_path)
    applied_flags = read_applied_flags(sv_path)
    wipe_all, cleared_weeks = read_cleared_weeks(sv_path)

    if wipe_all:
        history = {}
    else:
        for cw in cleared_weeks:
            if cw in history:
                del history[cw]

    # Clean and deduplicate details array for incoming awards
    for award in awards:
        seen_det = set()
        clean_det = []
        for d in award.get("details", []):
            dname = str(d.get("dungeon", "")).strip().lower()
            lvl = int(d.get("level", 0))
            ts_val = int(d.get("ts", 0))
            ts_rounded = round(ts_val / 300) * 300 if ts_val > 0 else 0
            d_key = (ts_rounded, lvl) if ts_rounded > 0 else (dname, lvl)
            if d_key in seen_det:
                continue
            seen_det.add(d_key)
            clean_det.append(d)
        award["details"] = clean_det
        award["run_count"] = len(clean_det)

    # Determine if week was previously applied
    is_applied = False
    if week_str in history and history[week_str].get("applied"):
        is_applied = True
    if applied_flags.get(week_str):
        is_applied = True

    # Build new week entry (raw runs only, no EP)
    new_week = {
        "week":       week_str,
        "generated":  int(time.time()),
        "applied":    is_applied,
        "finalized":  lock,   # True only when written AFTER the week's reset passed
        "awards":     sorted(awards, key=lambda a: -a.get("run_count", 0)),
    }
    history[week_str] = new_week

    # Clean, deduplicate details, and preserve applied flags for ALL weeks in history
    for wk_str, wk in history.items():
        if applied_flags.get(wk_str):
            wk["applied"] = True
        for award in wk.get("awards", []):
            seen_det = set()
            clean_det = []
            for d in award.get("details", []):
                dname = str(d.get("dungeon", "")).strip().lower()
                lvl = int(d.get("level", 0))
                ts_val = int(d.get("ts", 0))
                ts_rounded = round(ts_val / 300) * 300 if ts_val > 0 else 0
                d_key = (ts_rounded, lvl) if ts_rounded > 0 else (dname, lvl)
                if d_key in seen_det:
                    continue
                seen_det.add(d_key)
                clean_det.append(d)
            award["details"] = clean_det
            award["run_count"] = len(clean_det)

    # Save JSON sidecar
    with open(json_path, "w", encoding="utf-8") as f:
        json.dump(history, f, indent=2)

    # Build Lua block — raw runs only, EP calculated in-game
    lines = [
        "RaidLootMatrixMplusImport = {",
        "  -- Raw Raider.IO run data. EP is calculated in-game from Settings -> Mythic+.",
        "  weeks = {",
    ]

    for wk_str in sorted(history.keys(), reverse=True):
        wk = history[wk_str]
        lines.append(f"    [{lua_str(wk_str)}] = {{")
        lines.append(f"      week      = {lua_str(wk_str)},")
        lines.append(f"      generated = {wk.get('generated', 0)},")
        lines.append(f"      applied   = {str(wk.get('applied', False)).lower()},")
        lines.append(f"      awards    = {{")
        for award in wk.get("awards", []):
            lines.append("        {")
            lines.append(f"          player  = {lua_str(award['player'])},")
            lines.append(f"          highest = {award.get('highest', 0)},")
            lines.append(f"          details = {{")
            
            # Deduplicate player details by (ts_rounded, level)
            seen_det = set()
            for d in award.get("details", []):
                dname = str(d.get("dungeon", "")).strip().lower()
                lvl = int(d.get("level", 0))
                ts_val = int(d.get("ts", 0))
                ts_rounded = round(ts_val / 300) * 300 if ts_val > 0 else 0
                d_key = (ts_rounded, lvl) if ts_rounded > 0 else (dname, lvl)
                if d_key in seen_det:
                    continue
                seen_det.add(d_key)
                lines.append(
                    f"            {{dungeon={lua_str(d['dungeon'])}, level={d['level']}, "
                    f"timed={str(d['timed']).lower()}, rosterExtras={d.get('rosterExtras', 0)}, "
                    f"ts={d.get('ts', 0)}}},")
            lines.append(f"          }},")
            lines.append("        },")
        lines.append(f"      }},")
        lines.append(f"    }},")

    lines.append("  },")
    lines.append("}")

    lua_block = "\n".join(lines)

    # Dedicated SavedVariables file registered in RaidLootMatrix.toc
    mplus_sv_path = sv_path / "RaidLootMatrixMplusImport.lua"

    # Warn if WoW is running — simultaneous writes cause file corruption
    try:
        import subprocess
        is_running = False
        system = platform.system()
        if system == "Windows":
            result = subprocess.run(["tasklist", "/FI", "IMAGENAME eq Wow.exe", "/NH"],
                                    capture_output=True, text=True, check=False,
                                    creationflags=0x08000000)
            if "Wow.exe" in result.stdout:
                is_running = True
        elif system == "Darwin":
            result = subprocess.run(["pgrep", "-f", "World of Warcraft"],
                                    capture_output=True, text=True, check=False)
            if result.stdout.strip():
                is_running = True

        if is_running:
            print("\n[WARNING] World of Warcraft is running.")
            print("          Writing M+ data while WoW is open can overwrite SavedVariables upon logout.")
            print("          Do /reload after this script finishes to pull in static sync data!\n")
    except Exception:
        pass

    # Always back up existing SavedVariables file before writing
    import datetime, shutil
    ts = datetime.datetime.now().strftime("%Y%m%d_%H%M%S")
    if mplus_sv_path.exists():
        bak_path = mplus_sv_path.with_suffix(f".lua.backup_{ts}")
        try:
            shutil.copy2(mplus_sv_path, bak_path)
            # Keep only the 3 most recent backups to prevent WTF folder accumulation
            parent_dir = mplus_sv_path.parent
            base_name = mplus_sv_path.name
            old_baks = sorted(parent_dir.glob(f"{base_name}.backup_*"), key=lambda p: os.path.getmtime(p), reverse=True)
            for old_f in old_baks[3:]:
                try:
                    old_f.unlink()
                except Exception:
                    pass
        except Exception:
            pass

    # Write directly to RaidLootMatrixMplusImport.lua
    try:
        mplus_sv_path.write_text(lua_block + "\n", encoding="utf-8")
        print(f"[SUCCESS] SavedVariables written to {mplus_sv_path}")
    except Exception as e:
        print(f"[WARNING] Failed to write {mplus_sv_path}: {e}")

    # Also update RaidLootMatrixDB.lua or RaidLootMatrix.lua if present (using brace-matched replacement so RaidLootMatrixDB is never truncated)
    def _replace_lua_global_block(src_text: str, var_name: str, replacement_block: str) -> str:
        m = re.search(rf'(?:^|\n)\s*{re.escape(var_name)}\s*=\s*\{{', src_text)
        if not m:
            return src_text.rstrip() + "\n\n" + replacement_block.strip() + "\n"
        brace_start = src_text.find("{", m.start())
        depth = 0
        in_str = False
        escape = False
        block_end = -1
        for i in range(brace_start, len(src_text)):
            c = src_text[i]
            if escape:
                escape = False
                continue
            if c == "\\":
                escape = True
                continue
            if c == '"':
                in_str = not in_str
                continue
            if not in_str:
                if c == "{":
                    depth += 1
                elif c == "}":
                    depth -= 1
                    if depth == 0:
                        block_end = i + 1
                        break
        if block_end == -1:
            return src_text
        start_pos = m.start()
        if src_text[start_pos] == "\n":
            start_pos += 1
        return src_text[:start_pos] + replacement_block.strip() + "\n" + src_text[block_end:].lstrip("\r\n")

    for db_name in ["RaidLootMatrixDB.lua", "RaidLootMatrix.lua"]:
        db_file = sv_path / db_name
        if db_file.exists():
            try:
                db_text = db_file.read_text(encoding="utf-8", errors="replace")
                if "RaidLootMatrixDB" not in db_text:
                    print(f"[WARNING] Skipping update to {db_file}: RaidLootMatrixDB not found in file.")
                    continue
                new_db_text = _replace_lua_global_block(db_text, "RaidLootMatrixMplusImport", lua_block)
                if "RaidLootMatrixDB" not in new_db_text:
                    print(f"[ERROR] Aborted write to {db_file}: RaidLootMatrixDB would have been lost!")
                    continue
                tmp_file = db_file.with_suffix(f".lua.tmp_{os.getpid()}_{threading.get_ident() if 'threading' in sys.modules else 0}")
                tmp_file.write_text(new_db_text, encoding="utf-8")
                os.replace(tmp_file, db_file)
            except Exception:
                pass

    # Write to static addon sync data file to allow direct updates via /reload without logout!
    try:
        retail_dir = None
        for parent in sv_path.parents:
            if parent.name in ["_retail_", "_classic_", "_beta_", "_ptr_", "_classic_era_"] or parent.name.startswith("_"):
                retail_dir = parent
                break
        if not retail_dir:
            retail_dir = sv_path.parents[3]
        addon_mplus_file = retail_dir / "Interface" / "AddOns" / "RaidLootMatrix" / "sync" / "mplus_data.lua"
        addon_mplus_file.parent.mkdir(parents=True, exist_ok=True)
        
        static_lua_block = lua_block.replace("RaidLootMatrixMplusImport =", "RaidLootMatrixMplusImportStatic =")
        addon_mplus_file.write_text(static_lua_block + "\n", encoding="utf-8")
        print(f"[SUCCESS] Addon M+ sync data file written to {addon_mplus_file} (allows /reload updates!)")
    except Exception as e:
        print(f"[WARNING] Failed to write addon folder M+ sync file: {e}")

    return mplus_sv_path

# ─────────────────────────────────────────────────────────────────────────────
# Main
# ─────────────────────────────────────────────────────────────────────────────
def main():
    if sys.stdout:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    parser = argparse.ArgumentParser(description="RaidLootMatrix Mythic+ Weekly Run Import")
    parser.add_argument("--week",       choices=["last", "current", "both", "all"], default="all",
                        help="Which week(s): all (default, auto-detects from data), current, last, both")
    parser.add_argument("--reprocess",  action="store_true",
                        help="Force re-import of locked past weeks (ignores freeze-on-import)")
    parser.add_argument("--force",      action="store_true",
                        help="Force re-import of locked past weeks")
    parser.add_argument("--dry-run",    action="store_true",
                        help="Print results but don't write the file")
    parser.add_argument("--sv",      help="Override SavedVariables directory path")
    parser.add_argument("--account", default=ACCOUNT,
                        help=f"WoW account name (default: {ACCOUNT})")
    parser.add_argument("--standalone", action="store_true",
                        help="Run M+ import only without chaining Guild Data or Discord sync")
    args, _ = parser.parse_known_args()

    def _run_chained_guild_and_discord_sync():
        if not getattr(args, "standalone", False) and not args.dry_run:
            try:
                print("\n--- Running Automated Guild Data Sync (Roster & Calendar Schedule) ---")
                import rlm_wowaudit_sync
                rlm_wowaudit_sync.main()
            except Exception as e:
                print(f"[WARNING] Guild Data Sync error: {e}")

            try:
                import rlm_discord_sync
                if hasattr(rlm_discord_sync, "sync_if_configured"):
                    rlm_discord_sync.sync_if_configured()
            except Exception:
                pass

    # Defer import if WoW is running and this is a scheduled background execution
    if not args.dry_run and os.environ.get("RAIDLOOTMATRIX_SCHEDULED") == "1":
        if is_wow_running():
            print("[Scheduler] World of Warcraft is currently running. Deferring import until game closes...")
            while is_wow_running():
                time.sleep(30)
            print("[Scheduler] World of Warcraft exit detected. Resuming import...")

    # Resolve Retail-only WTF Account paths (WoW: Forever has no Mythic+ and is excluded)
    sv_paths = []
    forever_sv_found = False
    if args.sv:
        candidate_sv = pathlib.Path(args.sv)
        if _is_forever_sv_path(candidate_sv):
            print("ℹ️ Skipping Mythic+ Import: WoW: Forever does not have Mythic+.")
            _run_chained_guild_and_discord_sync()
            return
        sv_paths = [candidate_sv]
    else:
        custom_path = config_data.get("wow_path")
        try:
            import rlm_wowaudit_sync
            retail_files = rlm_wowaudit_sync.discover_sv_files(custom_path, include_forever=False, include_retail=True)
            forever_files = rlm_wowaudit_sync.discover_sv_files(custom_path, include_forever=True, include_retail=False)
            sv_paths = [f.parent for f in retail_files]
            forever_sv_found = len(forever_files) > 0
        except Exception:
            if custom_path:
                p = pathlib.Path(custom_path)
                if p.exists():
                    for match in p.glob("**/SavedVariables/RaidLootMatrix.lua"):
                        if match.is_file():
                            if _is_forever_sv_path(match):
                                forever_sv_found = True
                            else:
                                sv_paths.append(match.parent)

        if not sv_paths:
            if forever_sv_found:
                print("ℹ️ WoW: Forever installation detected (no Retail Mythic+ accounts found) — skipping Raider.IO M+ import.")
                _run_chained_guild_and_discord_sync()
                return
            raise RuntimeError(
                "Could not find any WoW Account directories containing RaidLootMatrix saved variables.\n"
                "Please configure your WoW Directory or WTF Path in the RLM Desktop UI."
            )

    if not REGION:
        if forever_sv_found:
            print("ℹ️ Raider.IO Region not configured; skipping Retail M+ import and continuing with Forever sync.")
            _run_chained_guild_and_discord_sync()
            return
        print("[ERROR] Raider.IO Region is not configured. Please open the RLM Desktop UI to select your region.")
        sys.exit(1)

    print(f"Discovered {len(sv_paths)} Retail account(s) to process for Mythic+:")
    for p in sv_paths:
        print(f"  - {p.parent.name} ({p})")

    # 1. Parse rosters across all Retail accounts to build unified fetch list
    combined_roster = set()
    account_rosters = {} # sv_path -> roster
    account_configs = {} # sv_path -> config
    
    for path in sv_paths:
        try:
            roster, config = parse_sv(path)
            account_rosters[path] = roster
            account_configs[path] = config
            combined_roster.update(roster)
        except Exception as e:
            print(f"[WARNING] Failed to parse SavedVariables at {path}: {e}")

    if not combined_roster:
        print("No active Retail players found for Mythic+ import. Skipping Raider.IO fetch.")
        _run_chained_guild_and_discord_sync()
        return

    # 2. Fetch all recent runs once per player in the combined roster
    print(f"\nFetching Raider.IO data for {len(combined_roster)} unique players")
    print(f"(requesting 50 recent runs to cover {'both weeks' if args.week == 'both' else 'this week'})...\n")

    player_all_runs = {}
    for player_key in sorted(combined_roster):
        m = re.match(r"^([^-]+)-(.+)$", player_key)
        if not m:
            print(f"  ? Cannot parse: {player_key}")
            continue
        name, realm = m.group(1), m.group(2)
        print(f"  {name}-{realm}...", end=" ", flush=True)
        all_runs = fetch_runs(name, realm, max_recent=50)
        player_all_runs[player_key] = (name, realm, all_runs)
        print(f"{len(all_runs)} total runs found")
        time.sleep(RIO_DELAY)

    # ── Cross-reference table: who ran together? ──────────────────────────────
    def run_bucket(dungeon_name, level, ts):
        return (dungeon_name.lower().strip(), int(level), round(int(ts) / 120))

    run_membership = {}
    for pkey, (_, _, all_runs) in player_all_runs.items():
        for raw in all_runs:
            ts  = int(raw.get("_ts", 0))
            dng = raw.get("_dungeon_name", "Unknown")
            lvl = raw.get("mythic_level", 0)
            bk  = run_bucket(dng, lvl, ts)
            run_membership.setdefault(bk, set()).add(pkey)

    # 3. Process each week window and save back to each account
    now_utc       = datetime.datetime.now(datetime.timezone.utc)
    curr_start = current_reset_utc()
    
    # Auto-detect weeks present in data
    if args.week == "all":
        week_starts = {curr_start}
        for _, (_, _, pruns) in player_all_runs.items():
            for raw in pruns:
                ts = int(raw.get("_ts", 0))
                if ts > 0:
                    ws = get_week_start(ts)
                    if ws <= curr_start:
                        week_starts.add(ws)
        week_windows = sorted(
            [(ws, next_reset_utc(ws), ws.strftime("%Y-%m-%d")) for ws in week_starts],
            key=lambda x: x[0], reverse=True
        )
    elif args.week == "both":
        prev_start = prev_reset_utc()
        week_windows = [
            (curr_start, next_reset_utc(curr_start), "current"),
            (prev_start, curr_start,                 "previous"),
        ]
    elif args.week == "last":
        prev_start = prev_reset_utc()
        week_windows = [(prev_start, curr_start, "previous")]
    else:
        week_windows = [(curr_start, next_reset_utc(curr_start), "current")]

    # Loop over accounts to perform individual writing
    for sv_path in sv_paths:
        roster = account_rosters.get(sv_path)
        config = account_configs.get(sv_path)
        if not roster or not config:
            continue

        print(f"\n=======================================================")
        print(f"ACCOUNT: {sv_path.parent.name}")
        print(f"=======================================================")
        
        existing_hist = load_history(sv_path)
        last_out_path = None

        for ws, we, wlabel in week_windows:
            week_str = ws.strftime("%Y-%m-%d")
            is_past = we < now_utc

            if is_past and not args.reprocess:
                finalized = existing_hist.get(week_str, {}).get("finalized", False)
                if finalized:
                    print(f"\n-- Week {week_str} [finalized — skipping] -------")
                    continue

            print(f"\n-- Processing week {week_str} [{wlabel}] -------")

            awards = []
            for player_key in roster:
                if player_key not in player_all_runs:
                    continue
                name, realm, all_runs = player_all_runs[player_key]
                week_runs = [r for r in all_runs
                             if ws.timestamp() <= r.get("_ts", 0) < we.timestamp()]

                preview_ep = 0
                highest = 0
                details = []

                for raw in week_runs:
                    run = parse_rio_run(raw)
                    bk = run_bucket(run["dungeon"], run["level"], run["ts"])
                    members = run_membership.get(bk, set())
                    # Only count group members who are in THIS account's roster
                    roster_members = members.intersection(roster)
                    extras = max(0, min(len(roster_members) - 1, 4))

                    ep_preview = calc_ep_preview(run["level"], run["timed"], extras, config)
                    preview_ep += ep_preview

                    if run["level"] > highest:
                        highest = run["level"]

                    details.append({
                        "dungeon": run["dungeon"],
                        "level": run["level"],
                        "timed": run["timed"],
                        "rosterExtras": extras,
                        "ts": run["ts"]
                    })

                if week_runs:
                    if config["weeklyCap"] > 0 and preview_ep > config["weeklyCap"]:
                        preview_ep = config["weeklyCap"]

                    awards.append({
                        "player": player_key,
                        "run_count": len(week_runs),
                        "highest": highest,
                        "details": details,
                        "_preview_ep": preview_ep
                    })

            # Terminal summary (preview EP shown, clearly labeled)
            active = [a for a in awards if a["run_count"] > 0]
            total_pool = sum(a["_preview_ep"] for a in awards)
            print(f"  {len(active)}/{len(roster)} players with runs | EP pool preview: {total_pool}")
            for a in sorted(awards, key=lambda x: -x["_preview_ep"]):
                ep_str = f"{a['_preview_ep']:>5} EP (preview)" if a["_preview_ep"] > 0 else f"{'—':>5}         "
                print(f"  {a['player']:<32} {ep_str}  {a['run_count']} runs")

            if not args.dry_run:
                # Strip _preview_ep before writing (not part of data contract)
                clean_awards = [{k: v for k, v in a.items() if k != "_preview_ep"} for a in awards]
                # Lock completed past weeks so roster changes never retroactively alter them
                last_out_path = write_sidecar(sv_path, ws, clean_awards, lock=is_past)

        # If every week was skipped (all locked) we still need to write the Lua from JSON
        if not args.dry_run and last_out_path is None:
            last_out_path = write_sidecar(sv_path, curr_start,
                                          existing_hist.get(curr_start.strftime("%Y-%m-%d"), {}).get("awards", []),
                                          lock=False)

        if args.dry_run:
            print("\n[DRY RUN] No file written.")
        else:
            print(f"\nWrote: {last_out_path}  (raw run data in RaidLootMatrixMplusImport)")
            print("EP will be calculated in-game from Settings -> Mythic+.")
            print("Log in (or /reload) with an officer and open the Mythic+ tab.")

            if not getattr(args, "standalone", False):
                # Automatically run Guild Roster & Calendar Event Schedule Sync
                try:
                    print("\n--- Running Automated Guild Data Sync (Roster & Calendar Schedule) ---")
                    import rlm_wowaudit_sync
                    rlm_wowaudit_sync.main()
                except Exception as e:
                    print(f"[WARNING] Guild Data Sync error: {e}")

                # Automatically sync to Discord/Web backend if configured
                try:
                    import rlm_discord_sync
                    if hasattr(rlm_discord_sync, "sync_if_configured"):
                        rlm_discord_sync.sync_if_configured()
                except Exception:
                    pass

if __name__ == "__main__":
    try:
        main()
    except Exception as e:
        print(f"\n[ERROR] {e}")
        import traceback
        traceback.print_exc()
    finally:
        print("\n" + "-" * 55)
        # isatty() alone is unreliable under Task Scheduler (stdin stays a tty even in hidden windows).
        # The batch file sets RAIDLOOTMATRIX_SCHEDULED=1 for all automated runs.
        is_scheduled = os.environ.get("RAIDLOOTMATRIX_SCHEDULED") == "1"
        if sys.stdin and sys.stdin.isatty() and not is_scheduled:
            input("Press Enter to close...")

