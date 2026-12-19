---
title: session-checkpoints
description: 다중 저장소 에이전트 세션 체크포인트를 CURRENT.json 단일 정본 + 자동 파생 CURRENT.md로 관리하는 프로그래머블 CLI 및 Python SDK
status: draft
created_date: '2026-12-13'
updated_date: '2026-12-19'
authors:
  - ai-antigravity
license: AGPL-3.0-only
---
<!--
[왜] 여러 저장소에 분산된 에이전트 작업 상태, 세션 식별자, Git 스냅샷, 남은 할 일을 사람과 스크립트·워크플로우·에이전트 모두가 프로그래밍 방식으로 조회·갱신·검증할 수 있도록 공개 도구 저장소와 엔진을 구축했다.
[동작] 로컬 `checkpoints/<에이전트>/<저장소-슬러그>/CURRENT.json`(단일 정본, `.gitignore` 격리)을 바운드 I/O와 원자적 쓰기로 갱신하고 파생 `CURRENT.md`를 결정론적으로 렌더링하며, `ck` CLI와 `ckpt_core.CheckpointRepository` Python SDK를 제공한다.
[확인] Python 3.14/3.9 `unittest`(메모리·버퍼·ReDoS·ENOSPC 테스트 포함), `ruff check --no-cache`, `arch-fitness.py --strict`, `source-header lint --strict`, `cli-audit --strict`, `ck validate --strict`로 검증한다.
[한계] 이 공개 저장소에는 도구 코드·스키마·테스트만 추적하며, 실제 로컬 체크포인트 데이터(`checkpoints/*/*`)는 `.gitignore`로 제외해 개인 경로·세션 식별자가 원격에 올라가지 않게 격리한다.
-->

# session-checkpoints (`ck 3.0`)

여러 저장소를 오가며 `Antigravity`(`agy`)와 `Claude Code`(`claude`)를 함께 쓸 때 사용하는 **프로그래머블 세션 체크포인트 도구**입니다.

> **데이터 격리 원칙**: 이 저장소는 공개 도구 코드·스키마·테스트만 추적합니다. 실제 로컬 체크포인트 데이터(`checkpoints/*/*`)는 `.gitignore`로 제외되어 개인 경로·세션 식별자·작업 메모가 GitHub에 올라가지 않습니다.

## 1. 일상 명령어 3개 (`ck`)

```bash
ck                     # 1) 보기 — 저장소 안이면 현재 상태, 밖이거나 -a면 전체 저장소 현황판
ck go                  # 2) 작업 — 담당 도구(agy/claude)로 이전 세션 이어서 실행
ck go --new            #    새 세션 열면서 저장된 다음 프롬프트까지 자동 주입 (복붙 없음)
ck save                # 3) 저장 — 직전 대화 자동 요약 + Git 스냅샷 + 이력 보관까지 1번에
ck save "한 줄 메모"   #    (옵션) 토큰 없이 한 줄 메모만 즉시 저장
```

## 2. 아키텍처 및 안전 경계

```mermaid
flowchart LR
    CLI["ck CLI (ckpt.py)<br/>here · go · save · ingest · query · validate"] --> Core["ckpt_core (Python 3.9+ 표준 라이브러리)<br/>io_bounds(64 KiB 청크·상한) · O(n) 펜스 스캐너"]
    Core -->|"O_NOFOLLOW · fsync · os.replace"| JSON["checkpoints/<agent>/<repo>/CURRENT.json<br/>(단일 정본 · .gitignore 격리)"]
    JSON --> MD["CURRENT.md (결정론적 파생 문서)"]
    JSON --> Hist["history/<UTC>.json (이력 스냅샷)"]
```

- **단일 정본(Single Source of Truth)**: `checkpoints/<agent>/<repo-slug>/CURRENT.json` (`schema_version: 1`)
- **자동 파생 문서**: `checkpoints/<agent>/<repo-slug>/CURRENT.md` (`source-header lint --strict` 호환, 결정론적 렌더링)
- **이력 스냅샷**: `checkpoints/<agent>/<repo-slug>/history/<UTC>.json` (`--archive-previous` 사용 시 자동 보관)
- **에이전트 물리 격리**: `antigravity/`, `claude/`, `claude-other/`, `human/` 네임스페이스 분리 + 소유권 경계 검증
- **메모리·버퍼 상한 및 보안 방벽** (`ckpt_core/io_bounds.py`, `ckpt_core/ingest.py`):
  - 파일·표준입력·서브프로세스 파이프 출력에 고정 청크(64 KiB) 및 바이트 상한(체크포인트 1 MiB, 매니페스트 2 MiB, 파이프·서브프로세스 8 MiB) 강제
  - 마크다운 코드 펜스 추출을 정규식 백트래킹 없는 O(n) 선형 스캐너로 구현(ReDoS 차단)
  - `O_NOFOLLOW` + 동일 디렉터리 임시 파일 `fsync` + `os.replace` 원자적 쓰기(`ENOSPC` 시 임시 파일 자동 회수)
  - 개인키·토큰 패턴 탐지 시 저장·검증 즉시 거부(Fail-Closed)

### 저장소 구조

```text
session-checkpoints/
├── ckpt.py                # 실행 진입점 (~/githubs/bin/ck 심볼릭 링크 대상)
├── ckpt_core/             # 바운드 I/O · 원자 쓰기 · 에이전트 격리 · 쿼리 · 렌더링 코어 패키지
├── schemas/               # 체크포인트 JSON Schema 계약
├── SCHEMA.md              # 체크포인트 스키마·필드 명세
├── tests/                 # 메모리·버퍼·ReDoS·ENOSPC·CLI 계약 단위 테스트
└── docs/docsync/          # docsync 사실 원장 및 증거 매니페스트
```

## 3. 확장·프로그래머블 사용법 (`ck`)

```bash
# 현재 저장소 상태 확인 및 대화형 실행
cd ~/githubs/my-repo
ck here                                  # 현재 저장소 체크포인트 + 실시간 Git 상태
ck go --new                              # 새 세션 + 저장된 다음 지시문 자동 주입
ck launch --auto-snap                    # 종료(Ctrl+D) 시 직전 대화 자동 요약 저장

# 순수 Unix 파이프 조합 (배치·자동화용)
agy -c -p "$(ck prompt)" --output-format json --json-schema "$(ck schema)" | ck ingest
claude -c -p "$(ck prompt)" --output-format json --json-schema "$(ck schema)" | ck ingest

# 전 저장소 현황판 및 조건 필터링 파이프라인 (table / json / ndjson)
ck workspace --only-dirty --agent antigravity
ck workspace --only-missing --format ndjson | jq -r '.relative_path'
ck query --status paused --has-todo --format ndjson | jq -r '"\(.repo_slug): \(.next_prompt)"'

# 상태 전이·배치 반영·검증
ck tick my-repo T01 --archive-previous
ck add-todo my-repo "추가 회귀 점검"
ck patch my-repo --state active --capture-git
ck diff my-repo
cat batch.ndjson | ck apply --from-json - --archive-previous --format json
ck validate --strict --stale-days 30
```

## 4. Python 소프트웨어 개발 키트(Software Development Kit)

```python
from pathlib import Path
from ckpt_core import CheckpointPatch, CheckpointRepository, QueryCriteria

repository = CheckpointRepository(Path.home() / "githubs" / "session-checkpoints" / "checkpoints")
open_items = repository.query(QueryCriteria(agent="antigravity", status="open", has_todo=True))
repository.tick_task("my-repo", "T01", done=True, archive_previous=True)
repository.patch("my-repo", CheckpointPatch(state="active"), capture_git=True)
```

## 5. 라이선스

`AGPL-3.0-only` ([`LICENSE`](./LICENSE))
