"""Install Token Counter in a dedicated local Codex marketplace."""
import json
import os
import shutil
import subprocess
import tempfile
from pathlib import Path

from server import panel_markup

NAME = "token-counter-codex"
MARKET = "token-counter-local"
SOURCE = Path(__file__).resolve().parent
HOME = Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex").expanduser()
STAGE = HOME / "local-marketplaces" / "token-counter"
DEST = STAGE / "plugins" / NAME
CATALOG = STAGE / ".agents" / "plugins" / "marketplace.json"


def write_json(path, value):
    path.write_text(json.dumps(value, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def version_tuple(value):
    return tuple(map(int, value.split(".")))


def main():
    cli = os.environ.get("TOKEN_COUNTER_CODEX") or shutil.which("codex")
    if not cli:
        raise SystemExit("未找到 Codex CLI。可用 TOKEN_COUNTER_CODEX 指定它的路径。")
    manifest = json.loads((SOURCE / "plugin.json").read_text(encoding="utf-8"))
    catalog = {
        "name": MARKET,
        "interface": {"displayName": "Token Counter Local"},
        "plugins": [{
            "name": NAME,
            "source": {"source": "local", "path": "./plugins/" + NAME},
            "policy": {"installation": "AVAILABLE", "authentication": "ON_INSTALL"},
        }],
    }
    if DEST.is_symlink() or CATALOG.is_symlink():
        raise SystemExit("插件目录或清单使用符号链接，安装已停止。")
    if CATALOG.exists() and json.loads(CATALOG.read_text(encoding="utf-8")) != catalog:
        raise SystemExit("本地插件目录已有不同的清单，安装已停止。")
    DEST.parent.mkdir(parents=True, exist_ok=True)
    CATALOG.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=STAGE) as temp:
        prepared = Path(temp) / NAME
        (prepared / ".codex-plugin").mkdir(parents=True)
        write_json(prepared / ".codex-plugin" / "plugin.json", {
            "name": NAME,
            "version": manifest["version"],
            "description": manifest["description"],
            "requires_local_executor": True,
            "interface": manifest["extensions"]["com.openai"]["interface"],
            "mcpServers": "./.mcp.json",
        })
        write_json(prepared / ".mcp.json", {"mcpServers": {"token_counter_codex": {
            "command": "/usr/bin/python3",
            "args": [str(DEST / "server.py"), "--codex-home", str(HOME)],
            "cwd": str(DEST),
            "startup_timeout_sec": 12,
            "tool_timeout_sec": 12,
        }}})
        for name in ("server.py", "locales.json", "themes.json"):
            shutil.copy2(SOURCE / name, prepared / name)
        (prepared / "panel.html").write_text(panel_markup(), encoding="utf-8")
        (prepared / "assets").mkdir()
        shutil.copy2(SOURCE / "assets/usage-icon.png", prepared / "assets/usage-icon.png")
        if DEST.exists():
            current_manifest = DEST / ".codex-plugin" / "plugin.json"
            if not CATALOG.exists() or not current_manifest.is_file() or any(p.is_symlink() for p in DEST.rglob("*")):
                raise SystemExit("无法确认现有插件目录的归属，安装已停止。")
            current = json.loads(current_manifest.read_text(encoding="utf-8"))
            if current.get("name") != NAME or version_tuple(current["version"]) > version_tuple(manifest["version"]):
                raise SystemExit("此目录含有其他插件或更新版本，安装已停止。")
            backup = Path(temp) / "previous"
            DEST.rename(backup)
            try:
                prepared.rename(DEST)
            except OSError:
                backup.rename(DEST)
                raise
        else:
            prepared.rename(DEST)
        if not CATALOG.exists():
            pending_catalog = Path(temp) / "marketplace.json"
            write_json(pending_catalog, catalog)
            pending_catalog.replace(CATALOG)
    for args in (["plugin", "marketplace", "add", str(STAGE), "--json"],
                 ["plugin", "add", NAME + "@" + MARKET, "--json"]):
        subprocess.run([cli, *args], check=True, timeout=30)


if __name__ == "__main__":
    main()
