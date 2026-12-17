import os
import sys
import json
import re
import time
import pathlib
import platform
import requests

import rlm_guild_providers
from rlm_guild_providers import PROVIDER_CLASSES, build_lua_table

WOW_FLAVOR_DIRS = {
    "_retail_",
    "_forever_",
    "_classic_",
    "_classic_era_",
    "_classic_beta_",
    "_beta_",
    "_ptr_",
}


def is_forever_path(path_val):
    if not path_val:
        return False
    try:
        parts = [pt.lower() for pt in pathlib.Path(path_val).parts]
        return "_forever_" in parts
    except Exception:
        return "_forever_" in str(path_val).lower()


def is_forever_profile(profile_key, path_val=None):
    if path_val and is_forever_path(path_val):
        return True
    if not profile_key:
        return False
    raw = str(profile_key).strip()
    if " / " in raw:
        raw = raw.split(" / ", 1)[1].strip()
    if raw.lower().startswith("[forever]"):
        return True
    if raw.startswith("::"):
        return True
    if "::" in raw:
        realm_part, prof_part = raw.split("::", 1)
        if not realm_part.strip() or "--" in prof_part:
            return True
    elif "--" in raw:
        return True
    return False


def format_profile_display_name(raw_profile_key, include_badge=True):
    """Format raw RLM profile key into a clean UI display label with [Forever] / [Retail] badge."""
    raw = str(raw_profile_key or "").strip()
    if not raw:
        return ""
    key = raw.split(" / ", 1)[1].strip() if " / " in raw else raw
    forever = is_forever_profile(key)
    badge = "[Forever] " if forever else "[Retail] "

    if "::" in key:
        realm, prof = key.split("::", 1)
    else:
        realm, prof = "", key

    if "--" in prof:
        owner, team = prof.split("--", 1)
        display = f"{owner.strip()} - {team.strip()}" if owner.strip() and team.strip() else (team.strip() or prof)
    else:
        parts = prof.rsplit("-", 1)
        display = f"{parts[0]} - {parts[1]}" if len(parts) == 2 else prof
        if not forever and realm.strip():
            # Disambiguate when storage realm differs from owner's home realm in profile slug
            owner_part = parts[0] if len(parts) == 2 else ""
            owner_realm = owner_part.split("-", 1)[1] if "-" in owner_part else ""
            if owner_realm.lower().replace(" ", "") != realm.strip().lower().replace(" ", ""):
                display = f"{display} ({realm.strip()})"

    return f"{badge}{display}" if include_badge else display


def _resolve_wow_root(base_path):
    """Locate the parent World of Warcraft installation directory containing _retail_ and/or _forever_."""
    if not base_path:
        return None
    try:
        p = pathlib.Path(base_path)
    except Exception:
        return None
    for anc in [p] + list(p.parents):
        try:
            if anc.name.lower() in WOW_FLAVOR_DIRS:
                return anc.parent
            if anc.exists() and anc.is_dir():
                if (anc / "_retail_").exists() or (anc / "_forever_").exists():
                    return anc
        except Exception:
            continue
    return None


def _scan_root_for_sv_files(root_dir):
    """Fast scan for SavedVariables/RaidLootMatrix.lua without walking gigabytes of WoW Data/ CASC archives."""
    found = []
    if not root_dir or not root_dir.exists():
        return found
    if root_dir.is_file() and root_dir.name == "RaidLootMatrix.lua":
        return [root_dir]
    if root_dir.name == "SavedVariables" and (root_dir / "RaidLootMatrix.lua").exists():
        return [root_dir / "RaidLootMatrix.lua"]
    if (root_dir / "SavedVariables" / "RaidLootMatrix.lua").exists():
        return [root_dir / "SavedVariables" / "RaidLootMatrix.lua"]

    # Fast structured check: <flavor>/WTF/Account/*/SavedVariables/RaidLootMatrix.lua or WTF/Account/*/SavedVariables/...
    wtf_acct_dirs = []
    if (root_dir / "WTF" / "Account").exists():
        wtf_acct_dirs.append(root_dir / "WTF" / "Account")
    elif root_dir.name.upper() == "WTF" and (root_dir / "Account").exists():
        wtf_acct_dirs.append(root_dir / "Account")
    elif root_dir.name.lower() == "account":
        wtf_acct_dirs.append(root_dir)

    for acct_dir in wtf_acct_dirs:
        try:
            for match in acct_dir.glob("*/SavedVariables/RaidLootMatrix.lua"):
                if match.is_file():
                    found.append(match)
        except Exception:
            pass

    if found:
        return found

    # Fallback recursive search (skipping Data and Interface folders for speed)
    try:
        for match in root_dir.glob("**/SavedVariables/RaidLootMatrix.lua"):
            if match.is_file():
                found.append(match)
    except Exception:
        pass
    return found


def discover_sv_files(wow_path=None, include_forever=True, include_retail=True):
    """
    Auto-discover RaidLootMatrix.lua SavedVariables files across _retail_ and _forever_
    from any configured wow_path (or default OS WoW installation folder).
    """
    search_roots = []
    p = pathlib.Path(wow_path) if wow_path else None

    if p and p.exists():
        search_roots.append(p)
        wow_root = _resolve_wow_root(p)
        if wow_root and wow_root.exists():
            if include_retail and (wow_root / "_retail_").exists():
                search_roots.append(wow_root / "_retail_")
            if include_forever and (wow_root / "_forever_").exists():
                search_roots.append(wow_root / "_forever_")

    if not search_roots:
        system = platform.system()
        default_root = None
        if system == "Windows":
            default_root = pathlib.Path(r"C:\Program Files (x86)\World of Warcraft")
        elif system == "Darwin":
            default_root = pathlib.Path.home() / "Library/Application Support/World of Warcraft"
        if default_root and default_root.exists():
            if include_retail and (default_root / "_retail_").exists():
                search_roots.append(default_root / "_retail_")
            if include_forever and (default_root / "_forever_").exists():
                search_roots.append(default_root / "_forever_")
            if not search_roots:
                search_roots.append(default_root)

    seen = set()
    results = []
    excluded_test_flavors = {"_ptr_", "_xptr_", "_beta_", "_classic_beta_"}
    explicit_test_flavor = False
    if p:
        try:
            explicit_test_flavor = any(pt.lower() in excluded_test_flavors for pt in p.parts)
        except Exception:
            explicit_test_flavor = False

    for root in search_roots:
        for sv_file in _scan_root_for_sv_files(root):
            if not explicit_test_flavor:
                try:
                    sv_parts = {pt.lower() for pt in pathlib.Path(sv_file).parts}
                    if sv_parts & excluded_test_flavors:
                        continue
                except Exception:
                    pass
            forever_file = is_forever_path(sv_file)
            if forever_file and not include_forever:
                continue
            if (not forever_file) and not include_retail:
                continue
            try:
                norm = os.path.normcase(str(sv_file.resolve()))
            except Exception:
                norm = os.path.normcase(str(sv_file))
            if norm not in seen:
                seen.add(norm)
                results.append(sv_file)
    return results


def locate_sv_path(wow_path):
    candidates = discover_sv_files(wow_path, include_forever=True, include_retail=True)
    if candidates:
        return candidates[0].parent
    return None

def extract_lua_table(content, start_pos):
    start_brace = content.find("{", start_pos)
    if start_brace == -1:
        return None
    brace_count = 1
    i = start_brace + 1
    while brace_count > 0 and i < len(content):
        c = content[i]
        if c == "{":
            brace_count += 1
        elif c == "}":
            brace_count -= 1
        i += 1
    return content[start_brace:i]

def get_rlm_profiles(wow_path):
    candidates = discover_sv_files(wow_path, include_forever=True, include_retail=True)
    all_keys = set()
    for lua_file in candidates:
        try:
            content = lua_file.read_text(encoding="utf-8", errors="replace")
            # Allow empty realm prefix before '::' for WoW: Forever profiles (e.g. "::Owner Name--Team Name")
            profile_keys = re.findall(r'\["([^"]*::[^"]+)"\]\s*=\s*\{', content)
            for pkey in profile_keys:
                prof_suffix = pkey.split("::", 1)[-1].strip()
                if not prof_suffix or prof_suffix.lower() == "default":
                    continue
                start_idx = content.find(f'["{pkey}"]')
                if start_idx == -1:
                    continue
                profile_table = extract_lua_table(content, start_idx)
                if not profile_table:
                    continue
                roster_start = profile_table.find('["roster"]')
                if roster_start == -1:
                    continue
                roster_table = extract_lua_table(profile_table, roster_start)
                if not roster_table:
                    continue
                player_matches = re.finditer(r'\["([^"]+)"\]\s*=\s*\{', roster_table)
                active_count = 0
                for match in player_matches:
                    player_start = match.start()
                    player_table = extract_lua_table(roster_table, player_start)
                    if player_table:
                        if '["deleted"] = true' not in player_table and 'deleted = true' not in player_table:
                            active_count += 1
                    else:
                        active_count += 1
                if active_count > 0:
                    all_keys.add(pkey)
        except Exception:
            pass
    return sorted(list(all_keys), key=lambda k: (is_forever_profile(k), k.lower()))

def parse_profile_roster(text, profile_key):
    start_idx = text.find(f'["{profile_key}"]')
    if start_idx == -1:
        return []
        
    profile_table = extract_lua_table(text, start_idx)
    if not profile_table:
        return []
        
    roster_start = profile_table.find('["roster"]')
    if roster_start == -1:
        return []
        
    roster_table = extract_lua_table(profile_table, roster_start)
    if not roster_table:
        return []
        
    player_matches = re.finditer(r'\["([^"]+)"\]\s*=\s*\{', roster_table)
    
    active_players = []
    for match in player_matches:
        player_name = match.group(1)
        player_start = match.start()
        
        player_table = extract_lua_table(roster_table, player_start)
        if player_table:
            if '["deleted"] = true' not in player_table and 'deleted = true' not in player_table:
                active_players.append(player_name)
        else:
            active_players.append(player_name)
            
    return active_players

def parse_existing_upcoming_events(content, profile_key):
    """Extract existing upcomingEvents dict for profile_key from lua_content if present."""
    for var_name in ["RaidLootMatrixCompanionSync", "RaidLootMatrixWoWAuditSync", "RaidLootMatrixWoWAuditSyncStatic"]:
        sync_idx = content.find(var_name)
        if sync_idx == -1:
            continue
            
        sync_table = extract_lua_table(content, sync_idx)
        if not sync_table:
            continue

        prof_idx = sync_table.find(f'"{profile_key}"')
        if prof_idx == -1:
            continue

        prof_table = extract_lua_table(sync_table, prof_idx)
        if not prof_table:
            continue

        ev_idx = prof_table.find('"upcomingEvents"')
        if ev_idx == -1:
            continue

        ev_table = extract_lua_table(prof_table, ev_idx)
        if not ev_table or ev_table.strip() == "{}":
            continue

        events = {}
        event_pattern = re.compile(r'\["([^"]+\|\d{4}-\d{2}-\d{2})"\]\s*=')
        for em in event_pattern.finditer(ev_table):
            event_key = em.group(1)
            event_text = extract_lua_table(ev_table, em.end())
            if not event_text:
                continue
            
            title = event_key.split("|")[0]
            date_str = event_key.split("|")[-1]
            diff_m = re.search(r'\["difficulty"\]\s*=\s*"([^"]+)"', event_text)
            start_m = re.search(r'\["startTime"\]\s*=\s*"([^"]+)"', event_text)
            end_m = re.search(r'\["endTime"\]\s*=\s*"([^"]+)"', event_text)
            id_m = re.search(r'\["id"\]\s*=\s*"?([^",\s\}]+)"?', event_text)
            
            signups = []
            signups_idx = event_text.find('"signups"')
            if signups_idx != -1:
                signups_table = extract_lua_table(event_text, signups_idx)
                if signups_table:
                    s_pattern = re.compile(r'\{\s*\["role"\]')
                    for sm in s_pattern.finditer(signups_table):
                        s_text = extract_lua_table(signups_table, sm.start())
                        if s_text:
                            s_name = (re.search(r'\["name"\]\s*=\s*"([^"]+)"', s_text) or re.search(r'name\s*=\s*"([^"]+)"', s_text))
                            s_realm = (re.search(r'\["realm"\]\s*=\s*"([^"]+)"', s_text) or re.search(r'realm\s*=\s*"([^"]+)"', s_text))
                            s_class = (re.search(r'\["class"\]\s*=\s*"([^"]+)"', s_text) or re.search(r'class\s*=\s*"([^"]+)"', s_text))
                            s_role = (re.search(r'\["role"\]\s*=\s*"([^"]+)"', s_text) or re.search(r'role\s*=\s*"([^"]+)"', s_text))
                            s_status = (re.search(r'\["status"\]\s*=\s*"([^"]+)"', s_text) or re.search(r'status\s*=\s*"([^"]+)"', s_text))
                            
                            if s_name:
                                signups.append({
                                    "name": s_name.group(1),
                                    "realm": s_realm.group(1) if s_realm else "",
                                    "class": s_class.group(1) if s_class else "UNKNOWN",
                                    "role": s_role.group(1) if s_role else "DAMAGER",
                                    "status": s_status.group(1) if s_status else "Invited"
                                })

            events[event_key] = {
                "id": id_m.group(1) if id_m else "event",
                "title": title,
                "date": date_str,
                "startTime": start_m.group(1) if start_m else "19:30",
                "endTime": end_m.group(1) if end_m else "22:00",
                "difficulty": diff_m.group(1) if diff_m else "Mythic",
                "signups": signups
            }

        if events:
            return events

    return {}

def get_normalized_providers(config):
    """Normalize guild_providers list, auto-migrating legacy wowaudit_sync if necessary."""
    providers = config.get("guild_providers")
    if providers is not None:
        return providers

    # Fallback to legacy wowaudit_sync
    legacy = config.get("wowaudit_sync", [])
    normalized = []
    for item in legacy:
        normalized.append({
            "provider": "wowaudit",
            "name": item.get("wowaudit_team_name", "WoW Audit Team"),
            "api_key": item.get("api_key", ""),
            "rlm_profile_key": item.get("rlm_profile_key", ""),
            "sync_roster": True,
            "sync_calendar": True,
            "sync_wishlists": True
        })
    return normalized

def main():
    if sys.stdout and hasattr(sys.stdout, "reconfigure"):
        try:
            sys.stdout.reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass
    print("--- Starting Guild Data Multi-Provider Sync ---")
    
    # 1. Load config
    if getattr(sys, "frozen", False):
        addon_dir = pathlib.Path(sys.executable).parent
    else:
        addon_dir = pathlib.Path(__file__).parent
        
    config_path = addon_dir / "rlm_importer_config.json"
    
    if not config_path.exists():
        print(f"[ERROR] Config file not found at: {config_path}")
        return
        
    try:
        with open(config_path, "r", encoding="utf-8", errors="replace") as f:
            config = json.load(f)
    except Exception as e:
        print(f"[ERROR] Failed to read config: {e}")
        return
        
    wow_path = config.get("wow_path", "")
    sync_targets = get_normalized_providers(config)
    
    if not wow_path:
        print("[ERROR] WoW WTF path is not configured. Please set it in RLM Importer UI.")
        return
        
    if not sync_targets:
        print("[INFO] No guild data sync targets mapped. Skipping sync.")
        return
        
    candidates = discover_sv_files(wow_path, include_forever=True, include_retail=True)
    if not candidates:
        print(f"[ERROR] Could not find any RaidLootMatrix.lua under path: {wow_path}")
        return

    file_contents = {}
    profile_to_files = {}
    for lua_file in candidates:
        try:
            content = lua_file.read_text(encoding="utf-8", errors="replace")
            file_contents[lua_file] = content
            keys = re.findall(r'\["([^"]*::[^"]+)"\]\s*=\s*\{', content)
            for k in keys:
                prof_suffix = k.split("::", 1)[-1].strip()
                if not prof_suffix or prof_suffix.lower() == "default":
                    continue
                profile_to_files.setdefault(k, []).append(lua_file)
        except Exception as e:
            print(f"[WARNING] Failed to pre-scan {lua_file}: {e}")

    file_to_targets = {}
    for target in sync_targets:
        rlm_profile_cfg = (target.get("rlm_profile_key") or target.get("mapped_profile") or target.get("profile") or "").strip()
        if not rlm_profile_cfg:
            continue
        
        if " / " in rlm_profile_cfg:
            account_name, profile_key = rlm_profile_cfg.split(" / ", 1)
        else:
            account_name, profile_key = None, rlm_profile_cfg

        target_forever = is_forever_profile(profile_key)
        target_files = []
        if account_name:
            for f in candidates:
                if f.parent.parent.name == account_name and (is_forever_path(f) == target_forever):
                    target_files.append(f)
            if not target_files:
                for f in candidates:
                    if f.parent.parent.name == account_name:
                        target_files.append(f)
                        break

        if not target_files:
            target_files = list(profile_to_files.get(profile_key, []))

        if not target_files:
            flavor_matches = [f for f in candidates if is_forever_path(f) == target_forever]
            target_files = [flavor_matches[0]] if flavor_matches else [candidates[0]]

        for target_file in target_files:
            if target_file not in file_to_targets:
                file_to_targets[target_file] = []
            file_to_targets[target_file].append((target, profile_key, rlm_profile_cfg))

    for lua_file, targets_info in file_to_targets.items():
        print(f"\n>>> Syncing for file: {lua_file}")
        lua_content = file_contents.get(lua_file) or ""
        
        sync_output = {
          "timestamp": int(time.time()),
          "profiles": {}
        }
        
        for target, rlm_profile, rlm_profile_cfg in targets_info:
            provider_type = target.get("provider", "wowaudit").lower()
            api_key = target.get("api_key", "").strip()
            group_id = target.get("group_id") or target.get("team_id") or target.get("team_key")
            team_name = target.get("name", "Guild Team").strip()
            
            sync_roster = target.get("sync_roster", True)
            sync_calendar = target.get("sync_calendar", True)
            sync_wishlists = target.get("sync_wishlists", False)
            sync_alts = target.get("sync_alts", True)
            is_forever = is_forever_profile(rlm_profile, lua_file)
            
            if not api_key or not rlm_profile:
                continue
                
            flavor_tag = "WoW: Forever" if is_forever else "Retail"
            print(f"Processing mapping [{provider_type.upper()} | {flavor_tag}]: {team_name} -> {rlm_profile}")
            print(f"  Sync Scope: Roster={sync_roster}, Calendar={sync_calendar}, Alts={sync_alts}")
            
            provider_cls = PROVIDER_CLASSES.get(provider_type, rlm_guild_providers.WoWAuditProvider)
            
            # Fetch remote data from provider
            fetched = provider_cls.fetch_data(
                api_key=api_key,
                group_id=group_id,
                sync_roster=sync_roster,
                sync_calendar=sync_calendar,
                sync_wishlists=sync_wishlists,
                sync_alts=sync_alts,
                is_forever=is_forever
            )
            
            if fetched.get("auth_error"):
                print(f"  ❌ [WARNING] {provider_type.upper()} API key for '{team_name}' is EXPIRED or REVOKED ({fetched.get('auth_error')}). Please update your API key in Data Sources tab.")

            remote_roster = fetched.get("roster", [])
            remote_wishlists = fetched.get("wishlists", {})
            remote_events = fetched.get("upcomingEvents", {})
            if not remote_events:
                prev_in_run = sync_output.get("profiles", {}).get(rlm_profile, {}).get("upcomingEvents", {})
                if prev_in_run:
                    remote_events = prev_in_run
                else:
                    live_lua_content = lua_file.read_text(encoding="utf-8", errors="replace") if lua_file.exists() else lua_content
                    existing_events = parse_existing_upcoming_events(live_lua_content, rlm_profile)
                    if existing_events:
                        remote_events = existing_events
                        print(f"  [INFO] Retained {len(remote_events)} existing calendar events from database.")
            
            # Perform roster diff if roster sync is enabled
            local_roster = parse_profile_roster(lua_content, rlm_profile)
            additions = []
            reductions = []
            
            if sync_roster and remote_roster:
                remote_active = {r["fullName"]: r for r in remote_roster}
                local_roster_set = {name.lower() for name in local_roster}
                
                for full_name, data in remote_active.items():
                    if full_name.lower() not in local_roster_set:
                        additions.append({
                            "name": data["name"],
                            "realm": "" if is_forever else data["realm"],
                            "class": data["class"],
                            "role": data["role"],
                            "isAlt": data.get("isAlt", False),
                            "mainName": data.get("mainName")
                        })
                        
                remote_active_set = {name.lower() for name in remote_active.keys()}
                for full_name in local_roster:
                    if full_name.lower() not in remote_active_set:
                        if is_forever:
                            reductions.append({
                                "name": full_name,
                                "realm": ""
                            })
                        else:
                            parts = full_name.split("-", 1)
                            reductions.append({
                                "name": parts[0],
                                "realm": parts[1] if len(parts) > 1 else ""
                            })
                print(f"  Roster Diff: +{len(additions)} additions, -{len(reductions)} reductions")
            
            print(f"  Calendar Events Synced: {len(remote_events)}")

            sync_output["profiles"][rlm_profile] = {
                "provider": provider_type,
                "rosterChanges": {
                    "additions": additions,
                    "reductions": reductions
                },
                "wishlists": remote_wishlists,
                "upcomingEvents": remote_events
            }

        # Write sync output back to SavedVariables
        print(f"\nWriting sync data back to SavedVariables for {lua_file}...")
        lua_sync_table = build_lua_table(sync_output, indent=0)
        lua_block = f"\nRaidLootMatrixWoWAuditSync = {lua_sync_table}\n"
        
        try:
            import datetime, shutil
            ts_str = datetime.datetime.now().strftime("%Y%m%d_%H%M%S")
            bak_path = lua_file.with_suffix(f".lua.backup_{ts_str}")
            shutil.copy2(lua_file, bak_path)
            # Keep only the 3 most recent backups to prevent WTF folder accumulation
            parent_dir = lua_file.parent
            base_name = lua_file.name
            old_baks = sorted(parent_dir.glob(f"{base_name}.backup_*"), key=lambda p: os.path.getmtime(p), reverse=True)
            for old_f in old_baks[3:]:
                try:
                    old_f.unlink()
                except Exception:
                    pass
            
            m_sync = re.search(r'(?:^|\n)\s*RaidLootMatrixWoWAuditSync\s*=\s*\{', lua_content)
            if not m_sync:
                new_lua_content = lua_content.rstrip() + "\n" + lua_block
            else:
                brace_start = lua_content.find("{", m_sync.start())
                depth = 0
                in_str = False
                escape = False
                block_end = -1
                for i in range(brace_start, len(lua_content)):
                    c = lua_content[i]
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
                if block_end != -1:
                    start_pos = m_sync.start()
                    if lua_content[start_pos] == "\n":
                        start_pos += 1
                    new_lua_content = lua_content[:start_pos] + lua_block.strip() + "\n" + lua_content[block_end:].lstrip("\r\n")
                else:
                    new_lua_content = lua_content.rstrip() + "\n" + lua_block

            if "RaidLootMatrixDB" not in new_lua_content:
                raise RuntimeError("Safety check failed: RaidLootMatrixDB would have been lost!")

            tmp_file = lua_file.with_suffix(f".lua.tmp_{os.getpid()}")
            tmp_file.write_text(new_lua_content, encoding="utf-8")
            os.replace(tmp_file, lua_file)
            print(f"[SUCCESS] Sync data written to SavedVariables: {lua_file}")
        except Exception as e:
            print(f"[ERROR] Failed to save sync data to {lua_file}: {e}")
            
        # Write to static addon sync data file for instant /reload in WoW
        try:
            retail_dir = None
            for parent in lua_file.parents:
                if parent.name in ["_retail_", "_forever_", "_classic_", "_beta_", "_ptr_", "_classic_era_", "_classic_beta_"] or parent.name.startswith("_"):
                    retail_dir = parent
                    break
            if not retail_dir:
                retail_dir = lua_file.parents[4]
            addon_sync_file = retail_dir / "Interface" / "AddOns" / "RaidLootMatrix" / "sync" / "wowaudit_data.lua"
            addon_sync_file.parent.mkdir(parents=True, exist_ok=True)
            
            addon_sync_file.write_text(f"RaidLootMatrixWoWAuditSyncStatic = {lua_sync_table}\n", encoding="utf-8")
            print(f"[SUCCESS] Addon sync data file written to {addon_sync_file} (allows instant /reload updates!)")
        except Exception as e:
            print(f"[WARNING] Failed to write addon folder sync file: {e}")

    print("\n--- Guild Data Sync Completed Successfully! ---")

if __name__ == "__main__":
    main()
