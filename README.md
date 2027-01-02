# Orche-lite

[한국어](#한국어) · [English](#english)

## 한국어

**가장 가벼운 오케스트레이션**

지금 쓰는 환경 그대로, 다른 AI 에이전트를 불러 함께 일하게 하세요.

- ChatGPT 데스크톱 앱에서 Claude에게 구현 맡기기
- Claude Code에서 Antigravity에게 리뷰 맡기기
- 쓰던 앱이나 터미널에서 MCP 서버 없이 여러 AI에게 일 나눠주기

### 설치

Python 3.9 이상과 아래 지원 도구가 하나 이상 필요합니다. 1개로도 시작할 수 있고(같은 AI가 새 대화에서 검토), 2개 이상이면 서로 교차 검토합니다.

- **macOS · Windows:** Claude·ChatGPT(Codex) 앱 내장 CLI를 자동으로 찾습니다. `PATH`에 있는 CLI를 먼저 씁니다.
- **Linux:** CLI를 따로 설치하세요.
- **Antigravity:** 데스크톱 앱만으로는 안 되며 `agy` CLI를 따로 설치해야 합니다.

첫 설정에서 로그인을 확인하고, 필요하면 로그인이나 공식 CLI 설치(동의한 경우에만)를 안내합니다. 나중에 "AI 추가해줘"라고 말해 다른 AI를 추가할 수 있습니다.

```bash
npx skills add SlopSpitBoy/Orche-lite
```

설치한 뒤 AI 앱에서 프로젝트를 열고 이렇게 말하세요.

```
/orche-lite 설정만 해줘. 화면은 한국어로 하나씩 보여줘.
```

Codex에서는 `/` 대신 `$`를 씁니다.

```
$orche-lite 설정만 해줘. 화면은 한국어로 하나씩 보여줘.
```

### 사용법

하고 싶은 일을 평소 말투로 적으면 됩니다.

```
/orche-lite 빈 값을 넣으면 멈추는 버그를 고치고, 다른 모델한테 검토받아줘
/orche-lite 이 두 작업을 병렬로 해줘
/orche-lite 이 설계를 두고 모델 둘이 토론하게 해줘
```

### 특징

- **적절한 모델 사용:** 초기 설정에서 역할별 모델을 지정하면, 작업에 맞는 모델과 추론 레벨을 골라 씁니다.
- **한도 관리:** 남은 사용량을 확인하고, 정해둔 한도에 닿으면 새 작업을 시작하지 않고 멈춥니다.
- **크로스 리뷰:** 가능하면 구현한 모델과 다른 회사의 모델이 검토합니다. 문제가 나오면 수정하고 재리뷰까지 합니다(기본 2회).
- **직접 검증:** AI의 "됐습니다"만 믿지 않고, 계획에 정한 테스트를 직접 실행합니다.
- **토큰 절약:** 대화 전체가 아니라 작업에 필요한 내용만 워커에게 넘기고, 짧은 결과만 돌려받습니다.
- **자동 인계:** 오케스트레이션이 모두 끝나면 알아서 핸드오프(다음 대화를 위한 진행 상황 저장)를 합니다. 중간에 끊거나 단일 에이전트로 작업한 내용을 남기고 싶을 때만 `/handoff-lite`(Codex는 `$handoff-lite`)를 직접 불러주세요.
- **가벼운 구조:** MCP 서버도, 추가 Python 패키지도 필요 없습니다. 쓰던 환경에서 그대로 쓰면 됩니다.

**지원 도구:** Claude Code, Codex, Pi, Gemini CLI, Antigravity. [다른 CLI도 연결](docs/guide.md#generic-providers)할 수 있습니다. Gemini CLI는 검토와 토론을 맡을 수 없습니다.

> [!WARNING]
> 작업이 중간에 멈추지 않게 하려면 전체 권한(`bypass`)을 추천합니다. 단, AI가 확인 없이 파일을 지우거나 시스템을 바꿀 수 있습니다. 걱정되면 `ask`나 `auto`를 고르세요.

[상세 설명서(영어)](docs/guide.md) · [ZIP 다운로드](https://github.com/SlopSpitBoy/Orche-lite/releases/latest)

---

## English

**The lightest way to orchestrate AI agents**

Bring other AI agents into the setup you already use.

- Have Claude write code from the ChatGPT desktop app
- Have Antigravity review work from Claude Code
- Split work across several AIs from your usual app or terminal, with no MCP server

### Install

You need Python 3.9+ and at least one supported tool below. You can start with one (the same AI reviews in a new conversation); with two or more, they cross-review each other.

- **macOS · Windows:** Orche-lite automatically finds the built-in CLIs in the Claude and ChatGPT (Codex) apps. CLIs on `PATH` take priority.
- **Linux:** Install the CLI separately.
- **Antigravity:** The desktop app alone is not enough; install the `agy` CLI separately.

First setup checks your sign-in and, if needed, guides you through signing in or installing an official CLI (only with your consent). Later, say "add an AI" to add another.

```bash
npx skills add SlopSpitBoy/Orche-lite
```

Then open your project in your AI app and say:

```
/orche-lite Set up only. Show me the screens in English, one at a time.
```

In Codex, use `$` instead of `/`.

```
$orche-lite Set up only. Show me the screens in English, one at a time.
```

### Usage

Just say what you want in plain language.

```
/orche-lite Fix the crash on empty input and have another model review it
/orche-lite Do these two tasks in parallel
/orche-lite Have two models debate this design
```

### Features

- **The right model for each job:** Assign models to roles during setup, and Orche-lite picks a suitable model and reasoning level for each task.
- **Usage limits:** It checks your remaining quota and stops starting new work when a set limit is reached.
- **Cross-review:** When possible, a model from a different company reviews the work. Problems are fixed and reviewed again, up to 2 times by default.
- **Real verification:** It runs the tests set in the plan itself instead of trusting the AI's "done".
- **Fewer tokens:** Workers get only what their task needs, not the whole conversation, and send back short results.
- **Automatic handoff:** When an orchestration finishes, it saves the progress for your next session. Run `/handoff-lite` (`$handoff-lite` in Codex) yourself only if you stop midway or want to save work done with a single agent.
- **Lightweight:** No MCP server and no extra Python packages. Keep using the setup you have.

**Supported tools:** Claude Code, Codex, Pi, Gemini CLI and Antigravity. You can also [connect other CLIs](docs/guide.md#generic-providers). Gemini CLI cannot be used for reviews or debates.

> [!WARNING]
> Full access (`bypass`) is recommended so work doesn't stall, but AI workers can then delete files or change your system without asking. Choose `ask` or `auto` for tighter control.

[Full guide](docs/guide.md) · [Download ZIP](https://github.com/SlopSpitBoy/Orche-lite/releases/latest)

## License

[MIT](LICENSE)
