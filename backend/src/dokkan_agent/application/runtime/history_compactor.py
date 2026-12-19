"""按最近轮次优先生成确定性的历史摘要。"""

from dokkan_agent.domain.conversation.models import ConversationTurn
from dokkan_agent.domain.memory.models import RollingSummary, SessionWorkingMemory

RECENT_FULL_TURNS = 6
MAX_SUMMARY_CHARS = 1200
USER_SNIPPET_CHARS = 48
ASSISTANT_SNIPPET_CHARS = 72


def _snippet(text: str, limit: int) -> str:
    lines = text.splitlines()
    single = ' '.join(lines)
    return single[:limit]


def _entity_index(memory: SessionWorkingMemory) -> str:
    card_index = memory.cards
    boss_index = memory.bosses
    cards = card_index.values()
    bosses = boss_index.values()
    names = [f'卡片{card.card_id} {card.name}' for card in cards]
    names.extend(f'Boss{boss.map_id} {boss.boss_name}' for boss in bosses)
    if not names:
        return ''
    entities = '、'.join(names)
    index = _snippet('已确认实体：' + entities, MAX_SUMMARY_CHARS)
    return index


def build_rolling_summary(dropped_turns: tuple[ConversationTurn, ...], memory: SessionWorkingMemory) -> RollingSummary | None:
    if not dropped_turns:
        return None
    count = len(dropped_turns)
    index = _entity_index(memory)
    lines = [index] if index else []
    size = len(index)
    numbers = range(count, 0, -1)
    for number in numbers:
        turn = dropped_turns[number - 1]
        question = _snippet(turn.user_content, USER_SNIPPET_CHARS)
        answer = _snippet(turn.assistant.content, ASSISTANT_SNIPPET_CHARS)
        line = f'第{number}轮 问：{question} → 答：{answer}'
        length = len(line)
        size += length + (1 if lines else 0)
        if size > MAX_SUMMARY_CHARS:
            break
        lines.insert(1 if index else 0, line)
    text = '\n'.join(lines)
    summary = RollingSummary(covered_turns=count, text=text)
    return summary
