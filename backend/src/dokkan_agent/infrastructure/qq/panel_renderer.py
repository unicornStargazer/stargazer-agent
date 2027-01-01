"""图片和纯文本共用同一份战报，避免降级时丢失计算口径。"""

import asyncio
import base64
import html
import logging
import math
import re
import shutil
import tempfile
from pathlib import Path
from typing import Any

import httpx

from dokkan_agent.application.runtime.models import CalculationResultReady, ClarificationRequested

LOGGER = logging.getLogger(__name__)
MAC_CHROME = '/Applications/Google Chrome.app/Contents/MacOS/Google Chrome'
type Data = dict[str, Any]
type Metrics = list[tuple[str, str]]
type Sections = list[tuple[str, Metrics]]


def resolve_chrome_binary(configured: str | None = None) -> str | None:
    for candidate in (configured, MAC_CHROME, 'google-chrome', 'chromium'):
        if candidate:
            binary = shutil.which(candidate)
            if binary:
                return binary
    return None


def _object(data: Data, key: str) -> Data:
    value = data.get(key)
    match value:
        case dict():
            return value
    return {}


def _value(value: Any) -> str:
    match value:
        case {'minDamage': low, 'maxDamage': high} if low is not None and high is not None:
            minimum = _value(low)
            maximum = _value(high)
            return f'{minimum}~{maximum}'
        case dict():
            for key in ('finalValue', 'damage', 'finalDamage', 'totalDamage', 'label', 'name', 'description', 'summary', 'text'):
                item = value.get(key)
                if item is not None:
                    formatted = _value(item)
                    return formatted
            return ''
        case list():
            parts = []
            for item in value:
                part = _value(item)
                if part:
                    parts.append(part)
            joined = '、'.join(parts)
            return joined
        case None:
            return ''
        case bool():
            return '开启' if value else '关闭'
        case int():
            return f'{value:,}'
        case float():
            integral = value.is_integer()
            if not integral:
                return f'{value}'
            return f'{value:,.0f}'
        case _:
            return f'{value}'


def _metrics(data: Data, fields: dict[str, str]) -> Metrics:
    rows: Metrics = []
    pairs = fields.items()
    for label, keys in pairs:
        candidates = keys.split()
        for key in candidates:
            raw = data.get(key)
            text = _value(raw)
            if text:
                percentage = key.endswith(('Pct', 'Percent'))
                if percentage and '%' not in text:
                    text += '%'
                rows.append((label, text))
                break
    return rows


def _attack(data: Data) -> Metrics:
    attack = _object(data, 'attackResult')
    turn = _object(data, 'turnSummary')
    expected = _object(turn, 'expectedTurn')
    fields = {'攻击面板': 'finalValue', '全属性克制': 'effectiveAllTypesValue', '暴击': 'criticalValue', '期望有效': 'expectedEffectiveValue'}
    rows = _metrics(attack, fields)
    crit = _metrics(turn, {'总暴击率': 'totalCritRatePct'})
    totals = {'必杀次数': 'superAttackCount superCount saCount expectedSuperCount', '原始总攻': 'totalRawAttack totalRawAtk rawTotalAttack totalAttack rawAttack', '期望有效总攻': 'expectedEffectiveAttack totalExpectedEffectiveAttack totalExpectedEffectiveAtk expectedEffectiveValue expectedEffective'}
    summary = _metrics(expected, totals)
    return rows + crit + summary


def _defense(data: Data, snapshot: Data) -> Metrics:
    breakdown = _object(data, 'defenseBreakdown')
    fields = {'动前防御': 'preAction', '动前受击': 'preActionOnHit', '动后保底': 'postActionGuaranteed', '动后最高': 'postActionMax'}
    rows = _metrics(breakdown, fields)
    if not rows:
        rows = _metrics(data, {'防御面板': 'defenseResult'})
    tags = {'减伤': 'damageReductionPct totalDamageReductionPct damageReductionPcts damageReduction', '全属性格挡': 'guardAll guardAllTypes', '动前减伤': 'preActionDamageReductionPct preActionDrPct', '动后减伤': 'postActionDamageReductionPct postActionDrPct', '动前格挡': 'preActionGuardAll', '动后格挡': 'postActionGuardAll'}
    protection = _metrics(snapshot, tags)
    return rows + protection


def _damage(data: Data) -> Metrics:
    nested = _object(data, 'damageResult')
    damage = {**data, **nested}
    boss = _object(damage, 'bossContext')
    context = {**damage, **boss}
    fields = {'Boss': 'bossName', '敌方属性': 'enemyPropType', '攻击类型': 'enemyAttackType', '敌方攻击': 'enemyAttackPanel'}
    rows = _metrics(context, fields)
    results = {'动前承伤': 'preActionTakenResult preActionTaken', '动后承伤': 'takenResult taken', '造成伤害': 'dealtResult dealt'}
    values = _metrics(damage, results)
    if not values and 'damageResult' in data:
        values = _metrics(data, {'伤害': 'damageResult'})
    if not values and not nested:
        return []
    return rows + values


def _report(card: CalculationResultReady) -> tuple[str, str, Sections]:
    data = card.data
    resolved = _object(data, 'resolvedCard')
    snapshot = _object(data, 'combatSnapshot')
    info = {**card.parameters, **data, **resolved}
    names = {'base': '基础', 'eza': '极限Z', 'seza': '超极限Z'}
    state = info.get('stateKey', 'base')
    key = f'{state}'.lower()
    info['stateKey'] = names.get(key, state)
    info['links'] = snapshot.get('activeLinkSummary')
    card_name = info.get('cardName')
    name = card_name or '战斗结算'
    header = _metrics(info, {'属性': 'propType', '状态': 'stateKey', '潜能': 'potentialPercent', '链接': 'links'})
    labels = [f'{label} {value}' for label, value in header]
    subtitle = '  /  '.join(labels)
    focus = data.get('displayFocus', 'both')
    sections: Sections = []
    if focus in ('attack', 'dealt', 'both'):
        attack = _attack(data)
        if attack:
            sections.append(('攻击', attack))
    if focus in ('defense', 'taken', 'both'):
        defense = _defense(data, snapshot)
        if defense:
            sections.append(('防御', defense))
    damage = _damage(data)
    if damage:
        sections.append(('Boss / 伤害', damage))
    conditions = snapshot.get('appliedConditions')
    match conditions:
        case list():
            tags: Metrics = []
            for condition in conditions[:8]:
                text = _value(condition)
                if text:
                    tags.append(('', text))
            if tags:
                sections.append(('生效条件', tags))
    return f'{name}', subtitle, sections


def format_panel_text_fallback(card: CalculationResultReady) -> str:
    name, subtitle, sections = _report(card)
    lines = [f'【{name}】', subtitle]
    for title, rows in sections:
        items = [f'{label}：{value}' if label else value for label, value in rows]
        body = '  ·  '.join(items)
        lines.append(f'【{title}】{body}')
    report = '\n'.join(lines)
    return report


_STYLE = '''
*{box-sizing:border-box}html{background:#0b0f17;color:#f1f5f9;font:16px system-ui,sans-serif}
body{margin:0;width:720px;padding:20px 24px;background:radial-gradient(ellipse at top right,#17304a,transparent 55%)}
img{width:48px;height:48px;border-radius:10px;object-fit:cover}
img.hero{float:left;width:64px;height:64px;border:2px solid #a78036;margin:10px 14px 0 0}
img.boss{border:2px solid #dc4444;vertical-align:middle;margin-right:10px}
aside:has(>img){grid-template-columns:40px 48px 1fr;align-items:center}
header{border-left:5px solid #f59e0b;padding-left:16px;height:94px}
small,h2{color:var(--accent,#f59e0b);font-weight:800;letter-spacing:2px}
h1,p,h2,b,span{margin:0;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
h1{font-size:28px;line-height:44px}p,span{color:#b8c9dd}p{line-height:26px}
section{--accent:#38bdf8;border:1px solid var(--accent);border-radius:10px;padding:8px 12px;margin-top:12px;background:#101927}
section[data-kind=攻击],section[data-kind^=Boss]{--accent:#f59e0b}
h2{font-size:16px;line-height:26px}main{display:grid;grid-template-columns:repeat(3,minmax(0,1fr));gap:5px}
div{background:#1b293c;border-radius:5px;padding:3px 9px;height:48px}
span,b{display:block}span{font-size:13px;line-height:18px}b{font-size:18px;line-height:24px;font-variant-numeric:tabular-nums}
section[data-kind=生效条件] div{height:30px}section[data-kind=生效条件] b{font-size:14px;color:#93dcff}
'''


def render_panel_html(card: CalculationResultReady, commentary: str | None = None, avatars: dict[str, str] | None = None) -> tuple[str, int]:
    name, subtitle, sections = _report(card)
    safe_name = html.escape(name)
    safe_info = html.escape(subtitle)
    hero, enemy = _panel_urls(card.data)
    portrait = _avatar(hero, avatars, 'hero')
    boss = _avatar(enemy, avatars, 'boss')
    pieces = [
        f'<!doctype html><html lang=zh-CN><meta charset=utf-8><style>{_STYLE}</style><body>',
        f'<header>{portrait}<small>DOKKAN  //  BATTLE REPORT</small><h1>{safe_name}</h1><p>{safe_info}</p></header>',
    ]
    height = 134
    for title, rows in sections:
        heading = html.escape(title)
        is_boss = title.startswith('Boss')
        icon = boss if is_boss else ''
        if icon:
            height += 26
        pieces.append(f'<section data-kind="{heading}"><h2>{icon}{heading}</h2><main>')
        for label, value in rows:
            caption = html.escape(label)
            text = html.escape(value)
            pieces.append(f'<div><span>{caption}</span><b>{text}</b></div>')
        pieces.append('</main></section>')
        # 三列网格，条件标签不占指标标题行。
        count = len(rows)
        height += 51 + (count + 2) // 3 * (35 if title == '生效条件' else 53)
    if commentary:
        fragment, extra = _markdown_to_html(commentary)
        pieces.append(f'<section><h2>战术解读与建议</h2><article>{fragment}</article></section>')
        height += extra + 80
    pieces.append('</body></html>')
    document = ''.join(pieces)
    compact = max(420, height)
    return document, compact


async def _screenshot(binary: str, folder: Path, document: str, height: int) -> bytes:
    page = folder / 'card.html'
    image = folder / 'panel.png'
    await asyncio.to_thread(page.write_text, document, encoding='utf-8')
    uri = page.as_uri()
    flags = [
        '--headless=new', '--disable-gpu', '--no-sandbox', '--hide-scrollbars', '--force-device-scale-factor=2',
        '--disable-background-networking', '--no-first-run', f'--user-data-dir={folder}/profile',
        f'--window-size=720,{height}', f'--screenshot={image}', uri,
    ]
    process = await asyncio.create_subprocess_exec(binary, *flags, stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL)
    try:
        waiting = process.wait()
        code = await asyncio.wait_for(waiting, timeout=15)
    finally:
        # 超时和服务关闭均须回收 Chrome，再删除配置目录。
        if process.returncode is None:
            process.kill()
            await process.wait()
    if code:
        raise RuntimeError('Chrome 截图失败')
    png = await asyncio.to_thread(image.read_bytes)
    valid = png.startswith(b'\x89PNG\r\n\x1a\n')
    if not valid:
        raise ValueError('截图格式异常')
    return png


async def _screenshot_html(document: str, height: int, chrome_path: str | None) -> bytes | None:
    try:
        binary = resolve_chrome_binary(chrome_path)
        if not binary:
            LOGGER.warning('未找到 Chrome，改用文字战报')
            return None
        temporary = tempfile.TemporaryDirectory()
        with temporary as directory:
            folder = Path(directory)
            # 超长回复不能截断，改用完整文字发送。
            if height > 3600:
                return None
            viewport = max(280, height)
            png = await _screenshot(binary, folder, document, viewport)
            return png
    except Exception as error:
        LOGGER.warning('卡片渲染失败，改用文字战报：%s', error.__class__.__name__)
        return None


_STYLE += '''
article,aside,footer{font-size:18px;line-height:29px;overflow-wrap:anywhere}
article p,article h1,article h2,article h3,aside p,body>h1{white-space:normal;overflow:visible;margin:0;padding:3px 0;line-height:29px;letter-spacing:0}
article h1,body>h1{font-size:24px;line-height:34px}article h2{font-size:21px}article h3{font-size:19px;color:#7dd3fc}
article ul,article ol{margin:0;padding:0 0 0 36px}li{padding:3px 0}li::marker,strong,footer{color:#ffcc70}
code{background:#23354d;color:#91deff;font:16px monospace}
aside{display:grid;grid-template-columns:40px 1fr;gap:12px;background:#172538;padding:12px;margin-top:10px;border-radius:9px}
mark{background:#503813;color:#ffd578;border:1px solid #bc8b37;border-radius:8px;text-align:center;font:bold 22px/38px system-ui;height:40px}
aside.exclusive{border-left:4px solid #f97316}
em.mutex{display:inline-block;margin-left:8px;padding:0 9px;border-radius:16px;background:#f97316;color:#241207;font:bold 15px/26px sans-serif;white-space:nowrap}
footer{padding-top:14px}
'''


def _lines(text: str, width: int) -> int:
    # 按显示字符计宽，避免 HTML 实体虚增高度。
    units = 0
    for char in text:
        narrow = char.isascii()
        units += 55 if narrow else 100
    count = math.ceil(units / (100 * width))
    rows = max(1, count)
    return rows


def _markdown_to_html(text: str) -> tuple[str, int]:
    pieces: list[str] = []
    height = 0
    active = ''
    lines = text.splitlines()
    for raw in lines:
        line = raw.strip()
        prefix = re.match(r'^(#{1,3}|[-*•]|[0-9]+[.])\s+', line)
        marker = ''
        body = line
        if prefix:
            marker = prefix.group(1)
            start = prefix.end()
            body = line[start:]
        safe = html.escape(body)
        inline = re.sub(r'`([^`]+)`', r'<code>\1</code>', safe)
        rich = re.sub(r'\*\*(.+?)\*\*', r'<strong>\1</strong>', inline)
        group = 'ul' if marker in ('-', '*', '•') else ''
        ordered = marker.endswith('.')
        if ordered:
            group = 'ol'
        if active != group:
            if active:
                pieces.append(f'</{active}>')
            if group:
                pieces.append(f'<{group}>')
            active = group
        if not line:
            pieces.append('<p></p>')
            height += 6
            continue
        tag = 'li' if group else 'p'
        width = 32 if group else 34
        heading = marker.startswith('#')
        if heading:
            level = len(marker)
            tag = f'h{level}'
            width = 23 + level * 3
        pieces.append(f'<{tag}>{rich}</{tag}>')
        rows = _lines(body, width)
        height += rows * (34 if tag == 'h1' else 30) + 6
    if active:
        pieces.append(f'</{active}>')
    fragment = ''.join(pieces)
    return fragment, height


def _document(title: str, body: str, height: int) -> tuple[str, int]:
    heading = html.escape(title)
    rows = _lines(title, 26)
    document = (
        f'<!doctype html><html lang=zh-CN><meta charset=utf-8><style>{_STYLE}</style><body>'
        f'<small>DOKKAN  //  INTEL</small><h1>{heading}</h1>{body}</body></html>'
    )
    viewport = max(280, height + rows * 34 + 126)
    return document, viewport


def render_text_html(content: str, title: str = 'DOKKAN 战术情报') -> tuple[str, int]:
    fragment, height = _markdown_to_html(content)
    page = _document(title, f'<section><article>{fragment}</article></section>', height)
    return page


def describe_exclusive_groups(event: ClarificationRequested) -> dict[str, str]:
    # 按首次出现顺序编号，内部组名仅用于查找。
    counts: dict[str, int] = {}
    for option in event.options:
        group = option.exclusive_group
        if group:
            previous = counts.get(group, 0)
            counts[group] = previous + 1
    entries = counts.items()
    active = [(key, count) for key, count in entries if count >= 2]
    labels = {}
    numbered = enumerate(active, start=1)
    for index, (key, count) in numbered:
        total = len(active)
        prefix = '互斥' if total == 1 else f'互斥组{index}'
        choice = '二选一' if count == 2 else f'{count}选一'
        labels[key] = f'{prefix} · {choice}'
    return labels


def clarification_hint(event: ClarificationRequested, has_groups: bool) -> str:
    hint = '请回复编号（仅选 1 项）'
    if event.selection_mode == 'multiple':
        hint = '请回复编号（多选用空格分隔）'
        if has_groups:
            hint = '请回复编号（多选用空格分隔，同组互斥项仅选 1 个）'
    if event.allow_custom_input:
        hint += '，也可直接输入说明'
    return hint


def render_clarification_html(event: ClarificationRequested, avatars: dict[str, str] | None = None) -> tuple[str, int]:
    groups = describe_exclusive_groups(event)
    question, height = _markdown_to_html(event.question)
    pieces = [f'<article>{question}</article>']
    options = enumerate(event.options, start=1)
    for number, option in options:
        url = option.card_icon or ''
        icon = _avatar(url, avatars, 'choice')
        width = 28 if icon else 31
        label = html.escape(option.label)
        description = option.description or ''
        detail = html.escape(description)
        paragraph = f'<p>{detail}</p>' if detail else ''
        badge = groups.get(option.exclusive_group or '')
        style = ' class="exclusive"' if badge else ''
        chip = f'<em class="mutex">{badge}</em>' if badge else ''
        if badge:
            height += 30  # 徽章可能独占一行。
        pieces.append(f'<aside{style}><mark>{number}</mark>{icon}<article><strong>{label}</strong>{chip}{paragraph}</article></aside>')
        rows = _lines(option.label, width)
        if description:
            extra = _lines(description, width)
            rows += extra
        height += 46 + rows * 30
    has_groups = bool(groups)
    hint = clarification_hint(event, has_groups)
    if groups:
        height += 30
    pieces.append(f'<footer>{hint}</footer>')
    body = ''.join(pieces)
    page = _document(event.title, body, height + 50)
    return page


async def render_panel_png(card: CalculationResultReady, chrome_path: str | None = None, commentary: str | None = None) -> bytes | None:
    urls = _panel_urls(card.data)
    pending = [url for url in urls if url]
    avatars = await _resolve_avatar_map(pending)
    document, height = render_panel_html(card, commentary, avatars)
    png = await _screenshot_html(document, height, chrome_path)
    return png


async def render_text_png(content: str, chrome_path: str | None = None, title: str = 'DOKKAN 战术情报') -> bytes | None:
    document, height = render_text_html(content, title)
    png = await _screenshot_html(document, height, chrome_path)
    return png


async def render_clarification_png(event: ClarificationRequested, chrome_path: str | None = None) -> bytes | None:
    urls = [option.card_icon for option in event.options if option.card_icon]
    avatars = await _resolve_avatar_map(urls)
    document, height = render_clarification_html(event, avatars)
    png = await _screenshot_html(document, height, chrome_path)
    return png


async def _fetch_image_data_uri(url: str) -> str | None:
    allowed = url.startswith(('http://', 'https://'))
    if not allowed:
        return None
    try:
        client = httpx.AsyncClient(timeout=3.0, follow_redirects=True)
        async with client:
            stream = client.stream('GET', url)
            async with stream as response:
                response.raise_for_status()
                headers = response.headers
                content_type = headers.get('content-type', '')
                mime, _, _ = content_type.partition(';')
                mime = mime.strip()
                valid = re.fullmatch(r'image/[a-zA-Z0-9.+-]+', mime, re.I)
                if not valid:
                    return None
                # 流式限制实际体积，不依赖响应头。
                image = bytearray()
                chunks = response.aiter_bytes()
                async for chunk in chunks:
                    size = len(image)
                    extra = len(chunk)
                    if size + extra > 2 * 1024 * 1024:
                        return None
                    image.extend(chunk)
                if not image:
                    return None
                raw = base64.b64encode(image)
                encoded = raw.decode('ascii')
                return f'data:{mime};base64,{encoded}'
    except (httpx.HTTPError, httpx.InvalidURL, ValueError):
        return None


async def _resolve_avatar_map(urls: list[str]) -> dict[str, str]:
    unique = dict.fromkeys(urls)
    tasks = []
    for url in unique:
        task = _fetch_image_data_uri(url)
        tasks.append(task)
    results = await asyncio.gather(*tasks)
    pairs = zip(unique, results, strict=True)
    return {url: uri for url, uri in pairs if uri}


def _panel_urls(data: Data) -> tuple[str, str]:
    resolved = _object(data, 'resolvedCard')
    boss = _object(data, 'bossContext')
    hero = resolved.get('cardIcon')
    if not hero:
        hero = data.get('cardIcon')
    enemy = boss.get('bossIcon')
    if not enemy:
        enemy = data.get('bossIcon')
    match hero, enemy:
        case str(), str():
            return hero, enemy
        case str(), _:
            return hero, ''
        case _, str():
            return '', enemy
    return '', ''


def _avatar(url: str, avatars: dict[str, str] | None, kind: str) -> str:
    if not avatars or not url:
        return ''
    uri = avatars.get(url, '')
    embedded = uri.startswith('data:image/')
    if not embedded:
        return ''
    source = html.escape(uri)
    return f'<img class="{kind}" src="{source}" alt="" onerror="this.remove()">'
