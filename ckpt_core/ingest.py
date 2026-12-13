# ---
# title: ckpt_core/ingest.py
# description: agy/claude json·stream-json 파이프 출력 파서 및 안전한 명령 조립기 (L0 Zero I/O)
# authors: [ai-antigravity]
# license: AGPL-3.0-only
# status: draft
# created_date: '2026-12-13'
# updated_date: '2026-12-13'
# ---
# [왜] agy와 claude의 -p --output-format json|stream-json 출력을 표준입력 파이프로 직접 받아
#   체크포인트로 저장할 때, 두 CLI의 래퍼 포맷 차이와 마크다운 펜스·오류 응답·명령 인젝션(CWE-78)을
#   순수 함수형 코어에서 방어적으로 정규화하기 위해 만들었다.
# [동작] 입력: stdin 원문 문자열(단일 JSON / NDJSON stream-json / 펜스 JSON) 또는 실행 인자 →
#   처리: 오류 래퍼 거부, session_id/conversation_id 추출, 구조화 체크포인트 필드 검증,
#   셸 보간 없는 argv 리스트 조립 → 출력: IngestedPayload 또는 안전한 subprocess argv 목록.
# [확인] tests/test_pipe_and_launch.py의 agy/claude 픽스처·오류·펜스·명령 조립 테스트,
#   ruff check --no-cache, arch-fitness.py --strict, source-header lint --strict 통과.
# [한계] LLM이 생성한 출력에서 agent·repo_slug·target_path는 의도적으로 무시하고 로컬 repos.tsv·CLI 컨텍스트만 신뢰한다.
"""Pure functional parser for agy/claude JSON/NDJSON pipe output and safe argv builders."""

from __future__ import annotations

import json
from collections.abc import Iterator
from dataclasses import dataclass
from typing import Any

from ckpt_core.schema import ALLOWED_STATES, validate_state_name

SESSION_ID_KEYS: tuple[str, ...] = ("session_id", "sessionId", "conversation_id", "conversationId")
ERROR_STATUS_VALUES: frozenset[str] = frozenset({"ERROR", "FAILED", "FAILURE", "TIMEOUT"})
PAYLOAD_WRAPPER_KEYS: tuple[str, ...] = (
    "structured_output",
    "structuredOutput",
    "result",
    "response",
    "output",
    "text",
)

DEFAULT_SUMMARIZE_PROMPT = (
    "지금까지 진행한 이 저장소 작업을 다음 세션에서 바로 이어갈 수 있도록 "
    "지정된 JSON 스키마에 맞춰 간결하고 사실 중심으로 요약해 줘. "
    "비밀키·토큰·개인정보는 절대 포함하지 마."
)


@dataclass(frozen=True)
class IngestedPayload:
    """Normalized checkpoint fields extracted from an agent pipe stream."""

    title: str
    state: str
    done_items: tuple[str, ...]
    todo_items: tuple[str, ...]
    next_prompt: str
    notes: str = ""
    meta: tuple[tuple[str, str], ...] = ()
    detected_session_id: str = ""


def _parse_raw_objects(raw_text: str) -> list[dict[str, Any]]:
    """Parse raw text as single JSON object, NDJSON events, or markdown fenced JSON."""
    stripped = raw_text.strip()
    if not stripped:
        raise ValueError("파이프 입력(stdin)이 비어 있습니다.")
    try:
        loaded = json.loads(stripped)
        if isinstance(loaded, dict):
            return [loaded]
        raise TypeError("JSON 최상위는 객체여야 합니다.")
    except json.JSONDecodeError:
        pass
    events = _try_parse_ndjson(stripped)
    if events:
        return events
    fenced = _extract_json_object_from_text(stripped)
    if fenced is not None:
        return [fenced]
    raise ValueError("파이프 입력에서 유효한 JSON 또는 stream-json 이벤트를 찾지 못했습니다.")


def _try_parse_ndjson(stripped: str) -> list[dict[str, Any]]:
    """Parse newline-delimited JSON objects when every non-empty line is a JSON dict."""
    events: list[dict[str, Any]] = []
    for raw_line in stripped.splitlines():
        clean_line = raw_line.strip()
        if not clean_line:
            continue
        try:
            parsed = json.loads(clean_line)
        except json.JSONDecodeError:
            return []
        if not isinstance(parsed, dict):
            return []
        events.append(parsed)
    return events


def _iter_fenced_blocks(text_content: str) -> Iterator[str]:
    """Yield markdown fenced code block bodies in strict O(n) linear time (no regex ReDoS)."""
    cursor = 0
    total_length = len(text_content)
    while cursor < total_length:
        fence_start = text_content.find("```", cursor)
        if fence_start < 0:
            break
        line_end = text_content.find("\n", fence_start + 3)
        if line_end < 0:
            break
        body_start = line_end + 1
        fence_end = text_content.find("```", body_start)
        if fence_end < 0:
            break
        yield text_content[body_start:fence_end].strip()
        cursor = fence_end + 3


def _extract_json_object_from_text(text_content: str) -> dict[str, Any] | None:
    """Extract a JSON object from plain JSON text or ```json ... ``` markdown fence."""
    trimmed = text_content.strip()
    if trimmed.startswith("{") and trimmed.endswith("}"):
        try:
            parsed = json.loads(trimmed)
            if isinstance(parsed, dict):
                return parsed
        except json.JSONDecodeError:
            pass
    for block_body in _iter_fenced_blocks(text_content):
        if not block_body.startswith("{"):
            continue
        try:
            parsed = json.loads(block_body)
            if isinstance(parsed, dict):
                return parsed
        except json.JSONDecodeError:
            continue
    return None


def _extract_session_id_from_events(events: list[dict[str, Any]]) -> str:
    """Scan JSON/NDJSON events for a non-empty session or conversation identifier."""
    for event in reversed(events):
        for key_name in SESSION_ID_KEYS:
            candidate = event.get(key_name)
            if isinstance(candidate, str) and candidate.strip():
                return candidate.strip()
    return ""


def _check_error_envelopes(events: list[dict[str, Any]]) -> None:
    """Reject agent CLI error envelopes Fail-Closed so broken runs never overwrite state."""
    for event in events:
        status_upper = str(event.get("status", "")).strip().upper()
        if (
            event.get("is_error") is True
            or event.get("type") == "error"
            or status_upper in ERROR_STATUS_VALUES
        ):
            detail = str(event.get("result") or event.get("error") or event.get("message") or "")
            raise ValueError(f"에이전트 CLI가 오류 응답을 반환했습니다: {detail or 'unknown error'}")


def _unwrap_checkpoint_dict(event: dict[str, Any]) -> dict[str, Any] | None:
    """Extract inner structured checkpoint dictionary from an agent envelope or raw dict."""
    if "title" in event and "next_prompt" in event:
        return event
    for wrapper_key in PAYLOAD_WRAPPER_KEYS:
        inner = event.get(wrapper_key)
        if isinstance(inner, dict) and "title" in inner and "next_prompt" in inner:
            return inner
        if isinstance(inner, str) and inner.strip():
            extracted = _extract_json_object_from_text(inner)
            if extracted is not None and "title" in extracted:
                return extracted
    return None


def _select_checkpoint_dict(events: list[dict[str, Any]]) -> dict[str, Any]:
    """Select the last event containing a structured checkpoint payload."""
    for event in reversed(events):
        candidate = _unwrap_checkpoint_dict(event)
        if candidate is not None:
            return candidate
    raise ValueError(
        "에이전트 출력에서 체크포인트 JSON(title, next_prompt)을 찾을 수 없습니다. "
        "--json-schema 옵션을 함께 사용하세요."
    )


def _coerce_string_list(raw_value: Any, field_name: str) -> tuple[str, ...]:
    """Coerce an optional JSON array of strings into a clean tuple."""
    if raw_value is None:
        return ()
    if not isinstance(raw_value, list):
        raise TypeError(f"{field_name} 필드는 문자열 배열이어야 합니다.")
    cleaned = [str(item).strip() for item in raw_value if str(item).strip()]
    return tuple(cleaned)


def _coerce_meta_dict(raw_meta: Any) -> tuple[tuple[str, str], ...]:
    """Coerce optional flat metadata dictionary into sorted string pairs."""
    if raw_meta is None:
        return ()
    if not isinstance(raw_meta, dict):
        raise TypeError("meta 필드는 JSON 객체여야 합니다.")
    pairs: list[tuple[str, str]] = []
    for meta_key in sorted(raw_meta.keys()):
        cleaned_key = str(meta_key).strip()
        if cleaned_key:
            pairs.append((cleaned_key, str(raw_meta[meta_key]).strip()))
    return tuple(pairs)


def parse_agent_pipe_output(raw_text: str) -> IngestedPayload:
    """Parse agy/claude json, stream-json, or fenced JSON output into IngestedPayload."""
    events = _parse_raw_objects(raw_text)
    _check_error_envelopes(events)
    detected_session = _extract_session_id_from_events(events)
    payload = _select_checkpoint_dict(events)
    title = str(payload.get("title", "")).strip()
    next_prompt = str(payload.get("next_prompt", "")).strip()
    if not title or not next_prompt:
        raise ValueError("추출된 체크포인트에 필수 필드(title, next_prompt)가 비어 있습니다.")
    raw_state = str(payload.get("state", "paused")).strip()
    safe_state = validate_state_name(raw_state) if raw_state in ALLOWED_STATES else "paused"
    return IngestedPayload(
        title=title,
        state=safe_state,
        done_items=_coerce_string_list(payload.get("done_items"), "done_items"),
        todo_items=_coerce_string_list(payload.get("todo_items"), "todo_items"),
        next_prompt=next_prompt,
        notes=str(payload.get("notes", "")).strip(),
        meta=_coerce_meta_dict(payload.get("meta")),
        detected_session_id=detected_session,
    )


def resolve_cli_binary_for_agent(agent: str) -> str:
    """Map checkpoint agent namespace to its interactive CLI executable name."""
    if agent == "antigravity":
        return "agy"
    if agent in ("claude", "claude-other"):
        return "claude"
    raise ValueError(f"자동 CLI 실행을 지원하지 않는 에이전트입니다: {agent!r}")


def build_extract_command(
    agent: str,
    *,
    session_id: str,
    schema_json_inline: str,
    prompt_text: str,
    continue_recent: bool,
) -> list[str]:
    """Build non-interactive print/JSON extraction argv for agy or claude (no shell)."""
    binary = resolve_cli_binary_for_agent(agent)
    argv = [binary]
    cleaned_session = session_id.strip()
    if cleaned_session and cleaned_session.lower() not in ("none", "auto"):
        argv.extend(["-r", cleaned_session])
    elif continue_recent:
        argv.append("-c")
    argv.extend([
        "-p",
        prompt_text,
        "--output-format",
        "json",
        "--json-schema",
        schema_json_inline,
    ])
    return argv


def build_launch_command(
    agent: str,
    *,
    session_id: str,
    initial_prompt: str,
    force_new: bool,
    new_claude_uuid: str = "",
) -> list[str]:
    """Build interactive TTY launch argv for agy or claude without losing terminal control."""
    binary = resolve_cli_binary_for_agent(agent)
    cleaned_session = session_id.strip()
    has_resumable = (not force_new) and bool(cleaned_session) and cleaned_session.lower() != "none"
    if binary == "agy":
        if has_resumable:
            return ["agy", "-r", cleaned_session]
        if initial_prompt.strip():
            return ["agy", "-i", initial_prompt.strip()]
        return ["agy"]
    argv = ["claude"]
    if has_resumable:
        argv.extend(["-r", cleaned_session])
    elif new_claude_uuid.strip():
        argv.extend(["--session-id", new_claude_uuid.strip()])
    if initial_prompt.strip():
        argv.append(initial_prompt.strip())
    return argv
