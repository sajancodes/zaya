"""Expiring owner-authorized activity for contextual WhatsApp replies.

No chat history, profile, command arguments, files or credentials are exported.
State is in memory and vanishes when Zaya exits.
"""
import re
import threading
import time
from core.audit import redact
from core.execution_policy import (
    TRUST_AUTHENTICATED_REMOTE_OWNER,
    TRUST_LOCAL_OWNER,
    TRUST_SYSTEM_EVENT,
    TRUST_UNKNOWN,
    get_trust,
    require_owner,
)


_RUNTIME_MEDIA_TRUST = {
    TRUST_LOCAL_OWNER,
    TRUST_AUTHENTICATED_REMOTE_OWNER,
    TRUST_SYSTEM_EVENT,
    TRUST_UNKNOWN,
}


def _require_runtime_media_update():
    """Allow local runtime media callbacks without widening privileged tool access.

    Qt playback signals can fire after the owner tool-call context has ended, so
    production sees them as ``unknown``.  Media activity is only contextual,
    in-memory bookkeeping; external/web/document/tool-output trust levels remain
    unable to mutate it.
    """
    if get_trust() not in _RUNTIME_MEDIA_TRUST:
        require_owner()


_PRIVATE_TITLE_MARKERS = (
    'whatsapp', 'instagram', 'telegram', 'messenger', 'signal', 'discord',
    'gmail', 'outlook', 'mail', 'inbox', 'incognito', 'inprivate', 'private',
    'password', 'bitwarden', '1password', 'keepass', 'bank', 'paypal', 'esewa', 'khalti',
)

_MUSIC_PROCESSES = {
    'spotify.exe': 'Spotify',
    'applemusic.exe': 'Apple Music',
    'foobar2000.exe': 'foobar2000',
    'aimp.exe': 'AIMP',
    'musicbee.exe': 'MusicBee',
}

_VIDEO_PROCESSES = {
    'vlc.exe': 'VLC',
    'mpv.exe': 'mpv',
    'potplayermini64.exe': 'PotPlayer',
    'mpc-hc64.exe': 'MPC-HC',
    'stremio.exe': 'Stremio',
}

_GAME_PROCESSES = {
    'valorant-win64-shipping.exe': 'Valorant',
    'cs2.exe': 'CS2',
    'gta5.exe': 'GTA V',
    'eldenring.exe': 'Elden Ring',
    'minecraft.windows.exe': 'Minecraft',
    'javaw.exe': 'Minecraft',
    'fortniteclient-win64-shipping.exe': 'Fortnite',
    'dota2.exe': 'Dota 2',
    'league of legends.exe': 'League of Legends',
    'cyberpunk2077.exe': 'Cyberpunk 2077',
    'r5apex.exe': 'Apex Legends',
    'rocketleague.exe': 'Rocket League',
    'fifa23.exe': 'FIFA',
    'fc24.exe': 'EA FC 24',
    'fc25.exe': 'EA FC 25',
}

_PROJECT_APP_SUFFIXES = (
    'visual studio code', 'vscode', 'cursor', 'antigravity', 'pycharm',
    'intellij idea', 'webstorm', 'android studio', 'zed', 'sublime text',
    'unity', 'godot', 'blender', 'figma', 'fl studio', 'ableton live',
    'adobe premiere pro', 'davinci resolve', 'photoshop',
)


def _safe_activity_text(value: str, limit: int = 120) -> str:
    text = str(value or '').strip()
    if not text:
        return ''
    text = re.sub(r'\s+', ' ', text)
    if (redact(text) != text
            or re.search(r'https?://|[A-Za-z]:[\\/]|[\w.+-]+@[\w.-]+\.[A-Za-z]{2,}', text)):
        return ''
    return text[:limit].strip(' -–—|')


def _classify_window_activity(proc_name: str, title: str) -> dict | None:
    """Turn a foreground or active media/game/IDE window into a safe activity dict."""
    pname = (proc_name or '').strip().lower()
    raw_title = (title or '').strip()
    low_title = raw_title.lower()
    # Dedicated media players are exempt from the private-title blanket: a
    # movie literally titled "Saving Private Ryan" in VLC is media activity,
    # and _safe_activity_text still redacts anything sensitive from it.
    _is_media_player = pname in _MUSIC_PROCESSES or pname in _VIDEO_PROCESSES
    if not _is_media_player and any(marker in low_title for marker in _PRIVATE_TITLE_MARKERS):
        return None

    # 1. Games (javaw.exe is every Java app — only call it Minecraft when the
    # title actually says Minecraft)
    if pname in _GAME_PROCESSES and not (pname == 'javaw.exe' and 'minecraft' not in low_title):
        return {'kind': 'game', 'summary': f'Sajan is playing {_GAME_PROCESSES[pname]} right now.', 'age_seconds': 0}

    # 2. Dedicated music players
    if pname in _MUSIC_PROCESSES:
        clean = _safe_activity_text(raw_title)
        if clean and clean.lower() not in {'spotify', 'spotify free', 'spotify premium', 'apple music'}:
            return {'kind': 'media', 'summary': f'Sajan is listening to {clean} on {_MUSIC_PROCESSES[pname]}.', 'age_seconds': 0}
        return {'kind': 'media', 'summary': f'Sajan is listening to music on {_MUSIC_PROCESSES[pname]}.', 'age_seconds': 0}

    # 3. Video / movie players
    if pname in _VIDEO_PROCESSES:
        _player_names = '|'.join(re.escape(v) for v in sorted(set(_VIDEO_PROCESSES.values()), key=len, reverse=True))
        clean = re.sub(r'\s*-\s*(?:' + _player_names + r').*$', '', raw_title, flags=re.IGNORECASE).strip()
        clean = re.sub(r'\.(?:mp4|mkv|avi|mov|webm|mp3|flac|wav)$', '', clean, flags=re.IGNORECASE).strip()
        clean = _safe_activity_text(clean)
        if clean and clean.lower() not in {'vlc media player', 'mpv', 'stremio', 'potplayer'}:
            return {'kind': 'media', 'summary': f'Sajan is watching {clean}.', 'age_seconds': 0}
        return {'kind': 'media', 'summary': f'Sajan is watching something on {_VIDEO_PROCESSES[pname]}.', 'age_seconds': 0}

    # 4. Browser music / streaming tabs (never leak arbitrary browsing or private pages)
    if 'youtube music' in low_title:
        clean = re.sub(r'\s*[-–—|]\s*YouTube Music.*$', '', raw_title, flags=re.IGNORECASE).strip()
        clean = _safe_activity_text(clean)
        if clean:
            return {'kind': 'media', 'summary': f'Sajan is listening to {clean} on YouTube Music.', 'age_seconds': 0}
        return {'kind': 'media', 'summary': 'Sajan is listening to music on YouTube Music.', 'age_seconds': 0}
    for service in ('netflix', 'prime video', 'disney+', 'hotstar'):
        # Watch-page shape only: the service must be a trailing " - Service"
        # segment, not a mere mention in an article/report title.
        segments = [p.strip().lower() for p in raw_title.split(' - ')]
        if len(segments) > 1 and any(service in seg for seg in segments[1:]):
            return {'kind': 'media', 'summary': f'Sajan is watching a movie/show on {service.title()}.', 'age_seconds': 0}
    if 'youtube' in low_title and any('youtube' in seg.strip().lower()
                                      for seg in raw_title.split(' - ')[1:]):
        clean = re.sub(r'\s*[-–—|]\s*YouTube.*$', '', raw_title, flags=re.IGNORECASE).strip()
        clean = re.sub(r'\s*[-–—]\s*(?:Google Chrome|Brave|Microsoft Edge|Mozilla Firefox).*$', '', clean, flags=re.IGNORECASE).strip()
        clean = _safe_activity_text(clean)
        if clean and clean.lower() not in {'youtube', 'home'}:
            return {'kind': 'media', 'summary': f'Sajan is watching "{clean}" on YouTube.', 'age_seconds': 0}
        return {'kind': 'media', 'summary': 'Sajan is watching YouTube right now.', 'age_seconds': 0}

    # 5. Projects / IDEs / creative apps. Word-boundary matching: substring
    # hits ("zed" in "amazed", "unity" in "community") fabricate activity.
    for suffix in _PROJECT_APP_SUFFIXES:
        title_hit = re.search(r'\b' + re.escape(suffix) + r'\b', low_title)
        if title_hit or suffix.replace(' ', '') in pname:
            parts = [p.strip() for p in re.split(r'\s+[-–—]\s+', raw_title) if p.strip()]
            filtered = [p for p in parts
                        if not any(re.search(r'\b' + re.escape(s) + r'\b', p.lower()) for s in _PROJECT_APP_SUFFIXES)]
            project = _safe_activity_text(filtered[-1] if filtered else '', limit=60)
            _BROWSER_NAMES = {'welcome', 'new tab', 'untitled', 'visual studio', 'google chrome',
                              'chrome', 'brave', 'microsoft edge', 'mozilla firefox', 'firefox'}
            if project and re.search(r'[A-Za-z0-9]{2,}', project) and project.lower() not in _BROWSER_NAMES:
                return {'kind': 'project', 'summary': f'Sajan is working on the {project} project right now.', 'age_seconds': 0}
            return {'kind': 'project', 'summary': f'Sajan is working in {suffix.title()} right now.', 'age_seconds': 0}

    return None


def detect_live_activity() -> list[dict]:
    """Read safe, non-private live owner activity on Windows (music/video/game/project)."""
    import sys
    if sys.platform != 'win32':
        return []
    found: dict[str, dict] = {}
    try:
        import ctypes
        import psutil
        from ctypes import wintypes

        user32 = ctypes.windll.user32
        EnumWindowsProc = ctypes.WINFUNCTYPE(ctypes.c_bool, wintypes.HWND, wintypes.LPARAM)
        fg_hwnd = user32.GetForegroundWindow()

        def _inspect(hwnd):
            if not hwnd or not user32.IsWindowVisible(hwnd):
                return
            length = user32.GetWindowTextLengthW(hwnd)
            if length <= 0:
                return
            buf = ctypes.create_unicode_buffer(length + 1)
            user32.GetWindowTextW(hwnd, buf, length + 1)
            title = buf.value
            pid = wintypes.DWORD()
            user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
            try:
                proc_name = psutil.Process(pid.value).name()
            except Exception:
                proc_name = ''
            item = _classify_window_activity(proc_name, title)
            if item and item['kind'] not in found:
                found[item['kind']] = item

        # Prioritize the currently focused window first, then scan visible background apps (e.g. Spotify).
        _inspect(fg_hwnd)

        def _enum(hwnd, _lparam):
            if len(found) >= 3:
                return False
            if hwnd != fg_hwnd:
                _inspect(hwnd)
            return True

        user32.EnumWindows(EnumWindowsProc(_enum), 0)
    except Exception:
        return []
    return list(found.values())


class SessionActivity:
    def __init__(self, clock=time.monotonic):
        self.clock = clock
        self.lock = threading.RLock()
        self.items = {}

    def _set(self, kind, summary, seconds=1200):
        if kind not in {'media', 'project', 'other'}:
            raise ValueError('Activity kind must be media, project or other.')
        summary = str(summary).strip()
        if (not summary or len(summary) > 220 or '\n' in summary or '\r' in summary
                or redact(summary) != summary
                or re.search(r'https?://|[A-Za-z]:[\\/]|[\w.+-]+@[\w.-]+\.[A-Za-z]{2,}', summary)):
            raise ValueError('Use a short activity description without secrets, links, email addresses or local paths.')
        with self.lock:
            self.items[kind] = {'kind': kind, 'summary': summary, 'at': self.clock(),
                                'expires': None if seconds is None else self.clock() + max(1, min(seconds, 3600))}

    def set(self, kind, summary, seconds=1200):
        require_owner()
        self._set(kind, summary, seconds)

    def _clear(self, kind=None):
        with self.lock:
            if kind is None:
                self.items.clear()
            else:
                self.items.pop(kind, None)

    def clear(self, kind=None):
        # Qt's media-close callback runs outside the originating owner context.
        # Permit that one non-privileged bookkeeping operation, but keep every
        # other activity mutation owner-only.
        if kind == 'media':
            _require_runtime_media_update()
        else:
            require_owner()
        self._clear(kind)

    def snapshot(self):
        with self.lock:
            now = self.clock()
            return [{'kind': item['kind'], 'summary': item['summary'], 'age_seconds': round(max(0, now - item['at']))}
                    for item in self.items.values() if item['expires'] is None or now < item['expires']]

    def live_snapshot(self):
        """Return explicit owner activity plus safe live desktop activity (music, video, game, project)."""
        items = list(self.snapshot())
        seen_kinds = {item.get('kind') for item in items}
        for detected in detect_live_activity():
            if detected.get('kind') not in seen_kinds:
                items.append(detected)
                seen_kinds.add(detected.get('kind'))
        return items

    def media(self, title, playing):
        # QMediaPlayer playback-state signals are asynchronous and commonly run
        # with TRUST_UNKNOWN after the owner-authorized video tool has returned.
        _require_runtime_media_update()
        if not playing:
            self._clear('media')
            return
        try:
            self._set('media', f'Sajan is currently playing {str(title).strip()[:160] or "media"} on his display.', seconds=None)
        except ValueError:
            self._set('media', 'Sajan is currently playing media on his display.', seconds=None)


activity = SessionActivity()
