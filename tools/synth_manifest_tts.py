#!/usr/bin/env python3
"""
synth_manifest_tts.py - Synthesizes speech audio from manifest.json.

Primary engine (`--engine gemini_cdp`, default):
  Drives the single configured Donut profile (--profile or VS_ACCOUNT) via native CDP
  (`studio/aistudio_tts_driver.js`) at:
    https://aistudio.google.com/generate-speech?model=gemini-3.8-flash-tts
  through the signed-in web session without selecting an API key. This does
  not imply Gemini API quota coverage. Passes inline vocal tags and turn-level
  style prompts to the web model; subtitle text strips the vocal tags.

Explicit alternative engines (no implicit fallback):
  - `gemini_api`: Direct REST call to `gemini-3.8-flash-tts:generateContent`
    only with --engine gemini_api or --fallback-engine gemini_api and
    GEMINI_TTS_API_KEY (paid; GOOGLE_API_KEY is deliberately NOT read).
  - `orin`: Orin IndexTTS2 (`$ORIN_API_URL`, default `http://localhost:7861/v1/audio/speech`).

Generates `out/tts_en/clipNN_raw.wav`, builds `out/voiceover.vtt` (with inline
`<...>` vocal tags stripped), concatenates `voiceover.mp3`, executes
`studio timing`, and builds timeline-aligned `out/narration_master_en.wav`.
"""

import atexit
import base64
import os
import re
import sys
import json
import time
import signal
import struct
import argparse
import subprocess
import urllib.request

REPO_ROOT = os.path.abspath(os.path.join(os.path.dirname(os.path.abspath(__file__)), '..'))
if REPO_ROOT not in sys.path:
    sys.path.insert(0, REPO_ROOT)

ORIN_API_URL = os.environ.get('ORIN_API_URL', 'http://localhost:7861/v1/audio/speech')
AISTUDIO_DRIVER_JS = os.path.join(REPO_ROOT, 'studio', 'aistudio_tts_driver.js')


LEGACY_TO_GEMINI_VOICE = {
    'matrix_female': 'Lumi',
    'natural_american_male': 'Sadaltager',
    'Fenrir': 'Bodi',
}

TTS_LOCK_PATH = os.path.join(REPO_ROOT, 'registry', 'tts_generation.lock')
TTS_LOCK_POLL_SEC = 15


def strip_tts_tags(text: str) -> str:
    """Strip inline Gemini 3.8 TTS vocal tags (<short pause>, <breath>, etc.) and |backchannel| markers."""
    t = re.sub(r'<[a-zA-Z][^>]*>', ' ', str(text or ''))
    t = re.sub(r'\|[^|]+\|', ' ', t)
    return re.sub(r'\s+', ' ', t).strip()


def pcm16_to_wav_bytes(pcm_bytes: bytes, sample_rate: int = 24000, channels: int = 1, bits: int = 16) -> bytes:
    byte_rate = sample_rate * channels * (bits // 8)
    block_align = channels * (bits // 8)
    data_size = len(pcm_bytes)
    header = struct.pack(
        '<4sI4s4sIHHIIHH4sI',
        b'RIFF',
        36 + data_size,
        b'WAVE',
        b'fmt ',
        16,
        1,
        channels,
        sample_rate,
        byte_rate,
        block_align,
        bits,
        b'data',
        data_size,
    )
    return header + pcm_bytes


def read_tts_lock():
    try:
        with open(TTS_LOCK_PATH, 'r', encoding='utf-8') as f:
            value = json.load(f)
            return value if isinstance(value, dict) else None
    except Exception:
        return None


def pid_alive(pid):
    if not isinstance(pid, int) or pid <= 0:
        return False
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True


def release_tts_lock():
    held = read_tts_lock()
    if held and held.get('pid') == os.getpid():
        try:
            os.unlink(TTS_LOCK_PATH)
        except OSError:
            pass


class TtsLock:
    """Lazy, single-holder lock around TTS synthesis."""

    def __init__(self, project, wait=True):
        self.project = project
        self.wait = wait
        self.held = False

    def acquire(self):
        if self.held:
            return
        os.makedirs(os.path.dirname(TTS_LOCK_PATH), exist_ok=True)
        waited = 0
        while True:
            try:
                fd = os.open(TTS_LOCK_PATH, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o644)
                with os.fdopen(fd, 'w', encoding='utf-8') as f:
                    json.dump({'pid': os.getpid(), 'project': self.project,
                               'started_at': time.strftime('%Y-%m-%dT%H:%M:%S%z')}, f)
                self.held = True
                atexit.register(release_tts_lock)
                for sig in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
                    signal.signal(sig, _signal_release)
                if waited:
                    print(f"[+] TTS lock acquired after waiting {waited}s", flush=True)
                return
            except FileExistsError:
                pass
            holder = read_tts_lock()
            if holder and isinstance(holder.get('pid'), int) and holder['pid'] > 0 and not pid_alive(holder['pid']):
                print('[!] TTS lock owner is no longer live; inspect registry/tts_generation.lock before retrying. Automatic reclaim is disabled.', file=sys.stderr)
                sys.exit(75)
            label = f"{holder.get('project')} (pid {holder.get('pid')})" if isinstance(holder, dict) else 'unverified owner'
            if not self.wait:
                print(f"[!] TTS lock is busy: {label}", file=sys.stderr)
                sys.exit(75)
            if waited % 60 == 0:
                print(f"[*] TTS lock is busy: {label}; waiting without replacing it...", flush=True)
            time.sleep(TTS_LOCK_POLL_SEC)
            waited += TTS_LOCK_POLL_SEC

    def release(self):
        if self.held:
            release_tts_lock()
            self.held = False


def _signal_release(signum, frame):
    release_tts_lock()
    sys.exit(130)


def fmt_time(sec):
    h = int(sec // 3600)
    m = int((sec % 3600) // 60)
    s = sec % 60
    return f"{h:02d}:{m:02d}:{s:06.3f}"


def resolve_channel_tts_defaults(manifest: dict, cli_voice: str, cli_style: str):
    """Resolve Gemini 3.8 TTS voice, style, and preferred AI Pro Donut profile from manifest & channel config."""
    audio_cfg = manifest.get('audio') or {}
    pub_cfg = manifest.get('publish') or {}
    profile_key = (
        pub_cfg.get('profile')
        or pub_cfg.get('generation_profile')
        or manifest.get('channel')
        or ''
    ).strip()

    chan_cfg = {}
    if profile_key:
        try:
            from studio.channel_config import get_channel_config
            chan_cfg = get_channel_config(profile_key) or {}
        except Exception:
            pass

    raw_voice = (
        cli_voice
        or audio_cfg.get('tts_voice')
        or chan_cfg.get('gemini_tts_voice')
        or chan_cfg.get('voice_profile')
        or 'Lumi'
    )
    raw_voice = str(raw_voice).strip()
    gemini_voice = LEGACY_TO_GEMINI_VOICE.get(raw_voice, raw_voice)

    style = (
        cli_style
        or audio_cfg.get('tts_style')
        or chan_cfg.get('gemini_tts_style')
        or 'Warm, conversational, and grounded video essay narrator'
    )

    preferred_donut = (
        chan_cfg.get('donut_tts_profile')
        or chan_cfg.get('donut_generation_profile')
        or profile_key
    )
    return gemini_voice, str(style).strip(), preferred_donut


def discover_ai_pro_cdp_ports(preferred_account: str = '', explicit_port: int = 0) -> list[int]:
    """Return live permitted TTS ports; an explicit profile is a hard restriction.

    If missing, automatically launches the target profile via donut-profile-manager
    in the background.
    """
    from studio.cdp_discovery import discover_endpoints, launch_profile_via_manager, probe_endpoint
    from studio.single_account import account_email, canonical_account, get_usable_tts_accounts, port_allows_service

    preferred_account = canonical_account(preferred_account) if preferred_account else ''
    if explicit_port:
        if explicit_port <= 0 or explicit_port > 65535:
            raise ValueError('CDP port must be between 1 and 65535')
        if port_allows_service(explicit_port, 'tts', preferred_account):
            return [explicit_port]
        raise ValueError('Explicit CDP port does not match the permitted TTS profile')

    ordered_accounts = get_usable_tts_accounts(preferred_account)
    eps = discover_endpoints()
    live_ports: list[int] = []
    for acc in ordered_accounts:
        for ep in eps:
            if ep.reachable and account_email(acc) in [em.lower() for em in ep.emails] and ep.port not in live_ports:
                live_ports.append(ep.port)

    # Auto-launch target profile if none is currently active
    if not live_ports and ordered_accounts:
        target = preferred_account or ordered_accounts[0]
        print(f"[*] Auto-launching Donut profile {target} for TTS via donut-profile-manager...", flush=True)
        port = launch_profile_via_manager(target)
        if port:
            import time
            for _ in range(10):
                ep = probe_endpoint(port)
                if ep.reachable:
                    live_ports.append(port)
                    break
                time.sleep(0.5)

    return live_ports


VOICE_MAP = {
    'matrix_female': 'Lumi',
    'natural_american_male': 'Sadaltager',
    'Fenrir': 'Bodi',
}


def cache_matches(raw_wav: str, meta_file: str, text: str, voice: str, style: str, engine: str) -> bool:
    """Both cache layers use text, actual voice, style, engine and valid audio."""
    if not os.path.isfile(raw_wav) or not os.path.isfile(meta_file):
        return False
    expected_engine = 'gemini-3.8-flash-tts-cdp' if engine == 'gemini_cdp' else engine
    canonical_voice = VOICE_MAP.get(voice, voice)
    try:
        with open(meta_file, 'r', encoding='utf-8') as f:
            meta = json.load(f)
        cached_voice = meta.get('voice')
        cached_actual = meta.get('actual_voice')
        if (meta.get('text') != text
                or (cached_voice not in (voice, canonical_voice) and cached_actual not in (voice, canonical_voice))
                or meta.get('style') != style.strip()
                or meta.get('engine') != expected_engine):
            return False
        duration = float(subprocess.check_output([
            'ffprobe', '-v', 'error', '-show_entries', 'format=duration',
            '-of', 'default=noprint_wrappers=1:nokey=1', raw_wav,
        ], stderr=subprocess.DEVNULL).decode().strip())
        return duration > 0.15
    except (OSError, ValueError, TypeError, subprocess.SubprocessError):
        return False


LEGACY_TO_GEMINI_VOICE = {
    'matrix_female': 'Lumi',
    'natural_american_male': 'Sadaltager',
}
GEMINI_TO_LEGACY_VOICE = {
    'Lumi': 'matrix_female',
    'Sadaltager': 'natural_american_male',
    'Bodi': 'natural_american_male',
    'Koda': 'natural_american_male',
    'Sola': 'matrix_female',
    'Nika': 'matrix_female',
}


def resolve_orin_voice(cli_voice: str) -> str:
    """Resolve an Orin voice profile, accepting either legacy names or Gemini voice aliases."""
    voice = str(cli_voice or '').strip()
    if not voice:
        return 'matrix_female'
    if voice in LEGACY_TO_GEMINI_VOICE:
        return voice
    if voice in GEMINI_TO_LEGACY_VOICE:
        return GEMINI_TO_LEGACY_VOICE[voice]
    return 'natural_american_male'


def clip_cache_request(clip: dict, voice: str, style: str, engine: str, cli_voice: str = ''):
    if engine == 'orin':
        return resolve_orin_voice(cli_voice or voice), ''
    return voice, str(clip.get('tts_style') or style or '').strip()


def synth_via_gemini_cdp(manifest_path: str, voice: str, style: str, preferred_account: str,
                         explicit_port: int, timeout_sec: int, force: bool) -> bool:
    """Run the background AI Studio driver on permitted live TTS profiles."""
    ports = discover_ai_pro_cdp_ports(preferred_account=preferred_account, explicit_port=explicit_port)
    if not ports:
        print("[!] No reachable AI Pro Donut CDP ports found for Gemini 3.8 Flash TTS.", flush=True)
        return False

    for idx, port in enumerate(ports):
        cmd = [
            'node', AISTUDIO_DRIVER_JS,
            '--plan', manifest_path,
            '--port', str(port),
            '--voice', voice,
            '--style', style,
            '--timeout', str(timeout_sec),
        ]
        if force and idx == 0:
            cmd.append('--force')

        print(f"[+] Driving Gemini 3.8 Flash TTS via AI Studio on Donut CDP port {port} (voice={voice})...", flush=True)
        res = subprocess.run(cmd)
        if res.returncode == 0:
            return True
        print(f"[!] AI Studio CDP synthesis on port {port} exited with code {res.returncode}; trying next profile if available...", flush=True)

    return False


def synth_clip_via_gemini_api(text: str, voice: str, style: str, api_key: str, timeout_sec: int) -> bytes:
    """Direct Gemini 3.8 Flash TTS REST API call (used when GEMINI_TTS_API_KEY is supplied)."""
    url = f"https://generativelanguage.googleapis.com/v1beta/models/gemini-3.8-flash-tts:generateContent?key={api_key}"
    part = {"text": text}
    if style:
        part["speech_metadata"] = {"style": style}
    payload = {
        "contents": [{"parts": [part]}],
        "generationConfig": {
            "responseModalities": ["AUDIO"],
            "speechConfig": {
                "voiceConfig": {
                    "prebuiltVoiceConfig": {
                        "voiceName": voice
                    }
                }
            }
        }
    }
    req = urllib.request.Request(
        url,
        data=json.dumps(payload).encode('utf-8'),
        headers={'Content-Type': 'application/json'},
    )
    with urllib.request.urlopen(req, timeout=timeout_sec) as resp:
        body = json.loads(resp.read().decode('utf-8'))
    inline = body['candidates'][0]['content']['parts'][0]['inlineData']
    raw_bytes = base64.b64decode(inline['data'])
    mime = inline.get('mimeType', '')
    if 'wav' in mime.lower() or raw_bytes[:4] == b'RIFF':
        return raw_bytes
    return pcm16_to_wav_bytes(raw_bytes, sample_rate=24000, channels=1, bits=16)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--project', required=True, help='Path to project directory')
    parser.add_argument('--engine', choices=['gemini_cdp', 'gemini_api', 'orin'], default='gemini_cdp',
                        help='TTS synthesis engine (default: gemini_cdp via AI Studio on permitted live Donut profiles)')
    parser.add_argument('--profile', default='', help='Explicit TTS resource profile; no account rotation')
    parser.add_argument('--fallback-engine', choices=['none', 'gemini_api', 'orin'], default='none',
                        help='Explicit alternative after browser failure (default: none; API billing is separate)')
    parser.add_argument('--voice', default='', help='TTS voice (e.g. Lumi, Sadaltager, Bodi, Koda)')
    parser.add_argument('--style', default='', help='Turn-level style prompt for Gemini 3.8 Flash TTS')
    parser.add_argument('--port', type=int, default=0, help='Optional explicit Donut CDP port for gemini_cdp')
    parser.add_argument('--force', action='store_true', help='Force regenerate existing clips')
    parser.add_argument('--head', type=float, default=0.4,
                        help='Silent lead-in before speech inside each shot, in seconds. Must match the '
                             '--head passed to studio timing (default 0.4).')
    parser.add_argument('--timeout', type=int, default=180,
                        help='Per-request timeout in seconds.')
    parser.add_argument('--no-wait', action='store_true',
                        help='Exit 75 immediately instead of queueing when another project holds the TTS lock.')
    parser.add_argument('--allow-locked', action='store_true',
                        help='Re-voice a project the ledger lists as PUBLISHED/SCHEDULED. Only on an explicit '
                             'Operator request: its shipped master is frozen (studio/ledger.py LOCKED_STATUSES).')
    args = parser.parse_args()
    if args.engine == 'orin':
        try:
            resolve_orin_voice(args.voice)
        except ValueError as error:
            parser.error(str(error))

    project_dir = os.path.abspath(args.project)
    manifest_path = os.path.join(project_dir, 'manifest.json')
    if not os.path.exists(manifest_path):
        print(f"Error: manifest.json not found in {project_dir}")
        sys.exit(1)

    with open(manifest_path, 'r', encoding='utf-8') as f:
        manifest = json.load(f)

    # A shipped episode's narration is frozen: re-voicing it rewrites out/tts_en, voiceover.mp3,
    # the manifest timing and narration_master_en.wav behind the published master. Refuse before
    # touching anything; a re-voice belongs in a new project or an experiments/ copy.
    from studio import ledger as _ledger
    slug = os.path.basename(project_dir.rstrip(os.sep))
    locked = [r for r in _ledger.load_ledger()
              if r.get('project_slug') == slug and str(r.get('status', '')).upper() in _ledger.LOCKED_STATUSES]
    if locked and not args.allow_locked:
        row = locked[0]
        print(f"[!] {slug} is {row.get('status')} in registry/published_ledger.json "
              f"(video {row.get('youtube_video_id') or row.get('video_id') or '?'}); its narration is frozen.")
        print("    Copy manifest.json into experiments/<name>/ (or start a new project) and synthesize there; "
              "pass --allow-locked only when the Operator asked to re-voice this episode.")
        sys.exit(2)

    out_dir = os.path.join(project_dir, 'out')
    tts_dir = os.path.join(out_dir, 'tts_en')
    os.makedirs(tts_dir, exist_ok=True)

    clips = manifest.get('clips', [])
    gemini_voice, gemini_style, preferred_donut = resolve_channel_tts_defaults(manifest, args.voice, args.style)
    preferred_donut = args.profile or preferred_donut
    print(f"[+] Synthesizing TTS for {len(clips)} clips in {project_dir} (engine={args.engine}, voice={gemini_voice})")

    tts_lock = TtsLock(os.path.relpath(project_dir, REPO_ROOT), wait=not args.no_wait)

    # Check if any clips actually need synthesis
    need_any = False
    for c in clips:
        cid = c['id']
        text = (c.get('spoken_en') or c.get('vo_en') or '').strip()
        raw_wav = os.path.join(tts_dir, f"clip{cid:02d}_raw.wav")
        meta_file = os.path.join(tts_dir, f"clip{cid:02d}_meta.json")
        cache_voice, cache_style = clip_cache_request(c, gemini_voice, gemini_style, args.engine, args.voice)
        need_synth = args.force or not cache_matches(
            raw_wav, meta_file, text, cache_voice, cache_style, args.engine
        )
        if need_synth:
            need_any = True
            break

    if need_any:
        tts_lock.acquire()
        engine_used = args.engine

        if engine_used == 'gemini_cdp':
            ok = synth_via_gemini_cdp(
                manifest_path=manifest_path,
                voice=gemini_voice,
                style=gemini_style,
                preferred_account=preferred_donut,
                explicit_port=args.port,
                timeout_sec=args.timeout,
                force=args.force,
            )
            if not ok:
                if args.fallback_engine == 'none':
                    print('Error: Browser TTS failed. No fallback was authorized; key presence does not enable one.')
                    sys.exit(1)
                engine_used = args.fallback_engine
                print(f'[*] Using explicitly selected fallback engine: {engine_used}', flush=True)

        if engine_used in ('gemini_api', 'orin'):
            opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
            api_key = os.environ.get('GEMINI_TTS_API_KEY') or ''
            if engine_used == 'gemini_api' and not api_key:
                print("Error: --engine gemini_api needs GEMINI_TTS_API_KEY (GOOGLE_API_KEY is intentionally not used).")
                sys.exit(1)
            orin_token = os.environ.get('ORIN_TOKEN') or ''
            if engine_used == 'orin' and not orin_token:
                print('Error: --engine orin or --fallback-engine orin needs ORIN_TOKEN.')
                sys.exit(1)
            try:
                orin_voice = resolve_orin_voice(args.voice or gemini_voice) if engine_used == 'orin' else ''
            except ValueError as error:
                parser.error(str(error))

            for c in clips:
                cid = c['id']
                text = (c.get('spoken_en') or c.get('vo_en') or '').strip()
                raw_wav = os.path.join(tts_dir, f"clip{cid:02d}_raw.wav")
                meta_file = os.path.join(tts_dir, f"clip{cid:02d}_meta.json")

                cache_voice, clip_style = clip_cache_request(c, gemini_voice, gemini_style, engine_used, args.voice)
                need_synth = args.force or not cache_matches(
                    raw_wav, meta_file, text, cache_voice, clip_style, engine_used
                )

                if not need_synth:
                    print(f"  [Clip {cid:02d}] Up-to-date cache: {raw_wav}")
                    continue

                max_retries = 3
                success = False
                for attempt in range(max_retries):
                    try:
                        if engine_used == 'gemini_api':
                            print(f"  [Clip {cid:02d}] Synthesizing via Gemini API ({gemini_voice}): '{text[:60]}...'", flush=True)
                            audio_data = synth_clip_via_gemini_api(text, gemini_voice, clip_style, api_key, args.timeout)
                        else:
                            clean_orin_text = strip_tts_tags(text)
                            print(f"  [Clip {cid:02d}] Synthesizing via Orin ({orin_voice}): '{clean_orin_text[:60]}...'", flush=True)
                            payload = {
                                'model': 'indextts2',
                                'input': clean_orin_text,
                                'voice': orin_voice,
                                'speed': 1.0,
                            }
                            req = urllib.request.Request(
                                ORIN_API_URL,
                                data=json.dumps(payload).encode('utf-8'),
                                headers={
                                    'Authorization': f'Bearer {orin_token}',
                                    'Content-Type': 'application/json',
                                },
                            )
                            with opener.open(req, timeout=args.timeout) as resp:
                                audio_data = resp.read()
                        with open(raw_wav, 'wb') as f_out:
                            f_out.write(audio_data)
                        success = True
                        break
                    except Exception as e:
                        print(f"    [!] Attempt {attempt+1} failed: {e}", flush=True)
                        time.sleep(4.0)

                if not success:
                    print(f"Error: Failed to synthesize clip {cid} after {max_retries} attempts.")
                    sys.exit(1)

                dur_str = subprocess.check_output([
                    'ffprobe', '-v', 'error',
                    '-show_entries', 'format=duration',
                    '-of', 'default=noprint_wrappers=1:nokey=1',
                    raw_wav,
                ]).decode().strip()
                dur = float(dur_str)

                with open(meta_file, 'w', encoding='utf-8') as mf:
                    json.dump({
                        'id': cid,
                        'text': text,
                        'duration': dur,
                        'voice': cache_voice,
                        'actual_voice': cache_voice,
                        'style': clip_style,
                        'engine': engine_used,
                    }, mf, indent=2)
                time.sleep(0.5)
    else:
        for c in clips:
            cid = c['id']
            raw_wav = os.path.join(tts_dir, f"clip{cid:02d}_raw.wav")
            print(f"  [Clip {cid:02d}] Up-to-date cache: {raw_wav}")

    tts_lock.release()

    # Build voiceover.vtt (strip inline <...> vocal tags so subtitles stay clean!)
    vtt_lines = ['WEBVTT\n']
    cum = 0.0
    for i, c in enumerate(clips, 1):
        cid = c['id']
        raw_wav = os.path.join(tts_dir, f"clip{cid:02d}_raw.wav")
        dur_str = subprocess.check_output([
            'ffprobe', '-v', 'error',
            '-show_entries', 'format=duration',
            '-of', 'default=noprint_wrappers=1:nokey=1',
            raw_wav,
        ]).decode().strip()
        dur = float(dur_str)
        start = cum
        end = cum + dur
        vo_text = strip_tts_tags(c.get('spoken_en') or c.get('vo_en') or '')
        vtt_lines.append(f"{i}\n{fmt_time(start)} --> {fmt_time(end)}\n{vo_text}\n")
        cum = end

    vtt_path = os.path.join(out_dir, 'voiceover.vtt')
    with open(vtt_path, 'w', encoding='utf-8') as f:
        f.write('\n'.join(vtt_lines))
    print(f"[+] Created {vtt_path} (Total speech: {cum:.2f}s)")

    # Build concatenated voiceover.mp3 for project root
    concat_list_path = os.path.join(tts_dir, 'concat_list.txt')
    with open(concat_list_path, 'w', encoding='utf-8') as f:
        for c in clips:
            raw_wav = os.path.join(tts_dir, f"clip{c['id']:02d}_raw.wav")
            f.write(f"file '{raw_wav}'\n")
    vo_mp3_path = os.path.join(project_dir, 'voiceover.mp3')
    subprocess.check_call([
        'ffmpeg', '-y', '-f', 'concat', '-safe', '0', '-i', concat_list_path,
        '-c:a', 'libmp3lame', '-q:a', '2', vo_mp3_path,
    ], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    print(f"[+] Concatenated voiceover: {vo_mp3_path}")

    # Run studio timing
    is_image = manifest.get('asset_type') == 'image' or any(c.get('asset_type') == 'image' for c in clips)
    if is_image:
        cmd = [sys.executable, '-m', 'studio', 'timing', project_dir, '--cues', vtt_path]
    else:
        cmd = [
            sys.executable, '-m', 'studio', 'timing', project_dir,
            '--cues', vtt_path,
            '--snap', '4,6,8,10',
            '--head', str(args.head),
            '--tail', '0.85',
        ]
    print(f"[+] Executing timing: {' '.join(cmd)}")
    subprocess.check_call(cmd)

    effective_head = 0.0 if is_image else args.head
    build_narration_master(project_dir, manifest_path, tts_dir, out_dir, effective_head)


def build_narration_master(project_dir, manifest_path, tts_dir, out_dir, head):
    """Lay each shot's dry voice onto the shot timeline and concatenate."""
    with open(manifest_path, 'r', encoding='utf-8') as f:
        manifest = json.load(f)
    clips = manifest.get('clips', [])

    padded = []
    for c in clips:
        cid = c['id']
        target = float(c['duration_sec'])
        raw_wav = os.path.join(tts_dir, f"clip{cid:02d}_raw.wav")
        pad_wav = os.path.join(tts_dir, f"clip{cid:02d}_padded.wav")
        speech = float(subprocess.check_output([
            'ffprobe', '-v', 'error', '-show_entries', 'format=duration',
            '-of', 'default=noprint_wrappers=1:nokey=1', raw_wav,
        ]).decode().strip())
        if speech + head > target + 1e-3:
            print(f"Error: clip {cid} speech {speech:.2f}s + head {head:.2f}s exceeds its "
                  f"{target:.1f}s shot. Re-run studio timing or shorten the line; this tool "
                  f"will not time-stretch the voice to hide it.")
            sys.exit(1)
        delay_ms = int(round(head * 1000))
        subprocess.check_call([
            'ffmpeg', '-y', '-i', raw_wav,
            '-af', f'adelay={delay_ms}|{delay_ms},apad=whole_dur={target},atrim=0:{target}',
            '-ar', '48000', '-ac', '2', pad_wav,
        ], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        padded.append(pad_wav)

    list_path = os.path.join(tts_dir, 'narration_concat.txt')
    with open(list_path, 'w', encoding='utf-8') as f:
        for pw in padded:
            f.write(f"file '{os.path.abspath(pw)}'\n")
    master = os.path.join(out_dir, 'narration_master_en.wav')
    subprocess.check_call([
        'ffmpeg', '-y', '-f', 'concat', '-safe', '0', '-i', list_path,
        '-ar', '48000', '-ac', '2', master,
    ], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

    got = float(subprocess.check_output([
        'ffprobe', '-v', 'error', '-show_entries', 'format=duration',
        '-of', 'default=noprint_wrappers=1:nokey=1', master,
    ]).decode().strip())
    want = sum(float(c['duration_sec']) for c in clips)
    print(f"[+] Narration master: {master} ({got:.3f}s; timeline {want:.3f}s, drift {got - want:+.3f}s)")
    if abs(got - want) > 0.05:
        print("Error: narration master does not match the shot timeline.")
        sys.exit(1)

    if head > 0:
        vo_mp3_path = os.path.join(project_dir, 'voiceover.mp3')
        subprocess.check_call([
            'ffmpeg', '-y', '-i', master,
            '-c:a', 'libmp3lame', '-q:a', '2', vo_mp3_path,
        ], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        print(f"[+] Synced timeline-aligned voiceover.mp3 ({got:.3f}s) from narration_master_en.wav")


if __name__ == '__main__':
    main()
