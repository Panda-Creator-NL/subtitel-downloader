import os, random, requests, re, subprocess, struct, time, threading, difflib
from flask import Flask, render_template, request, jsonify

app = Flask(__name__)

MEDIA_DIR = os.environ.get('MEDIA_DIR', '/media')
_api_keys_env = os.environ.get('OS_API_KEYS', '')
API_KEY = _api_keys_env.split(',')[0].strip() if _api_keys_env else ''

OS_USER = os.environ.get('OS_USERNAME', '')
OS_PASS = os.environ.get('OS_PASSWORD', '')
DISCORD_WEBHOOK = os.environ.get('DISCORD_WEBHOOK', '')

API_BASE = "https://api.opensubtitles.com/api/v1"
USER_AGENT = "UnraidSubDownloader v1.0"

DEFAULT_LANGUAGES = [
    {"language_code": "nl", "language_name": "Dutch (Nederlands)"},
    {"language_code": "en", "language_name": "English (Engels)"},
    {"language_code": "de", "language_name": "German (Duits)"},
    {"language_code": "fr", "language_name": "French (Frans)"},
    {"language_code": "es", "language_name": "Spanish (Spaans)"},
    {"language_code": "it", "language_name": "Italian (Italiaans)"},
    {"language_code": "pt-pt", "language_name": "Portuguese (Portugees)"},
    {"language_code": "pl", "language_name": "Polish (Pools)"},
    {"language_code": "tr", "language_name": "Turkish (Turks)"},
    {"language_code": "sv", "language_name": "Swedish (Zweeds)"},
    {"language_code": "da", "language_name": "Danish (Deens)"},
    {"language_code": "no", "language_name": "Norwegian (Noors)"}
]

batch_logs = []
is_batch_running = False
stop_batch_flag = False
tvshow_feature_cache = {}
sync_check_cache = {}

SYNC_OFFSET_THRESHOLD_SEC = 0.35
SYNC_SCALE_THRESHOLD = 0.002
MAX_END_DRIFT_SEC = 2.5

def log_msg(msg, msg_type='info'):
    global batch_logs
    t = time.strftime('%d-%m-%Y %H:%M:%S')
    batch_logs.append({"time": t, "msg": msg, "type": msg_type})
    if len(batch_logs) > 500: batch_logs.pop(0)

def natural_sort_key(text):
    """Sorteert tekst op natuurlijke volgorde zodat bijv. 'Season 2' vóór 'Season 10' komt."""
    return [int(part) if part.isdigit() else part.lower() for part in re.split(r'(\d+)', str(text))]

def hashFile(name):
    try:
        longlongformat = '<q'
        bytesize = struct.calcsize(longlongformat)
        f = open(name, "rb")
        filesize = os.path.getsize(name)
        hash = filesize
        if filesize < 65536 * 2: return None
        for x in range(65536//bytesize):
            buffer = f.read(bytesize)
            (l_value,)= struct.unpack(longlongformat, buffer)
            hash += l_value
            hash = hash & 0xFFFFFFFFFFFFFFFF
        f.seek(max(0,filesize-65536),0)
        for x in range(65536//bytesize):
            buffer = f.read(bytesize)
            (l_value,)= struct.unpack(longlongformat, buffer)
            hash += l_value
            hash = hash & 0xFFFFFFFFFFFFFFFF
        f.close()
        return "%016x" % hash
    except: return None

def get_video_fps(video_path):
    """Leest de framerate van het videobestand uit via ffprobe voor nauwkeurige FPS-matching."""
    try:
        cmd = [
            "ffprobe", "-v", "error", "-select_streams", "v:0",
            "-show_entries", "stream=avg_frame_rate,r_frame_rate",
            "-of", "csv=p=0", video_path
        ]
        result = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, timeout=10)
        line = result.stdout.strip().splitlines()[0] if result.stdout.strip() else ""
        for rate in line.split(','):
            rate = rate.strip()
            if '/' in rate:
                num, den = rate.split('/', 1)
                if float(den) > 0:
                    fps = float(num) / float(den)
                    if 15.0 <= fps <= 120.0:
                        return round(fps, 3)
            elif rate:
                fps = float(rate)
                if 15.0 <= fps <= 120.0:
                    return round(fps, 3)
    except Exception:
        pass
    return None

def get_video_duration(video_path):
    """Leest de totale duur in seconden uit via ffprobe."""
    try:
        cmd = [
            "ffprobe", "-v", "error", "-show_entries", "format=duration",
            "-of", "default=noprint_wrappers=1:nokey=1", video_path
        ]
        result = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, timeout=10)
        val = float(result.stdout.strip())
        return val if val > 0 else None
    except Exception:
        return None

def parse_srt_timestamps(srt_path):
    """Leest SRT-cues uit en geeft (min_start, max_end, cue_count) terug."""
    ts_pattern = re.compile(r'(\d{2}):(\d{2}):(\d{2})[,.](\d{3})\s*-->\s*(\d{2}):(\d{2}):(\d{2})[,.](\d{3})')
    min_start = None
    max_end = None
    cue_count = 0
    try:
        with open(srt_path, 'r', encoding='utf-8', errors='replace') as f:
            for line in f:
                m = ts_pattern.search(line)
                if m:
                    cue_count += 1
                    sh, sm, ss, sms, eh, em, es, ems = map(int, m.groups())
                    start = sh * 3600 + sm * 60 + ss + sms / 1000.0
                    end = eh * 3600 + em * 60 + es + ems / 1000.0
                    if end < start:
                        return None, None, 0
                    if min_start is None or start < min_start:
                        min_start = start
                    if max_end is None or end > max_end:
                        max_end = end
    except Exception:
        return None, None, 0
    return min_start, max_end, cue_count

def run_ffsubsync_with_metrics(video_path, input_srt, output_srt):
    """Voert ffsubsync uit en haalt offset_seconds en framerate_scale op uit de output."""
    last_err = ""
    for vad_engine in ("webrtc", "auditok"):
        tmp_out = f"{output_srt}.probe.tmp.srt"
        try:
            cmd = [
                "ffs", video_path,
                "-i", input_srt,
                "-o", tmp_out,
                "--vad", vad_engine,
                "--gss",
                "--max-offset-seconds", "180"
            ]
            res = subprocess.run(
                cmd,
                check=True,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                timeout=300
            )
            if not (os.path.exists(tmp_out) and os.path.getsize(tmp_out) > 50):
                last_err = "Lege sync-uitvoer"
                continue

            output_all = f"{res.stdout}\n{res.stderr}"
            m_off = re.search(r'offset seconds:\s*([-+]?\d+(?:\.\d+)?)', output_all, re.I)
            m_scale = re.search(r'framerate scale factor:\s*(\d+(?:\.\d+)?)', output_all, re.I)
            offset = float(m_off.group(1)) if m_off else None
            scale = float(m_scale.group(1)) if m_scale else 1.0

            os.replace(tmp_out, output_srt)
            return True, offset, scale, ""
        except subprocess.TimeoutExpired:
            last_err = f"Timeout bij sync ({vad_engine})"
        except subprocess.CalledProcessError as ce:
            err_lines = [l.strip() for l in (ce.stderr or ce.stdout or "").splitlines() if l.strip()]
            last_err = err_lines[-1] if err_lines else str(ce)
        except Exception as ex:
            last_err = str(ex)
        finally:
            if os.path.exists(tmp_out):
                try: os.remove(tmp_out)
                except Exception: pass
    return False, None, None, last_err

def verify_full_sync(video_path, srt_path, offset=None, scale=None):
    """Controleert of een SRT-bestand tot het einde synchroon en binnen de videoduur loopt."""
    min_start, max_end, cue_count = parse_srt_timestamps(srt_path)
    if cue_count == 0 or max_end is None or min_start is None:
        return False, None, "Ongeldige of lege SRT-tijdstempels"

    duration = get_video_duration(video_path)
    eff_scale = scale if (scale is not None and scale > 0) else 1.0
    eff_offset = offset if offset is not None else 0.0

    scale_drift_end = abs((eff_scale - 1.0) * max_end)
    end_drift = round(eff_offset + ((eff_scale - 1.0) * max_end), 2)

    if duration:
        if max_end > duration + 15:
            return False, end_drift, f"SRT eindigt na video ({max_end:.0f}s > {duration:.0f}s)"
        if max_end < duration * 0.55:
            return False, end_drift, f"SRT stopt te vroeg ({max_end:.0f}s van {duration:.0f}s)"

    if scale_drift_end > MAX_END_DRIFT_SEC:
        return False, end_drift, f"Eind-drift te groot ({end_drift:+.2f}s)"

    recheck_tmp = f"{srt_path}.endcheck.tmp.srt"
    ok, rem_offset, rem_scale, _ = run_ffsubsync_with_metrics(video_path, srt_path, recheck_tmp)
    if os.path.exists(recheck_tmp):
        try: os.remove(recheck_tmp)
        except Exception: pass

    if ok and rem_offset is not None:
        total_end_drift = round(abs(rem_offset) + scale_drift_end, 2)
        if total_end_drift > MAX_END_DRIFT_SEC:
            return False, rem_offset, f"Rest-drift aan einde {rem_offset:+.2f}s"
        return True, rem_offset, f"eind-drift {rem_offset:+.2f}s, schaal {eff_scale:.4f}"

    return True, end_drift, f"eind-drift {end_drift:+.2f}s, schaal {eff_scale:.4f}"

def check_subtitle_sync(video_path, srt_path):
    """Controleert of een bestaand SRT-bestand al synchroon loopt (inclusief tot het einde)."""
    if not os.path.exists(video_path) or not os.path.exists(srt_path):
        return {"in_sync": False, "reason": "Bestand ontbreekt", "offset": None, "scale": None, "end_drift": None}

    v_stat = os.stat(video_path)
    s_stat = os.stat(srt_path)
    cache_key = (srt_path, s_stat.st_mtime_ns, s_stat.st_size, v_stat.st_mtime_ns)
    if cache_key in sync_check_cache:
        return sync_check_cache[cache_key]

    min_start, max_end, cue_count = parse_srt_timestamps(srt_path)
    if cue_count == 0 or max_end is None:
        res = {"in_sync": False, "reason": "Ongeldige SRT-tijdstempels", "offset": None, "scale": None, "end_drift": None}
        sync_check_cache[cache_key] = res
        return res

    duration = get_video_duration(video_path)
    if duration and max_end > duration + 15:
        res = {"in_sync": False, "reason": f"SRT eindigt na video ({max_end:.0f}s > {duration:.0f}s)", "offset": None, "scale": None, "end_drift": None}
        sync_check_cache[cache_key] = res
        return res

    probe_target = f"{srt_path}.check.tmp.srt"
    ok, offset, scale, err = run_ffsubsync_with_metrics(video_path, srt_path, probe_target)
    if os.path.exists(probe_target):
        try: os.remove(probe_target)
        except Exception: pass

    if not ok or offset is None:
        res = {"in_sync": False, "reason": f"Sync-check mislukt ({err[:60]})", "offset": offset, "scale": scale, "end_drift": None}
        sync_check_cache[cache_key] = res
        return res

    end_ok, end_drift, end_msg = verify_full_sync(video_path, srt_path, offset, scale)
    scale_ok = abs((scale or 1.0) - 1.0) <= SYNC_SCALE_THRESHOLD
    offset_ok = abs(offset) <= SYNC_OFFSET_THRESHOLD_SEC
    in_sync = bool(scale_ok and offset_ok and end_ok)
    reason = f"offset {offset:+.2f}s, {end_msg}"
    res = {"in_sync": in_sync, "reason": reason, "offset": offset, "scale": scale, "end_drift": end_drift}
    sync_check_cache[cache_key] = res
    return res

def find_external_subtitle(video_path, lang):
    base_path = os.path.splitext(video_path)[0]
    possible_srts = [f"{base_path}.{lang}.srt", f"{base_path}.srt"]
    if lang == 'nl':
        possible_srts.extend([f"{base_path}.nld.srt", f"{base_path}.dut.srt", f"{base_path}.dutch.srt"])
    elif lang == 'en':
        possible_srts.extend([f"{base_path}.eng.srt", f"{base_path}.english.srt"])
    for srt in possible_srts:
        if os.path.exists(srt):
            return srt
    return None

def clean_query(name):
    if '.' in name and name.rsplit('.', 1)[-1].lower() in ['mkv', 'mp4', 'avi', 'srt']:
        name = name.rsplit('.', 1)[0]
    words = ['extended edition', 'directors cut', "director's cut", 'unrated', 'special edition', 'theatrical cut', 'remastered', '1080p', '720p', '2160p', '4k', '8k', 'bluray', 'web-dl', 'webrip', 'hdtv', 'x264', 'x265', 'hevc', 'remux', 'aac', 'dts', 'ac3']
    for w in words:
        name = re.sub(rf'(?i)(?<![a-z0-9]){w}(?![a-z0-9])', ' ', name)
    season, episode, year = "", "", ""

    match_se = (
        re.search(r'(?i)(?<![a-z0-9])s(\d{1,2})\s*[-._ ]?\s*e(\d{1,3})(?![a-z0-9])', name)
        or re.search(r'(?i)(?<![a-z0-9])(\d{1,2})x(\d{1,3})(?![a-z0-9])', name)
    )
    if match_se:
        season = int(match_se.group(1))
        episode = int(match_se.group(2))
        name = name[:match_se.start()]
    else:
        match_s = (
            re.search(r'(?i)(?<![a-z0-9])(?:season|seizoen)\s*(\d{1,2})(?![a-z0-9])', name)
            or re.search(r'(?i)^s(\d{1,2})(?![a-z0-9])', name.strip())
        )
        if match_s:
            season = int(match_s.group(1))
            name = name[:match_s.start()]

        match_e = re.search(r'(?i)(?<![a-z0-9])(?:episode|aflevering|ep|e)\s*(\d{1,3})(?![a-z0-9])', name)
        if match_e:
            episode = int(match_e.group(1))
            name = name[:match_e.start()]

    paren_years = list(re.finditer(r'\((19\d{2}|20\d{2})\)', name))
    years = list(re.finditer(r'(?<![a-z0-9])(19\d{2}|20\d{2})(?![a-z0-9])', name))
    if paren_years and re.sub(r'[-_\[\]\.\(\)\s]', '', name[:paren_years[-1].start()]):
        match_year = paren_years[-1]
        year = match_year.group(1)
        name = name[:match_year.start()]
    elif years and re.sub(r'[-_\[\]\.\(\)\s]', '', name[:years[-1].start()]):
        match_year = years[-1]
        year = match_year.group(1)
        name = name[:match_year.start()]

    name = re.sub(r'[-_\[\]\.\(\)]', ' ', name)
    return re.sub(r'\s+', ' ', name).strip(), year, season, episode

def get_best_search_terms(fullpath):
    fullpath = fullpath.replace('\\', '/')
    path_parts = [p for p in fullpath.split('/') if p]
    if not path_parts: return "", "", "", ""
    filename = path_parts[-1]
    folder_name = path_parts[-2] if len(path_parts) > 1 else ""
    grandparent = path_parts[-3] if len(path_parts) > 2 else ""
    f_title, f_year, f_season, f_ep = clean_query(filename)
    d_title, d_year, d_season, d_ep = clean_query(folder_name)
    season = f_season if f_season != "" else d_season
    episode = f_ep if f_ep != "" else d_ep

    if season != "" and episode == "":
        lead_ep = re.match(r'^\s*(\d{1,3})(?:\s*[-._ ]|\b)', os.path.splitext(filename)[0])
        if lead_ep and int(lead_ep.group(1)) < 200:
            episode = int(lead_ep.group(1))

    year = d_year or f_year
    title = f_title
    if d_year and season == "": title = d_title
    if season != "" and episode != "":
        if len(f_title.replace(' ', '')) < 3 or f_title.isdigit():
            if not d_title or 'season' in folder_name.lower() or 'seizoen' in folder_name.lower() or re.match(r'(?i)^s\d+$', folder_name.strip()):
                gp_title, gp_year, _, _ = clean_query(grandparent)
                title = gp_title
                if not year and gp_year: year = gp_year
            else:
                title = d_title
    if not title: title = d_title or filename.rsplit('.', 1)[0]
    return title, year, season, episode

def get_file_sort_key(rel_path):
    norm_path = rel_path.replace('\\', '/')
    parts = [p for p in norm_path.split('/') if p]
    _, _, season, episode = get_best_search_terms(norm_path)

    dir_parts = parts[:-1]
    if dir_parts and re.search(r'(?i)^(?:season|seizoen|s)\s*\d+\b', dir_parts[-1].strip()):
        group_folder = '/'.join(dir_parts[:-1])
    else:
        group_folder = '/'.join(dir_parts)

    s_num = int(season) if season != "" else 999999
    e_num = int(episode) if episode != "" else 999999

    return (
        natural_sort_key(group_folder),
        s_num,
        e_num,
        natural_sort_key(norm_path)
    )

def has_existing_subtitle(video_path, lang):
    ext_srt = find_external_subtitle(video_path, lang)
    if ext_srt:
        return True, "Extern SRT-bestand gevonden", ext_srt

    try:
        cmd = ["ffprobe", "-v", "error", "-select_streams", "s", "-show_entries", "stream_tags=language", "-of", "csv=p=0", video_path]
        result = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, timeout=10)
        if result.stdout:
            langs = [line.strip().lower() for line in result.stdout.split('\n') if line.strip()]
            search_langs = [lang.lower()]
            if lang == 'nl': search_langs.extend(['nld', 'dut', 'dutch'])
            elif lang == 'en': search_langs.extend(['eng', 'english'])
            for l in langs:
                if l in search_langs: return True, f"Ingebakken '{l.upper()}' track gevonden", None
    except Exception: pass
    return False, "", None

def send_discord_alert(title, description, color):
    if not DISCORD_WEBHOOK: return
    embed = {"title": title, "description": description, "color": color}
    try: requests.post(DISCORD_WEBHOOK, json={"embeds": [embed]}, timeout=10)
    except: pass

def send_discord_webhook(success_list, failed_list, skipped_list=None):
    if not DISCORD_WEBHOOK: return
    if skipped_list is None: skipped_list = []
    embed = {"title": "🎬 Subtitel downloader: Batch Voltooid!", "color": 3066993 if len(failed_list) == 0 else 15158332, "fields": []}
    if success_list:
        val = "\n".join(success_list)
        if len(val) > 1000: val = val[:950] + "\n...(Lijst ingekort)"
        embed["fields"].append({"name": f"✅ Succesvol ({len(success_list)})", "value": val})
    if skipped_list:
        val = "\n".join(skipped_list)
        if len(val) > 1000: val = val[:950] + "\n...(Lijst ingekort)"
        embed["fields"].append({"name": f"⏭️ Overgeslagen ({len(skipped_list)})", "value": val})
    if failed_list:
        val = "\n".join(failed_list)
        if len(val) > 1000: val = val[:950] + "\n...(Lijst ingekort)"
        embed["fields"].append({"name": f"❌ Mislukt / Gestopt ({len(failed_list)})", "value": val})
    if not success_list and not failed_list and not skipped_list: embed["description"] = "Niets verwerkt."
    try: requests.post(DISCORD_WEBHOOK, json={"embeds": [embed]}, timeout=10)
    except: pass

def get_user_quota():
    if not API_KEY: return False, False, 0
    payload = {"username": OS_USER, "password": OS_PASS}
    headers = {"Api-Key": API_KEY, "Content-Type": "application/json", "User-Agent": USER_AGENT, "Accept": "application/json"}
    try:
        r = requests.post(f"{API_BASE}/login", json=payload, headers=headers, timeout=10)
        if r.status_code == 200:
            token = r.json().get('token')
            auth_headers = {"Api-Key": API_KEY, "Authorization": f"Bearer {token}", "User-Agent": USER_AGENT, "Accept": "application/json"}
            user_r = requests.get(f"{API_BASE}/infos/user", headers=auth_headers, timeout=10)
            if user_r.status_code == 200:
                data = user_r.json().get('data', {})
                return True, data.get('vip', False), data.get('remaining_downloads', 0)
    except Exception:
        pass
    return False, False, 0

def extract_release_group(name):
    name = re.sub(r'\.(mkv|mp4|avi|srt)$', '', name, flags=re.I)
    m = re.search(r'-([a-z0-9]+)(?:\[.*?\])?$', name.strip(), flags=re.I)
    if m:
        grp = m.group(1).lower()
        if grp not in ['dl', 'hd', 'rip', 'x264', 'x265', 'hevc', '1080p', '720p', '2160p', '4k']:
            return grp
    return ""

def resolve_tvshow_feature(title, year=""):
    """Zoekt via /api/v1/features het exacte parent_feature_id en imdb_id van een serie op (met cache)."""
    if not API_KEY or not title:
        return None, None, False
    cache_key = (title.lower().strip(), str(year).strip())
    if cache_key in tvshow_feature_cache:
        fid, imdb_id = tvshow_feature_cache[cache_key]
        return fid, imdb_id, False

    headers = {"Api-Key": API_KEY, "User-Agent": USER_AGENT, "Accept": "application/json"}
    params = {"query": title, "type": "tvshow"}
    if year:
        params["year"] = year

    try:
        r = requests.get(f"{API_BASE}/features", headers=headers, params=params, timeout=10)
        if r.status_code == 429:
            time.sleep(3)
            r = requests.get(f"{API_BASE}/features", headers=headers, params=params, timeout=10)
            if r.status_code == 429:
                return None, None, True

        items = r.json().get('data', []) if r.status_code == 200 else []
        if not items and year:
            r = requests.get(f"{API_BASE}/features", headers=headers, params={"query": title, "type": "tvshow"}, timeout=10)
            if r.status_code == 429:
                return None, None, True
            items = r.json().get('data', []) if r.status_code == 200 else []

        t_norm = re.sub(r'\s+', ' ', re.sub(r'[^a-z0-9]', ' ', title.lower())).strip()
        best_item = None
        best_score = -1

        for item in items:
            a = item.get('attributes') or {}
            ftype = str(a.get('feature_type') or item.get('type') or '').lower()
            if ftype and ftype != 'tvshow':
                continue

            cand_titles = [str(a.get('title') or ''), str(a.get('original_title') or '')]
            cand_norm = [re.sub(r'\s+', ' ', re.sub(r'[^a-z0-9]', ' ', ct.lower())).strip() for ct in cand_titles if ct]
            if not cand_norm:
                continue

            sc = 0
            if t_norm in cand_norm:
                sc += 1000
            elif any(t_norm == re.sub(r'^the\s+', '', cn) or cn == re.sub(r'^the\s+', '', t_norm) for cn in cand_norm):
                sc += 800
            elif any(t_norm in cn for cn in cand_norm):
                sc += 300
            else:
                sc += int(max(difflib.SequenceMatcher(None, t_norm, cn).ratio() for cn in cand_norm) * 200)

            if year and str(year) == str(a.get('year', '')):
                sc += 500
            sub_cnt = int(a.get('subtitles_count') or 0)
            sc += min(100, sub_cnt // 10)

            if sc > best_score:
                best_score = sc
                best_item = item

        if best_item and best_score >= 300:
            a = best_item.get('attributes') or {}
            fid = a.get('feature_id') or best_item.get('id')
            imdb_id = a.get('imdb_id')
            try:
                fid = int(fid) if fid is not None else None
            except (ValueError, TypeError):
                fid = None
            try:
                imdb_id = int(str(imdb_id).lstrip('t')) if imdb_id else None
            except (ValueError, TypeError):
                imdb_id = None
            tvshow_feature_cache[cache_key] = (fid, imdb_id)
            return fid, imdb_id, False
    except Exception:
        pass

    tvshow_feature_cache[cache_key] = (None, None)
    return None, None, False

def internal_search(fullpath, lang):
    title, year, season, episode = get_best_search_terms(fullpath)
    abs_path = os.path.abspath(os.path.join(MEDIA_DIR, fullpath))
    file_hash = hashFile(abs_path) if os.path.exists(abs_path) else None
    video_fps = get_video_fps(abs_path) if os.path.exists(abs_path) else None

    norm_path = fullpath.replace('\\', '/')
    path_parts = [p for p in norm_path.split('/') if p]
    raw_filename = path_parts[-1] if path_parts else ""
    raw_folder = path_parts[-2] if len(path_parts) > 1 else ""
    video_stem = os.path.splitext(raw_filename)[0].lower()
    folder_stem = raw_folder.lower()
    combined_local_raw = f"{folder_stem} {video_stem}"
    
    video_clean = re.sub(r'[^a-z0-9]', ' ', video_stem)
    combined_local_clean = re.sub(r'[^a-z0-9]', ' ', combined_local_raw)
    local_tokens = set(combined_local_clean.split())
    local_group = extract_release_group(video_stem) or extract_release_group(folder_stem)

    editions = [
        ('extended', ['extended']),
        ('directors_cut', ['directors cut', 'director s cut', 'dc']),
        ('unrated', ['unrated']),
        ('remastered', ['remastered']),
        ('theatrical', ['theatrical']),
        ('imax', ['imax']),
        ('proper', ['proper']),
        ('repack', ['repack'])
    ]
    sources = [
        ('remux', ['remux']),
        ('bluray', ['bluray', 'blu ray', 'bdrip', 'brrip', 'bdr']),
        ('webdl', ['web dl', 'webdl']),
        ('webrip', ['webrip', 'web rip']),
        ('web', ['web']),
        ('hdtv', ['hdtv', 'pdtv', 'dsr']),
        ('dvd', ['dvdrip', 'dvd', 'dvdr'])
    ]
    services = ['amzn', 'amazon', 'nf', 'netflix', 'dsnp', 'disney', 'atvp', 'hmax', 'max', 'pcok', 'hulu', 'bbc', 'itvx']
    resolutions = ['2160p', '1080p', '720p', '480p', '4k']
    codecs = [
        ('x265', ['x265', 'h265', 'hevc']),
        ('x264', ['x264', 'h264', 'avc']),
        ('av1', ['av1']),
        ('xvid', ['xvid', 'divx'])
    ]

    def has_any(text_clean, token_set, keywords):
        for kw in keywords:
            if ' ' in kw:
                if re.search(rf'\b{re.escape(kw)}\b', text_clean): return True
            elif kw in token_set:
                return True
        return False

    def fetch_and_filter(prms, check_strict=True, is_hash_search=False):
        if not API_KEY: return [], False
        valid = []
        prms = dict(prms)
        prms["foreign_parts_only"] = "exclude"
        headers = {"Api-Key": API_KEY, "User-Agent": USER_AGENT, "Accept": "application/json"}
        try:
            r = requests.get(f"{API_BASE}/subtitles", headers=headers, params=prms, timeout=10)
            if r.status_code == 429:
                time.sleep(3) 
                r = requests.get(f"{API_BASE}/subtitles", headers=headers, params=prms, timeout=10)
                if r.status_code == 429: return [], True 
                    
            raw_subs = r.json().get('data', []) if r.status_code == 200 else []
            for sub in raw_subs:
                a = sub.get('attributes', {})
                files_list = a.get('files') or []
                if not files_list:
                    continue

                if a.get('foreign_parts_only') is True:
                    continue

                if is_hash_search and a.get('moviehash_match') is not True:
                    continue

                release = str(a.get('release', '')).lower()
                sub_fname = str(files_list[0].get('file_name', '')).lower()
                sub_fname_stem = os.path.splitext(sub_fname)[0]

                feature = a.get('feature_details') or {}
                m_name = str(feature.get('movie_name', '')).lower()
                t_name = str(feature.get('title', '')).lower()
                p_name = str(feature.get('parent_title', '')).lower()
                t_lower = title.lower()
                
                release_clean = re.sub(r'[^a-z0-9]', ' ', release)
                sub_fname_clean = re.sub(r'[^a-z0-9]', ' ', sub_fname_stem)
                combined_sub_clean = f"{release_clean} {sub_fname_clean}".strip()
                sub_tokens = set(combined_sub_clean.split())

                m_name_clean = re.sub(r'[^a-z0-9]', ' ', m_name)
                t_name_clean = re.sub(r'[^a-z0-9]', ' ', t_name)
                p_name_clean = re.sub(r'[^a-z0-9]', ' ', p_name)
                t_clean = re.sub(r'[^a-z0-9]', ' ', t_lower)

                if season != "" and episode != "" and not is_hash_search:
                    f_season = feature.get('season_number')
                    f_ep = feature.get('episode_number')
                    if f_season is not None and f_ep is not None:
                        if int(f_season) != int(season) or int(f_ep) != int(episode):
                            continue
                    else:
                        m_sub_se = re.search(r'(?i)\bs(\d{1,2})\s*[-._ ]?\s*e(\d{1,3})\b', combined_sub_clean) or re.search(r'(?i)\b(\d{1,2})x(\d{1,3})\b', combined_sub_clean)
                        if m_sub_se and (int(m_sub_se.group(1)) != int(season) or int(m_sub_se.group(2)) != int(episode)):
                            continue

                if check_strict:
                    target_words = [w for w in t_clean.split() if w not in ['the', 'and', 'a', 'an', 'of', 'in', 'on', 'de', 'het', 'een'] and len(w) > 0]
                    if not target_words: target_words = [w for w in t_clean.split() if len(w) > 0]
                    pattern_ordered = r'.*?'.join([rf'\b{re.escape(w)}\b' for w in target_words])
                    match_release = bool(re.search(pattern_ordered, combined_sub_clean))
                    match_mname = all(re.search(rf'\b{re.escape(w)}\b', m_name_clean) for w in target_words) if m_name_clean else False
                    match_tname = all(re.search(rf'\b{re.escape(w)}\b', t_name_clean) for w in target_words) if t_name_clean else False
                    match_pname = all(re.search(rf'\b{re.escape(w)}\b', p_name_clean) for w in target_words) if p_name_clean else False
                    if not (match_release or match_mname or match_tname or match_pname): continue

                score = 0.0

                if a.get('moviehash_match') is True:
                    score += 1000000000

                if t_lower == m_name or t_lower == t_name or t_lower == p_name:
                    score += 100000000
                elif (m_name and (t_clean in m_name_clean or m_name_clean in t_clean)) or (p_name and (t_clean in p_name_clean or p_name_clean in t_clean)):
                    score += 50000000

                if year and season == "":
                    if str(year) == str(feature.get('year', '')):
                        score += 10000000
                    elif re.search(rf'\b{year}\b', combined_sub_clean):
                        score += 5000000

                if video_stem and (video_stem == release or video_stem == sub_fname_stem):
                    score += 50000000
                elif video_clean and (video_clean == release_clean or video_clean == sub_fname_clean):
                    score += 40000000

                try:
                    sub_fps = float(a.get('fps') or 0)
                except (ValueError, TypeError):
                    sub_fps = 0.0
                if video_fps and sub_fps > 0:
                    diff_fps = abs(video_fps - sub_fps)
                    if diff_fps < 0.1:
                        score += 4000000
                    elif diff_fps > 0.5:
                        score -= 3000000

                if a.get('machine_translated') is True or a.get('ai_translated') is True:
                    score -= 1500000
                if a.get('hearing_impaired') is True:
                    score -= 200000

                for _, kw_list in editions:
                    local_has = has_any(combined_local_clean, local_tokens, kw_list)
                    sub_has = has_any(combined_sub_clean, sub_tokens, kw_list)
                    if local_has and sub_has:
                        score += 5000000
                    elif local_has != sub_has:
                        score -= 5000000

                sub_group = extract_release_group(release) or extract_release_group(sub_fname_stem)
                if local_group:
                    if sub_group and local_group == sub_group:
                        score += 3000000
                    elif local_group in sub_tokens:
                        score += 2500000

                local_matched_sources = {s_name for s_name, kw_list in sources if has_any(combined_local_clean, local_tokens, kw_list)}
                sub_matched_sources = {s_name for s_name, kw_list in sources if has_any(combined_sub_clean, sub_tokens, kw_list)}
                if local_matched_sources and sub_matched_sources:
                    if local_matched_sources & sub_matched_sources:
                        score += 2000000
                    elif ('webdl' in local_matched_sources or 'webrip' in local_matched_sources or 'web' in local_matched_sources) and \
                         ('webdl' in sub_matched_sources or 'webrip' in sub_matched_sources or 'web' in sub_matched_sources):
                        score += 1000000
                    else:
                        score -= 1000000

                for srv in services:
                    if srv in local_tokens and srv in sub_tokens:
                        score += 500000

                for res in resolutions:
                    if res in local_tokens and res in sub_tokens:
                        score += 300000

                for _, kw_list in codecs:
                    if has_any(combined_local_clean, local_tokens, kw_list) and has_any(combined_sub_clean, sub_tokens, kw_list):
                        score += 200000

                if local_tokens and sub_tokens:
                    common_tokens = local_tokens & sub_tokens
                    score += len(common_tokens) * 25000

                if video_clean and release_clean:
                    seq_ratio = difflib.SequenceMatcher(None, video_clean, release_clean).ratio()
                    score += int(seq_ratio * 500000)

                dl_count = int(a.get('download_count') or 0)
                rating = float(a.get('ratings') or 0)
                tie_breaker = min(0.99, (rating * 0.05) + (min(dl_count, 100000) / 1000000.0))
                score += tie_breaker

                sub['sort_score'] = round(score, 4)
                valid.append(sub)
        except Exception:
            pass
            
        valid.sort(key=lambda x: x['sort_score'], reverse=True)
        return valid, False

    try:
        subs, search_term_display = [], ""
        is_tv = (season != "" and episode != "")

        if file_hash:
            search_term_display = f"Hash: {file_hash}"
            subs, is_limited = fetch_and_filter({"moviehash": file_hash, "moviehash_match": "only", "languages": lang}, check_strict=False, is_hash_search=True)
            if is_limited: return True, search_term_display, [], "API limiet bereikt"

        if not subs and is_tv:
            fid, imdb_id, is_limited = resolve_tvshow_feature(title, year)
            if is_limited: return True, f"Serie: '{title}'", [], "API limiet bereikt"

            if fid:
                search_term_display = f"Serie: '{title}' (ID: {fid}) | S{int(season):02d}E{int(episode):02d}"
                subs, is_limited = fetch_and_filter({
                    "parent_feature_id": fid,
                    "season_number": season,
                    "episode_number": episode,
                    "languages": lang
                }, check_strict=False)
                if is_limited: return True, search_term_display, [], "API limiet bereikt"

            if not subs and imdb_id:
                search_term_display = f"Serie: '{title}' (IMDb: tt{imdb_id}) | S{int(season):02d}E{int(episode):02d}"
                subs, is_limited = fetch_and_filter({
                    "parent_imdb_id": imdb_id,
                    "season_number": season,
                    "episode_number": episode,
                    "languages": lang
                }, check_strict=False)
                if is_limited: return True, search_term_display, [], "API limiet bereikt"

        if not subs:
            if is_tv:
                search_term_display = f"Serie: '{title}' | S{int(season):02d}E{int(episode):02d}"
                p3 = {"query": title, "languages": lang, "type": "episode", "season_number": season, "episode_number": episode}
            else:
                search_term_display = f"Titel: '{title}' | Jaar: '{year}'"
                p3 = {"query": title, "languages": lang}
                if year: p3["year"] = year
            subs, is_limited = fetch_and_filter(p3, check_strict=True)
            if is_limited: return True, search_term_display, [], "API limiet bereikt"
            
        if not subs and year and not is_tv:
            search_term_display = f"Titel: '{title} {year}'"
            p3b = {"query": f"{title} {year}", "languages": lang}
            subs, is_limited = fetch_and_filter(p3b, check_strict=True)
            if is_limited: return True, search_term_display, [], "API limiet bereikt"
            
        if not subs and year and not is_tv:
            search_term_display = f"Titel: '{title}' (Zonder Jaar)"
            p4 = {"query": title, "languages": lang}
            subs, is_limited = fetch_and_filter(p4, check_strict=True)
            if is_limited: return True, search_term_display, [], "API limiet bereikt"
            
        return False, search_term_display, subs, ""
    except Exception as e:
        return False, "", [], str(e)

def internal_download(file_id, video_path, lang, require_full_sync=False):
    if not API_KEY: return False, False, "", "Geen API key gevonden."
    payload = {"username": OS_USER, "password": OS_PASS}
    headers = {"Api-Key": API_KEY, "Content-Type": "application/json", "User-Agent": USER_AGENT, "Accept": "application/json"}
    try:
        login_r = requests.post(f"{API_BASE}/login", json=payload, headers=headers, timeout=10)
        if login_r.status_code != 200: return False, False, "", "Inloggen mislukt."
        
        token = login_r.json().get('token')
        dl_headers = {"Api-Key": API_KEY, "Authorization": f"Bearer {token}", "Content-Type": "application/json", "User-Agent": USER_AGENT, "Accept": "application/json"}
        dl_r = requests.post(f"{API_BASE}/download", headers=dl_headers, json={"file_id": int(file_id)}, timeout=10)
        
        if dl_r.status_code != 200:
            error_text = dl_r.text.lower()
            if dl_r.status_code in [406, 429] or 'limit' in error_text or 'remaining' in error_text or 'exceeded' in error_text:
                return False, True, "", "Dagelijkse downloadlimiet bereikt."
            return False, False, "", f"OpenSubtitles API Fout: {dl_r.status_code}"
            
        if dl_r.status_code == 200:
            link = dl_r.json().get('link')
            srt_data = requests.get(link, headers={"User-Agent": USER_AGENT}, timeout=15)
            if len(srt_data.content) < 50 or b'<html' in srt_data.content.lower():
                return False, False, "", "Corrupt bestand van OpenSubtitles."
            
            abs_video_path = os.path.join(MEDIA_DIR, video_path)
            srt_path = f"{os.path.splitext(abs_video_path)[0]}.{lang}.srt"

            raw_bytes = srt_data.content
            decoded_text = None
            for enc in ('utf-8-sig', 'utf-8', 'cp1252', 'iso-8859-1'):
                try:
                    decoded_text = raw_bytes.decode(enc)
                    break
                except UnicodeDecodeError:
                    continue
            if decoded_text is not None:
                with open(srt_path, 'w', encoding='utf-8', newline='\n') as f:
                    f.write(decoded_text)
            else:
                with open(srt_path, 'wb') as f:
                    f.write(raw_bytes)

            synced, offset, scale, last_err = run_ffsubsync_with_metrics(abs_video_path, srt_path, srt_path)
            if synced:
                end_ok, end_drift, end_msg = verify_full_sync(abs_video_path, srt_path, offset, scale)
                details = []
                if offset is not None: details.append(f"offset: {offset:+.2f}s")
                if scale is not None and abs(scale - 1.0) > 0.001: details.append(f"schaal: {scale:.4f}")
                details.append(end_msg)
                sync_info = f" ({', '.join(details)})"
                if end_ok:
                    msg = f"✅ Synchroon tot einde!{sync_info}"
                    return True, False, srt_path, msg
                msg = f"⚠️ Niet synchroon tot einde{sync_info}"
                if require_full_sync:
                    return False, False, srt_path, msg
                return True, False, srt_path, msg

            print(f"[SYNC FOUT] {os.path.basename(abs_video_path)}: {last_err}", flush=True)
            msg = f"⚠️ Sync fout: {last_err[:80]}"
            if require_full_sync:
                return False, False, srt_path, msg
            return True, False, srt_path, msg
    except Exception as e:
        return False, False, "", str(e)
        
    return False, False, "", "Onbekende fout tijdens downloaden."

def collect_media_files(paths):
    found_files = []
    for p in sorted(paths, key=natural_sort_key):
        full_path = os.path.abspath(os.path.join(MEDIA_DIR, p))
        if not full_path.startswith(os.path.abspath(MEDIA_DIR)):
            continue
        if os.path.isfile(full_path) and full_path.lower().endswith(('.mkv', '.mp4', '.avi')):
            fname = os.path.basename(full_path)
            if not fname.startswith('.') and 'sample' not in fname.lower():
                found_files.append({"name": fname, "path": os.path.relpath(full_path, MEDIA_DIR)})
        elif os.path.isdir(full_path):
            if os.path.basename(full_path).lower() == 'featurettes':
                continue
            for root, dirs, files in os.walk(full_path):
                dirs[:] = sorted([d for d in dirs if d.lower() != 'featurettes'], key=natural_sort_key)
                for file in sorted(files, key=natural_sort_key):
                    if file.lower().endswith(('.mkv', '.mp4', '.avi')):
                        if not file.startswith('.') and 'sample' not in file.lower():
                            fp = os.path.join(root, file)
                            found_files.append({"name": file, "path": os.path.relpath(fp, MEDIA_DIR)})
    found_files.sort(key=lambda item: get_file_sort_key(item['path']))
    return found_files

def background_sync_scanner(paths, lang):
    global is_batch_running, stop_batch_flag
    is_batch_running = True
    stop_batch_flag = False
    batch_logs.clear()
    log_msg("📡 Sync-scan gestart (zonder downloads)... Bestanden verzamelen...", "info")

    found_files = collect_media_files(paths)
    log_msg(f"📂 {len(found_files)} video's gevonden om te controleren.", "info")

    in_sync_count = 0
    out_of_sync_count = 0
    missing_srt_count = 0

    for item in found_files:
        if stop_batch_flag:
            log_msg("🛑 Sync-scan handmatig gestopt door gebruiker.", "warn")
            break

        fullpath = item['path']
        filename = item['name']
        abs_video = os.path.abspath(os.path.join(MEDIA_DIR, fullpath))
        _, _, s_num, e_num = get_best_search_terms(fullpath)
        se_label = f"[S{int(s_num):02d}E{int(e_num):02d}] " if (s_num != "" and e_num != "") else (f"[S{int(s_num):02d}] " if s_num != "" else "")

        srt_path = find_external_subtitle(abs_video, lang)
        if not srt_path:
            missing_srt_count += 1
            log_msg(f"⬜ Geen SRT: {se_label}{filename}", "warn")
            continue

        res = check_subtitle_sync(abs_video, srt_path)
        off_txt = f"{res['offset']:+.2f}s" if isinstance(res.get('offset'), (int, float)) else "n.v.t."
        scl_txt = f"{res['scale']:.4f}" if isinstance(res.get('scale'), (int, float)) else "n.v.t."
        drift_txt = f"{res['end_drift']:+.2f}s" if isinstance(res.get('end_drift'), (int, float)) else "n.v.t."

        if res.get("in_sync"):
            in_sync_count += 1
            log_msg(f"✅ Synchroon: {se_label}{filename} | offset {off_txt}, schaal {scl_txt}, eind-drift {drift_txt}", "success")
        else:
            out_of_sync_count += 1
            log_msg(f"⚠️ Niet synchroon: {se_label}{filename} | offset {off_txt}, schaal {scl_txt}, eind-drift {drift_txt} ({res.get('reason', '')})", "error")

    if not stop_batch_flag:
        log_msg(
            f"🏁 Sync-scan afgerond — ✅ {in_sync_count} synchroon | ⚠️ {out_of_sync_count} niet synchroon | ⬜ {missing_srt_count} geen SRT.",
            "success"
        )

    is_batch_running = False
    stop_batch_flag = False

def background_batch_processor(paths, lang):
    global is_batch_running, stop_batch_flag
    is_batch_running = True
    stop_batch_flag = False
    batch_logs.clear()
    log_msg("🚀 Achtergrond-Batch is gestart! Bestanden scannen en sorteren...", "info")
    
    found_files = collect_media_files(paths)

    log_msg(f"✅ Gevonden: {len(found_files)} video's (netjes gesorteerd op seizoen & aflevering).", "success")
    success_list = []
    failed_list = []
    skipped_list = []
    
    def check_milestone():
        total = len(success_list) + len(failed_list) + len(skipped_list)
        if total > 0 and total % 100 == 0:
            send_discord_alert(
                f"🔄 Batch Tussenstand: {total} bestanden verwerkt", 
                f"✅ Succesvol: {len(success_list)}\n⏭️ Overgeslagen: {len(skipped_list)}\n❌ Mislukt / Gestopt: {len(failed_list)}\n\nNog te gaan: {len(found_files) - total}", 
                3447003
            )
            
    for item in found_files:
        if stop_batch_flag:
            log_msg("🛑 Batch handmatig afgebroken door gebruiker!", "warn")
            break

        fullpath = item['path']
        filename = item['name']
        abs_path = os.path.abspath(os.path.join(MEDIA_DIR, fullpath))
        _, _, s_num, e_num = get_best_search_terms(fullpath)
        se_label = f"[S{int(s_num):02d}E{int(e_num):02d}] " if (s_num != "" and e_num != "") else (f"[S{int(s_num):02d}] " if s_num != "" else "")
        
        exists, reason, ext_srt = has_existing_subtitle(abs_path, lang)
        if exists:
            if ext_srt:
                check = check_subtitle_sync(abs_path, ext_srt)
                if check["in_sync"]:
                    log_msg(f"⏭️ Overslaan: {se_label}{filename} (Al synchroon tot einde: {check['reason']})", "info")
                    skipped_list.append(filename)
                    check_milestone()
                    continue
                log_msg(f"🔧 Bestaande SRT niet synchroon ({check['reason']}), opnieuw synchroniseren...", "warn")
                synced, offset, scale, err = run_ffsubsync_with_metrics(abs_path, ext_srt, ext_srt)
                if synced:
                    end_ok, end_drift, end_msg = verify_full_sync(abs_path, ext_srt, offset, scale)
                    if end_ok:
                        log_msg(f"✅ Hersteld tot einde: {se_label}{filename} ({end_msg})", "success")
                        success_list.append(filename)
                        check_milestone()
                        continue
                log_msg(f"⚠️ Sync-herstel onvoldoende, zoek betere kandidaat op OpenSubtitles...", "warn")
            else:
                log_msg(f"⏭️ Overslaan: {se_label}{filename} ({reason})", "info")
                skipped_list.append(filename)
                check_milestone()
                continue
            
        log_msg(f"🎬 Starten met: {se_label}{filename}", "info")
        
        is_rate_limited, search_term, subs, err = internal_search(fullpath, lang)
        
        if is_rate_limited:
            log_msg("⏳ API zoeklimiet bereikt. Batch gepauzeerd... (Druk op Stop om af te breken)", "warn")
            while True:
                if stop_batch_flag: break
                for _ in range(12): 
                    if stop_batch_flag: break
                    time.sleep(5)
                break
            if stop_batch_flag: break
            
            is_rate_limited, search_term, subs, err = internal_search(fullpath, lang)
            if is_rate_limited:
                log_msg(f"❌ Zoeken mislukt vanwege aanhoudende rate-limiet: {se_label}{filename}", "error")
                failed_list.append(f"{filename} (Rate limit)")
                check_milestone()
                continue

        if not subs:
            log_msg(f"❌ Niet gevonden: {se_label}{filename}", "error")
            failed_list.append(f"{filename} (Niet gevonden)")
            check_milestone()
            continue
            
        downloaded = False
        fallback_msg = ""
        
        while not downloaded:
            if stop_batch_flag: break

            rate_limited_dl = False
            for sub in subs[:5]:
                file_id = sub['attributes']['files'][0]['file_id']
                rel_name = sub['attributes'].get('release', 'Onbekende release')
                dl_success, dl_limit, path, msg = internal_download(file_id, fullpath, lang, require_full_sync=True)
                
                if dl_limit:
                    rate_limited_dl = True
                    break
                    
                if dl_success:
                    log_msg(f"📥 {se_label}{rel_name} → {msg}", "success")
                    success_list.append(filename)
                    check_milestone()
                    downloaded = True
                    break
                fallback_msg = msg
                log_msg(f"↩️ {se_label}{rel_name} afgekeurd ({msg}), probeer volgende kandidaat...", "warn")
            
            if rate_limited_dl:
                log_msg("⏳ Dagelijkse downloadlimiet bereikt. Batch gepauzeerd... (Druk op Stop om af te breken)", "warn")
                send_discord_alert("⏸️ Batch Gepauzeerd", "De dagelijkse limiet is bereikt. De app wacht nu op nieuwe downloads.", 16753920)
                
                while True:
                    if stop_batch_flag: break
                    
                    for _ in range(360): 
                        if stop_batch_flag: break
                        time.sleep(5)
                        
                    if stop_batch_flag: break
                        
                    success, is_vip, remaining = get_user_quota()
                    if success and remaining > 0:
                        log_msg(f"▶️ Limiet is gereset ({remaining} resterend)! Batch wordt hervat.", "success")
                        send_discord_alert("▶️ Batch Hervat", "Limieten gereset. Batch gaat verder!", 3066993)
                        break
                continue 
                
            if not downloaded and not rate_limited_dl:
                if fallback_msg:
                    log_msg(f"⚠️ Geen kandidaat haalde eind-sync ({fallback_msg}); laatste versie behouden voor {se_label}{filename}", "warn")
                    success_list.append(filename)
                else:
                    log_msg(f"❌ Download mislukt: {se_label}{filename}", "error")
                    failed_list.append(f"{filename} (Mislukt)")
                check_milestone()
                break
            
    if stop_batch_flag:
        log_msg("🛑 Batch definitief gestopt.", "warn")
    else:
        log_msg("🎉 Achtergrond-Batch is afgerond!", "success")
        
    send_discord_webhook(success_list, failed_list, skipped_list)
    is_batch_running = False
    stop_batch_flag = False

@app.route('/')
def index(): return render_template('index.html')

@app.route('/api/languages')
def get_languages():
    headers = {"User-Agent": USER_AGENT, "Accept": "application/json"}
    if API_KEY:
        headers["Api-Key"] = API_KEY
    try:
        r = requests.get(f"{API_BASE}/infos/languages", headers=headers, timeout=5)
        if r.status_code == 200:
            json_data = r.json()
            if isinstance(json_data.get("data"), list) and len(json_data["data"]) > 0:
                return jsonify(json_data)
    except Exception:
        pass
    return jsonify({"data": DEFAULT_LANGUAGES})

@app.route('/api/browse')
def browse():
    sub_path = request.args.get('path', '')
    target_path = os.path.abspath(os.path.join(MEDIA_DIR, sub_path))
    if not target_path.startswith(os.path.abspath(MEDIA_DIR)): return jsonify({"error": "Toegang geweigerd"}), 403
    dirs_list = []
    files_list = []
    if os.path.exists(target_path):
        for entry in sorted(os.listdir(target_path), key=natural_sort_key):
            if entry.lower() == 'featurettes': continue
                
            f = os.path.join(target_path, entry)
            rel_f = os.path.relpath(f, MEDIA_DIR)
            if os.path.isdir(f):
                dirs_list.append({"name": entry, "is_dir": True, "path": rel_f})
            elif entry.lower().endswith(('.mkv', '.mp4', '.avi')):
                if not entry.startswith('.') and 'sample' not in entry.lower():
                    files_list.append({"name": entry, "is_dir": False, "path": rel_f})
        files_list.sort(key=lambda item: get_file_sort_key(item['path']))
    return jsonify({"current_path": sub_path, "items": dirs_list + files_list})

@app.route('/api/check_sync', methods=['POST'])
def check_sync():
    data = request.json or {}
    video_path = data.get('video_path', '')
    lang = data.get('language', 'nl')
    abs_video = os.path.abspath(os.path.join(MEDIA_DIR, video_path))
    if not abs_video.startswith(os.path.abspath(MEDIA_DIR)):
        return jsonify({"error": "Toegang geweigerd"}), 403
    srt_path = find_external_subtitle(abs_video, lang)
    if not srt_path:
        return jsonify({"found": False, "in_sync": False, "reason": "Geen externe SRT gevonden"}), 404
    result = check_subtitle_sync(abs_video, srt_path)
    result["found"] = True
    result["srt_path"] = srt_path
    return jsonify(result)

@app.route('/api/resync', methods=['POST'])
def resync():
    data = request.json or {}
    video_path = data.get('video_path', '')
    lang = data.get('language', 'nl')
    abs_video = os.path.abspath(os.path.join(MEDIA_DIR, video_path))
    if not abs_video.startswith(os.path.abspath(MEDIA_DIR)):
        return jsonify({"error": "Toegang geweigerd"}), 403

    srt_path = find_external_subtitle(abs_video, lang)
    if not srt_path:
        return jsonify({"found": False, "in_sync": False, "error": "Geen externe SRT gevonden"}), 404

    ok, offset, scale, err = run_ffsubsync_with_metrics(abs_video, srt_path, srt_path)
    if not ok:
        return jsonify({"found": True, "success": False, "error": err or "Sync mislukt"}), 500

    stale_keys = [k for k in sync_check_cache if k[0] == srt_path]
    for k in stale_keys:
        sync_check_cache.pop(k, None)

    result = check_subtitle_sync(abs_video, srt_path)
    result["found"] = True
    result["success"] = True
    result["srt_path"] = srt_path
    if result.get("offset") is None:
        result["offset"] = offset
    if result.get("scale") is None:
        result["scale"] = scale
    return jsonify(result)

@app.route('/api/batch_scan_sync', methods=['POST'])
def batch_scan_sync():
    global stop_batch_flag
    data = request.json or {}
    paths = data.get('paths', [])
    lang = data.get('language', 'nl')
    if not paths:
        return jsonify({"success": False, "error": "Geen mappen of bestanden geselecteerd."}), 400
    if is_batch_running:
        return jsonify({"success": False, "error": "Er draait al een batch of scan!"}), 409

    stop_batch_flag = False
    thread = threading.Thread(target=background_sync_scanner, args=(paths, lang))
    thread.daemon = True
    thread.start()
    return jsonify({"success": True})

@app.route('/api/search', methods=['POST'])
def search():
    data = request.json
    fullpath = data.get('fullpath', data.get('filename'))
    lang = data.get('language', 'nl')
    is_limit, search_term, subs, err = internal_search(fullpath, lang)
    if is_limit: return jsonify({"success": False, "rate_limited": True, "error": "API limiet bereikt!"})
    if err: return jsonify({"success": False, "search_term": search_term, "error": err})
    return jsonify({"success": True, "search_term": search_term, "data": subs})

@app.route('/api/download', methods=['POST'])
def download():
    data = request.json
    success, is_limit, path, msg = internal_download(data.get('file_id'), data.get('video_path'), data.get('language', 'nl'))
    if is_limit: return jsonify({"rate_limited": True, "error": "Download limiet bereikt."}), 429
    if not success: return jsonify({"error": msg}), 500
    return jsonify({"success": True, "path": path, "message": msg})

@app.route('/api/batch_logs', methods=['GET'])
def get_batch_logs():
    return jsonify({"running": is_batch_running, "logs": batch_logs})

@app.route('/api/batch_start', methods=['POST'])
def batch_start():
    global stop_batch_flag
    data = request.json
    paths = data.get('paths', [])
    lang = data.get('language', 'nl')
    if is_batch_running: return jsonify({"success": False, "error": "Er draait al een batch!"})
    stop_batch_flag = False
    thread = threading.Thread(target=background_batch_processor, args=(paths, lang))
    thread.daemon = True
    thread.start()
    return jsonify({"success": True})

@app.route('/api/batch_stop', methods=['POST'])
def batch_stop():
    global stop_batch_flag
    if is_batch_running:
        stop_batch_flag = True
    return jsonify({"success": True})

@app.route('/api/clear_logs', methods=['POST'])
def clear_logs():
    if not is_batch_running:
        batch_logs.clear()
    return jsonify({"success": True})

@app.route('/api/status', methods=['GET'])
def status():
    if not API_KEY:
        return jsonify({"account_type": "⚠ Geen API key ingesteld", "remaining_downloads": 0, "logged_in": False})
    
    success, is_vip, remaining = get_user_quota()
    if success:
        account_type = "⭐ VIP Account" if is_vip else "🆓 Gratis Account"
        return jsonify({"account_type": account_type, "remaining_downloads": remaining, "logged_in": True})
        
    return jsonify({"account_type": "⚠️ Fout bij inloggen", "remaining_downloads": 0, "logged_in": False})

if __name__ == '__main__':
    app.run(host='0.0.0.0', port=5000)