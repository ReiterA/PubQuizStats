import os
import re


_FINALE_FILE = re.compile(r"^\d{8}_Finale\.xlsx$", re.IGNORECASE)
_FINALE_BONUS = re.compile(r"\s*\+([123])$")


def is_finale(source_file: str) -> bool:
    return bool(_FINALE_FILE.fullmatch(os.path.basename(source_file)))


def split_finale_team_name(team_name: str) -> tuple[str, int]:
    match = _FINALE_BONUS.search(team_name)
    if not match:
        return team_name.strip(), 0
    name = team_name[:match.start()].strip()
    if not name:
        raise ValueError(f"Finale team name is empty: '{team_name}'")
    return name, int(match.group(1))
