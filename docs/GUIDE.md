---
title: session-checkpoints-guide
description: session-checkpoints 아키텍처·보안 경계·확장 명령줄 인터페이스 사용법 및 Python 소프트웨어 개발 키트 상세 가이드
authors:
  - ai-antigravity
license: AGPL-3.0-only
status: draft
created_date: '2026-12-19'
updated_date: '2026-12-19'
---
<!--
[왜] 루트 README.md를 5단 요약과 5절 골격으로 간결하게 유지하면서, 아키텍처 계층·메모리 및 보안 경계·확장 명령줄 인터페이스 파이프라인·Python 소프트웨어 개발 키트 예제를 유실 없이 한곳에 보존한다.
[동작] ckpt.py와 ckpt_core 패키지의 실제 모듈 구조, 바운드 입출력 상한, 원자적 쓰기 절차, 확장 명령줄 조합, 환경변수·종료 코드 계약, 공개 Python 인터페이스 심볼을 사실 기반으로 정리한다.
[확인] python3 -B -m unittest, ruff check --no-cache, source-header lint --strict, docsync check --strict 실행으로 문서와 구현 정합성을 검증한다.
[한계] 로컬 POSIX 파일시스템과 읽기 전용 Git·repos.tsv 조회를 전제로 하며, 실제 체크포인트 데이터 디렉터리는 .gitignore로 공개 저장소에서 제외한다.
-->

# session-checkpoints 상세 가이드

이 문서는 `session-checkpoints`(`ck 3.0`)의 아키텍처, 보안·메모리 경계, 확장 명령줄 인터페이스(Command-Line Interface) 파이프라인, Python 소프트웨어 개발 키트(Software Development Kit) 사용법을 정리한 정본 가이드입니다.

단일 정본 JSON 스키마 필드 명세와 `ck validate --strict` 불변식은 [`SCHEMA.md`](../SCHEMA.md)에서, 에이전트 파이프 추출 계약은 [`schemas/checkpoint-extract.schema.json`](../schemas/checkpoint-extract.schema.json)에서 확인합니다.

---

## 1. 아키텍처 및 모듈 경계

`session-checkpoints`는 외부 패키지 없이 Python 3.9 이상 표준 라이브러리만 사용하며, 부작용 없는 함수형 코어(Functional Core, `L0`)와 파일시스템·서브프로세스 경계인 명령형 셸(Imperative Shell, `L1`)을 분리합니다.

| 계층 | 모듈 | 책임 |
| :--- | :--- | :--- |
| **`L0` 순수 도메인 커널** | `ckpt_core/schema.py`, `ckpt_core/operations.py`, `ckpt_core/ingest.py` | `CURRENT.json`(`schema_version: 1`) 불변 모델·검증·시크릿 탐지, 순수 상태 전이(`patch`/`tick`/`add-todo`/`diff`/`query`), `CURRENT.md` 결정론적 렌더링, 선형 시간(`O(n)`) 코드 펜스 스캐너 기반 `agy`/`claude` 출력 파싱 |
| **`L1` 바운드 입출력·저장소** | `ckpt_core/io_bounds.py`, `ckpt_core/repository.py` | 64 KiB 고정 청크 읽기·바이트 상한 강제, `O_NOFOLLOW`·`fsync`·`os.replace` 원자적 쓰기, `history/<UTC>.json` 보관, `CheckpointRepository` 영속화 어댑터 |
| **`L1` 워크스페이스·Git 조회** | `ckpt_core/workspace.py`, `ckpt_core/git_probe.py` | `dev-toolchain`의 `repos.tsv` 파싱, 현재 작업 디렉터리 최장 접두 매칭, 읽기 전용 Git 스냅샷 수집 및 드리프트 감지, 에이전트 세션 식별자 환경변수 감지 |
| **명령줄 인터페이스 진입점·핸들러** | `ckpt.py`, `ckpt_core/simple_cli.py`, `ckpt_core/cli_handlers.py`, `ckpt_core/pipe_cli.py`, `ckpt_core/workspace_cli.py` | 사람용 핵심 3명령(`ls`/`go`/`save`), 확장 조회·변경·검증 명령, `agy`/`claude` 파이프 프리미티브(`schema`/`prompt`/`ingest`/`snap`/`launch`) |

### 데이터 배치 및 격리 원칙

- **단일 정본(Single Source of Truth)**: `checkpoints/<agent>/<repo-slug>/CURRENT.json` (`schema_version: 1`)
- **자동 파생 문서**: `checkpoints/<agent>/<repo-slug>/CURRENT.md` (`source-header lint --strict` 호환, 결정론적 렌더링)
- **이력 스냅샷**: `checkpoints/<agent>/<repo-slug>/history/<UTC>.json` (`--archive-previous` 사용 시 자동 보관)
- **에이전트 물리 격리**: `antigravity/`, `claude/`, `human/` 네임스페이스 분리 및 `repos.tsv` 기반 소유권 경계 검증
- **원격 유출 차단**: 이 공개 저장소는 도구 코드·스키마·테스트만 추적하며, 실제 로컬 체크포인트 데이터(`checkpoints/*/*`)는 `.gitignore`로 제외해 개인 경로·세션 식별자·작업 메모가 원격 저장소에 올라가지 않게 격리합니다.

---

## 2. 보안 및 메모리·버퍼 상한 경계

모든 파일 읽기, 표준입력 파이프, 서브프로세스 출력, 체크포인트 저장 경로에 장애 시 안전 차단(Fail-Closed) 규칙을 적용합니다.

| 경계 | 구현 위치 | 적용 규칙 및 상한 |
| :--- | :--- | :--- |
| **고정 청크 · 바이트 상한** | `ckpt_core/io_bounds.py` | `CHUNK_SIZE_BYTES = 65_536`(64 KiB) 단위 누적 검사. 체크포인트 파일 1 MiB(`MAX_CHECKPOINT_FILE_BYTES`), 매니페스트·표준입력 파이프 2 MiB(`MAX_MANIFEST_FILE_BYTES`, `MAX_PIPE_INPUT_BYTES`), 서브프로세스 표준출력 8 MiB(`MAX_SUBPROCESS_STDOUT_BYTES`), 표준오류 1 MiB(`MAX_SUBPROCESS_STDERR_BYTES`) 초과 시 `BufferLimitExceededError`로 즉시 차단 |
| **정규식 역추적(Regular Expression Denial of Service) 차단** | `ckpt_core/ingest.py` | 마크다운 코드 펜스 추출을 정규식 백트래킹 없는 선형 시간(`O(n)`) 문자열 스캐너(`_iter_fenced_blocks`)로 구현 |
| **원자적 쓰기 · 디스크 고갈 복구** | `ckpt_core/repository.py` | `O_NOFOLLOW`로 심볼릭 링크 거부 후 동일 디렉터리 임시 파일(`.ckpt.*.tmp`)에 기록·`fsync`·`os.replace` 원자 교체. 디스크 공간 부족(`ENOSPC`) 등 예외 발생 시 임시 파일을 즉시 회수하고 기존 정본 보존 |
| **경로 탈출 · 격리 백업 차단** | `ckpt_core/repository.py`, `ckpt_core/schema.py` | 심볼릭 링크 경로(`CWE-59`), 상위 경로 순회(`CWE-22`), 격리 백업 접미사 슬러그 및 경로 접근 차단 |
| **비밀 정보 저장·검증 거부** | `ckpt_core/schema.py` | 개인키 블록 및 주요 토큰·인증 키 패턴 탐지 시 저장·검증 즉시 실패(`E_SECRET`) |
| **서브프로세스 격리** | `ckpt_core/io_bounds.py`, `ckpt_core/git_probe.py`, `ckpt_core/ingest.py` | 셸 보간 없는 `argv` 리스트 조립(`CWE-78` 차단), `stdin=DEVNULL`, 읽기 전용 Git 5초 타임아웃 및 이중 스레드 바운드 파이프 드레인, 대규모 언어 모델(Large Language Model) 출력의 `agent`·`repo_slug`·`target_path` 무시 |

---

## 3. 확장 · 프로그래머블 명령줄 인터페이스 (`ck`)

핵심 3명령(`ck`, `ck go`, `ck save`) 외에 스크립트·자동화·배치 파이프라인용 확장 명령을 모두 지원합니다.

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

### 환경변수 및 종료 코드 계약 (`ckpt.py`)

| 항목 | 이름 / 코드 | 의미 |
| :--- | :--- | :--- |
| **환경변수** | `SESSION_CHECKPOINTS_ROOT` | 기본 체크포인트 루트 디렉터리 재정의 (`--root`로 우선 지정 가능) |
| **환경변수** | `SESSION_WORKSPACE_ROOT` | 워크스페이스 루트 경로 재정의 (`--workspace-root`로 우선 지정 가능) |
| **환경변수** | `SESSION_REPOS_TSV` | `dev-toolchain` `repos.tsv` 경로 재정의 (`--repos-tsv`로 우선 지정 가능) |
| **환경변수** | `ANTIGRAVITY_CONVERSATION_ID`, `CLAUDE_SESSION_ID` | `--session-id auto` 시 현재 에이전트 세션 식별자 자동 수집 |
| **환경변수** | `NO_COLOR` | 비어 있지 않은 값 설정 시 ANSI 제어문자 출력 금지 |
| **종료 코드** | `0` | 정상 완료 |
| **종료 코드** | `1` | 조회 대상 없음, 검증 실패, 실행 오류 |
| **종료 코드** | `2` | 알 수 없는 옵션, 인자 오류, 버퍼 상한 초과(`BufferLimitExceededError`) |
| **종료 코드** | `141` | 하류 파이프 조기 종료(`SIGPIPE`) |

---

## 4. Python 소프트웨어 개발 키트 (`ckpt_core`)

[`ckpt_core/__init__.py`](../ckpt_core/__init__.py)에서 공개 애플리케이션 프로그래밍 인터페이스(Application Programming Interface) 파사드를 제공합니다. 내부 하위 모듈 경로에 직접 결합하지 않고 최상위 `ckpt_core`에서 가져다 쓸 수 있습니다.

```python
from pathlib import Path
from ckpt_core import CheckpointPatch, CheckpointRepository, QueryCriteria

repository = CheckpointRepository(Path.home() / "githubs" / "session-checkpoints" / "checkpoints")
open_items = repository.query(QueryCriteria(agent="antigravity", status="open", has_todo=True))
repository.tick_task("my-repo", "T01", done=True, archive_previous=True)
repository.patch("my-repo", CheckpointPatch(state="active"), capture_git=True)
```

| 구분 | 주요 공개 심볼 | 용도 |
| :--- | :--- | :--- |
| **저장소 영속화** | `CheckpointRepository`, `SaveResult` | 체크포인트 조회·저장·패치·배치 반영·이력 비교·파생 마크다운 재렌더·엄격 검증 |
| **스키마 · 검증** | `CheckpointDocument`, `TaskItem`, `GitSnapshot`, `ValidationIssue`, `validate_checkpoint_document`, `detect_secret_leaks` | 단일 정본 모델 직렬화·역직렬화 및 스키마·시크릿 순수 검증 |
| **상태 전이 · 쿼리** | `CheckpointPatch`, `QueryCriteria`, `CheckpointDiff`, `apply_checkpoint_patch`, `toggle_task_done`, `add_todo_task`, `filter_checkpoints`, `compute_checkpoint_diff`, `render_checkpoint_markdown` | 부작용 없는 체크포인트 수정·필터링·차분 계산·마크다운 렌더링 |
| **파이프 · Git · 워크스페이스** | `IngestedPayload`, `parse_agent_pipe_output`, `build_extract_command`, `build_launch_command`, `capture_git_snapshot`, `compare_git_drift`, `build_workspace_matrix`, `detect_repo_from_cwd` | `agy`/`claude` 파이프 파싱, 읽기 전용 Git 드리프트 점검, 전 저장소 현황판 조인 |

---

## 5. 로컬 검증 명령

이 저장소는 별도 원격 지속적 통합 워크플로 대신 아래 로컬 명령으로 회귀·포맷·문서일치를 검증합니다.

```bash
python3 -B -m unittest discover -s tests -t .
~/githubs/bin/source-header lint --strict .
~/githubs/bin/docsync check --strict .
ck validate --strict
```
