from __future__ import annotations

import json
import logging
import math
import os
import random
import re
import secrets
import time
import urllib.error
import urllib.request
import queue
from collections.abc import Iterator
from concurrent.futures import CancelledError, ThreadPoolExecutor, as_completed
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path
from threading import Event

from fingerprint import analyze_global_outputs, generate_challenges, parse_numbers
from bank_builder import build_bank, read_rows
from challenge_suite import fingerprint_suite
from completion_stream import completion_deltas
from v6_portable import CANONICAL_SUITE_PROMPT_KEYS


PROJECT = Path(__file__).resolve().parent
DATA_FILE = PROJECT / "data" / "gpt_reference.jsonl"
BANK_FILE = PROJECT / "data" / "gpt_bank.json"

# urllib 默认的 Python-urllib User-Agent 会被 Cloudflare/WAF 网关直接拦成 403，
# 因此伪装成真实客户端（与 gpt56 检测器使用的 UA 一致）。
DEFAULT_UPSTREAM_USER_AGENT = (
    "Codex Desktop/0.147.0-alpha.1.2 (Windows 10.0.26200; x86_64) unknown "
    "(codex_exec; 0.147.0-alpha.1.2)"
)
RETRYABLE_STATUS = {408, 429, 500, 502, 503, 504}
MAX_ATTEMPTS = 3
RETRY_BASE_DELAY = 1.0
logger = logging.getLogger(__name__)


def upstream_user_agent() -> str:
    override = (
        os.environ.get("MODELTRACE_USER_AGENT")
        or os.environ.get("GPT56_USER_AGENT")
        or ""
    ).strip()
    return override or DEFAULT_UPSTREAM_USER_AGENT


def bank_summary(bank: dict) -> dict:
    return {
        "model_count": len(bank["models"]),
        "response_count": sum(model["response_count"] for model in bank["models"]),
        "number_count": sum(model["valid_number_count"] for model in bank["models"]),
        "calibration": bank.get("calibration", {}),
        "models": [
            {
                "id": model["id"],
                "display_name": model["display_name"],
                "responses": model["response_count"],
                "valid_numbers": model["valid_number_count"],
            }
            for model in bank["models"]
        ],
    }


def make_row(
    model_label: str,
    text: str,
    condition: str,
    challenge_id: str,
    expected_count: int = 0,
    temperature: str | float = "unknown",
    bank_id: str = "reference-bank",
    wrapper_transport: str | None = None,
    provider: str = "api",
    prompt: str | None = None,
    base_prompt: str | None = None,
    system_prompt: str | None = None,
    user_prefix: str | None = None,
) -> dict:
    numbers = parse_numbers(text)
    threshold = max(80, math.ceil(expected_count * 0.55)) if expected_count else 80
    row_id = f"{condition}-{secrets.token_hex(8)}"
    return {
        "row_id": row_id,
        "parent_row_id": row_id,
        "bank_id": bank_id,
        "source": model_label,
        "model_id": model_label,
        "exact_version": model_label,
        "condition_id": condition,
        "nuisance_condition_id": condition,
        "wrapper_id": condition,
        "wrapper_transport": wrapper_transport or ("manual_import" if condition == "manual" else "clean"),
        "provider": "manual" if condition == "manual" else provider,
        "challenge_id": challenge_id,
        "task_index": 0,
        "requested_count": expected_count,
        "parsed_count": len(numbers),
        "strict_threshold": threshold,
        "strict_valid": len(numbers) >= threshold,
        "temperature": temperature,
        "reasoning_effort": "unknown",
        "prompt_key": CANONICAL_SUITE_PROMPT_KEYS.get(challenge_id, f"{condition}::{challenge_id}"),
        "config_id": "enrollment",
        "prompt": prompt,
        "base_prompt": base_prompt,
        "system_prompt": system_prompt,
        "user_prefix": user_prefix,
        "text": text,
        "error": None,
        "collected_at": datetime.now(timezone.utc).isoformat(),
    }


def append_rows(rows: list[dict], data_file: Path = DATA_FILE) -> None:
    with data_file.open("a", encoding="utf-8") as handle:
        for row in rows:
            handle.write(json.dumps(row, ensure_ascii=False) + "\n")


def rebuild_bank(data_file: Path = DATA_FILE, bank_file: Path = BANK_FILE) -> dict:
    previous = json.loads(bank_file.read_text(encoding="utf-8")) if bank_file.exists() else None
    bank = build_bank(read_rows(data_file), previous["calibration"] if previous else None)
    bank_file.write_text(json.dumps(bank, ensure_ascii=False, separators=(",", ":")) + "\n", encoding="utf-8")
    return bank


def enroll_manual(
    model_label: str,
    pasted: str,
    data_file: Path = DATA_FILE,
    bank_file: Path = BANK_FILE,
    bank_id: str = "reference-bank",
) -> dict:
    blocks = [
        block.strip()
        for block in re.split(r"(?m)^\s*===OUTPUT===\s*$", pasted)
        if block.strip()
    ]
    rows = [
        make_row(
            model_label=model_label,
            text=block,
            condition="manual",
            challenge_id=f"manual-{secrets.token_hex(6)}",
            bank_id=bank_id,
        )
        for block in blocks
    ]
    accepted = [row for row in rows if row["strict_valid"]]
    append_rows(accepted, data_file)
    bank = rebuild_bank(data_file, bank_file)
    return {
        "submitted": len(rows),
        "accepted": len(accepted),
        "rejected": len(rows) - len(accepted),
        "parsed_numbers": [row["parsed_count"] for row in rows],
        "bank": bank_summary(bank),
    }


def completion_url(base_url: str, api_format: str = "openai") -> str:
    normalized = base_url.rstrip("/")
    if api_format == "anthropic":
        if normalized.endswith("/messages"):
            return normalized
        if normalized.endswith("/v1"):
            return normalized + "/messages"
        return normalized + "/v1/messages"
    if normalized.endswith("/chat/completions"):
        return normalized
    if normalized.endswith("/v1"):
        return normalized + "/chat/completions"
    return normalized + "/v1/chat/completions"


def _looks_like_waf_block(text: str) -> bool:
    lowered = text.lower()
    return any(
        marker in lowered
        for marker in ("cloudflare", "just a moment", "cf-ray", "access denied", "attention required")
    )


def _compact_upstream_error(details: str, fallback: str) -> str:
    text = (details or fallback or "").strip()
    if not text:
        return "上游接口返回错误"
    if _looks_like_waf_block(text):
        return (
            "请求被上游网关拦截（Cloudflare/WAF 拦截页）。"
            "请确认 base_url 指向 API 端点而非网页地址、API Key 有效，"
            "或该服务是否限制当前网络/IP"
        )
    if text.startswith("<") or "{" not in text and "html" in text.lower():
        return text[:200]
    try:
        payload = json.loads(text)
        if isinstance(payload, dict):
            error = payload.get("error")
            if isinstance(error, dict):
                return str(error.get("message") or error)
            if error:
                return str(error)
            return json.dumps(payload, ensure_ascii=False)[:500]
    except (json.JSONDecodeError, TypeError, ValueError):
        pass
    return text[:500]


def _iter_completion(
    base_url: str,
    api_key: str,
    api_model: str,
    prompt: str,
    temperature: float | None,
    api_format: str,
    system_prompt: str = "",
    stream: bool = False,
    cancel: Event | None = None,
) -> Iterator[str]:
    if api_format == "anthropic":
        body_data = {
            "model": api_model,
            "max_tokens": 4096,
            "messages": [{"role": "user", "content": prompt}],
        }
        if system_prompt:
            body_data["system"] = system_prompt
        headers = {
            "x-api-key": api_key,
            "Authorization": f"Bearer {api_key}",
            "anthropic-version": "2023-06-01",
            "Content-Type": "application/json",
            "Accept": "application/json",
            "User-Agent": upstream_user_agent(),
        }
    else:
        body_data = {
            "model": api_model,
            "messages": [
                *([{"role": "system", "content": system_prompt}] if system_prompt else []),
                {"role": "user", "content": prompt},
            ],
        }
        headers = {
            "Authorization": f"Bearer {api_key}",
            "Content-Type": "application/json",
            "Accept": "application/json",
            "User-Agent": upstream_user_agent(),
        }
    if temperature is not None:
        body_data["temperature"] = temperature
    body_data["stream"] = stream
    if stream:
        headers["Accept"] = "text/event-stream"
    body = json.dumps(body_data).encode("utf-8")
    url = completion_url(base_url, api_format)
    payload = None
    emitted = False
    for attempt in range(1, MAX_ATTEMPTS + 1):
        if cancel is not None and cancel.is_set():
            raise CancelledError("测试已停止")
        request = urllib.request.Request(url, data=body, headers=headers, method="POST")
        try:
            with urllib.request.urlopen(request, timeout=240) as response:
                if stream:
                    if "text/event-stream" not in response.headers.get("Content-Type", ""):
                        raise RuntimeError("上游未返回流式响应，可关闭流式输出后重试")
                    for text in completion_deltas(response, api_format):
                        if cancel is not None and cancel.is_set():
                            raise CancelledError("测试已停止")
                        emitted = True
                        yield text
                    return
                payload = json.loads(response.read().decode("utf-8"))
            break
        except urllib.error.HTTPError as error:
            with error:
                details = error.read().decode("utf-8", errors="replace").strip()
            message = _compact_upstream_error(details, error.reason)
            retried = f"（已自动重试 {attempt - 1} 次）" if attempt > 1 else ""
            logger.warning("upstream_http_error format=%s attempt=%s status=%s", api_format, attempt, error.code)
            if attempt < MAX_ATTEMPTS and error.code in RETRYABLE_STATUS:
                delay = RETRY_BASE_DELAY * attempt + random.uniform(0, 0.5)
                if cancel is not None:
                    cancel.wait(delay)
                else:
                    time.sleep(delay)
                continue
            raise RuntimeError(f"HTTP {error.code}: {message}{retried}") from error
        except urllib.error.URLError as error:
            reason = getattr(error, "reason", str(error))
            logger.warning("upstream_connection_error format=%s attempt=%s emitted=%s", api_format, attempt, emitted)
            if attempt < MAX_ATTEMPTS and not emitted:
                delay = RETRY_BASE_DELAY * attempt + random.uniform(0, 0.5)
                if cancel is not None:
                    cancel.wait(delay)
                else:
                    time.sleep(delay)
                continue
            retried = f"（已自动重试 {attempt - 1} 次）" if attempt > 1 else ""
            raise RuntimeError(f"无法连接接口：{reason}{retried}") from error
    if api_format == "anthropic":
        content = "".join(
            block.get("text", "")
            for block in payload["content"]
            if block.get("type") == "text"
        )
        stop_reason = payload.get("stop_reason")
        if stop_reason == "refusal":
            raise RuntimeError("模型拒绝生成，本次回答不计入")
        if stop_reason == "max_tokens":
            raise RuntimeError("回答因 max_tokens 截断，本次回答不计入")
    else:
        choice = payload["choices"][0]
        content = choice["message"]["content"]
        if isinstance(content, list):
            content = "".join(part.get("text", "") for part in content)
        if choice.get("finish_reason") in {"length", "content_filter"}:
            raise RuntimeError(f"回答未正常完成（{choice['finish_reason']}），本次回答不计入")
    yield str(content)


def iter_completion(
    base_url: str,
    api_key: str,
    api_model: str,
    prompt: str,
    temperature: float | None,
    api_format: str = "auto",
    system_prompt: str = "",
    stream: bool = False,
    cancel: Event | None = None,
) -> Iterator[str]:
    formats = ("openai", "anthropic") if api_format == "auto" else (api_format,)
    errors = []
    for candidate in formats:
        emitted = False
        try:
            for text in _iter_completion(
                base_url, api_key, api_model, prompt, temperature, candidate, system_prompt, stream, cancel
            ):
                emitted = True
                yield text
            return
        except RuntimeError as error:
            message = str(error).replace(api_key, "[已隐藏]") if api_key else str(error)
            logger.warning("completion_failed format=%s stream=%s emitted=%s error=%s", candidate, stream, emitted, message)
            # 已向页面输出正文后不能切换协议并拼接另一个回答。
            if emitted or api_format != "auto":
                raise
            errors.append(f"{candidate}: {error}")
    raise RuntimeError("接口格式自动探测失败；" + "；".join(errors))


def request_completion(
    base_url: str,
    api_key: str,
    api_model: str,
    prompt: str,
    temperature: float | None,
    api_format: str = "auto",
    system_prompt: str = "",
    stream: bool = False,
    cancel: Event | None = None,
) -> str:
    return "".join(iter_completion(
        base_url, api_key, api_model, prompt, temperature, api_format, system_prompt, stream, cancel
    ))


def iter_test_events(
    base_url: str,
    api_key: str,
    api_model: str,
    temperature: float | None,
    bank: dict,
    api_format: str = "openai",
    stream: bool = False,
    cancel: Event | None = None,
    concurrency: int = 1,
) -> Iterator[dict]:
    """逐个产出测试进度事件，最后产出 result。

    concurrency > 1 时多个挑战同时请求，事件按到达顺序产出，delta 带 attempt 区分来源；
    进行中的请求数加已有效回答数不超过目标数，避免多花请求。
    """
    target_count = 3
    max_attempts = 6
    worker_limit = max(1, min(int(concurrency), max_attempts))
    challenges = generate_challenges(max_attempts)
    outputs: list[dict] = []
    errors: list[str] = []
    attempted = 0
    # 工作线程把事件放入队列，由生成器所在线程统一产出；stop 在外部取消或调用方关闭生成器时通知工作线程。
    messages: queue.Queue = queue.Queue()
    stop = Event()

    def cancelled() -> bool:
        return cancel is not None and cancel.is_set()

    def run_probe(attempt: int, challenge: dict) -> None:
        output = None
        try:
            parts = []
            with closing(iter_completion(
                base_url,
                api_key,
                api_model,
                challenge["prompt"],
                temperature,
                api_format,
                stream=stream,
                cancel=stop,
            )) as chunks:
                for text in chunks:
                    parts.append(text)
                    if stream:
                        messages.put((None, {"type": "delta", "attempt": attempt, "text": text}))
            text = "".join(parts)
            minimum = max(80, math.ceil(challenge["expected_count"] * 0.55))
            parsed_count = len(parse_numbers(text))
            if parsed_count >= minimum:
                output = {"text": text, "expected_count": challenge["expected_count"]}
                error = None
            else:
                error = f"有效数字不足：{parsed_count}/{minimum}"
            event = {"type": "challenge_result", "attempt": attempt, "accepted": output is not None,
                     "parsed_numbers": parsed_count, "minimum_numbers": minimum}
        except CancelledError:
            error, event = None, None
        except Exception as error_value:
            error = str(error_value)
            event = {"type": "challenge_error", "attempt": attempt, "error": error}
        messages.put(((output, error), event))

    with ThreadPoolExecutor(max_workers=worker_limit, thread_name_prefix="modeltrace-test") as pool:
        try:
            next_index = 0
            running = 0
            while True:
                if cancelled():
                    raise CancelledError("测试已停止")
                while next_index < max_attempts and running < worker_limit and len(outputs) + running < target_count:
                    attempt = next_index + 1
                    yield {"type": "challenge", "attempt": attempt, "target": target_count, "max_attempts": max_attempts}
                    pool.submit(run_probe, attempt, challenges[next_index])
                    next_index += 1
                    running += 1
                if running == 0:
                    break
                try:
                    # 定时醒来检查外部取消，避免一直阻塞在慢请求上。
                    done, event = messages.get(timeout=0.5)
                except queue.Empty:
                    continue
                if done is not None:
                    running -= 1
                    output, error = done
                    if output is not None:
                        outputs.append(output)
                    elif error is not None:
                        errors.append(error)
                    if event is not None:
                        attempted += 1
                if event is not None:
                    yield event
        finally:
            stop.set()
    if cancelled():
        raise CancelledError("测试已停止")
    if not outputs:
        raise ValueError("没有获得可分析输出。" + "；".join(errors))
    result = analyze_global_outputs(outputs, bank)
    result["api_test"] = {
        "requested": target_count,
        "attempted": attempted,
        "max_attempts": max_attempts,
        "received": len(outputs),
        "concurrency": worker_limit,
        "errors": errors,
    }
    yield {"type": "result", "result": result}


def test_automatic(
    base_url: str,
    api_key: str,
    api_model: str,
    temperature: float | None,
    bank: dict,
    api_format: str = "openai",
    stream: bool = False,
    cancel: Event | None = None,
    concurrency: int = 3,
) -> dict:
    events = iter_test_events(base_url, api_key, api_model, temperature, bank, api_format, stream, cancel, concurrency)
    for event in events:
        if event["type"] == "result":
            return event["result"]
    raise RuntimeError("测试未返回结果")


def enroll_automatic(
    base_url: str,
    api_key: str,
    api_model: str,
    model_label: str,
    sample_count: int,
    temperature: float | None,
    api_format: str = "openai",
    data_file: Path = DATA_FILE,
    bank_file: Path = BANK_FILE,
    bank_id: str = "reference-bank",
    provider: str = "api",
) -> dict:
    suite = fingerprint_suite()
    if sample_count < 3 or sample_count > len(suite):
        raise ValueError(f"采集回答数必须在 3 到 {len(suite)} 之间")
    selected = [suite[int(index * len(suite) / sample_count)] for index in range(sample_count)]
    rows = []
    errors = []

    def collect(task: dict) -> tuple[dict | None, list[str]]:
        task_errors = []
        base_prompt = task["prompt"]
        prompt = base_prompt
        if task["user_prefix"]:
            prompt = task["user_prefix"] + "\n\nFinal task:\n" + prompt
        system_prompt = task["system"]
        for _ in range(2):
            try:
                text = request_completion(
                    base_url,
                    api_key,
                    api_model,
                    prompt,
                    temperature,
                    api_format,
                    system_prompt,
                )
                row = make_row(
                    model_label=model_label,
                    text=text,
                    condition=task["condition"],
                    challenge_id=task["challenge_id"],
                    expected_count=task["expected_count"],
                    temperature=temperature if temperature is not None else "provider_default",
                    bank_id=bank_id,
                    wrapper_transport=task["transport"],
                    provider=provider,
                    prompt=prompt,
                    base_prompt=base_prompt,
                    system_prompt=system_prompt,
                    user_prefix=task["user_prefix"],
                )
                if row["strict_valid"]:
                    return row, task_errors
                task_errors.append(
                    f"{task['challenge_id']} 有效数字不足：{row['parsed_count']}/{row['strict_threshold']}"
                )
            except Exception as error:
                task_errors.append(f"{task['challenge_id']}: {error}")
        return None, task_errors

    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = [pool.submit(collect, task) for task in selected]
        for future in as_completed(futures):
            row, task_errors = future.result()
            errors.extend(task_errors)
            if row is not None:
                rows.append(row)
    accepted = [row for row in rows if row["strict_valid"]]
    if not accepted:
        raise ValueError("没有获得可用回答，指纹库未修改")
    append_rows(accepted, data_file)
    bank = rebuild_bank(data_file, bank_file)
    return {
        "requested": sample_count,
        "received": len(accepted),
        "accepted": len(accepted),
        "rejected": sample_count - len(accepted),
        "errors": errors,
        "bank": bank_summary(bank),
    }
