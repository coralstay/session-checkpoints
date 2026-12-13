---
title: Checkpoint JSON Schema (v1) & Derived Markdown Spec
description: checkpoints/<agent>/<repo-slug>/CURRENT.json 단일 정본 스키마와 파생 CURRENT.md 동기화 규격
status: draft
created_date: '2026-12-13'
updated_date: '2026-12-13'
authors:
  - ai-antigravity
license: AGPL-3.0-only
---
<!--
[왜] Antigravity, Claude Code, 외부 자동화 스크립트가 동일한 JSON 계약을 통해 체크포인트를 안전하게 생성·패치·비교·검증할 수 있도록 schema_version=1 규격을 문서화한다.
[동작] CURRENT.json 필수/선택 필드, tasks[] 작업 ID 규격(T01..), git_snapshot 구조, 파생 CURRENT.md 동기화 검증 규칙, 시크릿 차단 목록을 정의한다.
[확인] ckpt_core/schema.py, tests/test_core_operations.py, ck validate --strict 통과로 규격 일치를 확인한다.
[한계] schema_version=1 스칼라 문자열 메타데이터(meta: dict[str, str])와 평면 작업 목록(tasks[])을 기준으로 한다.
-->

# 체크포인트 단일 정본 스키마 (`CURRENT.json` · `schema_version: 1`)

## 1. 파일 배치 규격

- 단일 정본: `checkpoints/<agent>/<repo-slug>/CURRENT.json`
- 파생 뷰: `checkpoints/<agent>/<repo-slug>/CURRENT.md` (`ck render`로 결정론적 재생성)
- 이력 보관: `checkpoints/<agent>/<repo-slug>/history/<YYYY-MM-DDTHHMMSSZ>.json`
- 허용 `<agent>`: `antigravity`, `claude`, `claude-other`, `human`
- 허용 `<repo-slug>`: `^[a-z0-9][a-z0-9_-]{0,80}$` (`.bak` 접미사 금지)

## 2. `CURRENT.json` 필드 명세

| 필드 | 타입 | 필수 | 설명 |
| :--- | :--- | :---: | :--- |
| `schema_version` | `int` | O | 현재 `1` 고정 |
| `agent` | `string` | O | 허용 에이전트(폴더명과 일치 필수) |
| `repo_slug` | `string` | O | 저장소/캠페인 슬러그(폴더명과 일치 필수) |
| `title` | `string` | O | 체크포인트 제목 |
| `state` | `string` | O | `active` / `paused` / `done` |
| `session_id` | `string` | O | 재개용 세션 ID (없으면 `"none"`) |
| `target_path` | `string` | O | 대상 저장소 또는 작업 루트 절대 경로 |
| `detail_doc` | `string` | 선택 | 상세 감사/체크포인트 문서 절대 경로 |
| `next_prompt` | `string` | O | 다음 세션 재개 지시문 |
| `created_at` / `updated_at` | `string` | O | UTC `YYYY-MM-DDTHH:MM:SSZ` |
| `tasks` | `list[object]` | O | `{"id": "T01", "text": "...", "done": true/false}` |
| `git_snapshot` | `object \| null` | 선택 | `{"branch", "head_sha", "dirty_count", "captured_at"}` |
| `meta` | `dict[str, str]` | 선택 | 필터링·자동화용 사용자 정의 키-값 |
| `notes` | `string` | 선택 | 안전 경계 및 부가 메모 |

## 3. 검증 및 보안 불변식 (`ck validate --strict`)

1. `CURRENT.json` 스키마·필수 필드·고유 작업 ID(`T\d{2,4}`)·폴더 일치 검증
2. `CURRENT.md`가 `render_checkpoint_markdown(CURRENT.json)`과 바이트 단위로 일치(`E_MD_DRIFT` 차단)
3. 개인키·토큰(`ghp_`, `github_pat_`, `sk-`, `AKIA`, `xoxb-`, `AIza`) 탐지 시 저장·검증 즉시 실패(`E_SECRET`)
4. 심볼릭 링크 경로(`CWE-59`), 상위 경로 순회(`CWE-22`), 대소문자 무관 `*.bak` 격리 경로 차단
