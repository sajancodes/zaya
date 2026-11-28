"""Local-only project aliases, kept separate from personal prompt memory."""
import json
from pathlib import Path
from core.runtime_paths import mutable_path
import time

INDEX_PATH = mutable_path(Path(__file__).resolve().parent / 'projects.json')


def _read_records() -> dict:
    """Read the index defensively; malformed stores cannot crash resolution."""
    if not INDEX_PATH.exists():
        return {}
    try:
        data = json.loads(INDEX_PATH.read_text(encoding='utf-8'))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def register_project(path: str, name: str, aliases: list[str] | None = None, **metadata) -> dict:
    resolved = Path(path).expanduser().resolve()
    if not resolved.is_dir():
        raise ValueError('Project directory does not exist.')
    records = _read_records()
    record = {
        'name': name, 'path': str(resolved), 'aliases': aliases or [],
        'last_seen': time.time(), **metadata,
    }
    records[str(resolved)] = record
    INDEX_PATH.parent.mkdir(parents=True, exist_ok=True)
    temporary = INDEX_PATH.with_suffix('.tmp')
    temporary.write_text(json.dumps(records, indent=2), encoding='utf-8')
    temporary.replace(INDEX_PATH)
    return record


def resolve_project(name: str) -> Path:
    requested = (name or '').strip()
    if not requested:
        raise ValueError('Project not found or ambiguous; supply its exact path.')
    wanted = requested.casefold()
    matches: dict[str, tuple[float, Path]] = {}
    for value in _read_records().values():
        if not isinstance(value, dict):
            continue
        # Never assume the record has a name/path key or that aliases are a list.
        rec_name = value.get('name')
        rec_path = value.get('path')
        if not isinstance(rec_name, str) or not isinstance(rec_path, str):
            continue
        aliases = value.get('aliases') or []
        if not isinstance(aliases, (list, tuple)):
            aliases = []
        known_names = {rec_name.casefold(), *(str(a).casefold() for a in aliases if isinstance(a, str))}
        if wanted not in known_names:
            continue
        try:
            resolved = Path(rec_path).expanduser().resolve()
        except (OSError, RuntimeError):
            continue
        stamp = value.get('last_seen', 0)
        stamp = float(stamp) if isinstance(stamp, (int, float)) else 0.0
        name_key = rec_name.casefold()
        # Repeated registrations of one project (name + path) should not look
        # like two different repositories; the newest sighting wins.
        if name_key not in matches or stamp >= matches[name_key][0]:
            matches[name_key] = (stamp, resolved)
    paths = list(dict.fromkeys(path for _, path in matches.values()))
    if len(paths) == 1:
        return paths[0]
    # Discover exact folder names only; never guess between ambiguous repositories.
    discovered = [base / requested for base in (Path.home() / 'Desktop', Path.home() / 'Documents', Path.cwd().parent) if (base / requested).is_dir()]
    discovered = list(dict.fromkeys(p.resolve() for p in discovered))
    if len(discovered) != 1:
        raise ValueError('Project not found or ambiguous; supply its exact path.')
    return discovered[0]
