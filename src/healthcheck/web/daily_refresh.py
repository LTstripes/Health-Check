"""Read local owner-refresh receipts and the matching Windows task's last attempt."""

import json
import os
import re
import subprocess
from datetime import UTC, datetime
from heapq import nlargest
from pathlib import Path
from zoneinfo import ZoneInfo

from healthcheck.owner_refresh import OwnerRefreshStatus

# The installed operator layout is documented in OWNER_OPERATIONS.
# Check the registered action and its configured profile before exposing its result.
_TASK_PROBE = r"""
$ErrorActionPreference = 'Stop'
$service = New-Object -ComObject 'Schedule.Service'
$service.Connect()
$task = $service.GetFolder('\').GetTask('Health-Check owner refresh')
$actions = $task.Definition.Actions
if ($actions.Count -ne 1 -or $actions.Item(1).Type -ne 0) { exit 1 }
$consumer = [regex]::Escape($env:HC_STATUS_CONSUMER)
$config = [regex]::Escape($env:HC_STATUS_CONFIG)
$pattern = '^\s*(?:-(?:I|B)\s+)*"?' + $consumer + '"?\s+run-owner-refresh\s+--config\s+"?'
$pattern += $config + '"?\s*$'
if ($actions.Item(1).Arguments -notmatch $pattern) { exit 1 }
if ($task.LastRunTime.Year -lt 2000) { exit 1 }
[pscustomobject]@{
  at = $task.LastRunTime.ToUniversalTime().ToString('o')
  code = [long]$task.LastTaskResult
  running = ($task.State -eq 4)
} | ConvertTo-Json -Compress
"""
_LOG_NAME = re.compile(r"owner-refresh-(\d{8}T\d{6})\d*Z-[a-zA-Z0-9-]+\.log")


def _scheduler(profile: Path) -> dict | None:
    if os.name != "nt":
        return None
    ops = profile.parent / "ops" / "stable-release"
    config = ops / "consumers.private.json"
    try:
        if not config.is_file():
            return None
        binding = json.loads(config.read_text(encoding="utf-8-sig"))
        if Path(binding["profile"]).resolve() != profile.resolve():
            return None
        shell = Path(os.environ["SystemRoot"]) / "System32/WindowsPowerShell/v1.0/powershell.exe"
        result = subprocess.run(
            [str(shell), "-NoProfile", "-NonInteractive", "-Command", _TASK_PROBE],
            env=dict(os.environ, HC_STATUS_CONFIG=str(config),
                     HC_STATUS_CONSUMER=str(ops / "consumers.py")),
            capture_output=True, timeout=5, check=True, creationflags=subprocess.CREATE_NO_WINDOW,
        )
        task = json.loads(result.stdout)
        at = datetime.fromisoformat(task["at"])
        if at.tzinfo is None or type(task["code"]) is not int or type(task["running"]) is not bool:
            return None
        return {"at": at, "code": task["code"], "running": task["running"]}
    except (KeyError, TypeError, ValueError, OSError, subprocess.SubprocessError):
        return None


def _log_status(path: Path) -> str:
    try:
        with path.open("rb") as stream:
            raw = stream.read(2 * 1024 * 1024 + 1)
        if len(raw) <= 2 * 1024 * 1024:
            report, _ = json.JSONDecoder().raw_decode(raw.decode("utf-8-sig").lstrip())
            if report["operation"] == "owner-refresh":
                return OwnerRefreshStatus(report["refresh"]["status"]).value
    except (KeyError, TypeError, ValueError, OSError, RecursionError):
        pass
    return "unknown"


def daily_refresh_status(profile: Path, owner_zone: ZoneInfo) -> dict:
    task = _scheduler(profile)
    if task:
        task["at"] = task["at"].astimezone(owner_zone).isoformat(timespec="seconds")
    summary = {"task": task, "latest": None, "last_success": None}
    try:
        files = nlargest(30, (p for p in (profile / "logs").glob("owner-refresh-*.log")
                              if _LOG_NAME.fullmatch(p.name)))
    except OSError:
        return summary
    for path in files:
        match = _LOG_NAME.fullmatch(path.name)
        try:
            started = datetime.strptime(match[1], "%Y%m%dT%H%M%S").replace(tzinfo=UTC)
        except ValueError:
            continue
        at = started.astimezone(owner_zone).isoformat(timespec="seconds")
        status = _log_status(path)
        if summary["latest"] is None:
            summary["latest"] = {"at": at, "status": status}
        if status == "succeeded":
            summary["last_success"] = at
            break
    return summary
