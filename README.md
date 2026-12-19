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
[동작] 로컬 checkpoints/<에이전트>/<저장소-슬러그>/CURRENT.json(단일 정본, .gitignore 격리)을 바운드 입출력과 원자적 쓰기로 갱신하고 파생 CURRENT.md를 결정론적으로 렌더링하며, ck 명령줄 도구와 ckpt_core.CheckpointRepository Python 소프트웨어 개발 키트를 제공한다.
[확인] Python unittest(메모리·버퍼·정규식 역추적·디스크 고갈 테스트 포함), ruff check --no-cache, source-header lint --strict, docsync check --strict, ck validate --strict로 검증한다.
[한계] 이 공개 저장소에는 도구 코드·스키마·테스트만 추적하며, 실제 로컬 체크포인트 데이터(checkpoints/*/*)는 .gitignore로 제외해 개인 경로·세션 식별자가 원격에 올라가지 않게 격리한다.
-->

# session-checkpoints

- **소개**: 여러 저장소를 오가며 `Antigravity`(`agy`)와 `Claude Code`(`claude`)를 함께 쓸 때 세션 상태·할 일·Git 스냅샷을 `CURRENT.json` 단일 정본과 자동 파생 `CURRENT.md`로 관리하는 프로그래머블 명령줄 도구 및 Python 소프트웨어 개발 키트(Software Development Kit)입니다.
- **실측 · 특징**: Python 3.9 이상 표준 라이브러리 전용, 64 KiB 청크·바이트 상한(1/2/8 MiB)·선형 시간(`O(n)`) 코드 펜스 스캐너·`O_NOFOLLOW`·`fsync`·`os.replace` 원자적 쓰기·비밀 패턴 저장 차단(Fail-Closed) 적용, 로컬 체크포인트 데이터 `.gitignore` 완전 격리.
- **설치 · CLI**: `~/githubs/bin/ck` (`ck` · `ck go` · `ck save` 및 확장 파이프 명령) · [Python 소프트웨어 개발 키트 (`ckpt_core/__init__.py`)](ckpt_core/__init__.py) · [확장 명령줄·소프트웨어 개발 키트 가이드 (`docs/GUIDE.md`)](docs/GUIDE.md)
- **설계 · 운영 문서**: [아키텍처·보안·확장 가이드 (`docs/GUIDE.md`)](docs/GUIDE.md) · [체크포인트 스키마·계약 (`SCHEMA.md`)](SCHEMA.md) · [파이프 추출 JSON Schema (`schemas/checkpoint-extract.schema.json`)](schemas/checkpoint-extract.schema.json) · [전체 문서 (`docs/`)](docs/)
- **실측 · 근거**: [표준 검증 리포트 (`docs/docsync/VERIFICATION.md`)](docs/docsync/VERIFICATION.md) · [사실 원장 (`docs/docsync/facts.v1.json`)](docs/docsync/facts.v1.json)

---

## 1. 핵심 구조

```mermaid
flowchart LR
    CLI["ck 명령줄 인터페이스 (ckpt.py)<br/>ls · go · save · ingest · query · validate"] --> Core["ckpt_core (Python 3.9+ 표준 라이브러리)<br/>io_bounds(64 KiB 청크·상한) · O(n) 펜스 스캐너"]
    Core -->|"O_NOFOLLOW · fsync · os.replace"| JSON["checkpoints/{agent}/{repo}/CURRENT.json<br/>(단일 정본 · .gitignore 격리)"]
    JSON --> MD["CURRENT.md (결정론적 파생 문서)"]
    JSON --> Hist["history/{UTC}.json (이력 스냅샷)"]
```

| 계층 | 구성 모듈 | 핵심 역할 |
| :--- | :--- | :--- |
| **`L0` 순수 도메인 커널** | `ckpt_core/schema.py`, `operations.py`, `ingest.py` | `CURRENT.json`(`schema_version: 1`) 검증·비밀 차단, 순수 상태 전이·`CURRENT.md` 렌더링, 선형 시간(`O(n)`) 코드 펜스 스캐너 |
| **`L1` 바운드 입출력·저장소** | `ckpt_core/io_bounds.py`, `repository.py` | 64 KiB 청크·1/2/8 MiB 바이트 상한, `O_NOFOLLOW`·`fsync`·`os.replace` 원자 교체(`ENOSPC` 임시 파일 회수) |
| **`L1` 워크스페이스·Git 조회** | `ckpt_core/workspace.py`, `git_probe.py` | `dev-toolchain` `repos.tsv` 소유권·경로 자동 매칭, 읽기 전용 Git 스냅샷·드리프트 감지 |
| **명령줄 진입점·핸들러** | `ckpt.py`, `simple_cli.py`, `cli_handlers.py`, `pipe_cli.py` | 일상 3명령(`ls`/`go`/`save`), 배치 파이프라인(`query`/`apply`/`tick`/`patch`/`diff`/`validate`), `agy`/`claude` 파이프 |

- 에이전트 네임스페이스(`antigravity/`, `claude/`, `human/`) 물리 격리 및 상세 보안 경계는 [`docs/GUIDE.md`](docs/GUIDE.md)와 [`SCHEMA.md`](SCHEMA.md)에 정리되어 있습니다.

---

## 2. 저장소 구조

```text
session-checkpoints/
├── ckpt.py                # 실행 진입점 (~/githubs/bin/ck 심볼릭 링크 대상)
├── ckpt_core/             # 바운드 입출력 · 원자 쓰기 · 에이전트 격리 · 쿼리 · 렌더링 코어 및 Python 소프트웨어 개발 키트
├── schemas/               # 에이전트 파이프 추출 JSON Schema 계약 (checkpoint-extract.schema.json)
├── SCHEMA.md              # CURRENT.json 단일 정본 스키마·필드·보안 불변식 명세
├── tests/                 # 메모리·버퍼·정규식 역추적·디스크 고갈·명령줄 계약 단위 테스트
└── docs/                  # GUIDE.md (상세 가이드) · docsync/ (사실 원장·증거·표준 검증 리포트)
```

---

## 3. 빠른 시작

### 일상 명령어 3개 (`ck`)

```bash
ck                     # 1) 보기 — 저장소 안이면 현재 상태, 밖이거나 -a면 전체 저장소 현황판
ck go                  # 2) 작업 — 담당 도구(agy/claude)로 이전 세션 이어서 실행
ck go --new            #    새 세션 열면서 저장된 다음 프롬프트까지 자동 주입 (복붙 없음)
ck save                # 3) 저장 — 직전 대화 자동 요약 + Git 스냅샷 + 이력 보관까지 1번에
ck save "한 줄 메모"   #    (옵션) 토큰 없이 한 줄 메모만 즉시 저장
```

### Python 소프트웨어 개발 키트 (`ckpt_core`) 및 확장 파이프

```python
from pathlib import Path
from ckpt_core import CheckpointRepository, QueryCriteria

repository = CheckpointRepository(Path.home() / "githubs" / "session-checkpoints" / "checkpoints")
open_items = repository.query(QueryCriteria(agent="antigravity", status="open", has_todo=True))
```

- 순수 Unix 파이프(`ck prompt` · `ck schema` · `ck ingest`), 전 저장소 현황판(`ck workspace`), 조건 필터링(`ck query`), 상태 전이(`ck tick` · `ck patch` · `ck apply` · `ck validate --strict`) 및 전체 Python 소프트웨어 개발 키트 예제는 [`docs/GUIDE.md`](docs/GUIDE.md)와 [`ckpt_core/__init__.py`](ckpt_core/__init__.py)에서 확인합니다.

---

## 4. 문서 지도

| 문서 | 경로 | 내용 |
| :--- | :--- | :--- |
| **아키텍처 · 보안 · 확장 가이드** | [`docs/GUIDE.md`](docs/GUIDE.md) | `L0`/`L1` 계층 구조, 메모리·보안 경계, 확장 `ck` 명령줄 전체 예제, 환경변수·종료 코드, Python 소프트웨어 개발 키트 사용법 |
| **단일 정본 스키마 · 계약** | [`SCHEMA.md`](SCHEMA.md) | `CURRENT.json`(`schema_version: 1`) 필드 명세, 파생 `CURRENT.md` 동기화, `ck validate --strict` 보안 불변식 |
| **파이프 추출 JSON Schema** | [`schemas/checkpoint-extract.schema.json`](schemas/checkpoint-extract.schema.json) | `agy`/`claude` `--json-schema` 파이프 출력 추출 계약 (`ck schema`) |
| **Python 소프트웨어 개발 키트 진입점** | [`ckpt_core/__init__.py`](ckpt_core/__init__.py) | `CheckpointRepository` 및 순수 도메인 모델·상태 전이 공개 파사드 |
| **표준 기계 실측 검증 리포트** | [`docs/docsync/VERIFICATION.md`](docs/docsync/VERIFICATION.md) | `docsync v2` 사실 원장 기반 표준 검증 리포트 |
| **사실 원장 · 증거 매니페스트** | [`docs/docsync/facts.v1.json`](docs/docsync/facts.v1.json) | `docsync` 결정론적 사실 원장 (증거 해시: [`evidence.v1.json`](docs/docsync/evidence.v1.json)) |
| **전체 문서 디렉터리** | [`docs/`](docs/) | 상세 가이드 및 `docsync` 검증 산출물 디렉터리 |

---

## 5. 적용 경계 및 라이선스

- **데이터 격리 경계**: 공개 저장소는 도구 코드·스키마·테스트만 추적하며, 실제 로컬 체크포인트 데이터(`checkpoints/*/*`)는 `.gitignore`로 제외해 개인 경로·세션 식별자·작업 메모가 원격에 올라가지 않게 격리합니다.
- **실행 · 운영 경계**: 외부 패키지 없이 Python 3.9 이상 표준 라이브러리와 읽기 전용 로컬 Git·`repos.tsv` 상태만 다루며 원격 Git 푸시는 수행하지 않습니다. 별도 원격 지속적 통합 워크플로 및 외부 참고 문헌 아카이브는 두지 않고 로컬 테스트·정적 점검과 `SCHEMA.md`·`schemas/` 자체 규격으로 완결합니다.
- **라이선스**: `AGPL-3.0-only` ([`LICENSE`](LICENSE)).
