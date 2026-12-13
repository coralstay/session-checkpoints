# ---
# title: tests/__init__.py
# description: session-checkpoints 테스트 패키지 초기화 모듈
# authors: [ai-antigravity]
# license: AGPL-3.0-only
# status: draft
# created_date: '2026-12-13'
# updated_date: '2026-12-13'
# ---
# [왜] unittest 디스커버리에서 tests 패키지를 명시적으로 인식하도록 빈 패키지를 선언한다.
# [동작] 모듈 임포트 시 부작용 없이 패키지 네임스페이스를 제공한다.
# [확인] python3 -B -m unittest discover -s tests -t . 통과로 확인한다.
# [한계] 테스트 로직은 포함하지 않는다.
"""Test package for session-checkpoints."""
