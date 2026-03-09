#!/usr/bin/env python3
"""
Run all runnable PowerShell code blocks from amzi.md in one go.

Usage:
  python run_amzi_tests.py
  python run_amzi_tests.py --markdown amzi.md --timeout 120 --output amzi-results.json
  python run_amzi_tests.py --export-dir extracted_commands
  python run_amzi_tests.py --list-only
"""

from __future__ import annotations

import argparse
import json
import re
import shutil
import subprocess
import sys
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path
from typing import List, Optional


FENCE_RE = re.compile(r"^```([A-Za-z0-9_-]*)\s*$")
HEADING_RE = re.compile(r"^(#{1,6})\s+(.*)\s*$")
SHELL_HINT_RE = re.compile(
    r"(\$[A-Za-z_]|Add-Type|New-Object|Invoke-|Write-|Start-|function\s+|class\s+)",
    re.IGNORECASE,
)


@dataclass
class CodeBlock:
    index: int
    heading: str
    language: str
    content: str
    start_line: int
    end_line: int
    runnable: bool
    reason: str


def parse_markdown_code_blocks(markdown_text: str) -> List[CodeBlock]:
    lines = markdown_text.splitlines()
    blocks: List[CodeBlock] = []
    current_heading = "Document Start"
    in_fence = False
    fence_lang = ""
    block_lines: List[str] = []
    start_line = 0

    for i, line in enumerate(lines, start=1):
        heading_match = HEADING_RE.match(line)
        if heading_match and not in_fence:
            current_heading = heading_match.group(2).strip()

        fence_match = FENCE_RE.match(line)
        if fence_match:
            if not in_fence:
                in_fence = True
                fence_lang = (fence_match.group(1) or "").strip().lower()
                block_lines = []
                start_line = i + 1
            else:
                in_fence = False
                content = "\n".join(block_lines).rstrip() + "\n"
                index = len(blocks) + 1
                runnable, reason = classify_block(fence_lang, content)
                blocks.append(
                    CodeBlock(
                        index=index,
                        heading=current_heading,
                        language=fence_lang or "plain",
                        content=content,
                        start_line=start_line,
                        end_line=i - 1,
                        runnable=runnable,
                        reason=reason,
                    )
                )
                fence_lang = ""
                block_lines = []
            continue

        if in_fence:
            block_lines.append(line)

    return blocks


def classify_block(language: str, content: str) -> tuple[bool, str]:
    lang = language.lower().strip()
    stripped = content.strip()
    if not stripped:
        return False, "Empty code block"
    if lang in {"powershell", "pwsh", "ps1", "ps"}:
        return True, "PowerShell fenced block"
    if lang in {"csharp", "cs", "python", "bash", "shell", "cmd", "yaml", "json"}:
        return False, f"Non-PowerShell language '{lang}'"
    if SHELL_HINT_RE.search(stripped):
        return True, "Unlabeled block with PowerShell-like syntax"
    return False, "Not recognized as runnable PowerShell"


def select_powershell_executable() -> str:
    pwsh = shutil.which("pwsh")
    if pwsh:
        return pwsh
    powershell = shutil.which("powershell")
    if powershell:
        return powershell
    raise FileNotFoundError("Neither 'pwsh' nor 'powershell' is available in PATH.")


def sanitize_filename(text: str) -> str:
    safe = re.sub(r"[^A-Za-z0-9._ -]", "", text).strip()
    safe = re.sub(r"\s+", "-", safe)
    return safe[:60] if safe else "untitled"


def export_blocks(export_dir: Path, blocks: List[CodeBlock]) -> List[dict]:
    export_dir.mkdir(parents=True, exist_ok=True)
    exported: List[dict] = []
    for block in blocks:
        base_name = sanitize_filename(block.heading)
        file_name = f"{block.index:02d}-{base_name}.ps1"
        file_path = export_dir / file_name
        script_body = (
            "$ErrorActionPreference = 'Stop'\n"
            "$ProgressPreference = 'SilentlyContinue'\n"
            f"# Block {block.index} from: {block.heading}\n"
            + block.content
        )
        file_path.write_text(script_body, encoding="utf-8")
        exported.append(
            {
                "index": block.index,
                "heading": block.heading,
                "line_range": f"{block.start_line}-{block.end_line}",
                "path": str(file_path),
            }
        )
    return exported


def run_block(
    executable: str, block: CodeBlock, timeout_seconds: int, script_path: Optional[Path] = None
) -> dict:
    started = time.time()
    if script_path is None:
        ps_script = (
            "$ErrorActionPreference = 'Stop'\n"
            "$ProgressPreference = 'SilentlyContinue'\n"
            f"# Block {block.index} from: {block.heading}\n"
            + block.content
        )
        with tempfile.NamedTemporaryFile(
            mode="w", suffix=".ps1", encoding="utf-8", delete=False
        ) as tmp:
            tmp.write(ps_script)
            tmp_path = tmp.name
        should_delete = True
    else:
        tmp_path = str(script_path)
        should_delete = False

    cmd = [
        executable,
        "-NoProfile",
        "-NonInteractive",
        "-ExecutionPolicy",
        "Bypass",
        "-File",
        tmp_path,
    ]

    try:
        proc = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            timeout=timeout_seconds,
            encoding="utf-8",
            errors="replace",
        )
        duration = round(time.time() - started, 2)
        status = "PASS" if proc.returncode == 0 else "FAIL"
        return {
            "index": block.index,
            "heading": block.heading,
            "language": block.language,
            "line_range": f"{block.start_line}-{block.end_line}",
            "status": status,
            "exit_code": proc.returncode,
            "duration_sec": duration,
            "stdout": proc.stdout,
            "stderr": proc.stderr,
            "reason": block.reason,
        }
    except subprocess.TimeoutExpired as exc:
        duration = round(time.time() - started, 2)
        return {
            "index": block.index,
            "heading": block.heading,
            "language": block.language,
            "line_range": f"{block.start_line}-{block.end_line}",
            "status": "TIMEOUT",
            "exit_code": None,
            "duration_sec": duration,
            "stdout": exc.stdout or "",
            "stderr": (exc.stderr or "") + f"\nTimed out after {timeout_seconds}s.",
            "reason": block.reason,
        }
    finally:
        if should_delete:
            try:
                Path(tmp_path).unlink(missing_ok=True)
            except OSError:
                pass


def print_list(blocks: List[CodeBlock]) -> None:
    print("Discovered code blocks:")
    for b in blocks:
        marker = "RUN" if b.runnable else "SKIP"
        print(
            f"[{marker:4}] #{b.index:02d} {b.heading} "
            f"(lang={b.language}, lines={b.start_line}-{b.end_line}) - {b.reason}"
        )


def print_summary(results: List[dict], skipped: List[CodeBlock]) -> None:
    passed = sum(1 for r in results if r["status"] == "PASS")
    failed = sum(1 for r in results if r["status"] == "FAIL")
    timed_out = sum(1 for r in results if r["status"] == "TIMEOUT")

    print("\n=== Execution Summary ===")
    print(f"Total runnable blocks: {len(results)}")
    print(f"Passed: {passed}")
    print(f"Failed: {failed}")
    print(f"Timed out: {timed_out}")
    print(f"Skipped: {len(skipped)}")

    print("\n=== Per-block Result ===")
    for r in results:
        print(
            f"[{r['status']:<7}] #{r['index']:02d} "
            f"{r['heading']} (lines {r['line_range']}, {r['duration_sec']}s, exit={r['exit_code']})"
        )


def save_json(
    path: Path,
    markdown_path: Path,
    results: List[dict],
    skipped: List[CodeBlock],
    exported: List[dict],
) -> None:
    payload = {
        "source_markdown": str(markdown_path),
        "generated_at_epoch": int(time.time()),
        "results": results,
        "exported_commands": exported,
        "skipped": [
            {
                "index": b.index,
                "heading": b.heading,
                "language": b.language,
                "line_range": f"{b.start_line}-{b.end_line}",
                "reason": b.reason,
            }
            for b in skipped
        ],
    }
    path.write_text(json.dumps(payload, indent=2), encoding="utf-8")


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(
        description="Run all runnable PowerShell snippets from amzi.md in one go."
    )
    parser.add_argument(
        "--markdown",
        default="amzi.md",
        help="Path to markdown file containing code blocks (default: amzi.md)",
    )
    parser.add_argument(
        "--timeout",
        type=int,
        default=90,
        help="Per-snippet timeout in seconds (default: 90)",
    )
    parser.add_argument(
        "--output",
        default="amzi-test-results.json",
        help="Result JSON output path (default: amzi-test-results.json)",
    )
    parser.add_argument(
        "--list-only",
        action="store_true",
        help="Only list discovered blocks without execution",
    )
    parser.add_argument(
        "--export-dir",
        default="extracted_commands",
        help="Directory where extracted runnable commands are saved (default: extracted_commands)",
    )
    args = parser.parse_args(argv)

    markdown_path = Path(args.markdown)
    if not markdown_path.exists():
        print(f"ERROR: File not found: {markdown_path}")
        return 2

    markdown_text = markdown_path.read_text(encoding="utf-8", errors="replace")
    blocks = parse_markdown_code_blocks(markdown_text)
    runnable_blocks = [b for b in blocks if b.runnable]
    skipped_blocks = [b for b in blocks if not b.runnable]
    exported = export_blocks(Path(args.export_dir), runnable_blocks)

    print_list(blocks)
    print(f"\nExported runnable commands: {len(exported)} -> {args.export_dir}")
    if args.list_only:
        return 0

    if not runnable_blocks:
        print("No runnable PowerShell blocks were found.")
        return 1

    try:
        ps_exe = select_powershell_executable()
    except FileNotFoundError as exc:
        print(f"ERROR: {exc}")
        return 3

    print(f"\nUsing PowerShell executable: {ps_exe}")
    print(f"Per-block timeout: {args.timeout}s")
    print(f"Running {len(runnable_blocks)} blocks...\n")

    export_by_index = {item["index"]: item["path"] for item in exported}
    results: List[dict] = []
    for block in runnable_blocks:
        print(f"--- Running #{block.index:02d}: {block.heading} ---")
        script_path = Path(export_by_index[block.index])
        result = run_block(ps_exe, block, args.timeout, script_path=script_path)
        result["script_path"] = str(script_path)
        results.append(result)
        print(
            f"Result: {result['status']} (exit={result['exit_code']}, {result['duration_sec']}s)"
        )
        if result["stdout"].strip():
            print("STDOUT:")
            print(result["stdout"].rstrip())
        if result["stderr"].strip():
            print("STDERR:")
            print(result["stderr"].rstrip())
        print()

    print_summary(results, skipped_blocks)
    save_json(Path(args.output), markdown_path, results, skipped_blocks, exported)
    print(f"\nDetailed JSON report written to: {args.output}")

    return 0 if all(r["status"] == "PASS" for r in results) else 1


if __name__ == "__main__":
    raise SystemExit(main())
