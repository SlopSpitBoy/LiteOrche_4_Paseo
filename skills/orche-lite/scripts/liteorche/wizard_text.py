"""Fixed setup wizard screens. Agents must show this output unchanged."""

import re

def _paired_screens(worker, reviewer, heavy=False):
    if heavy:
        labels = ('헤비 워커', '헤비 리뷰어', 'Heavy worker', 'Heavy reviewer')
        descriptions = (
            '복잡한 기능 구현과 높은 수준의 판단이 필요한 고난도 작업을 맡는 역할입니다. **추론 능력이 뛰어난 상위 모델**을 추천합니다.',
            '보안, 공개 API, 구조 변경처럼 위험한 변경과 최종 리뷰를 맡는 역할입니다. **구현 워커와 다른 회사의 상위 모델**을 추천합니다.',
            'They implement complex features and handle difficult tasks that require careful judgment. **Top-tier models with strong reasoning skills** are recommended.',
            'They handle high-risk changes involving security, public APIs or architecture, and final reviews. **Top-tier models from a different company than the implementation worker** are recommended.')
    else:
        labels = ('라이트 워커', '라이트 리뷰어', 'Light worker', 'Light reviewer')
        descriptions = (
            '일상적인 기능 구현과 간단한 오류 수정을 맡는 역할입니다. **속도와 비용 효율이 좋은 표준 모델**을 추천합니다.',
            '작고 위험이 낮은 변경을 빠르게 검토하는 역할입니다. **구현 워커와 다른 회사의 표준 모델**을 추천합니다.',
            'They implement routine features and fix simple bugs. **Fast, cost-effective standard models** are recommended.',
            'They quickly check small, low-risk changes. **Standard models from a different company than the implementation worker** are recommended.')
    screens = {}
    for i, notes in enumerate((worker, reviewer)):
        n = 2 + 2 * i + int(heavy)
        screens[f'4-{n}'] = (
            f'**[설정 마법사 4/6 — {labels[i]} 설정 ({n}/6)]**\n\n다음으로 **{labels[i]}**를 고릅니다. {descriptions[i]}\n\n' + notes[0],
            f'**[Setup wizard 4/6 — {labels[i+2]} ({n}/6)]**\n\nNext, choose the **{labels[i+2].lower()}**. {descriptions[i+2]}\n\n' + notes[1])
    return screens


# '{models}' is replaced by the numbered model lines, '{n}' by the next number.
# step: (Korean, English)
_MODEL_CHOICES = ('''{models}
{n}. **직접 입력** — 리스트에 없는 다른 모델을 적어 주세요. *(예시: "muse의 muse spark로 해줘.")*

번호로 답해 주세요. *(여러 개 선택 가능, 예: `1, 2, 4`)*''', '''{models}
{n}. **Enter manually** — Enter a model that isn't on the list. *(Example: "Use Muse Spark from Muse.")*

Reply with numbers. *(You can pick more than one, e.g. `1, 2, 4`)*''')

SCREENS = {
    '0': ('''**준비: AI 도구 추가**

터미널에서 쓸 수 있는 AI 도구가 1개 이하입니다. 데스크톱 앱만으로는 일을 맡길 수 없습니다.
터미널용 도구가 2개 이상이면 서로의 작업을 검토할 수 있습니다.

1. 설치하기 (추천)
2. 설치하지 않기

번호(1, 2)로 답해 주세요.''', '''**Preparation: add an AI tool**

One or no AI tools are available in your terminal. Desktop apps alone cannot take on work.
With two or more terminal tools, they can review each other's work.

1. Install one (recommended)
2. Don't install

Reply with a number (1, 2).'''),
    '1': ('''**1/6 작업 권한**

다른 AI에게 일을 맡길 때 어디까지 허용할까요?

1. `bypass` (추천): 묻지 않고 전부 허용합니다. 중간에 멈추지 않고, Codex 샌드박스(안전 격리 기능)의 차단·오류도 피합니다. **⚠️ 확인 없이 파일을 지우거나 시스템을 바꿀 수 있습니다.**
2. `auto`: 일반 작업은 알아서 하고, 위험한 작업은 막거나 물어봅니다. Codex에서는 샌드박스 차단·오류로 작업이 멈출 수 있습니다.
3. `ask`: 위험한 명령마다 먼저 물어봅니다. Codex에서는 `auto`와 같은 샌드박스 차단·오류가 생길 수 있습니다.

도구에 따라 `auto`와 `ask`가 똑같이 동작하거나 적용되지 않을 수 있습니다.

번호(1, 2, 3)로 답해 주세요.''', '''**1/6 Permissions**

How much should other AIs be allowed to do when you give them work?

1. `bypass` (recommended): Allows everything without asking. Work doesn't stop midway, and you avoid blocks and errors from the Codex sandbox (a safety isolation feature). **⚠️ It can delete files or change your system without confirmation.**
2. `auto`: Handles routine work on its own; blocks or asks about risky work. With Codex, sandbox blocks and errors can stop the work.
3. `ask`: Asks before each risky command. With Codex, the same sandbox blocks and errors as `auto` can occur.

With some tools, `auto` and `ask` behave the same or do not apply.

Reply with a number (1, 2, 3).'''),
    '2': ('''**2/6 동시 작업**

여러 AI가 동시에 일하게 할까요?

1. `auto` (추천): 서로 독립된 작업은 동시에 하고, 같은 파일을 고치거나 앞 작업의 결과가 필요하면 하나씩 합니다. 애매하면 동시에 합니다. 판단이 틀릴 수 있고, 동시에 하면 한도를 빨리 씁니다.
2. `prefer`: 나눌 수 있는 일은 적극적으로 쪼개 동시에 합니다. `auto`보다 동시에 하는 일이 많아 한도도 더 빨리 쓸 수 있습니다.
3. `ask`: 동시에 하기 전에 먼저 물어봅니다.
4. `off`: 항상 하나씩 합니다.

번호(1, 2, 3, 4)로 답해 주세요.''', '''**2/6 Parallel work**

Should several AIs work at the same time?

1. `auto` (recommended): Runs independent tasks together. Tasks that edit the same files or need an earlier result run one by one. If unsure, it runs them together. It can misjudge, and running together uses quota quickly.
2. `prefer`: Actively splits work wherever possible to run it together. More runs at once than with `auto`, so it can use quota even faster.
3. `ask`: Asks before running tasks together.
4. `off`: Always works on one task at a time.

Reply with a number (1, 2, 3, 4).'''),
    '3': ('''**3/6 반복 횟수**

검토하고 고치는 과정을 최대 몇 번 반복할까요?

1. 기본값 (추천): 검토·수정 2번, AI끼리 설계 토론 2번
2. 직접 정하기: 검토 수정 1~n회 or 리뷰통과할 때까지 무한 반복, 토론 1~n회 or 결론이 나올 때까지 무한 반복

설정과 관계없이 세션마다 수동으로 지정이 가능합니다. (ex: 이번에는 통과할 때까지 리뷰-수정해, 이번에는 5번까지 수정해)

기본값(검토·수정 2번, 토론 2번)으로 하려면 "기본값", 직접 정하려면 원하는 횟수를 적어 주세요. (ex: 검토 수정 5회, 토론은 결론이 나올 때까지)''', '''**3/6 Repeat counts**

How many times at most should work be reviewed and fixed?

1. Default (recommended): 2 rounds of review and fixes, 2 rounds of design debate between AIs
2. Choose my own: 1 to n rounds of review and fixes or repeat without limit until the review passes, 1 to n rounds of debate or repeat without limit until they reach a conclusion

Whatever you save here, you can set it manually in each session. (e.g. "Review and fix until it passes this time", "Fix it up to 5 times this time")

For the default (2 rounds of review and fixes, 2 rounds of debate), reply "default". To choose your own, write the counts you want. (e.g. 5 rounds of review and fixes, debate until they reach a conclusion)'''),
    '4-1': ('''**[설정 마법사 4/6 — 관제탑 설정 (1/6)]**


**관제탑**은 전체 계획을 세우고 작업을 나누며 결과를 검수하는 총괄 역할입니다. 판단력이 중요하므로 **상위 모델**을 추천합니다.

*(안내: 평소 메인 관제탑은 처음 대화를 열고 스킬을 실행한 AI가 자동으로 맡습니다. 예: 이번 대화를 Claude Opus로 열고 `/orche-lite`를 실행하면 Claude Opus가 관제탑이 되므로, 가급적 상위 모델을 써 주세요. 여기서 고르는 모델들은 큰 독립 기능을 보조 지휘하거나 설계 비교를 할 때 쓸 관제탑 후보 목록으로 저장됩니다.)*

''' + _MODEL_CHOICES[0], '''**[Setup wizard 4/6 — Coordinator (1/6)]**


The **coordinator** is the overall lead: it makes the plan, splits the work and checks the results. Judgment matters here, so **top-tier models** are recommended.

*(Note: Normally the AI that opened the conversation and ran the skill automatically becomes the main coordinator. For example, if you open this conversation with Claude Opus and run `/orche-lite`, Claude Opus becomes the coordinator, so use a top-tier model where possible. The models you pick here are saved as coordinator candidates for leading large independent features or comparing designs.)*

''' + _MODEL_CHOICES[1]),
    '4-6': ('''**[설정 마법사 4/6 — 단순 탐색기 설정 (6/6)]**

마지막으로 **단순 탐색기**를 고릅니다. 파일 위치 찾기, 코드 구조 요약, 간단한 사실 확인처럼 가벼운 읽기 작업을 맡는 역할입니다. 빠르고 한도 소모가 적은 **가벼운 모델**을 추천합니다.

*(안내: 고른 모델들은 고정 순위가 아닌 **후보 목록**으로 등록되며, 추론 레벨은 작업 난이도와 남은 한도를 보고 관제탑이 알아서 배정합니다. 매번 프롬프트로 직접 지정해 주면 그게 최우선순위입니다. 예: "이번 구조 조사는 가벼운 모델 말고 표준 모델로 깊게 봐 줘")*

''' + _MODEL_CHOICES[0], '''**[Setup wizard 4/6 — Simple explorer (6/6)]**

Finally, choose the **simple explorers**. They handle light reading work such as locating files, summarizing code structure and checking simple facts. Fast, **lightweight models** that use little quota are recommended.

*(Note: The models you pick are registered as a **candidate list**, not a fixed ranking. The coordinator assigns the reasoning level based on task difficulty and remaining quota. If you name one in a prompt, that always takes top priority. For example: "Look into this structure in depth with a standard model instead of a lightweight one")*

''' + _MODEL_CHOICES[1]),
}

_WORKER = ('''*(안내: 고른 모델들은 고정 순위가 아닌 **후보 목록**으로 등록되며, 추론 레벨과 모델은 작업 난이도와 남은 한도를 보고 관제탑이 알아서 배정합니다. 매번 프롬프트로 직접 지정해 주면 그게 최우선순위입니다. 예: "이번에는 사용량 조절해서 Claude Sonnet 위주로 해 줘")*

''' + _MODEL_CHOICES[0], '''*(Note: The models you pick are registered as a **candidate list**, not a fixed ranking. The coordinator assigns the reasoning level and model based on task difficulty and remaining quota. If you name one in a prompt, that always takes top priority. For example: "Watch usage this time and mostly use Claude Sonnet")*

''' + _MODEL_CHOICES[1])
_REVIEWER = ('''*(안내: 고른 모델들은 고정 순위가 아닌 **후보 목록**으로 등록되며, 구현에 쓰지 않은 다른 회사 모델과 추론 레벨을 작업 난이도·남은 한도에 맞춰 관제탑이 알아서 선택합니다. 매번 프롬프트로 직접 지정해 주면 그게 최우선순위입니다. 예: "이번 리뷰는 Claude Opus로 꼼꼼히 봐 줘")*

''' + _MODEL_CHOICES[0], '''*(Note: The models you pick are registered as a **candidate list**, not a fixed ranking. The coordinator selects a model from a company not used for implementation, and its reasoning level, based on task difficulty and remaining quota. If you name one in a prompt, that always takes top priority. For example: "Review this one carefully with Claude Opus")*

''' + _MODEL_CHOICES[1])
SCREENS.update(_paired_screens(_WORKER, _REVIEWER))
SCREENS.update(_paired_screens(_WORKER, _REVIEWER, heavy=True))
SCREENS.update({
    'change-worker': ('어떤 워커를 바꿀까요?\n\n1. 라이트 워커\n2. 헤비 워커\n3. 둘 다\n\n번호로 답해 주세요.',
                      'Which worker would you like to change?\n\n1. Light worker\n2. Heavy worker\n3. Both\n\nReply with a number.'),
    'change-reviewer': ('어떤 리뷰어를 바꿀까요?\n\n1. 라이트 리뷰어\n2. 헤비 리뷰어\n3. 둘 다\n\n번호로 답해 주세요.',
                        'Which reviewer would you like to change?\n\n1. Light reviewer\n2. Heavy reviewer\n3. Both\n\nReply with a number.'),
    '4-7': ('''**[설정 마법사 4/6 — Pi 스티어링 설정]**

작업 중 Pi에게 명령을 내릴 수 있는 스티어링 기능을 설치하시겠습니까?

1. 설치 (추천)
2. 설치 안 함

번호(1, 2)로 답해 주세요.''', '''**[Setup wizard 4/6 — Pi steering]**

Would you like to install the steering feature that lets you give Pi instructions while it is working?

1. Install (recommended)
2. Do not install

Reply with a number (1, 2).'''),
    '5/6': ('''**5/6 작업 전 브리핑**

작업을 시작하기 전에 계획을 요약해서 보여드릴까요?

1. 보여주고 바로 시작 (추천)
2. 보여주고 확인받은 뒤 시작
3. 사용 안 함

예시:

**시작하기 전에 이번 작업을 요약하겠습니다.**

**작업:** 게임 모델링 및 스킬 사용 처리

**병렬 작업:** 구현 1.1과 1.2는 서로 다른 파일을 고치므로, 각자 분리된 작업 폴더(워크트리)에서 동시에 합니다.

**리뷰·수정 횟수:** 최대 2번

**단계**

1. **구현**
   - 1.1 캐릭터 모델링 연결 (`pi: gpt-6.3-astra`)
   - 1.2 스킬 사용 처리 (`claude: sonnet`)
2. **리뷰:** 1.1과 1.2를 모아서 검토 (`agy: gemini-4-neon`)
3. **수정:** 문제가 나오면 구현한 AI가 이어서 수정 (세션 재활용)
4. **구현** (`pi: gpt-6.3-astra`)
   - 4.1 스킬 효과 연결
5. **최종 리뷰:** 전체를 한 번에 검토 (`claude: opus`)
6. **최종 수정:** 문제가 나오면 수정 (`pi: gpt-6.3-astra`)

**특이사항**
- Claude는 주간 한도를 확인하며 사용합니다.

**해당 브리핑은 계획이며, 변수 발생 시 기존 에이전트 프로필을 참고해 조금 수정 진행될 수 있습니다.**

번호(1, 2, 3)로 답해 주세요.''', '''**5/6 Pre-task briefing**

Would you like to see a summary of the plan before starting the task?

1. Show it and start right away (recommended)
2. Show it and start after my confirmation
3. Don't use

Example:

**Before starting, I'll summarize this task.**

**Task:** Game modeling and skill usage handling

**Parallel work:** Steps 1.1 and 1.2 edit different files, so they run at the same time in separate working folders (worktrees).

**Review and fix rounds:** Up to 2 times

**Steps**

1. **Implementation**
   - 1.1 Connect character modeling (`pi: gpt-6.3-astra`)
   - 1.2 Handle skill usage (`claude: sonnet`)
2. **Review:** Review 1.1 and 1.2 together (`agy: gemini-4-neon`)
3. **Fix:** If issues come up, the implementing AI fixes them (session reused)
4. **Implementation** (`pi: gpt-6.3-astra`)
   - 4.1 Connect skill effects
5. **Final review:** Review everything at once (`claude: opus`)
6. **Final fix:** If issues come up, fix them (`pi: gpt-6.3-astra`)

**Notes**
- Claude is used while checking the weekly quota.

**This briefing is a plan and may change slightly based on existing agent profiles if variables come up.**

Reply with a number (1, 2, 3).'''),
    'change': ('''**[설정 바꾸기]**

무엇을 바꿀까요?

1. 작업 권한
2. 동시 작업
3. 반복 횟수
4. 에이전트 프로필 재설정
5. 작업 전 브리핑
6. 처음부터 다시 설정

번호로 답해 주세요.''', '''**Change settings**

What would you like to change?

1. Permissions
2. Parallel work
3. Repeat counts
4. Reset agent profiles
5. Pre-task briefing
6. Start setup over

Reply with a number.'''),
    'change-4': ('''**[에이전트 프로필 재설정]**

어떤 역할을 바꿀까요?

1. 관제탑
2. 라이트 워커
3. 헤비 워커
4. 라이트 리뷰어
5. 헤비 리뷰어
6. 단순 탐색기

번호로 답해 주세요. *(여러 개 선택 가능, 예: `1, 3`)*''', '''**Reset agent profiles**

Which role would you like to change?

1. Coordinator
2. Light worker
3. Heavy worker
4. Light reviewer
5. Heavy reviewer
6. Simple explorer

Reply with a number. *(You can pick more than one, e.g. `1, 3`)*'''),
    'changed': ('''**설정을 바꿨습니다.**

{changes}

{pi}다음 작업부터 적용됩니다.''', '''**Settings updated.**

{changes}

{pi}Applies from your next task.'''),
    'welcome': ('''안녕하세요! 어디서나 여러 에이전트를 동시에 쓸 수 있게 하는 터미널 기반 오케스트레이션 스킬, **Orche-lite**를 선택해 주셔서 감사합니다!

**여러 AI를 동시에 사용하면서도 불필요한 토큰 소모는 최소화하세요.**

Orche-lite는 지금 대화하고 있는 AI가 관제탑이 되어 여러 AI에게 작업을 분배하고, 진행 상황을 관리하며, 결과를 검토하는 경량 오케스트레이션 스킬입니다.

**Orche-lite는 무엇이 다른가요?**

- **가벼운 실행 구조** — 토큰 소모를 늘리는 불필요한 도구 호출과 MCP 의존성을 줄이고, 별도의 오케스트레이션 프로그램 없이 **Python 엔진만으로** 터미널을 통해 각 AI를 직접 실행합니다.

- **AI는 판단이 필요한 일에만** — 복잡한 추론이 필요 없는 작업까지 AI에게 맡겨 토큰을 낭비하지 않습니다. 작업 순서 관리, 테스트 실행, 변경 범위 확인, 사용량 조회 등 정해진 규칙으로 처리할 수 있는 일은 Python 엔진이 직접 수행합니다.

- **독립적인 작업 맥락** — 일반적인 오케스트레이션에서 많은 토큰을 소모하는 에이전트 간 맥락 공유를 최소화합니다. MD 파일과 요약된 작업 지시를 통해 필요한 맥락만 공유하여 불필요한 토큰 소모를 줄입니다.

- **코드 모드를 통한 토큰 절약** — 반복적인 조회와 긴 실행 결과의 가공은 코드로 처리하여 AI가 읽어야 하는 정보량을 줄입니다.

- **MD 파일 기반의 장기 기억** — 작업 맥락을 문서로 관리하여 새로운 대화에서도 이전 작업을 효율적으로 이어갈 수 있습니다.

- **병렬 작업과 교차 검증** — 여러 AI가 동시에 작업하고 서로 다른 AI가 결과를 검토하여 작업 속도와 완성도를 높입니다.

- **효율적인 모델 배정** — 작업 난이도와 각 서비스의 남은 사용량을 고려하여 적절한 모델을 배정합니다.

**AI가 판단해야 하는 일은 AI에게, 코드로 처리할 수 있는 일은 코드에게.**

복잡한 명령어를 외울 필요 없이 평소처럼 AI에게 원하는 작업을 말해 주세요.

**이제 나만의 AI 팀을 구성해 볼까요?**

최초 설정은 한 번만 진행하면 되며, 모든 설정은 나중에 언제든 변경할 수 있습니다.

사용 중 문의나 건의 사항, 버그 제보는 언제든 환영합니다.

- [GitHub 이슈 등록하기](https://github.com/SlopSpitBoy/Orche-lite/issues/new)
- [spitslopboy@gmail.com](mailto:spitslopboy@gmail.com)

**준비되셨으면 "시작"이라고 입력해 주세요.**''', '''Welcome to **Orche-lite**, a lightweight, terminal-based orchestration skill that lets you run multiple AI agents in parallel.

**More agents. Less wasted tokens.**

Your current AI becomes the coordinator, delegating tasks, managing progress, and reviewing results across multiple AI services.

**Why Orche-lite?**

- **Lightweight by design** — Run agents directly through the terminal with **just a Python engine**. No MCP server or separate orchestration app required.

- **AI only where it matters** — Python handles routine tasks like scheduling, testing, change verification, and usage monitoring. Save AI tokens for actual reasoning.

- **Independent contexts** — Agents share only what they need through Markdown files and concise instructions, not entire conversation histories.

- **Code Mode** — Process repetitive queries and lengthy outputs with code before they reach the AI.

- **Persistent memory** — Markdown-based work records let you resume seamlessly in a new conversation.

- **Parallel execution & cross-review** — Multiple agents work simultaneously and review each other's results.

- **Smart model allocation** — Assign models based on task complexity and remaining usage limits.

**Let AI think. Let code do the rest.**

Just tell your AI what you need in plain language.

**Ready to build your own AI team?**

Set up once. Change anything, anytime.

Questions, suggestions, or bug reports?

- [Open a GitHub Issue](https://github.com/SlopSpitBoy/Orche-lite/issues/new)
- [spitslopboy@gmail.com](mailto:spitslopboy@gmail.com)

**Type "Start" when you're ready.**'''),
    'done': ('''**6/6 사용법 안내**

**설정이 끝났습니다.**

**시작하기**

`/orche-lite`는 매번 자동으로 켜지면 토큰을 더 소모할 수 있어서 수동 호출이 기본값입니다. 사용하고 싶으면 직접 입력해야 합니다.

새 대화를 열면 `/orche-lite`를 한 번만 입력해 주세요. 그다음부터는 그냥 말하면 됩니다. (Codex에서는 `$orche-lite`)

**작업지시 예시**

이런 식으로 자연어를 통해 원하는 방식대로 얼마든 명령을 내려도 됩니다.

- "로그인에 카카오 계정 연결 기능을 추가할 거야. 클로드는 주간 한도 35%까지만 쓰고, 나머지 작업은 agy로 해."
- "이번엔 결제 화면을 고치고 싶어. 작업 전에 관제탑끼리 토의해서 결론 내고, 그대로 알아서 작업해."
- "검색, 알림, 프로필 화면을 동시에 만들어. 구현은 Astra로 하고 리뷰는 Opus로 해. 다 되면 합치기 전에 나한테 보여줘."
- "앱이 가끔 꺼지는데 원인부터 찾아. 고친 다음엔 다른 회사 AI한테 검토받고, 통과할 때까지 계속 고쳐."

*글자 색 변경이나 간단한 문구 수정처럼 짧은 작업은 오케스트레이션을 사용하지 않는 편이 더 빠르고 토큰도 절약됩니다. 이런 작업은 일반 대화에서 AI에게 바로 요청해 주세요.*

**작업 중 명령**

스티어링이 지원되는 하네스(Claude, ChatGPT, Antigravity 앱 등)를 사용하고 계시면 작업 중에 명령을 내려도 됩니다.

- "잠깐, 카카오 말고 구글 로그인부터 해. 지금까지 만든 화면은 그대로 써."
- "클로드 한도 얼마 안 남았으니까 남은 리뷰는 agy로 돌려."
- "지금 어디까지 됐어? 남은 것만 짧게 말해."

**설정 바꾸기**

지금까지 한 설정은 언제든 다시 바꿔도 됩니다. 아래와 비슷한 맥락으로 AI에게 말하면 됩니다.

- "설정 바꿔줘": 설정 메뉴 열기
- "리뷰어 바꿔줘": 그 역할만 바꾸기
- "브리핑 꺼줘": 작업 전 브리핑 끄기
- "도움말": 이 안내 다시 보기

**세션 마무리: 핸드오프**

관제탑을 닫기 전에 해야 할 일 입니다.

핸드오프는 작업 맥락을 기록해서 새 대화에서도 AI가 한 일과 할 일을 기억하고 바로 이어갈 수 있게 해주는 기능입니다.

세션이 길어져서 컨텍스트가 찰 수록 토큰을 더 많이 소모하므로, 작업이 끝났거나 대화가 길어졌을 땐 핸드오프를 하고 새로 대화방을 만드는 게 좋습니다.

*작업을 마무리하면 자동으로 handoff-lite를 사용하지만 마무리하지 않고 새로운 관제탑을 쓰거나 프로젝트 내에서 orche-lite를 쓰지 않고 단일 AI로 간단한 작업을 하셨으면 직접 `/handoff-lite`를 사용하여 수동으로 해야 합니다. (예시: 지금까지 한 거 `/handoff-lite` 해줘)*

- "세션 정리해줘", "핸드오프 해" 등 비슷한 맥락으로 말하면 자동으로 실행됩니다. 명령어를 외울 필요가 없습니다.
- 한 오케스트레이션이 끝나면 자동으로 핸드오프를 합니다.
- 대화가 길어지면 AI가 먼저 정리할지 물어봅니다.
- 정리가 끝나면 새 대화를 열고 `/orche-lite 이어서 해`라고 입력해 주세요.

**터미널에서 직접 보기**

터미널에서 아래 명령어를 치시면 현재 돌아가는 에이전트들을 확인하고, 각 서비스의 한도조회도 가능합니다.

- `orche watch`: 진행 상황
- `orche usage`: 남은 한도
- `orche doctor`: 설정 점검

도움말은 언제든 다시 “`/orche-lite 도움말 보여줘.`” 같이 도움말을 요청하면 다시 볼 수 있습니다.''', '''**6/6 Quick Guide**

**Setup is complete.**

**Getting Started**

Type `/orche-lite` once per conversation (`$orche-lite` in Codex), then talk naturally. Manual activation saves tokens.

**Example Instructions**

- "Add Google sign-in. Keep Claude's weekly usage below 35%."
- "Build three screens in parallel. Use Astra to code and Opus to review."
- "Fix the crash and keep reviewing until it passes."

*For small tasks, asking a single AI directly is faster and cheaper.*

**During Work**

If your app supports steering, you can give instructions anytime.

- "Wait, do Google sign-in first."
- "Switch the remaining reviews to agy."
- "What's left?"

**Changing Settings**

- "Change my settings"
- "Change the reviewer"
- "Turn off briefings"
- "Help"

**Handoff**

A handoff saves your progress so you can resume in a new conversation.

- Automatic when orchestration finishes.
- Available anytime with `/handoff-lite` or "Wrap up this session."
- Your AI will ask when conversations get long.

To resume, type `/orche-lite pick up where we left off` in a new conversation.

**Terminal Commands**

- `orche watch`: Progress
- `orche usage`: Remaining usage
- `orche doctor`: Setup check

Need this guide again? Just ask `/orche-lite help`.'''),
})

# Optional paragraph in the 'changed' screen when Pi steering was installed now.
CHANGED_PI = {
    'ko': 'Pi 스티어링을 설치했습니다. `/reload`를 입력하거나 새 세션을 열어 주세요.\n\n',
    'en': 'Pi steering has been installed. Enter `/reload` or open a new session.\n\n',
}

# Help shares the guide body but omits the step number and completion message.
SCREENS['help'] = tuple(
    title.replace('6/6 ', '', 1) + '\n\n' + body
    for title, _, body in (screen.split('\n\n', 2) for screen in SCREENS['done'])
)

# Optional last line in the 'done'/'help' screen when Pi steering was installed now.
DONE_PI = {
    'ko': '\n\nPi 스티어링을 켜려면 `/reload`를 입력하거나 새 세션을 열어 주세요.',
    'en': '\n\nTo turn on Pi steering, enter `/reload` or open a new session.',
}

# Leading words removed from single-item change screens.
_SINGLE_LEAD = {
    'ko': ('다음으로 ', '마지막으로 '),
    'en': ('Next, ', 'Finally, '),
}


def manual_prompt(lang):
    """Reuse the complete manual option, without its list number."""
    return _MODEL_CHOICES[0 if lang == 'ko' else 1].splitlines()[1].partition('. ')[2]


def render_screen(step, lang, single=False):
    """Return one fixed screen, optionally as a single-item change screen."""
    text = SCREENS[step][0 if lang == 'ko' else 1]
    if not single:
        return text
    lines = text.split('\n')
    lines[0] = re.sub(r' \([1-6]/6\)(?=\])', '', lines[0])
    lines[0] = re.sub(r'^\*\*(\d+/\d+) ', '**', lines[0])
    lines[0] = re.sub(r'^(\*\*\[(?:설정 마법사|Setup wizard)) \d+/\d+ — ', r'\1 — ', lines[0])
    text = '\n'.join(lines)
    for lead in _SINGLE_LEAD[lang]:
        marker = '\n\n' + lead
        if marker in text:
            head, tail = text.split(marker, 1)
            text = head + '\n\n' + tail[:1].upper() + tail[1:]
            break
    return text

# Fixed labels for the changed-item lines in the 'changed' screen.
CHANGE_LABELS = {
    'ko': {
        'permissions': '작업 권한', 'parallel': '동시 작업', 'repeat': '반복 횟수',
        'briefing': '작업 전 브리핑',
        'planner': '관제탑', 'standard': '라이트 워커', 'heavy_worker': '헤비 워커',
        'review': '라이트 리뷰어', 'heavy_review': '헤비 리뷰어', 'light': '단순 탐색기',
    },
    'en': {
        'permissions': 'Permissions', 'parallel': 'Parallel work', 'repeat': 'Repeat counts',
        'briefing': 'Pre-task briefing',
        'planner': 'Coordinator', 'standard': 'Light worker', 'heavy_worker': 'Heavy worker',
        'review': 'Light reviewer', 'heavy_review': 'Heavy reviewer',
        'light': 'Simple explorer',
    },
}

# Fixed labels and wording for the pre-task briefing template.
BRIEFING = {
    'ko': {
        'intro': "**시작하기 전에 이번 작업을 요약하겠습니다.**\n\n",
        'task': '**작업:** {value}\n\n',
        'parallel': '**병렬 작업:** {value}\n\n',
        'rounds': '**리뷰·수정 횟수:** {value}\n\n',
        'steps': '**단계**\n\n',
        'notes': '\n\n**특이사항**\n{lines}',
        'outro': '\n\n**해당 브리핑은 계획이며, 변수 발생 시 기존 에이전트 프로필을 참고해 '
                 '조금 수정 진행될 수 있습니다.**',
        'labels': {
            'impl': '구현', 'review': '리뷰', 'fix': '수정', 'final_review': '최종 리뷰',
            'final_fix': '최종 수정', 'check': '확인', 'explore': '조사', 'debate': '토론',
        },
        'coordinator': '관제탑',
        'reuse': '세션 재활용',
        'rounds_values': {
            'until-pass': '통과할 때까지', 'none': '리뷰 없음',
            'max': '최대 {n}번', 'once': '최대 {n}번 (이번 작업만)',
        },
    },
    'en': {
        'intro': "**Before starting, I'll summarize this task.**\n\n",
        'task': '**Task:** {value}\n\n',
        'parallel': '**Parallel work:** {value}\n\n',
        'rounds': '**Review and fix rounds:** {value}\n\n',
        'steps': '**Steps**\n\n',
        'notes': '\n\n**Notes**\n{lines}',
        'outro': '\n\n**This briefing is a plan and may change slightly based on existing '
                 'agent profiles if variables come up.**',
        'labels': {
            'impl': 'Implementation', 'review': 'Review', 'fix': 'Fix',
            'final_review': 'Final review', 'final_fix': 'Final fix', 'check': 'Check',
            'explore': 'Exploration', 'debate': 'Debate',
        },
        'coordinator': 'Coordinator',
        'reuse': 'session reused',
        'rounds_values': {
            'until-pass': 'Until it passes', 'none': 'No review',
            'max': 'Up to {n} times', 'once': 'Up to {n} times (this task only)',
        },
    },
}

STEP_KINDS = ('impl', 'review', 'fix', 'final_review', 'final_fix', 'check', 'explore', 'debate')


def _briefing_text(value, field):
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f'briefing {field} must be a non-empty string')
    return value


def _briefing_provider(value, field):
    if value is None:
        return ''
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f'briefing {field} must be a non-empty string')
    return value


def _briefing_rounds(value, words):
    if value in ('until-pass', 'none'):
        return words[value]
    if isinstance(value, dict) and set(value) == {'max', 'once'}:
        number, once = value['max'], value['once']
        if type(number) is not int or number < 1 or type(once) is not bool:
            raise ValueError('briefing rounds.max must be a positive integer and once true/false')
        return words['once' if once else 'max'].format(n=number)
    raise ValueError('briefing rounds must be {"max": N, "once": bool}, "until-pass" or "none"')


def render_briefing(data, lang, mode='show'):
    """Build the fixed pre-task briefing screen from content passed as JSON."""
    words = BRIEFING[lang]
    if not isinstance(data, dict):
        raise ValueError('briefing input must be a JSON object')
    allowed = {'task', 'parallel', 'rounds', 'steps', 'notes'}
    extra = set(data) - allowed
    if extra:
        raise ValueError('Unknown briefing keys: ' + ', '.join(sorted(extra)))
    for key in ('task', 'parallel', 'steps', 'rounds'):
        if key not in data:
            raise ValueError(f'briefing {key} is required')
    steps = data['steps']
    if not isinstance(steps, list) or not steps:
        raise ValueError('briefing steps must be a non-empty list')
    notes = data.get('notes', [])
    if not isinstance(notes, list):
        raise ValueError('briefing notes must be a list')
    if len(notes) > 5:
        raise ValueError('briefing notes may have at most 5 lines')
    notes = [_briefing_text(note, 'note') for note in notes]
    labels = words['labels']
    lines = []
    for number, step in enumerate(steps, 1):
        if not isinstance(step, dict):
            raise ValueError('briefing step must be an object')
        kind = step.get('kind')
        if kind not in STEP_KINDS:
            raise ValueError('briefing step kind must be one of: ' + ', '.join(STEP_KINDS))
        if kind == 'impl':
            if set(step) - {'kind', 'provider', 'items'}:
                raise ValueError('briefing impl step accepts kind, provider, items')
            items = step.get('items')
            if not isinstance(items, list) or not items:
                raise ValueError('briefing impl items must be a non-empty list')
            group_provider = _briefing_provider(step.get('provider'), 'provider')
            item_providers = []
            item_texts = []
            for item in items:
                if not isinstance(item, dict) or set(item) - {'text', 'provider'}:
                    raise ValueError('briefing impl item accepts text, provider')
                if 'text' not in item:
                    raise ValueError('briefing impl item text is required')
                item_texts.append(_briefing_text(item['text'], 'item text'))
                item_providers.append(_briefing_provider(item.get('provider'), 'item provider'))
            if not group_provider and item_providers and all(
                    p and p == item_providers[0] for p in item_providers):
                group_provider = item_providers[0]
                item_providers = [''] * len(item_providers)
            title = f"{number}. **{labels['impl']}**"
            if group_provider:
                title += f' (`{group_provider}`)'
            lines.append(title)
            for index, (text, provider) in enumerate(zip(item_texts, item_providers), 1):
                line = f'   - {number}.{index} {text}'
                if provider:
                    line += f' (`{provider}`)'
                lines.append(line)
            continue
        if kind == 'check':
            if set(step) - {'kind', 'text'}:
                raise ValueError('briefing check step accepts kind, text')
            if 'text' not in step:
                raise ValueError('briefing check step text is required')
            text = _briefing_text(step['text'], 'step text')
            lines.append(f"{number}. **{labels['check']}:** {text} ({words['coordinator']})")
            continue
        if set(step) - {'kind', 'text', 'provider', 'reuse'}:
            raise ValueError('briefing step accepts kind, text, provider, reuse')
        if 'text' not in step:
            raise ValueError('briefing step text is required')
        text = _briefing_text(step['text'], 'step text')
        provider = _briefing_provider(step.get('provider'), 'provider')
        reuse = step.get('reuse', False)
        if type(reuse) is not bool:
            raise ValueError('briefing reuse must be true/false')
        if reuse and kind not in ('fix', 'final_fix'):
            raise ValueError('briefing reuse is only valid for fix and final_fix steps')
        line = f"{number}. **{labels[kind]}:** {text}"
        if reuse:
            detail = f"`{provider}`, {words['reuse']}" if provider else words['reuse']
            line += f' ({detail})'
        elif provider:
            line += f' (`{provider}`)'
        lines.append(line)
    text = words['intro']
    text += words['task'].format(value=_briefing_text(data['task'], 'task'))
    text += words['parallel'].format(value=_briefing_text(data['parallel'], 'parallel'))
    text += words['rounds'].format(value=_briefing_rounds(data['rounds'], words['rounds_values']))
    text += words['steps'] + '\n'.join(lines)
    if notes:
        text += words['notes'].format(lines='\n'.join('- ' + note for note in notes))
    text += words['outro']
    if mode == 'confirm':
        text += '\n\n' + ('이대로 진행할까요?' if lang == 'ko' else 'Proceed with this plan?')
    return text
