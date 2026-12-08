r"""
Typed-input test mode (no microphone required) for BUDDHA.

Usage:
    .\.venv\Scripts\python.exe typed_cli.py --cmd "show outbox"
    .\.venv\Scripts\python.exe typed_cli.py --no-tts
"""

from __future__ import annotations

import argparse
import os
import sys

if hasattr(sys.stdout, "reconfigure"):
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass


def run_typed_command(text: str, no_tts: bool = True) -> dict:
    from SpeechToText.speech_buffer import get_speech_buffer
    from Brain.task_queue import TaskExecutor
    import Brain.intent_router as ir_mod

    buf = get_speech_buffer()
    if no_tts:
        ir_mod.speak_async = lambda *args, **kwargs: None  # type: ignore[assignment]
        ir_mod.show_results_in_popup = lambda *args, **kwargs: None  # type: ignore[assignment]

    if buf.is_stop_command(text):
        buf.force_stop()
        return {"status": "stopped", "intent": "STOP", "response": "Stopped and cleared pending state."}

    router = ir_mod.get_router()
    return TaskExecutor(router.process).process_input(text)


def main() -> int:
    parser = argparse.ArgumentParser(description="BUDDHA typed-input CLI (no microphone)")
    parser.add_argument("--cmd", "-c", help="Run a single typed command and exit")
    parser.add_argument("--dry-run", action="store_true", help="Prepend 'dry run ' without executing external tools")
    parser.add_argument("--no-tts", action="store_true", help="Suppress spoken audio & UI popups")
    args = parser.parse_args()

    if args.cmd:
        cmd_text = args.cmd.strip()
        if args.dry_run and not cmd_text.lower().startswith("dry run "):
            cmd_text = f"dry run {cmd_text}"
        res = run_typed_command(cmd_text, no_tts=args.no_tts)
        print(res.get("response") or res)
        return 0

    print("BUDDHA typed-input mode (type 'exit' or 'quit' to stop; no microphone needed).")
    while True:
        try:
            line = input("you> ").strip()
        except (EOFError, KeyboardInterrupt):
            print()
            break
        if not line:
            continue
        if line.lower() in ("exit", "quit"):
            break
        if args.dry_run and not line.lower().startswith("dry run "):
            line = f"dry run {line}"
        res = run_typed_command(line, no_tts=args.no_tts)
        print("buddha>", res.get("response") or res)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
