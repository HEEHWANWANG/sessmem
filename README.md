# sessmem

Claude Code 세션에서 한 일을 자동으로 요약해 두고, 같은 프로젝트의 다음 세션이나 압축 뒤의 같은 세션에 넣어 주는 작은 도구다.
세션이 끝나거나 대화가 압축될 때 그 세션의 기록을 몇 줄로 요약해 파일로 남긴다. 다음 세션은 지난 세션들이
무엇을 했고 무엇이 남았는지 알고 시작한다.

원래 아이디어는 [claude-mem](https://github.com/thedotmack/claude-mem)(thedotmack/claude-mem)에서 가져왔다.
claude-mem 은 세션 활동을 훅으로 모아 압축하고 다음 세션에 넣어 주는 Claude Code 플러그인이다.
sessmem 은 그 흐름(기록 → 요약 → 주입)만 따르고, 코드는 처음부터 새로 썼다. claude-mem 의 코드나 파일은 쓰지 않는다.

## 왜 claude-mem 대신 따로 만들었나

2026-12-01 NERSC Perlmutter 에 claude-mem(v17.1.3)을 설치해 시험했고, 아래 이유로 쓰지 않기로 했다.

1. **플러그인 훅이 실행되지 않았다.** 자세한 경위는 아래 "claude-mem 이 실패한 이유" 절. 요약하면, 클러스터 관리자가
   넣어 둔 관리 설정 때문에 Claude Code 내장 보안 플러그인이 사용자 플러그인의 훅을 건너뛰었고, 그래서 설치는 되지만
   아무것도 기록되지 않았다. 프로젝트 설정에 직접 쓴 훅은 정상으로 실행됐다.
2. **전역으로 켜진다.** 플러그인으로 설치되어 그 사용자의 모든 Claude Code 세션에 적용된다. 설치기도 전역 설정에서
   플러그인을 켠다. 프로젝트마다 성격(민감 자료 여부)이 달라 프로젝트별로만 켜고 싶었다.
3. **공유 홈에서 DB 충돌 위험이 있다.** 노드마다 상주 워커가 떠서 홈의 같은 SQLite 파일에 쓴다. 홈이 여러 로그인 노드가
   함께 쓰는 네트워크 파일시스템(GPFS)이면, 노드 여러 곳의 워커가 한 DB 에 동시에 쓰게 된다.
4. **외부 전송을 최소로 하고 싶었다.** 익명 텔레메트리가 기본으로 켜져 있고, 설치 과정에 클라우드 로그인 · 결제 체험
   단계가 있다(옵션으로 끌 수는 있다). 세션에 비공개 연구 자료의 경로나 참가자 정보가 오갈 수 있어,
   요약은 이미 쓰고 있는 Anthropic 플랜으로만 하고 그 밖의 전송은 없게 하고 싶었다.
5. **런타임이 무겁다.** Node, Bun, uv, Chroma 와 상주 워커가 필요하다. 이 환경에서는 일부 구성 요소
   (tree-sitter)가 시스템 glibc 가 낮아 실행되지도 않았다.

## claude-mem 이 실패한 이유 (NERSC Perlmutter 관리 설정)

- **관리 설정이 있다.** NERSC 는 로그인 노드에 Claude Code 관리 설정 `/etc/claude-code/managed-settings.json` 을
  두고 있다(root 소유, 사용자가 바꿀 수 없음). 내용은 훅 하나다: 모든 Bash 도구 호출 전(PreToolUse, matcher `Bash`)에
  NERSC 의 파일시스템 가드 스크립트를 실행해 "파일시스템 탐색 범위"를 검사한다(대용량 병렬 파일시스템에서
  재귀 탐색 같은 무거운 명령을 막는 용도로 보인다).
- **그래서 보안 플러그인이 가장 바깥에 놓인다.** 관리 설정이 있는 기계에서는 Claude Code 내장 보안 플러그인
  `cc-plugin-sec-default` 가 훅 체인의 가장 바깥(outermost)에 자리 잡는다. 디버그 로그:
  `cc-plugin-sec-default@builtin seated outermost: this machine has managed settings`
- **사용자 플러그인 훅을 건너뛴다.** 이 보안 플러그인은 사용자 단계(tier user) 플러그인인 claude-mem 의 이벤트를
  자기 단계에서 처리하고 넘겨 버려, claude-mem 의 훅이 실행되지 않았다. 세션 창에도 그대로 뜬다:
  `claude-mem: its classic.SessionStart hook was skipped. "cc-plugin-sec-default" runs first and sent the event on past it.`
  (`session.append` 훅도 같은 메시지). 세션 시작 훅이 막히니 워커가 뜨지 않고, 기록 DB 도 생기지 않았다.
- **프로젝트 설정 훅은 된다.** 같은 기계에서 프로젝트 `.claude/settings.json` 에 쓴 SessionStart · PostToolUse · Stop ·
  SessionEnd 훅은 모두 실행됐다. 플러그인 훅과 설정 파일 훅이 다른 경로로 처리되기 때문이다. sessmem 은 이 경로를 쓴다.
- 보안 플러그인의 동작은 우회하지 않았다. 플러그인을 꼭 써야 한다면 클러스터 관리자에게 정책을 문의해야 한다.

## 언제 sessmem 이 맞나

claude-mem 이 잘 돌아가는 개인 머신이라면 claude-mem 이 기능이 더 많다(의미 검색, 웹 뷰어, 여러 에이전트 지원).
아래 같은 제약이 있는 환경이라면 sessmem 이 맞다.

- 관리 설정이나 보안 정책 때문에 **플러그인 훅이 막히거나**, 플러그인 설치가 허용되지 않는 환경(HPC 로그인 노드, 회사 관리 머신 등)
- **홈 디렉터리가 여러 노드에 공유되는** 클러스터에서, 세션을 노드 여러 곳에 흩어 여는 경우
- 프로젝트마다 다루는 자료의 민감도가 달라, 기억 기능을 **특정 프로젝트에만** 켜고 싶은 경우
- 텔레메트리 · 클라우드 동기화 없이 **기존 Claude 플랜만** 쓰고 싶은 경우
- Node · Bun 같은 런타임을 설치하기 어렵거나, 상주 프로세스를 띄우기 곤란한 경우(시스템 `python3` 만 있으면 된다)

반대로 의미 검색, 여러 프로젝트를 가로지르는 검색, 웹 화면이 필요하면 sessmem 으로는 부족하다.
sessmem 은 최근 요약 몇 개를 넣어 주는 일만 한다.

claude-mem 과 다른 점:

| | claude-mem | sessmem |
| --- | --- | --- |
| 형태 | 플러그인(전역 등록) | 프로젝트 설정 훅(켠 프로젝트에만) |
| 런타임 | Node, Bun, uv, SQLite, Chroma, 상주 워커 | `/usr/bin/python3` 표준 라이브러리 |
| 요약 모델 | 클라우드 · 외부 키 · Anthropic 플랜 중 선택 | `claude -p`(Anthropic 플랜)만 |
| 외부 전송 | 텔레메트리 기본 켜짐 | 없음 |
| 공유 홈에서 여러 노드 | 같은 SQLite 에 워커 여럿 → 충돌 위험 | 파일에 덧붙이기만 함, 충돌 없음 |

## 동작

두 가지 일을 한다. **세션 일지**는 새 세션으로 넘어갈 때 지난 일을 이어 주고, **인계 메모**는 한 세션이 길어져
압축될 때 압축 요약에서 흐려지기 쉬운 규칙 · 결정 · 진행 중 작업 · 경로를 붙잡아 둔다.

| 시점 | 훅 | 하는 일 |
| --- | --- | --- |
| 세션 시작 | SessionStart | ① 15분 넘게 멈춘 지난 세션 중 요약 안 된 것을 백그라운드로 요약(강제 종료 대비) ② 고정 규칙(`rules.md`), 이 세션의 인계 메모(압축 뒤 · resume 때), 최근 일지 최대 8개 · 8,000자를 컨텍스트에 넣음 |
| 자동 압축 직전 | PreCompact | 백그라운드로 ① 세션 전체에서 구조화된 인계 메모(규칙 · 결정 · 진행 중 작업 · 경로 · 수치 · 대기 중 질문 · 다음 할 일) ② 새 부분의 일지 요약 |
| 프롬프트 제출 | UserPromptSubmit | 압축 뒤 다시 시작할 때 인계 메모가 아직 안 만들어졌으면, 만들어진 다음 첫 프롬프트에 붙여 넣음(최대 30분 기다림) |
| 세션 종료 | SessionEnd | 남은 부분을 백그라운드로 일지 요약 |

- **요약 입력:** Claude Code 세션 기록(`~/.claude/projects/<프로젝트>/<세션>.jsonl`)에서 사용자 · 어시스턴트 글과
  도구 호출 요약(명령, 파일 경로, 오류)만 뽑는다. 압축 요약문, 슬래시 명령 출력, 서브에이전트 기록은 뺀다.
- **요약:** `claude -p --model haiku --no-session-persistence` 로 한국어 12줄 이내(한 일과 결과 · 지시와 결정 ·
  바뀐 파일과 잡 · 남은 일). `/tmp` 에서 돌려 프로젝트 훅이 다시 돌지 않고, 요약 세션 자체는 저장되지 않는다.
- **이어 쓰기:** 세션마다 어디까지 요약했는지 기억해 새 부분만 요약한다(resume 하면 부분 2, 3 …).
- **가리기:** 참가자 ID 형식(`sub-…`, `NDAR…`, ADNI `###_S_####`)과 토큰 · 키 형식은 요약 전후로 `[ID]` · `[SECRET]` 로 바꾼다.
- **저장:** `~/.claude/sessmem/projects/<프로젝트 경로>/`(또는 작업 이름표가 있으면 `tracks/<이름>/`) 아래
  `summaries/*.md`(일지), `handoff/<세션 ID>.md`(인계 메모), `rules.md`(고정 규칙), `state/`, `logs/sessmem.log`.
- **세션과 저장소 연결:** 세션 ID 가 처음 쓴 저장소를 `~/.claude/sessmem/sessions/<세션 ID>` 에 적어 둔다.
  resume · 압축 · 강제 종료 뒤 정리 모두 이 연결을 따른다(resume 과 압축은 세션 ID 가 그대로이고, 새 세션은 새 ID 다).
- 처음 쓴 시각(`~/.claude/sessmem/installed_at`) 이전의 세션은 요약하지 않는다.
- 훅은 실패해도 세션을 막지 않는다(오류는 로그에만).

## 설치

```bash
mkdir -p ~/.claude/sessmem
cp sessmem.py ~/.claude/sessmem/sessmem.py
chmod 750 ~/.claude/sessmem/sessmem.py
```

## 프로젝트에 켜기

켜려는 프로젝트 폴더의 `.claude/settings.json` 에 넣는다. 전역 `~/.claude/settings.json` 에는 넣지 않는다.

```json
"hooks": {
  "SessionStart":     [{"hooks": [{"type": "command", "command": "/usr/bin/python3 $HOME/.claude/sessmem/sessmem.py hook SessionStart", "timeout": 20}]}],
  "UserPromptSubmit": [{"hooks": [{"type": "command", "command": "/usr/bin/python3 $HOME/.claude/sessmem/sessmem.py hook UserPromptSubmit", "timeout": 20}]}],
  "PreCompact":       [{"hooks": [{"type": "command", "command": "/usr/bin/python3 $HOME/.claude/sessmem/sessmem.py hook PreCompact", "timeout": 20}]}],
  "SessionEnd":       [{"hooks": [{"type": "command", "command": "/usr/bin/python3 $HOME/.claude/sessmem/sessmem.py hook SessionEnd", "timeout": 20}]}]
}
```

## 같은 폴더에서 여러 작업을 할 때: 작업 이름표

두 작업의 세션을 같은 폴더에서 열면 일지가 섞인다. 세션을 열 때 이름표를 붙이면 작업별로 따로 쌓인다.

```bash
SESSMEM_TRACK=bci claude              # 새 세션
SESSMEM_TRACK=fmfc claude --resume    # 이어 열기
```

- 이름표가 있는 세션은 `tracks/<이름>/` 에, 없는 세션은 폴더 기준 저장소에 쌓인다.
- 한 번 연결된 세션은 나중에 이름표 없이 resume 해도 원래 저장소를 쓴다.
- 이름표 없는 지난 세션은 이름표 저장소의 정리 대상이 되지 않는다. 이미 연 세션을 특정 이름표로 보내려면
  `~/.claude/sessmem/sessions/<세션 ID>` 에 저장소 경로(`…/tracks/<이름>`)를 적는다.

## 고정 규칙

저장소의 `rules.md` 에 적은 내용은 세션 시작 때마다, 그리고 압축 뒤 인계 메모와 함께 다시 넣는다.
압축 뒤에 잊기 쉬운 규칙(답하는 언어, 시간대 등)을 짧게 적는다.

- 끄기: 그 프로젝트 설정에서 `hooks` 항목을 지운다.
- 기록 지우기: `~/.claude/sessmem/projects/<프로젝트 경로>/` 를 지운다.
- 세션을 resume 목록에서도 없애려면 `~/.claude/projects/<프로젝트>/<세션 ID>.jsonl` 을 지운다.

## 설정 (환경변수)

| 변수 | 기본 | 뜻 |
| --- | --- | --- |
| `SESSMEM_MODEL` | `haiku` | 요약 모델 |
| `SESSMEM_IDLE_MIN` | `15` | 이 시간(분) 넘게 멈춘 지난 세션을 끝난 것으로 보고 요약 |
| `SESSMEM_CLAUDE` | `which claude` | `claude` 실행 파일 경로 |
| `SESSMEM_TRACK` | 없음 | 작업 이름표 |

## 운영 규칙

- 같은 프로젝트를 서로 다른 노드에서 동시에 두 세션으로 열지 않는다. 같은 세션을 두 프로세스가 동시에 요약하는 일은
  세션별 잠금 파일로 막지만, 일지 순서가 섞일 수 있다.
- 주입되는 "최근 세션 일지" 는 참고용이다. 사용자 지시, Claude Code 메모리, 실제 파일이 우선한다.

## 시험 결과 (2026-12-01, Perlmutter)

| 경우 | 결과 |
| --- | --- |
| 정상 종료 | 종료 직후 요약 생성 |
| 다음 세션 주입 | 새 세션이 지난 세션에서 만든 파일과 내용을 정확히 답함 |
| 강제 종료(kill -9) | SessionEnd 없이 끝난 세션을 다음 세션 시작 때 요약 |
| resume | 새 부분만 부분 2 로 요약 |
| 자동 압축(/compact) | PreCompact 훅 실행 확인, 압축 요약문은 다시 요약하지 않음 |
| 켜지 않은 폴더의 세션 | 아무것도 하지 않음 |
| 작업 이름표 | 이름표 세션은 `tracks/<이름>` 에만 쌓이고, 같은 폴더의 이름표 없는 세션 정리에 끌려오지 않음 |
| 압축 인계 메모 | 규칙(답하는 언어) · 결정(시드) · 실행 중 잡(ID · 노드 · 예상 완료) · 출력 경로를 그대로 담음 |
| 압축 뒤 재시작 | 인계 메모가 준비돼 있으면 세션 시작 때, 아직이면 다음 프롬프트에 넣음 |
