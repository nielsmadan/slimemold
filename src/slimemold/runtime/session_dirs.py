import re
import unicodedata
from pathlib import Path

BMP_MAX = 0xFFFF


def claude_project_folder(cwd: Path) -> str:
    text = unicodedata.normalize("NFC", str(cwd))
    return "".join(
        ch if ch.isascii() and ch.isalnum() else ("--" if ord(ch) > BMP_MAX else "-") for ch in text
    )


def pi_project_folder(cwd: Path) -> str:
    return f"--{re.sub(r'[/\\\\:]', '-', re.sub(r'^[/\\\\]+', '', str(cwd)))}--"
