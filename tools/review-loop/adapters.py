from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any


@dataclass
class AgentResult:
    provider: str
    ok: bool
    data: dict[str, Any] | None
    raw_stdout: str
    raw_stderr: str
    duration_sec: float
    error: str | None = None
    conversation_id: str | None = None


def _build_hook_env(
    *, skip_java_hook: bool, hook_files: list[str] | None = None
) -> dict[str, str]:
    """Return a clean subprocess env with explicit Java Quality Hook controls."""
    env = os.environ.copy()
    for key in (
        "SKIP_JAVA_QUALITY_HOOK",
        "JAVA_QUALITY_HOOK_FILES",
        "JAVA_QUALITY_HOOK_FILES_FILE",
    ):
        env.pop(key, None)
    if skip_java_hook:
        env["SKIP_JAVA_QUALITY_HOOK"] = "1"
    elif hook_files:
        cleaned = [f.strip() for f in dict.fromkeys(hook_files) if f and f.strip()]
        if cleaned:
            env["JAVA_QUALITY_HOOK_FILES"] = "\n".join(cleaned)
    return env


def _try_parse_json(text: str) -> Any | None:
    stripped = text.strip()
    if not stripped:
        return None
    try:
        return json.loads(stripped)
    except json.JSONDecodeError:
        pass

    # Try fenced ```json ... ``` blocks (prefer the last block)
    blocks = re.findall(r"```(?:json)?\s*([\s\S]*?)```", stripped)
    for block in reversed(blocks):
        try:
            return json.loads(block.strip())
        except json.JSONDecodeError:
            continue

    # Try single-line JSON envelopes (e.g. warning lines followed by a JSON line)
    for line in reversed(stripped.splitlines()):
        line = line.strip()
        if line.startswith("{") and line.endswith("}"):
            try:
                return json.loads(line)
            except json.JSONDecodeError:
                continue

    return None


def extract_structured_json(
    raw_text: str, required_keys: tuple[str, ...]
) -> dict[str, Any] | None:
    """Extract target JSON object, unwrapping CLI envelope fields if present."""

    def _unwrap(obj: Any, depth: int = 0) -> dict[str, Any] | None:
        if depth > 5:
            return None
        if isinstance(obj, str):
            nested = _try_parse_json(obj)
            return _unwrap(nested, depth + 1) if nested is not None else None
        if isinstance(obj, dict):
            if all(k in obj for k in required_keys):
                return obj
            for wrapper_key in (
                "structured_output",
                "output",
                "result",
                "response",
                "final_response",
                "text",
                "content",
                "message",
                "data",
            ):
                if wrapper_key in obj:
                    found = _unwrap(obj[wrapper_key], depth + 1)
                    if found is not None:
                        return found
        if isinstance(obj, list):
            for item in reversed(obj):
                found = _unwrap(item, depth + 1)
                if found is not None:
                    return found
        return None

    parsed = _try_parse_json(raw_text)
    if parsed is not None:
        found = _unwrap(parsed)
        if found is not None:
            return found

    # Fallback: scan '{' positions outermost-first and keep the first matching object
    decoder = json.JSONDecoder()
    idx = 0
    while idx < len(raw_text):
        brace = raw_text.find("{", idx)
        if brace == -1:
            break
        try:
            obj, end = decoder.raw_decode(raw_text, brace)
            found = _unwrap(obj)
            if found is not None:
                return found
            idx = max(end, brace + 1)
        except json.JSONDecodeError:
            idx = brace + 1
    return None


def _find_binary(name: str, extra_paths: tuple[str, ...] = ()) -> str:
    found = shutil.which(name)
    if found:
        return found
    for candidate in extra_paths:
        expanded = os.path.expanduser(candidate)
        if os.path.isfile(expanded) and os.access(expanded, os.X_OK):
            return expanded
    raise FileNotFoundError(
        f"找不到命令 '{name}'，请确认已安装并在 PATH 中。"
    )


def run_codex_review(
    repo_dir: Path,
    prompt: str,
    schema_path: Path,
    model: str | None = "gpt-6.3-astra",
    reasoning_effort: str | None = "medium",
    timeout_sec: int = 600,
) -> AgentResult:
    start = time.monotonic()
    try:
        codex_bin = _find_binary(
            "codex", ("/opt/homebrew/bin/codex", "/usr/local/bin/codex")
        )
    except FileNotFoundError as exc:
        return AgentResult(
            provider="codex",
            ok=False,
            data=None,
            raw_stdout="",
            raw_stderr="",
            duration_sec=0.0,
            error=str(exc),
        )

    with tempfile.NamedTemporaryFile(
        prefix="review-loop-codex-", suffix=".json", delete=False
    ) as out_tmp:
        out_path = Path(out_tmp.name)

    cmd = [codex_bin]
    codex_home = Path(os.environ.get("CODEX_HOME", str(Path.home() / ".codex")))
    if (codex_home / "exec-lean.config.toml").is_file():
        cmd.extend(["-p", "exec-lean"])
    cmd.extend([
        "exec",
        "--sandbox",
        "read-only",
        "--ephemeral",
        "--color",
        "never",
        "--output-schema",
        str(schema_path),
        "-o",
        str(out_path),
        "-C",
        str(repo_dir),
    ])
    if model:
        cmd.extend(["-m", model])
    if reasoning_effort:
        cmd.extend(["-c", f'model_reasoning_effort="{reasoning_effort}"'])
    cmd.append("-")

    try:
        proc = subprocess.run(
            cmd,
            input=prompt,
            text=True,
            capture_output=True,
            cwd=str(repo_dir),
            env=_build_hook_env(skip_java_hook=True),
            timeout=timeout_sec,
        )
        duration = time.monotonic() - start
        file_content = out_path.read_text(encoding="utf-8") if out_path.exists() else ""
        data = extract_structured_json(file_content, ("summary", "findings"))
        if data is None:
            data = extract_structured_json(proc.stdout, ("summary", "findings"))

        if proc.returncode != 0 and data is None:
            return AgentResult(
                provider="codex",
                ok=False,
                data=None,
                raw_stdout=proc.stdout,
                raw_stderr=proc.stderr,
                duration_sec=duration,
                error=f"codex exec 退出码 {proc.returncode}: {proc.stderr.strip()[:400]}",
            )
        if data is None:
            return AgentResult(
                provider="codex",
                ok=False,
                data=None,
                raw_stdout=file_content or proc.stdout,
                raw_stderr=proc.stderr,
                duration_sec=duration,
                error="无法从 codex 输出中解析符合 Schema 的 JSON",
            )
        return AgentResult(
            provider="codex",
            ok=True,
            data=data,
            raw_stdout=file_content or proc.stdout,
            raw_stderr=proc.stderr,
            duration_sec=duration,
        )
    except subprocess.TimeoutExpired:
        return AgentResult(
            provider="codex",
            ok=False,
            data=None,
            raw_stdout="",
            raw_stderr="",
            duration_sec=time.monotonic() - start,
            error=f"codex exec 超时（>{timeout_sec}s）",
        )
    finally:
        out_path.unlink(missing_ok=True)


def _prepare_agy_prompt_arg(prompt: str, run_temp_dir: Path | None = None) -> tuple[str, Path | None]:
    """Pass prompt directly via -p when small; spill to temp file if huge."""
    if len(prompt.encode("utf-8")) <= 120_000:
        return prompt, None
    tmp_dir = run_temp_dir or Path(tempfile.gettempdir())
    fd, path_str = tempfile.mkstemp(prefix="review-loop-prompt-", suffix=".md", dir=str(tmp_dir))
    os.close(fd)
    p = Path(path_str)
    p.write_text(prompt, encoding="utf-8")
    return f"请完整读取文件 `{p}` 中的评审/执行指令并严格按要求完成任务。", p


def run_agy_structured(
    repo_dir: Path,
    prompt: str,
    schema_path: Path,
    required_keys: tuple[str, ...],
    model: str = "gemini-4-neon-high",
    role_name: str = "gemini",
    timeout_sec: int = 600,
) -> AgentResult:
    start = time.monotonic()
    try:
        agy_bin = _find_binary("agy", ("~/.local/bin/agy",))
    except FileNotFoundError as exc:
        return AgentResult(
            provider=role_name,
            ok=False,
            data=None,
            raw_stdout="",
            raw_stderr="",
            duration_sec=0.0,
            error=str(exc),
        )

    prompt_arg, spill_file = _prepare_agy_prompt_arg(prompt)
    cmd = [
        agy_bin,
        "--mode",
        "plan",
        "--model",
        model,
        "--output-format",
        "json",
        "--json-schema",
        str(schema_path),
    ]
    if timeout_sec > 0:
        cmd.extend(["--print-timeout", f"{timeout_sec}s"])
    cmd.extend(["-p", prompt_arg])

    try:
        proc = subprocess.run(
            cmd,
            text=True,
            capture_output=True,
            cwd=str(repo_dir),
            env=_build_hook_env(skip_java_hook=True),
            timeout=timeout_sec + 30,
        )
        duration = time.monotonic() - start
        data = extract_structured_json(proc.stdout, required_keys)
        if proc.returncode != 0 and data is None:
            return AgentResult(
                provider=role_name,
                ok=False,
                data=None,
                raw_stdout=proc.stdout,
                raw_stderr=proc.stderr,
                duration_sec=duration,
                error=f"agy 退出码 {proc.returncode}: {proc.stderr.strip()[:400]}",
            )
        if data is None:
            return AgentResult(
                provider=role_name,
                ok=False,
                data=None,
                raw_stdout=proc.stdout,
                raw_stderr=proc.stderr,
                duration_sec=duration,
                error="无法从 agy 输出中解析符合 Schema 的 JSON",
            )
        return AgentResult(
            provider=role_name,
            ok=True,
            data=data,
            raw_stdout=proc.stdout,
            raw_stderr=proc.stderr,
            duration_sec=duration,
        )
    except subprocess.TimeoutExpired:
        return AgentResult(
            provider=role_name,
            ok=False,
            data=None,
            raw_stdout="",
            raw_stderr="",
            duration_sec=time.monotonic() - start,
            error=f"agy ({role_name}) 超时（>{timeout_sec}s）",
        )
    finally:
        if spill_file is not None:
            spill_file.unlink(missing_ok=True)


def run_agy_fixer(
    repo_dir: Path,
    prompt: str,
    model: str = "gemini-4-neon-high",
    mode: str = "accept-edits",
    timeout_sec: int = 600,
    conversation_id: str | None = None,
    hook_files: list[str] | None = None,
) -> AgentResult:
    start = time.monotonic()
    try:
        agy_bin = _find_binary("agy", ("~/.local/bin/agy",))
    except FileNotFoundError as exc:
        return AgentResult(
            provider="gemini-fixer",
            ok=False,
            data=None,
            raw_stdout="",
            raw_stderr="",
            duration_sec=0.0,
            error=str(exc),
        )

    prompt_arg, spill_file = _prepare_agy_prompt_arg(prompt)
    cmd = [
        agy_bin,
        "--mode",
        mode,
        "--model",
        model,
        "--output-format",
        "json",
    ]
    if conversation_id:
        cmd.extend(["--conversation", conversation_id])
    if timeout_sec > 0:
        cmd.extend(["--print-timeout", f"{timeout_sec}s"])
    cmd.extend(["-p", prompt_arg])

    try:
        proc = subprocess.run(
            cmd,
            text=True,
            capture_output=True,
            cwd=str(repo_dir),
            env=_build_hook_env(skip_java_hook=False, hook_files=hook_files),
            timeout=timeout_sec + 30,
        )
        duration = time.monotonic() - start
        envelope = extract_structured_json(proc.stdout, ("status",)) or _try_parse_json(proc.stdout)
        returned_cid = conversation_id
        response_text = proc.stdout.strip()
        env_error = None
        if isinstance(envelope, dict):
            if envelope.get("conversation_id"):
                returned_cid = str(envelope["conversation_id"])
            if isinstance(envelope.get("response"), str):
                response_text = envelope["response"].strip()
            if str(envelope.get("status", "")).upper() == "ERROR":
                env_error = str(envelope.get("error") or "agy 返回 status=ERROR")

        if proc.returncode != 0 or env_error:
            err_msg = env_error or proc.stderr.strip()[:400] or f"退出码 {proc.returncode}"
            return AgentResult(
                provider="gemini-fixer",
                ok=False,
                data=None,
                raw_stdout=proc.stdout,
                raw_stderr=proc.stderr,
                duration_sec=duration,
                error=f"agy fixer 失败 ({proc.returncode}): {err_msg}",
                conversation_id=returned_cid,
            )
        return AgentResult(
            provider="gemini-fixer",
            ok=True,
            data={"output": response_text},
            raw_stdout=response_text or proc.stdout,
            raw_stderr=proc.stderr,
            duration_sec=duration,
            conversation_id=returned_cid,
        )
    except subprocess.TimeoutExpired:
        return AgentResult(
            provider="gemini-fixer",
            ok=False,
            data=None,
            raw_stdout="",
            raw_stderr="",
            duration_sec=time.monotonic() - start,
            error=f"agy fixer 超时（>{timeout_sec}s）",
            conversation_id=conversation_id,
        )
    finally:
        if spill_file is not None:
            spill_file.unlink(missing_ok=True)
