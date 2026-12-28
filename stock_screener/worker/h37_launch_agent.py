"""安装和管理当前用户的 H37 行情提醒。"""
import argparse
from importlib.metadata import version
import json
import os
from pathlib import Path
import plistlib
import shutil
import subprocess
import sys

from dotenv import dotenv_values

LABEL = "com.moneymanager.h37"
SOURCE = Path(__file__).resolve().parents[1]
ROOT = Path.home() / "Library/Application Support/MoneyManager/h37"
PLIST = Path.home() / "Library/LaunchAgents" / f"{LABEL}.plist"
KEYS = ("FEISHU_WEBHOOK_URL", "FEISHU_APP_ID", "FEISHU_APP_SECRET", "FEISHU_CHAT_ID")


def prepare():
    ROOT.mkdir(parents=True, exist_ok=True, mode=0o700)
    ROOT.chmod(0o700)
    code = ROOT / "code"
    python = ROOT / "venv/bin/python"
    if not python.exists():
        subprocess.run(["uv", "venv", str(ROOT / "venv"), "--python", sys._base_executable], check=True)
    packages = [f"{name}=={version(name)}" for name in ("numpy", "pandas", "requests", "websockets")]
    subprocess.run(["uv", "pip", "install", "--python", str(python), *packages], check=True)
    for folder in ("worker", "scripts"):
        (code / folder).mkdir(parents=True, exist_ok=True)
    files = ["worker/__init__.py", "worker/h37_alert.py", "feishu_app_client.py",
             "feishu_notifier.py", "network_preflight.py", "account_provider_config.py"]
    files.extend(f"scripts/run_h37_{name}.py" for name in ("bottom_yearly", "bottom2", "bottom", "bear", "regime"))
    for filename in files:
        shutil.copy2(SOURCE / filename, code / filename)
    values = dotenv_values(SOURCE / ".env", interpolate=False)
    config = code / ".env"
    config.touch(mode=0o600)
    config.chmod(0o600)
    config.write_text("".join(f"{key}={os.getenv(key, values.get(key) or '')}\n" for key in KEYS))
    command = [str(python), "-u", "-m", "worker.h37_alert"]
    subprocess.run([*command, "check"], cwd=code, check=True)
    return {
        "Label": LABEL, "ProgramArguments": [*command, "daemon"], "WorkingDirectory": str(code),
        "RunAtLoad": True, "KeepAlive": True, "ThrottleInterval": 60, "ProcessType": "Background",
        "StandardOutPath": str(ROOT / "worker.log"), "StandardErrorPath": str(ROOT / "worker.log"),
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("install", "status", "stop", "uninstall"))
    action = parser.parse_args().action
    if sys.platform != "darwin":
        parser.error("仅支持 macOS")
    domain = f"gui/{os.getuid()}"
    target = f"{domain}/{LABEL}"
    if action == "status":
        result = subprocess.run(["launchctl", "print", target], capture_output=True, text=True)
        print("启动项已加载" if not result.returncode else "启动项未加载", ROOT)
        for line in result.stdout.splitlines():
            if line.strip().startswith(("state =", "pid =", "last exit code =")):
                print(line.strip())
        if (ROOT / "state.json").exists():
            state = json.loads((ROOT / "state.json").read_text())
            print("模拟持仓", state["position"], "待发", sum(not item["sent"] for item in state["events"]))
        if (ROOT / "worker.log").exists():
            print(*((ROOT / "worker.log").read_text().splitlines()[-5:]), sep="\n")
        return result.returncode
    if action == "install":
        settings = prepare()
    if subprocess.run(["launchctl", "print", target], capture_output=True).returncode == 0:
        subprocess.run(["launchctl", "bootout", target], check=True)
    if action == "install":
        PLIST.parent.mkdir(parents=True, exist_ok=True)
        PLIST.write_bytes(plistlib.dumps(settings))
        PLIST.chmod(0o600)
        subprocess.run(["launchctl", "bootstrap", domain, str(PLIST)], check=True)
    elif action == "uninstall":
        PLIST.unlink(missing_ok=True)
        (ROOT / "code/.env").unlink(missing_ok=True)
    print(action, LABEL)


if __name__ == "__main__":
    raise SystemExit(main())
