"""Bibliographic references to exact RelRAG selections, independent of the output format."""

import datetime as dt
import re
from html import escape
from urllib.parse import urlsplit

HEADING = 'Список источников'
STYLES = ('gost', 'apa', 'ieee')
ELEMENT = r'indexed|(?:text|table|image):[1-9][0-9]{0,4}'
LOCATOR = re.compile(rf'({ELEMENT})(?:~([0-9]{{1,8}})-([0-9]{{0,8}}))?')
KINDS = {'indexed': 'текст', 'text': 'фрагм.', 'table': 'табл.', 'image': 'рис.'}


def public_base():
    from open_webui.config import WEBUI_URL

    # Downloaded files must not inherit a request's Host or a tool-supplied URL.
    url = WEBUI_URL.rstrip('/')
    parsed = urlsplit(url)
    if (
        parsed.scheme not in ('https', 'http')
        or not parsed.hostname
        or parsed.username is not None
        or parsed.query
        or parsed.fragment
        or re.search(r'[\s\\<>"()]', url)
    ):
        raise ValueError('Configure WEBUI_URL to link to RelRAG sources')
    return url


def describe(file):
    meta = (file.meta or {}).get('data')
    meta = meta if isinstance(meta, dict) else {}

    def field(key):
        value = meta.get(key)
        if isinstance(value, (str, int)):
            return ' '.join(str(value).split())[:160]
        return ''

    year = field('year')
    return {
        'id': file.id,
        'title': field('title') or ' '.join(file.filename.split())[:200],
        'author': field('author'),
        'year': year if re.fullmatch(r'\d{4}', year) else '',
    }


def selection(locator):
    match = LOCATOR.fullmatch(locator)
    if not match:
        raise ValueError('Invalid element')
    key, start, end = match.groups()
    result = {'element': key}
    if start is not None:
        if key.startswith('image:') or (end and int(end) <= int(start)):
            raise ValueError('Invalid element range')
        result['start'] = int(start)
        if end:
            result['end'] = int(end)
    return result


def locator_for(block, source):
    key = block.get('element')
    if key is None and (
        block.get('attachment')
        or source['name'].lower().endswith(('.svg', '.png', '.jpg', '.jpeg', '.bmp', '.webp', '.gif', '.tif', '.tiff'))
    ):
        if 'start' in block or 'end' in block:
            raise ValueError('Select one text or table element for a range')
        return 'file' if block.get('attachment') else 'image:1'
    if not isinstance(key, str) or not re.fullmatch(ELEMENT, key):
        raise ValueError('Choose a specific RelRAG element from list_document_elements')
    if 'start' in block or 'end' in block:
        if any(not re.fullmatch('[0-9]{1,8}', str(block[k])) for k in ('start', 'end') if k in block):
            raise ValueError('Invalid element range')
        key += f'~{block.get("start", 0)}-{block.get("end", "")}'
        selection(key)
    return key


def location(locator):
    if locator == 'file':
        return 'вложение'
    block = selection(locator)
    kind, _, number = block['element'].partition(':')
    result = (KINDS[kind] + ' ' + number).strip()
    if 'start' in block:
        first, last = block['start'] + 1, block.get('end')
        unit = ('строка' if last == first else 'строки') if kind == 'table' else 'симв.'
        span = str(first) if last == first else f'{first}–{last or "конец"}'
        result += f', {unit} {span}'
    return result


def _format(style, src, number, target, version, accessed):
    title, author, year = (src[k] for k in ('title', 'author', 'year'))
    destination = f'{target} · {version[:12]}'
    if style == 'apa':
        author_date = f'{author or title}, {year or "n.d."}'
        entry = f'{author or title} ({year or "n.d."}). ' + (f'{title}. ' if author else '') + 'RelRAG.'
        return f'({author_date}, {target})', f'{entry} {destination}'
    if style == 'ieee':
        byline = f'{author}, ' if author else ''
        entry = f'[{number}] {byline}“{title},” RelRAG, {year or "n.d."} [Online]. Available: {destination}'
        return f'[{number}, {target}]', entry
    byline = author.rstrip('.') + '. ' if author else ''
    entry = (
        f'[{number}] {byline}{title} [Электронный ресурс]. — RelRAG, {year + "." if year else "б. г."} '
        f'— URL: {destination} (дата обращения: {accessed:%d.%m.%Y}).'
    )
    return f'[{number}, {target}]', entry


def references(job, style):
    """One entry per file version. Each distinct selection has its own working link."""
    if style not in STYLES:
        raise ValueError('Choose gost, apa or ieee')
    items, entries = {}, {}
    base, accessed = None, dt.date.today()
    for index, block in enumerate(job['blocks']):
        info = job['sources'].get(block.get('source'))
        if not info or 'reference' not in info:
            continue
        src = info['reference']
        base = base or public_base()
        if core := src.get('core'):
            key = f'{base}/citation/relrag/{core["knowledge_id"]}/{src["id"]}/{core["version_id"]}'
            url = f'{key}/{core["element_id"]}'
            target = f'фрагм. {core["element_id"][:12]}'
        else:
            locator = locator_for(block, info)
            target = location(locator)
            key = f'{base}/api/v1/files/{src["id"]}/cite/{info["version"]}'
            url = f'{key}/{locator}'
        entry = entries.setdefault(key, {})
        inline, line = _format(style, src, list(entries).index(key) + 1, target, info['version'], accessed)
        items[str(index)] = {'label': inline, 'url': url}
        if url not in entry:
            entry[url] = {'label': target if entry else line, 'url': url}
    groups = list(entries.values())
    if style == 'apa':
        groups.sort(key=lambda group: next(iter(group.values()))['label'].casefold())
    return items, [link for group in groups for link in group.values()]


def anchor(link):
    return f'<a href="{escape(link["url"])}" target="_blank" rel="noopener noreferrer">{escape(link["label"])}</a>'
