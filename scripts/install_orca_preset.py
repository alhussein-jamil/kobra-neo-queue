"""Install the bundled ForgeQueue preset in the active OrcaSlicer profile."""

import json
import os
import sys
from pathlib import Path

PRESET = (
    Path(__file__).resolve().parents[1]
    / "orca"
    / "Anycubic Kobra Neo - ForgeQueue.json"
)
CONFIG_FILE = "OrcaSlicer.conf"


def config_directory() -> Path:
    if override := os.environ.get("ORCA_CONFIG"):
        candidates = [Path(override).expanduser()]
    elif sys.platform == "win32":
        candidates = [Path(os.environ["APPDATA"]) / "OrcaSlicer"]
    elif sys.platform == "darwin":
        candidates = [Path.home() / "Library" / "Application Support" / "OrcaSlicer"]
    else:
        config_home = Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config")
        candidates = [
            config_home / "OrcaSlicer",
            Path.home()
            / ".var"
            / "app"
            / "com.orcaslicer.OrcaSlicer"
            / "config"
            / "OrcaSlicer",
        ]
    configs = {path.resolve() for path in candidates if (path / CONFIG_FILE).is_file()}
    if len(configs) == 1:
        return configs.pop()
    if configs:
        raise ValueError(
            "Multiple OrcaSlicer configurations found. Set ORCA_CONFIG to the one you use."
        )
    raise ValueError(
        "Open OrcaSlicer once and finish setup, or set ORCA_CONFIG to its configuration folder."
    )


def install_preset(config_dir: Path, web_port: int) -> None:
    # Windows releases can append a checksum after the JSON object.
    config_text = (config_dir / CONFIG_FILE).read_text(encoding="utf-8-sig")
    config, _ = json.JSONDecoder().raw_decode(config_text.lstrip())
    settings = config.get("app", {}) if isinstance(config, dict) else None
    if not isinstance(settings, dict):
        raise TypeError(f"{CONFIG_FILE} has an invalid app settings section.")
    profile = settings.get("preset_folder") or "default"
    if (
        not isinstance(profile, str)
        or profile in {".", ".."}
        or any(char in profile for char in "/\\:")
    ):
        raise ValueError("OrcaSlicer has an invalid active profile folder.")

    preset = json.loads(PRESET.read_text(encoding="utf-8"))
    url = f"http://127.0.0.1:{web_port}"
    preset.update(print_host=url, print_host_webui=url)
    destination = config_dir / "user" / profile / "machine" / PRESET.name
    if not destination.parent.is_dir():
        destination.parent.mkdir(parents=True, exist_ok=True)
    try:
        output = destination.open("x", encoding="utf-8")
    except FileExistsError:
        print(f'"{preset["name"]}" is already installed. Select it in OrcaSlicer.')
        return
    try:
        with output:
            output.write(json.dumps(preset, indent=2) + "\n")
    except OSError:
        destination.unlink(missing_ok=True)
        raise
    print(
        f'Installed "{preset["name"]}" for {url}. Reopen OrcaSlicer and select the preset.'
    )


if __name__ == "__main__":
    try:
        port = int(os.environ.get("WEB_PORT", "8765"))
        if not 1 <= port <= 65535:
            raise ValueError("WEB_PORT must be between 1 and 65535.")
        install_preset(config_directory(), port)
    except (OSError, ValueError, TypeError, KeyError) as exc:
        sys.exit(f"OrcaSlicer setup failed: {exc}")
