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
    '1-2': ('''**[설정 마법사 1-2/6 — 작업 마무리 방식]**

모든 검증과 교차 리뷰가 통과했을 때, 결과를 어디까지 자동으로 마무리할지 고릅니다.
*(어떤 방식을 골라도 온라인 `git push`와 복구 불가한 강제 덮어쓰기·초기화는 자동으로 실행하지 않으며, 직접 지시하실 때만 진행합니다.)*

1. `local`: 온라인 `git push`를 제외한 로컬 마무리(작업 폴더 반영·로컬 커밋·충돌 없는 로컬 브랜치 병합·임시 폴더 및 완료 브랜치 정리)까지 전부 자동으로 마칩니다.
2. `commit`: 병렬 작업 결과를 반영·정리하고, 이번 작업에서 바꾼 파일만 자동 로컬 `git commit`합니다. 브랜치 병합·푸시는 확인합니다.
3. `merge` (추천): 병렬 작업 결과를 내 작업 폴더에 자동 반영하고 임시 폴더를 정리합니다. 커밋·브랜치 병합·푸시는 확인합니다.
4. `ask`: 병렬 결과 반영 전에도 미리보기를 보여주고, 커밋·병합·정리 모두 매번 확인합니다.

번호(1, 2, 3, 4)로 답해 주세요.''', '''**[Setup wizard 1-2/6 — Finish mode]**

Choose how much to do automatically once all checks and cross-reviews pass.
*(In every mode, `git push` and irreversible overwrites or resets require your explicit instructions. They never run automatically.)*

1. `local`: Automatically apply results to your working folder, commit locally, merge local branches when there are no conflicts, and clean up temporary folders and completed branches. Never push automatically.
2. `commit`: Apply parallel results, clean up temporary folders, and automatically run `git commit` locally only for files changed by this task. Ask before merging branches or pushing.
3. `merge` (recommended): Automatically apply parallel results to your working folder and clean up temporary folders. Ask before committing, merging branches, or pushing.
4. `ask`: Show a preview and ask before applying parallel results. Ask every time before committing, merging, or cleaning up.

Reply with a number (1, 2, 3, 4).'''),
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
6. 작업 마무리 방식
7. 처음부터 다시 설정

번호로 답해 주세요.''', '''**Change settings**

What would you like to change?

1. Permissions
2. Parallel work
3. Repeat counts
4. Reset agent profiles
5. Pre-task briefing
6. Finish mode
7. Start setup over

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
    'welcome': ('''**Orche-lite**에 오신 것을 환영합니다.
지금 대화 중인 AI가 관제탑이 되어 여러 AI에게 작업을 분배·검토하는 경량 오케스트레이션 스킬입니다.

- **토큰 절약:** 규칙 작업은 Python 엔진이 처리하고, AI는 판단·구현에만 집중합니다.
- **병렬·교차 검증:** 여러 AI가 동시에 작업하고 다른 AI가 검토합니다.
- **자동 한도·장기 기억:** 남은 사용량에 맞춰 모델을 배정하고 MD 파일로 맥락을 이어갑니다.

최초 설정은 한 번만 진행하며, 언제든 바꿀 수 있습니다.
문의·제보: [GitHub 이슈](https://github.com/SlopSpitBoy/Orche-lite/issues/new) · [spitslopboy@gmail.com](mailto:spitslopboy@gmail.com)

**준비되셨으면 "시작"이라고 입력해 주세요.**''', '''Welcome to **Orche-lite**.
This lightweight orchestration skill lets the AI you're chatting with assign tasks to other AIs and review their work.

- **Save tokens:** Python handles rule-based tasks so AI can focus on decisions and implementation.
- **Work in parallel:** Multiple AIs work at once while another AI reviews their results.
- **Manage limits and retain context:** Orche-lite assigns models based on remaining usage and saves context in Markdown files.

Set up once and change your settings anytime.
Questions or bug reports: [GitHub Issues](https://github.com/SlopSpitBoy/Orche-lite/issues/new) · [spitslopboy@gmail.com](mailto:spitslopboy@gmail.com)

**Type "Start" when you're ready.**'''),
    'done': ('''**6/6 사용법 안내**

**설정이 끝났습니다.**

**시작하기**
새 대화에서 `/orche-lite`를 한 번 입력한 뒤 평소처럼 말하면 됩니다. (Codex는 `$orche-lite`)
*짧은 수정은 일반 대화에서 바로 요청하는 편이 빠르고 토큰도 적게 듭니다.*

**자연어 지시 예시**
- "로그인에 카카오 계정 추가해 줘. 클로드는 주간 한도 35%까지만 쓰고 나머지는 agy로."
- "검색·알림·프로필을 동시에 만들고 다른 회사 AI로 리뷰해 줘. 합치기 전에 보여줘."
- 작업 중 방향 수정·진행 확인도 말로 바로 지시할 수 있습니다.

**설정 변경**
`"설정 바꿔줘"`, `"리뷰어 바꿔줘"`, `"브리핑 꺼줘"`, `"도움말"`처럼 말하면 됩니다.

**핸드오프 (세션 정리)**
작업이 끝나면 자동 기록되며, 중간 정리나 일반 작업은 `"세션 정리해줘"` 또는 `/handoff-lite`로 저장합니다. 새 대화에서는 `/orche-lite 이어서 해`로 이어갑니다.

**터미널 명령**
`orche watch`(진행) · `orche usage`(한도) · `orche doctor`(점검)''', '''**6/6 Quick Guide**

**Setup is complete.**

**Getting Started**
In a new chat, type `/orche-lite` once (`$orche-lite` in Codex), then talk as usual.
*For small edits, asking directly in a regular chat is faster and uses fewer tokens.*

**Example Requests**
- "Add Kakao sign-in. Use up to 35% of Claude's weekly limit, then switch to agy."
- "Build search, notifications, and profiles in parallel. Have another provider's AI review them. Show me before merging."
- You can also change direction or ask for a progress update mid-task.

**Changing Settings**
Say `"Change my settings"`, `"Change the reviewer"`, `"Turn off briefings"`, or `"Help"`.

**Handoff (Session Wrap-up)**
Orche-lite saves progress automatically when work ends. To save mid-task or in a regular chat, say `"Wrap up this session"` or use `/handoff-lite`. Resume in a new chat with `/orche-lite pick up where we left off`.

**Terminal Commands**
`orche watch` (progress) · `orche usage` (limits) · `orche doctor` (setup check)'''),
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


INSTALL_TOOLS = {'claude': 'Claude Code', 'codex': 'Codex CLI', 'agy': 'Antigravity CLI (`agy`)'}
ADD_HINT = {'ko': '다른 AI도 나중에 "AI 추가해줘"라고 말해 추가할 수 있습니다.',
            'en': 'You can add more AIs later by saying "add an AI".'}


def preparation_screen(state, command=None):
    ko = state['lang'] == 'ko'
    step = state['queue'][0]
    name = state.get('target')
    tool = INSTALL_TOOLS.get(name, name)
    reply = '번호(1, 2)로 답해 주세요.' if ko else 'Reply with a number (1, 2).'
    if step == 'agy-guide':
        body = ('**준비: Antigravity CLI (`agy`) 설치 안내**\n\n'
                'Antigravity 앱이 설치돼 있지만, 다른 앱과 달리 내장 CLI가 없어 `agy` CLI를 따로 설치해야 함께 쓸 수 있습니다.\n\n'
                '1. `agy` CLI 설치하기 (추천)\n2. 이번에는 빼고 진행하기' if ko else
                '**Preparation: install Antigravity CLI (`agy`)**\n\n'
                'The Antigravity app is installed, but unlike other apps it has no built-in CLI—'
                'you need to install the `agy` CLI separately to use it here.\n\n'
                '1. Install `agy` CLI (recommended)\n2. Skip for now')
    elif step == 'login':
        body = (f'**준비: {tool} 로그인 필요**\n\n{tool}가 설치돼 있지만 아직 로그인되지 않았습니다.\n\n'
                '1. 로그인하기 (추천)\n2. 이번에는 빼기' if ko else
                f'**Preparation: sign in to {tool}**\n\n{tool} is installed, but you are not signed in yet.\n\n'
                '1. Sign in (recommended)\n2. Skip for now')
    elif step == 'one':
        body = (f'**준비: AI 도구 확인**\n\n지금 쓸 수 있는 AI 도구는 {tool} 1개입니다.\n'
                '1개만으로도 시작할 수 있고, 검토도 같은 AI가 새 대화에서 진행합니다. 다른 AI를 추가하면 서로 교차 검토할 수 있습니다.\n\n'
                f'1. {tool}만으로 시작\n2. 다른 AI 추가하기 (추천)' if ko else
                f'**Preparation: check AI tools**\n\nOnly one AI tool ({tool}) is ready right now.\n'
                'You can start with one tool—reviews will run in a fresh conversation with the same AI. '
                "Adding another AI lets them cross-review each other's work.\n\n"
                f'1. Start with {tool} only\n2. Add another AI (recommended)')
    elif step == 'confirm-install':
        body = (f'**{tool} 설치 확인**\n\n아래 공식 명령으로 {tool}를 설치할까요?\n\n`{command}`\n\n'
                '1. 설치 진행하기\n2. 취소하기' if ko else
                f'**Confirm {tool} installation**\n\nRun the official command below to install {tool}?\n\n`{command}`\n\n'
                '1. Run install\n2. Cancel')
    else:
        reply = '번호로 답해 주세요.' if ko else 'Reply with a number.'
        if step == 'install':
            body = ('**준비: AI 도구 설치**\n\n지금 바로 쓸 수 있는 AI 도구가 없습니다.' if ko else
                    '**Preparation: install an AI tool**\n\nNo AI tools are ready to use right now.')
            body += '\n\n설치할 도구를 골라 주세요.' if ko else '\n\nChoose a tool to install.'
            last = '나중에 직접 설치하기' if ko else 'Install later on my own'
        else:
            body = '**준비: AI 도구 추가**\n\n추가할 도구를 골라 주세요.' if ko else '**Preparation: add an AI tool**\n\nChoose a tool to add.'
            last = '추가하지 않기' if ko else "Don't add"
        options = [INSTALL_TOOLS[key] for key in state['choices']] + [last]
        body += '\n\n' + '\n'.join(f'{i}. {item}' for i, item in enumerate(options, 1))
    return body + '\n\n' + reply + '\n'


def manual_prompt(lang):
    """Reuse the complete manual option, without its list number."""
    return _MODEL_CHOICES[0 if lang == 'ko' else 1].splitlines()[1].partition('. ')[2]


def guard_screen(lang, targets):
    names = ', '.join(targets)
    if lang == 'ko':
        if not names:
            return '설치하거나 업데이트할 보호 훅이 없습니다.\n'
        return ('**[설정 마법사 4-8 — 보호 훅]**\n\n'
                'Orche-lite 밖에서 실수로 작업을 위임하지 않도록 보호 훅을 설치하거나 업데이트할까요?\n'
                f'대상: {names}\n\n1. 설치 (추천)\n2. 건너뛰기\n')
    if not names:
        return 'No guard hooks to install or update.\n'
    return ('**[Setup wizard 4-8 — Guard hooks]**\n\n'
            'Install or update guard hooks to prevent accidental delegation outside Orche-lite?\n'
            f'Targets: {names}\n\n1. Install (recommended)\n2. Skip\n')


GUARD_RESULTS = {
    'ko': {'installed': '설치 완료', 'updated': '업데이트 완료', 'failed': '설치 실패',
           'unchanged': '이미 설치됨', 'skip': '보호 훅 설치를 건너뛰었습니다.'},
    'en': {'installed': 'installed', 'updated': 'updated', 'failed': 'installation failed',
           'unchanged': 'already installed', 'skip': 'Guard hook installation skipped.'},
}
CODEX_APPROVAL = {
    'ko': ('**Codex 보호 훅은 한 번 직접 승인해야 합니다.**\n'
           'ChatGPT 데스크톱 앱 채팅창에서는 `/hooks`가 열리지 않습니다.\n'
           '터미널(PowerShell 또는 macOS 터미널)에서 `codex`를 실행하고 `/hooks`를 한 번 입력해 승인하세요.\n'),
    'en': ('**Codex guard hooks require one-time manual approval.**\n'
           'The ChatGPT desktop app chat window cannot open `/hooks`.\n'
           'Run `codex` in a terminal (PowerShell or macOS Terminal) and enter `/hooks` once to approve.\n'),
}


def render_screen(step, lang, single=False):
    """Return one fixed screen, optionally as a single-item change screen."""
    text = SCREENS[step][0 if lang == 'ko' else 1]
    if not single:
        return text
    lines = text.split('\n')
    lines[0] = re.sub(r' \([1-6]/6\)(?=\])', '', lines[0])
    lines[0] = re.sub(r'^\*\*(\d+/\d+) ', '**', lines[0])
    lines[0] = re.sub(r'^(\*\*\[(?:설정 마법사|Setup wizard)) \d+(?:-\d+)?/\d+ — ', r'\1 — ', lines[0])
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
        'briefing': '작업 전 브리핑', 'finish': '작업 마무리 방식',
        'planner': '관제탑', 'standard': '라이트 워커', 'heavy_worker': '헤비 워커',
        'review': '라이트 리뷰어', 'heavy_review': '헤비 리뷰어', 'light': '단순 탐색기',
    },
    'en': {
        'permissions': 'Permissions', 'parallel': 'Parallel work', 'repeat': 'Repeat counts',
        'briefing': 'Pre-task briefing', 'finish': 'Finish mode',
        'planner': 'Coordinator', 'standard': 'Light worker', 'heavy_worker': 'Heavy worker',
        'review': 'Light reviewer', 'heavy_review': 'Heavy reviewer',
        'light': 'Simple explorer',
    },
}

# Fixed labels and wording for the pre-task briefing template.
BRIEFING = {
    'ko': {
        'intro': "**작업 전 요약**\n\n",
        'task': '**작업:** {value}\n\n',
        'parallel': '**병렬 작업:** {value}\n\n',
        'rounds': '**리뷰·수정 횟수:** {value}\n\n',
        'finish': '**마무리:** {value}\n\n',
        'steps': '**단계**\n\n',
        'notes': '\n\n**특이사항**\n{lines}',
        'outro': '\n\n*상황에 따라 저장된 프로필 범위 안에서 일부 조정될 수 있습니다.*',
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
        'intro': "**Pre-task summary**\n\n",
        'task': '**Task:** {value}\n\n',
        'parallel': '**Parallel work:** {value}\n\n',
        'rounds': '**Review and fix rounds:** {value}\n\n',
        'finish': '**Finish:** {value}\n\n',
        'steps': '**Steps**\n\n',
        'notes': '\n\n**Notes**\n{lines}',
        'outro': '\n\n*Details may adjust within your saved profiles if conditions change.*',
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


def _followup(data, words, notes, ko, confirm):
    roles = {}
    for step in data['steps']:
        kind = step['kind']
        if kind in ('fix', 'final_fix', 'check'):
            continue
        providers = roles.setdefault(kind, [])
        for source in (step, *step.get('items', [])):
            provider = source.get('provider')
            if provider and provider not in providers:
                providers.append(provider)
    assignments = ' → '.join(words['labels'][kind] + ''.join(f' `{p}`' for p in providers)
                             for kind, providers in roles.items()) or '—'
    if isinstance(data['rounds'], dict):
        n = data['rounds']['max']
        rounds = f'수정 최대 {n}번' if ko else f'up to {n} ' + ('fix' if n == 1 else 'fixes')
    elif data['rounds'] == 'until-pass':
        rounds = '통과할 때까지 수정' if ko else 'fix until it passes'
    else:
        rounds = words['rounds_values']['none'].lower()
    task, team, finish, note = (('추가 작업', '담당', '끝나면', '참고') if ko else
                                ('Additional work', 'Assigned to', 'Finish', 'Note'))
    lines = [f"**{task}:** {data['task']}", f'**{team}:** {assignments} ({rounds})',
             f"**{finish}:** {data['finish']}"]
    if notes:
        lines.append(f'**{note}:** ' + '; '.join(notes))
    if confirm:
        lines.append('진행할까요?' if ko else 'Proceed?')
    return '\n\n'.join(' '.join(line.splitlines()) for line in lines)


def render_briefing(data, lang, mode='show'):
    """Build the fixed pre-task briefing screen from content passed as JSON."""
    words = BRIEFING[lang]
    if not isinstance(data, dict):
        raise ValueError('briefing input must be a JSON object')
    allowed = {'task', 'parallel', 'rounds', 'finish', 'steps', 'notes', 'followup'}
    followup = data.get('followup', False)
    if type(followup) is not bool:
        raise ValueError('briefing followup must be true/false')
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
    if 'finish' in data or followup:
        text += words['finish'].format(value=_briefing_text(data.get('finish'), 'finish'))
    if followup:
        return _followup(data, words, notes, lang == 'ko', mode == 'confirm')
    text += words['steps'] + '\n'.join(lines)
    if notes:
        text += words['notes'].format(lines='\n'.join('- ' + note for note in notes))
    text += words['outro']
    if mode == 'confirm':
        text += '\n\n' + ('이대로 진행할까요?' if lang == 'ko' else 'Proceed with this plan?')
    return text
