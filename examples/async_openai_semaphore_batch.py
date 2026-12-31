"""Production AsyncOpenAI Batch Runner (Semaphore + 429/5xx Retry + Pydantic + JSONL Checkpointing).

Works with any OpenAI-compatible LLM endpoint (including DeepSeek V4.1 Flash, DeepSeek V4 Pro,
Qwen3 Coder Plus, GLM-5.3, Kimi K3.1 Pro, Doubao Pro, MiniMax M3, and MiMo V2.5 Pro).
Interactive token-burn calculator & config generators:
https://mostafamh7136-cell.github.io/ai-coding-agent-21-llm-playbook/

Usage:
    export OPENAI_BASE_URL="https://your-openai-compatible-endpoint/v1"
    export OPENAI_API_KEY="your-api-key"
    export MODEL_NAME="deepseek-v4.1-flash"
    python examples/async_openai_semaphore_batch.py
"""
from __future__ import annotations

import asyncio
import json
import os
import random
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional

from openai import APIConnectionError, APIStatusError, AsyncOpenAI, RateLimitError
from pydantic import BaseModel, Field, ValidationError


class CodeReviewResult(BaseModel):
    """Strict JSON schema so broken model output never corrupts your downstream pipeline."""

    summary: str = Field(..., min_length=5)
    risk_level: str = Field(..., pattern="^(low|medium|high)$")
    action_items: List[str] = Field(default_factory=list)


RETRYABLE_STATUS_CODES = {408, 429, 500, 502, 503, 504}


def load_completed_ids(checkpoint_path: Path) -> set[str]:
    """Resume safely after crashes by skipping items already written to JSONL."""
    if not checkpoint_path.exists():
        return set()
    done: set[str] = set()
    for line in checkpoint_path.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        try:
            record = json.loads(line)
            if "id" in record:
                done.add(str(record["id"]))
        except json.JSONDecodeError:
            continue
    return done


def append_jsonl(path: Path, record: Dict[str, Any]) -> None:
    with path.open("a", encoding="utf-8") as f:
        f.write(json.dumps(record, ensure_ascii=False) + "\n")


async def call_with_retry(
    client: AsyncOpenAI,
    model: str,
    prompt: str,
    max_attempts: int = 5,
    base_delay: float = 0.8,
) -> CodeReviewResult:
    """Retry strictly on HTTP 429 / 5xx / transient network errors with jittered backoff."""
    last_error: Optional[Exception] = None
    for attempt in range(1, max_attempts + 1):
        try:
            resp = await client.chat.completions.create(
                model=model,
                temperature=0.1,
                response_format={"type": "json_object"},
                messages=[
                    {
                        "role": "system",
                        "content": (
                            "Return ONLY valid JSON matching: "
                            '{"summary": str, "risk_level": "low"|"medium"|"high", "action_items": [str]}'
                        ),
                    },
                    {"role": "user", "content": prompt},
                ],
            )
            raw = (resp.choices[0].message.content or "").strip()
            return CodeReviewResult.model_validate_json(raw)
        except (RateLimitError, APIConnectionError) as exc:
            last_error = exc
        except APIStatusError as exc:
            if exc.status_code not in RETRYABLE_STATUS_CODES:
                raise
            last_error = exc
        except ValidationError as exc:
            # One-time validation issue — retry carefully up to max_attempts
            last_error = exc

        if attempt < max_attempts:
            jitter = random.uniform(0.0, 0.35)
            await asyncio.sleep(base_delay * (2 ** (attempt - 1)) + jitter)

    assert last_error is not None
    raise last_error


async def run_batch(
    items: Iterable[Dict[str, str]],
    checkpoint_path: Path,
    concurrency: int = 10,
    model: str = "deepseek-v4.1-flash",
) -> Dict[str, int]:
    """Bounded concurrency via asyncio.Semaphore + return_exceptions=True isolation."""
    base_url = os.environ.get("OPENAI_BASE_URL")
    api_key = os.environ.get("OPENAI_API_KEY")
    if not api_key:
        raise RuntimeError("Set OPENAI_API_KEY before running.")

    completed = load_completed_ids(checkpoint_path)
    pending = [item for item in items if str(item["id"]) not in completed]
    if not pending:
        return {"skipped": len(completed), "succeeded": 0, "failed": 0}

    sem = asyncio.Semaphore(concurrency)
    write_lock = asyncio.Lock()
    client = AsyncOpenAI(base_url=base_url, api_key=api_key, timeout=60.0)

    async def worker(item: Dict[str, str]) -> str:
        async with sem:
            parsed = await call_with_retry(client, model=model, prompt=item["prompt"])
            record = {"id": item["id"], "status": "ok", "result": parsed.model_dump()}
            async with write_lock:
                append_jsonl(checkpoint_path, record)
            return str(item["id"])

    try:
        results = await asyncio.gather(*(worker(it) for it in pending), return_exceptions=True)
    finally:
        await client.close()

    succeeded = 0
    failed = 0
    for item, res in zip(pending, results):
        if isinstance(res, Exception):
            failed += 1
            append_jsonl(
                checkpoint_path,
                {"id": item["id"], "status": "error", "error": f"{type(res).__name__}: {res}"},
            )
        else:
            succeeded += 1

    return {"skipped": len(completed), "succeeded": succeeded, "failed": failed}


if __name__ == "__main__":
    sample_jobs = [
        {"id": "job-1", "prompt": "Review retry logic that retries HTTP 401 blindly in a loop."},
        {"id": "job-2", "prompt": "Review a SQL query using string interpolation for user_id."},
    ]
    out = Path("batch_results.jsonl")
    model_name = os.environ.get("MODEL_NAME", "deepseek-v4.1-flash")
    stats = asyncio.run(run_batch(sample_jobs, out, concurrency=10, model=model_name))
    print("Batch finished:", stats)
