import os
import re
import sys
import json
import time
import platform
import pathlib
from datetime import datetime
import requests

# Default config fallback path
if getattr(sys, 'frozen', False):
    _addon_dir = pathlib.Path(sys.executable).parent
else:
    _addon_dir = pathlib.Path(__file__).parent
_config_file = _addon_dir / "rlm_importer_config.json"
_sync_key = ""
_sync_url = "https://rlm-desktop-companion-production.up.railway.app/api/sync"

if _config_file.exists():
    try:
        with open(_config_file, "r", encoding="utf-8") as _f:
            _cfg = json.load(_f)
            _sync_key = _cfg.get("discord_sync_key", "")
            _sync_url = _cfg.get("discord_sync_url", "https://rlm-desktop-companion-production.up.railway.app/api/sync")
    except Exception:
        pass

# Paste your secure sync key here (retrieve it by typing !synckey in your Discord server)
SYNC_KEY = _sync_key or "YOUR_SYNC_KEY_HERE"

# The API URL of your running Discord Bot
SYNC_URL = _sync_url

# ─────────────────────────────────────────────────────────────────────────────
# LUA SAVEDVARIABLES PARSER
# ─────────────────────────────────────────────────────────────────────────────
def extract_block(text, start_pos):
    idx = text.find('{', start_pos)
    if idx == -1:
        return None, start_pos
    
    count = 1
    pos = idx + 1
    length = len(text)
    while pos < length and count > 0:
        char = text[pos]
        if char == '{':
            count += 1
        elif char == '}':
            count -= 1
        pos += 1
    if count == 0:
        return text[idx:pos], pos
    return None, start_pos

def parse_lua_saved_variables(file_path):
    if not os.path.exists(file_path):
        raise FileNotFoundError(f"RaidLootMatrix.lua file not found at: {file_path}")
        
    print(f"Reading database file: {file_path}")
    with open(file_path, "r", encoding="utf-8", errors="replace") as f:
        content = f.read()
        
    # Remove standalone full-line Lua comments (do NOT strip '--' inside string literals like Forever "::Owner--Team" keys!)
    content = re.sub(r'^\s*--.*$', '', content, flags=re.MULTILINE)
    
    # Locate RaidLootMatrixDB variable
    db_idx = content.find("RaidLootMatrixDB")
    if db_idx == -1:
        # Fallback in case of variable name variations
        db_idx = content.find("EPGP_RC_DB")
        if db_idx == -1:
            # Final fallback search
            db_match = re.search(r'\w+DB', content)
            if db_match:
                db_idx = db_match.start()
            else:
                raise ValueError("Could not find any database table (RaidLootMatrixDB) in the Lua file.")
            
    db_block, _ = extract_block(content, db_idx)
    if not db_block:
        raise ValueError("Failed to extract RaidLootMatrixDB block.")
    
    # Extract the guild table block
    guild_idx = db_block.find('["guild"]')
    if guild_idx == -1:
        raise ValueError("Could not find the 'guild' roster table inside your RaidLootMatrix data.")
        
    guild_block, _ = extract_block(db_block, guild_idx)
    if not guild_block:
        raise ValueError("Failed to extract guild block.")
    
    # Extract profiles
    profiles = {}
    # Profile keys are formatted as: ["Realm-Name::Profile-Name"] (Retail) or ["::Owner Name--Team Name"] (WoW: Forever)
    profile_pattern = re.compile(r'\["([^"]*::[^"]+)"\]\s*=')
    
    for pm in profile_pattern.finditer(guild_block):
        profile_key = pm.group(1)
        prof_suffix = profile_key.split("::", 1)[-1].strip()
        if not prof_suffix or prof_suffix.lower() == "default":
            continue
        profile_text, _ = extract_block(guild_block, pm.end())
        if not profile_text:
            continue
        
        # Find the ["roster"] section in the profile
        roster_idx = profile_text.find('["roster"]')
        if roster_idx == -1:
            continue
            
        roster_text, _ = extract_block(profile_text, roster_idx)
        if not roster_text:
            continue
        
        # Player entries are formatted as: ["PlayerName-Realm"] = { ... } or ["FirstName LastName"] = { ... }
        player_pattern = re.compile(r'\["([^"]+-[^"]+|[^"\s]+\s+[^"]+)"\]\s*=')
        
        try:
            file_mtime = float(os.path.getmtime(file_path))
        except Exception:
            file_mtime = 0.0

        roster = {}
        for pl_m in player_pattern.finditer(roster_text):
            player_name = pl_m.group(1)
            player_text, _ = extract_block(roster_text, pl_m.end())
            if not player_text:
                continue
            
            ep = 0.0
            gp = 0.0
            player_class = "Unknown"
            is_alt = False
            main_name = ""
            deleted = False
            last_ts = 0
            
            # ep
            ep_m = re.search(r'\["ep"\]\s*=\s*([0-9.-]+)', player_text)
            if ep_m: ep = float(ep_m.group(1))
            
            # gp
            gp_m = re.search(r'\["gp"\]\s*=\s*([0-9.-]+)', player_text)
            if gp_m: gp = float(gp_m.group(1))
            
            # class
            class_m = re.search(r'\["class"\]\s*=\s*"([^"]+)"', player_text)
            if class_m: player_class = class_m.group(1)
            
            # isAlt
            alt_m = re.search(r'\["isAlt"\]\s*=\s*(true|false)', player_text)
            if alt_m: is_alt = alt_m.group(1) == "true"
            
            # mainName
            main_m = re.search(r'\["mainName"\]\s*=\s*"([^"]+)"', player_text)
            if main_m: main_name = main_m.group(1)
            
            # deleted
            del_m = re.search(r'\["deleted"\]\s*=\s*(true|false)', player_text)
            if del_m: deleted = del_m.group(1) == "true"

            # last ledger/roster mutation timestamp
            last_m = re.search(r'\["last"\]\s*=\s*(\d+)', player_text)
            if last_m: last_ts = int(last_m.group(1))

            if main_name and main_name.strip().lower() != player_name.strip().lower():
                is_alt = True
            
            roster[player_name] = {
                "ep": ep,
                "gp": gp,
                "class": player_class,
                "isAlt": is_alt,
                "mainName": main_name,
                "deleted": deleted,
                "last": last_ts,
                "_mtime": file_mtime,
            }
        
        if roster:
            profiles[profile_key] = roster
            
    return profiles

def extract_raid_end_timestamps(file_path):
    """Extract highest 'Raid End' timestamp for each profile from RaidLootMatrix.lua."""
    timestamps = {}
    if not os.path.exists(file_path):
        return timestamps
    try:
        with open(file_path, "r", encoding="utf-8", errors="replace") as f:
            content = f.read()

        profile_pattern = re.compile(r'\["([^"]*::[^"]+)"\]\s*=')
        for pm in profile_pattern.finditer(content):
            profile_key = pm.group(1)
            prof_suffix = profile_key.split("::", 1)[-1].strip()
            if not prof_suffix or prof_suffix.lower() == "default":
                continue
            profile_text, _ = extract_block(content, pm.end())
            if not profile_text:
                continue

            max_ts = 0
            hist_idx = profile_text.find('["history"]')
            if hist_idx != -1:
                hist_block, _ = extract_block(profile_text, hist_idx)
                if hist_block:
                    pos = 1
                    while pos < len(hist_block):
                        entry_block, next_pos = extract_block(hist_block, pos)
                        if not entry_block or next_pos <= pos:
                            break
                        pos = next_pos
                        r_m = re.search(r'\["reason"\]\s*=\s*"([^"]+)"', entry_block)
                        is_raid_end = False
                        if r_m:
                            reason_val = r_m.group(1).strip()
                            if re.match(r'^(Raid Complete|Raid End|End Raid|Raid Ended)(\s*\(.*\))?$', reason_val, re.IGNORECASE):
                                is_raid_end = True
                        if not is_raid_end and re.search(r'\["raidend"\]\s*=\s*true', entry_block):
                            is_raid_end = True
                        if is_raid_end:
                            t_m = re.search(r'\["(?:t|timestamp)"\]\s*=\s*(\d+)', entry_block)
                            if t_m:
                                ts = int(t_m.group(1))
                                if ts > max_ts:
                                    max_ts = ts

            if max_ts > 0:
                timestamps[profile_key] = max_ts
    except Exception as e:
        print(f"[WARNING] Could not parse raid end timestamps: {e}")
    return timestamps

# ─────────────────────────────────────────────────────────────────────────────
# MAIN CLIENT LOGIC
# ─────────────────────────────────────────────────────────────────────────────
def main():
    print("="*60)
    print(" RaidLootMatrix Desktop Sync Client (Method 2)")
    print("="*60)

    # Force UTF-8 on Windows
    if sys.platform == "win32" and sys.stdout is not None:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")

    def prompt_exit(code=0):
        if "--non-interactive" not in sys.argv and sys.stdin and hasattr(sys.stdin, "isatty") and sys.stdin.isatty():
            try:
                input("\nPress Enter to exit...")
            except Exception:
                pass
        if code != 0:
            sys.exit(code)

    # 1. Load config file from the workspace directory
    if getattr(sys, 'frozen', False):
        addon_dir = pathlib.Path(sys.executable).parent
    else:
        addon_dir = pathlib.Path(__file__).parent
    config_path = addon_dir / "rlm_importer_config.json"
    wow_path = ""
    account = ""
    cfg = {}
    
    sync_key = _sync_key
    sync_url = _sync_url
    
    if config_path.exists():
        try:
            with open(config_path, "r", encoding="utf-8", errors="replace") as f:
                cfg = json.load(f)
                wow_path = cfg.get("wow_path", "")
                account = cfg.get("account", "")
                sync_key = cfg.get("discord_sync_key", sync_key)
                sync_url = cfg.get("discord_sync_url", sync_url)
        except Exception as e:
            print(f"[WARNING] Failed to load config from {config_path}: {e}")

    # 2. Resolve SavedVariables paths across both _retail_ and _forever_
    sv_files = []
    try:
        import rlm_wowaudit_sync
        sv_files = rlm_wowaudit_sync.discover_sv_files(wow_path, include_forever=True, include_retail=True)
    except Exception as e:
        print(f"[WARNING] Multi-client auto-scan fallback notice: {e}")

    if not sv_files and wow_path:
        p = pathlib.Path(wow_path)
        if p.exists():
            if p.name == "SavedVariables" and (p / "RaidLootMatrix.lua").exists():
                sv_files = [p / "RaidLootMatrix.lua"]
            elif (p / "SavedVariables" / "RaidLootMatrix.lua").exists():
                sv_files = [p / "SavedVariables" / "RaidLootMatrix.lua"]
            else:
                try:
                    for match in p.glob("**/SavedVariables/RaidLootMatrix.lua"):
                        if match.is_file():
                            sv_files.append(match)
                except Exception as e:
                    print(f"[WARNING] Recursive search error: {e}")

    if not sv_files:
        # Fallback to default WoW installations if nothing found yet
        system = platform.system()
        default_dir = None
        if system == "Windows":
            default_dir = pathlib.Path(r"C:\Program Files (x86)\World of Warcraft")
        elif system == "Darwin":
            default_dir = pathlib.Path.home() / "Library/Application Support/World of Warcraft"
        
        if default_dir and default_dir.exists():
            try:
                for match in default_dir.glob("**/SavedVariables/RaidLootMatrix.lua"):
                    if match.is_file():
                        sv_files.append(match)
            except Exception:
                pass

    if sv_files:
        excluded_test_flavors = {"_ptr_", "_xptr_", "_beta_", "_classic_beta_"}
        explicit_test_flavor = False
        if wow_path:
            try:
                explicit_test_flavor = any(pt.lower() in excluded_test_flavors for pt in pathlib.Path(wow_path).parts)
            except Exception:
                explicit_test_flavor = False
        if not explicit_test_flavor:
            filtered_sv = []
            for f in sv_files:
                try:
                    pts = {pt.lower() for pt in pathlib.Path(f).parts}
                    if pts & excluded_test_flavors:
                        continue
                except Exception:
                    pass
                filtered_sv.append(f)
            if filtered_sv:
                sv_files = filtered_sv

        def _safe_mtime(path_obj):
            try:
                return float(os.path.getmtime(path_obj))
            except Exception:
                return 0.0

        sv_files = sorted(sv_files, key=_safe_mtime)

    if not sv_files:
        print("❌ Error: Could not locate your 'RaidLootMatrix.lua' SavedVariables file.")
        print("To fix this, please run 'Run RLM Importer UI.bat' first and configure your")
        print("World of Warcraft directory or WTF Path in the settings.")
        prompt_exit(1)

    def _check_is_forever(p_key, sv_file=None):
        try:
            import rlm_wowaudit_sync
            return rlm_wowaudit_sync.is_forever_profile(p_key, sv_file)
        except Exception:
            return str(p_key).startswith("::") or "--" in str(p_key).split("::")[-1]

    # 3. Parse EPGP and Roster data across all accounts (Retail & WoW: Forever)
    all_profiles = {}
    forever_profiles = set()
    try:
        raw_merged_profiles = {}
        for sv_file in sv_files:
            profiles = parse_lua_saved_variables(sv_file)
            for p_key, roster in profiles.items():
                if _check_is_forever(p_key, sv_file):
                    forever_profiles.add(p_key)
                if p_key not in raw_merged_profiles:
                    raw_merged_profiles[p_key] = {}
                target_roster = raw_merged_profiles[p_key]
                for char_name, char_data in roster.items():
                    existing = target_roster.get(char_name)
                    if existing is None:
                        target_roster[char_name] = dict(char_data)
                    else:
                        inc_rank = (int(char_data.get("last", 0)), float(char_data.get("_mtime", 0.0)))
                        cur_rank = (int(existing.get("last", 0)), float(existing.get("_mtime", 0.0)))
                        if inc_rank >= cur_rank:
                            target_roster[char_name] = dict(char_data)

        for p_key, merged_roster in raw_merged_profiles.items():
            active_roster = {}
            for char_name, char_data in merged_roster.items():
                if char_data.get("deleted", False):
                    continue
                active_roster[char_name] = {
                    "ep": float(char_data.get("ep", 0.0)),
                    "gp": float(char_data.get("gp", 0.0)),
                    "class": char_data.get("class", "Unknown"),
                    "isAlt": bool(char_data.get("isAlt", False)),
                    "mainName": char_data.get("mainName", ""),
                }

            # Inherit Main's EP/GP on linked Alts whose raw table uses ApplyAltMetatable in-game (ep=0, gp=0 on disk)
            ci_lookup = {cn.lower(): cn for cn in active_roster}
            for char_name, char_data in active_roster.items():
                if char_data.get("isAlt", False) and char_data.get("ep", 0.0) == 0.0 and char_data.get("gp", 0.0) == 0.0:
                    m_raw = (char_data.get("mainName") or "").strip().lower()
                    matched_main = ci_lookup.get(m_raw)
                    if matched_main and matched_main != char_name:
                        main_entry = active_roster[matched_main]
                        char_data["ep"] = main_entry.get("ep", 0.0)
                        char_data["gp"] = main_entry.get("gp", 0.0)

            if active_roster:
                all_profiles[p_key] = active_roster
                    
        if not all_profiles:
            print("❌ Error: No EPGP profiles or rosters found in the file(s).")
            prompt_exit(1)
            
        print(f"Successfully parsed {len(all_profiles)} database profiles across all accounts.")
        for p_key, roster in all_profiles.items():
            badge = "[Forever]" if p_key in forever_profiles else "[Retail]"
            mains_cnt = sum(1 for cd in roster.values() if not cd.get("isAlt", False))
            alts_cnt = len(roster) - mains_cnt
            print(f" - {badge} Profile '{p_key.split('::')[-1]}' ({mains_cnt} mains, {alts_cnt} alts)")

    except Exception as e:
        print(f"❌ Error parsing Lua SavedVariables: {e}")
        prompt_exit(1)

    # 3b. Check Post-Raid Raid End timestamp deduplication if running on WoW Exit
    is_post_raid_trigger = "--post-raid" in sys.argv
    last_posted_ends = cfg.get("last_posted_raid_end_timestamps", {})
    new_posted_ends = dict(last_posted_ends)

    if is_post_raid_trigger and "--force" not in sys.argv:
        has_new_raid_end = False
        for sv_file in sv_files:
            raid_ends = extract_raid_end_timestamps(sv_file)
            for p_key, latest_ts in raid_ends.items():
                last_ts = last_posted_ends.get(p_key, 0)
                if latest_ts > last_ts:
                    has_new_raid_end = True
                    new_posted_ends[p_key] = latest_ts

        if not has_new_raid_end and last_posted_ends:
            print("ℹ️ Post-Raid Sync skipped: No new 'Raid End' event detected since last post.")
            prompt_exit(0)

    # 4. Check per-team Sync Keys and upload standings for each configured team
    team_settings = cfg.get("team_discord_settings", {})
    has_any_per_team_key = any(
        isinstance(tv, dict) and tv.get("discord_sync_key", "").strip() not in ("", "YOUR_SYNC_KEY_HERE")
        for tv in team_settings.values()
    )
    synced_any = False
    mplus_leaderboard = {}
    processed_profile_uploads = set()

    for profile_key, roster in all_profiles.items():
        is_forever = (profile_key in forever_profiles) or _check_is_forever(profile_key)
        short_prof = profile_key.split("::")[-1]

        p_cfg = team_settings.get(profile_key)
        if p_cfg is None and short_prof in team_settings:
            p_cfg = team_settings.get(short_prof)
        if p_cfg is None:
            p_cfg = {}
            for tk_k, tval in team_settings.items():
                if tk_k and isinstance(tval, dict):
                    tk_short = tk_k.split("::")[-1]
                    if tk_short and tk_short == short_prof:
                        p_cfg = tval
                        break

        team_key = (p_cfg.get("discord_sync_key") or "").strip()
        if not team_key and not has_any_per_team_key:
            if sync_key and sync_key != "YOUR_SYNC_KEY_HERE":
                team_key = sync_key

        display_name = short_prof.replace("--", " - ") if is_forever else short_prof

        if not team_key or team_key == "YOUR_SYNC_KEY_HERE":
            print(f"ℹ️ Skipping team '{display_name}': No Sync Key set for this team in Discord Bot tab.")
            continue

        upload_pair = (team_key, profile_key)
        if upload_pair in processed_profile_uploads:
            continue
        processed_profile_uploads.add(upload_pair)

        include_alts = bool(p_cfg.get("include_alts", cfg.get("discord_include_alts", False)))
        if include_alts:
            filtered_roster = dict(roster)
        else:
            filtered_roster = {cn: cd for cn, cd in roster.items() if not cd.get("isAlt", False)}

        team_profiles = {profile_key: filtered_roster}
        epgp_ch_clean = (p_cfg.get("epgp_channel") or cfg.get("epgp_channel") or "").strip().lstrip("#")
        mplus_ch_clean = "" if is_forever else (p_cfg.get("mplus_channel") or cfg.get("mplus_channel") or "").strip().lstrip("#")

        epgp_sched = p_cfg.get("epgp_schedule", "Post-Raid (On WoW Exit)")
        mplus_sched = "Disabled" if is_forever else p_cfg.get("mplus_schedule", "Tuesday Post-Reset (Default)")

        should_send_epgp = True
        should_send_mplus = (not is_forever) and bool(mplus_ch_clean)

        if "--force" not in sys.argv:
            # 1. EPGP Schedule Check
            if epgp_sched == "Disabled":
                should_send_epgp = False
            elif epgp_sched == "Post-Raid (On WoW Exit)":
                latest_ts = 0
                for sv_file in sv_files:
                    r_ends = extract_raid_end_timestamps(sv_file)
                    latest_ts = max(latest_ts, r_ends.get(profile_key, 0))
                last_ts = last_posted_ends.get(profile_key, 0)
                
                if latest_ts <= last_ts and not ("--post-raid" in sys.argv and latest_ts > 0):
                    should_send_epgp = False
                    print(f"ℹ️ Skipping EPGP post for '{display_name}': Schedule is 'Post-Raid' and no new Raid End event was recorded.")
                elif latest_ts > last_ts:
                    new_posted_ends[profile_key] = latest_ts

            # 2. Mythic+ Schedule Check (Retail only)
            if not is_forever:
                if mplus_sched == "Disabled":
                    should_send_mplus = False
                elif mplus_sched == "Tuesday Post-Reset (Default)":
                    if datetime.now().weekday() != 1 and "--mplus-reset" not in sys.argv:
                        should_send_mplus = False
                        print(f"ℹ️ Skipping Mythic+ post for '{display_name}': Schedule is 'Tuesday Post-Reset' and today is not Tuesday.")

        if not should_send_epgp:
            epgp_ch_clean = ""
        if not should_send_mplus or is_forever:
            mplus_ch_clean = ""

        if not epgp_ch_clean and not mplus_ch_clean:
            print(f"ℹ️ No channel targets active for team '{display_name}' for this sync run — skipping HTTP post.")
            continue

        # Fetch Raider.IO Mythic+ leaderboard ONLY for Retail teams actively posting M+
        mplus_cache_key = (profile_key, include_alts)
        if not is_forever and mplus_ch_clean and mplus_cache_key not in mplus_leaderboard:
            mplus_leaderboard[mplus_cache_key] = []
            try:
                import raidlootmatrix_mplus
                print(f"Fetching Mythic+ scores from Raider.IO for Retail team '{display_name}' ({'Mains + Alts' if include_alts else 'Mains Only'})...")
                ordered_chars = sorted(
                    filtered_roster.keys(),
                    key=lambda k: (1 if filtered_roster[k].get("isAlt", False) else 0, k.lower())
                )
                for char_name in ordered_chars[:50]:
                    if "-" not in char_name:
                        continue
                    char_meta = filtered_roster.get(char_name, {})
                    cname, crealm = char_name.split("-", 1)
                    res = getattr(raidlootmatrix_mplus, "fetch_runs_with_score", None)
                    if callable(res):
                        runs, score_val = res(cname, crealm, max_recent=5)
                    else:
                        runs, score_val = raidlootmatrix_mplus.fetch_runs(cname, crealm, max_recent=5), 0.0

                    highest_level = max([r.get("mythic_level", 0) for r in runs], default=0)
                    mplus_leaderboard[mplus_cache_key].append({
                        "name": char_name,
                        "isAlt": bool(char_meta.get("isAlt", False)),
                        "mainName": char_meta.get("mainName", ""),
                        "score": score_val,
                        "highest_level": highest_level,
                        "recent_runs": [
                            {
                                "dungeon": r.get("_dungeon_name", "Unknown"),
                                "level": r.get("mythic_level", 0),
                                "timed": (r.get("num_keystone_upgrades", 0) > 0)
                            } for r in runs[:3]
                        ]
                    })
            except Exception as e:
                print(f"[WARNING] Could not fetch Raider.IO M+ leaderboard data: {e}")

        team_mplus = {} if is_forever else {profile_key: mplus_leaderboard.get(mplus_cache_key, [])}
        payload = {
            "timestamp": int(time.time()),
            "profiles": team_profiles,
            "include_alts": include_alts,
            "epgp_channel": epgp_ch_clean,
            "epgp_schedule": epgp_sched,
            "mplus_channel": mplus_ch_clean,
            "mplus_schedule": mplus_sched,
            "pin_update_mode": cfg.get("pin_update_mode", True),
            "mplus_leaderboard": team_mplus
        }

        headers = {
            "Authorization": team_key,
            "Content-Type": "application/json"
        }

        print(f"\nUploading standings data for team '{display_name}' ({'WoW: Forever' if is_forever else 'Retail'}) to {sync_url}...")
        print(f"  • Roster Mode: {'Mains + Alt Characters' if include_alts else 'Mains Only (Alts Hidden)'}")
        epgp_target = payload["epgp_channel"]
        mplus_target = payload["mplus_channel"]
        if epgp_target:
            print(f"  • EPGP Standings Target: #{epgp_target}")
        else:
            print(f"  • EPGP Standings Target: (Not configured — skipping EPGP post)")

        if is_forever:
            print("  • Mythic+ Leaderboard Target: (N/A — WoW: Forever)")
        elif mplus_target:
            print(f"  • Mythic+ Leaderboard Target: #{mplus_target}")
        else:
            print(f"  • Mythic+ Leaderboard Target: (Not configured — skipping M+ post)")

        try:
            response = requests.post(sync_url, json=payload, headers=headers, timeout=10)
            if response.status_code == 200:
                print(f"🚀 Sync Successful for team '{display_name}'!")
                synced_any = True
                try:
                    res_json = response.json()
                    results = res_json.get("results", {})
                    if results.get("epgp"):
                        print(f"   💬 Server EPGP Status: {results['epgp']}")
                    if results.get("mplus"):
                        print(f"   💬 Server Mythic+ Status: {results['mplus']}")
                except Exception:
                    pass
            else:
                print(f"❌ Sync Failed for team '{display_name}' with status code: {response.status_code}")
                try:
                    print(f"Error detail: {response.json().get('error', response.text)}")
                except Exception:
                    print(f"Error detail: {response.text}")
        except requests.exceptions.ConnectionError:
            print(f"❌ Sync Failed for team '{display_name}': Could not connect to Discord Bot API server.")
        except Exception as e:
            print(f"❌ Sync Failed for team '{display_name}': {e}")

    if synced_any and new_posted_ends:
        cfg["last_posted_raid_end_timestamps"] = new_posted_ends
        try:
            with open(config_path, "w", encoding="utf-8") as f:
                json.dump(cfg, f, indent=2)
        except Exception:
            pass

    prompt_exit(0)

if __name__ == "__main__":
    main()
