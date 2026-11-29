"""Zero-friction, secret-safe local .env key setup and Gradium live ping.

Supports THREE dead-simple ways to input keys without broken terminal paste:
  1. Clipboard (easiest!): copy key with Ctrl+C, then run:
       python -m reonic.set_keys --gradium --from-clipboard
  2. Native Windows popup dialog (Ctrl+V works cleanly):
       python -m reonic.set_keys --gradium --gui
  3. Plain terminal prompt (visible/paste-friendly if needed):
       python -m reonic.set_keys --gradium

NEVER prints the secret key. Writes ONLY to gitignored local .env files.
"""
from __future__ import annotations

import argparse
import io
import os
import struct
import subprocess
import sys
import urllib.error
import wave
from pathlib import Path
from typing import Dict, List

from .partners import gradium_transcribe_wav


def _target_env_paths() -> List[Path]:
    paths: List[Path] = []
    wt_root = Path(__file__).resolve().parents[1]
    paths.append(wt_root / ".env")
    extra_env = os.environ.get("SITEGATE_ENV_FILE")
    if extra_env:
        ep = Path(extra_env)
        if ep.resolve() != (wt_root / ".env").resolve():
            paths.append(ep)
    return paths


def _upsert_env_file(env_path: Path, updates: Dict[str, str]) -> None:
    existing_lines: List[str] = []
    if env_path.exists():
        existing_lines = env_path.read_text(encoding="utf-8", errors="ignore").splitlines()
    remaining = dict(updates)
    new_lines: List[str] = []
    for line in existing_lines:
        stripped = line.strip()
        if stripped and not stripped.startswith("#") and "=" in stripped:
            k = stripped.split("=", 1)[0].strip()
            if k in remaining:
                new_lines.append(f"{k}={remaining.pop(k)}")
                continue
        new_lines.append(line)
    for k, v in remaining.items():
        new_lines.append(f"{k}={v}")
    env_path.write_text("\n".join(new_lines).rstrip("\n") + "\n", encoding="utf-8")


def _make_tiny_silence_wav(duration_sec: float = 0.5, sample_rate: int = 16000) -> bytes:
    buf = io.BytesIO()
    n_samples = int(duration_sec * sample_rate)
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sample_rate)
        wf.writeframes(struct.pack("<" + "h" * n_samples, *([0] * n_samples)))
    return buf.getvalue()


def _read_clipboard() -> str:
    if sys.platform == "win32":
        out = subprocess.check_output(
            ["powershell", "-NoProfile", "-Command", "Get-Clipboard -Raw"],
            text=True,
            errors="ignore",
        )
        return out.strip().strip('"').strip("'")
    raise RuntimeError("Clipboard read only implemented on Windows")


def _prompt_gui_key(label: str) -> str:
    """Open a native Windows dialog box where Ctrl+V paste always works cleanly."""
    try:
        import tkinter as tk
        from tkinter import simpledialog

        root = tk.Tk()
        root.withdraw()
        root.attributes("-topmost", True)
        val = simpledialog.askstring(
            "Local Key Setup",
            f"Paste {label} below (Ctrl+V works, saved ONLY to gitignored .env):",
            show="*",
            parent=root,
        )
        root.destroy()
        return (val or "").strip().strip('"').strip("'")
    except Exception:
        # Fallback to native Windows Forms dialog via PowerShell
        ps = (
            "Add-Type -AssemblyName Microsoft.VisualBasic; "
            f"[Microsoft.VisualBasic.Interaction]::InputBox('Paste {label} (saved only to gitignored .env):', 'Key Setup', '')"
        )
        out = subprocess.check_output(["powershell", "-NoProfile", "-Command", ps], text=True, errors="ignore")
        return out.strip().strip('"').strip("'")


def test_gradium_live() -> int:
    print("Testing Gradium live ASR endpoint with 0.5s silent WAV...")
    try:
        res = gradium_transcribe_wav(_make_tiny_silence_wav(), language="de")
        print(f"GRADIUM LIVE CHECK: OK (mode={res.get('mode')}, chunks={res.get('chunks', 0)})")
        return 0
    except urllib.error.HTTPError as exc:
        print(f"GRADIUM LIVE CHECK: HTTP {exc.code} (check key validity or endpoint)", file=sys.stderr)
        return 2
    except Exception as exc:
        print(f"GRADIUM LIVE CHECK FAILED: {type(exc).__name__}", file=sys.stderr)
        return 2


def test_tavily_live() -> int:
    import json as _json
    import urllib.request as _ureq

    key = os.environ.get("TAVILY_API_KEY")
    if not key:
        print("TAVILY_API_KEY not set.", file=sys.stderr)
        return 2
    print("Testing Tavily live API key (Authorization: Bearer ...)...")
    req = _ureq.Request(
        "https://api.tavily.com/search",
        data=_json.dumps({"query": "Viessmann Vitodens 200-W datasheet", "max_results": 1, "include_answer": False}).encode("utf-8"),
        headers={"Content-Type": "application/json", "Authorization": f"Bearer {key}"},
        method="POST",
    )
    try:
        with _ureq.urlopen(req, timeout=12) as resp:
            data = _json.loads(resp.read().decode("utf-8"))
            print(f"TAVILY LIVE API KEY CHECK: OK (HTTP {resp.status}, results={len(data.get('results') or [])})")
            return 0
    except urllib.error.HTTPError as exc:
        print(f"TAVILY LIVE API KEY CHECK: HTTP {exc.code} (check key validity)", file=sys.stderr)
        return 2
    except Exception as exc:
        print(f"TAVILY LIVE API KEY CHECK FAILED: {type(exc).__name__}", file=sys.stderr)
        return 2


def main() -> int:
    ap = argparse.ArgumentParser(description="Safely save local partner API keys into gitignored .env.")
    ap.add_argument("--gradium", action="store_true", help="Save GRADIUM_API_KEY and verify live.")
    ap.add_argument("--key-name", default="GRADIUM_API_KEY", help="Env var name when using --from-clipboard or --gui.")
    ap.add_argument("--from-clipboard", action="store_true", help="Read key directly from Windows clipboard (no typing/pasting needed!).")
    ap.add_argument("--gui", action="store_true", help="Open a native Windows paste dialog box (Ctrl+V always works).")
    ap.add_argument("--test-only", action="store_true", help="Only run the live Gradium test using existing .env key.")
    ap.add_argument("--no-test", action="store_true", help="Skip the 1-second Gradium live ping.")
    args = ap.parse_args()

    if args.test_only:
        return test_gradium_live()

    updates: Dict[str, str] = {}
    if args.from_clipboard:
        kname = "GRADIUM_API_KEY" if args.gradium else args.key_name
        val = _read_clipboard()
        if not val or len(val) < 8 or any(ch.isspace() for ch in val):
            print(
                f"Clipboard did not look like an API key (len={len(val)}, contains spaces/newlines). "
                "Make sure you copied the key itself (e.g. tvly-... or gd_...), not the PowerShell command, then retry.",
                file=sys.stderr,
            )
            return 1
        if kname == "TAVILY_API_KEY" and not val.startswith("tvly-"):
            print("Clipboard text does not start with 'tvly-'. Copy your Tavily API key from the dashboard first, then retry.", file=sys.stderr)
            return 1
        updates[kname] = val
        os.environ[kname] = val
        print(f"Read {kname} from clipboard (length {len(val)} chars, hidden).")
    elif args.gui:
        kname = "GRADIUM_API_KEY" if args.gradium else args.key_name
        val = _prompt_gui_key(kname)
        if not val:
            print("Cancelled; nothing changed.")
            return 0
        updates[kname] = val
        os.environ[kname] = val
    else:
        keys_to_prompt = [("GRADIUM_API_KEY", "Gradium API key")]
        if not args.gradium:
            keys_to_prompt.extend(
                [
                    ("TAVILY_API_KEY", "Tavily API key (Enter to skip)"),
                    ("CLICKHOUSE_HOST", "ClickHouse host URL (Enter to skip)"),
                    ("CLICKHOUSE_USER", "ClickHouse user (Enter to skip)"),
                    ("CLICKHOUSE_PASSWORD", "ClickHouse password (Enter to skip)"),
                    ("VONAGE_API_KEY", "Vonage API key (Enter to skip)"),
                    ("VONAGE_API_SECRET", "Vonage API secret (Enter to skip)"),
                ]
            )
        print("Paste-friendly local key entry (writes ONLY to gitignored .env; never committed).")
        for env_name, label in keys_to_prompt:
            val = input(f"  {label}: ").strip().strip('"').strip("'")
            if val:
                updates[env_name] = val
                os.environ[env_name] = val

    if not updates:
        print("No keys entered; nothing changed.")
        return 0

    for ep in _target_env_paths():
        _upsert_env_file(ep, updates)
        print(f"Saved {len(updates)} key(s) into gitignored {ep}")

    if "GRADIUM_API_KEY" in updates and not args.no_test:
        rc = test_gradium_live()
        if rc != 0:
            return rc
    if "TAVILY_API_KEY" in updates and not args.no_test:
        rc = test_tavily_live()
        if rc != 0:
            return rc
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
