"""Catalog and copy original document elements inside the bounded export worker."""

import base64
import csv
import io
import re
import zipfile
from collections import Counter
from email import policy
from email.parser import BytesParser
from pathlib import Path

from open_webui.utils.document_images import raster
from open_webui.utils.document_render import rows_of

PICTURES = {'jpg', 'jpeg', 'webp', 'png', 'gif', 'bmp', 'tif', 'tiff'}
INLINE_IMAGE = re.compile(r'data:image/(png|jpeg|jpg|webp|gif|svg\+xml);base64,([A-Za-z0-9+/=\s]+)', re.I)


def _inline(value):
    match = INLINE_IMAGE.fullmatch(value)
    if match:
        yield (
            'svg' if match[1].lower() == 'svg+xml' else 'image',
            base64.b64decode(''.join(match[2].split()), validate=True),
        )


def _markup(text, asset=None):
    from bs4 import BeautifulSoup, NavigableString

    page = BeautifulSoup(text, 'html.parser')
    for el in page.find_all(['head', 'script', 'style', 'template']):
        el.decompose()
    for node in page.descendants:
        if node.find_parent(['table', 'svg']):
            continue
        if node.name == 'table':
            rows = [[c.get_text(' ', strip=True) for c in tr.find_all(['th', 'td'])] for tr in node.find_all('tr')]
            if any(rows):
                yield 'rows', rows_of([r for r in rows if r])
        elif node.name == 'img':
            uri = node.get('src', '')
            if asset and not uri.lower().startswith('data:'):
                yield from asset(uri)
            else:
                yield from _inline(uri)
        elif node.name == 'svg':
            yield 'svg', str(node).encode()
        elif type(node) is NavigableString and node.strip():
            yield 'text', str(node)


def _word(raw):
    from docx import Document
    from docx.oxml.ns import qn
    from docx.table import Table

    doc = Document(io.BytesIO(raw))
    paragraph = row = picture = 0
    for item in doc.iter_inner_content():
        if isinstance(item, Table):
            rows = rows_of([[c.text for c in r.cells] for r in item.rows])
            yield 'rows', rows, {'type': 'docx_table_row', 'row': row + 1}
            row += len(rows)
        else:
            paragraph += 1
            if item.text:
                yield 'text', item.text, {'type': 'docx_paragraph', 'paragraph': paragraph}
        for blip in item._element.iter(qn('a:blip')):
            key = blip.get(qn('r:embed'))
            if key:
                picture += 1
                yield 'image', doc.part.related_parts[key].blob, {'type': 'docx_image', 'picture': picture}


def _sheets(raw):
    from openpyxl import load_workbook

    for sheet in load_workbook(io.BytesIO(raw), data_only=True):
        if sheet.max_row * sheet.max_column > 200_000:
            raise ValueError('Sheet too large')
        rows = [[v if isinstance(v, (str, float, int, type(None))) else str(v) for v in row] for row in sheet.values]
        if rows and any(any(v is not None for v in row) for row in rows):
            yield 'rows', rows_of(rows), {'type': 'spreadsheet_range', 'sheet': sheet.title}
        for image in sheet._images:
            yield 'image', image._data()


def _slides(raw):
    from pptx import Presentation
    from pptx.enum.shapes import MSO_SHAPE_TYPE

    deck = Presentation(io.BytesIO(raw))

    def walk(shapes, slide, group=None):
        for shape in shapes:
            bounds = group or shape
            target = {'type': 'pptx_slide', 'slide': slide}
            if all(v is not None for v in (bounds.left, bounds.top, bounds.width, bounds.height)):
                target['box'] = [
                    bounds.left / deck.slide_width,
                    bounds.top / deck.slide_height,
                    bounds.width / deck.slide_width,
                    bounds.height / deck.slide_height,
                ]
            if shape.shape_type == MSO_SHAPE_TYPE.GROUP:
                yield from walk(shape.shapes, slide, bounds)
            elif shape.has_table:
                target['heights'] = [r.height for r in shape.table.rows]
                yield 'rows', rows_of([[c.text for c in r.cells] for r in shape.table.rows]), target
            elif shape.shape_type == MSO_SHAPE_TYPE.PICTURE:
                yield 'image', shape.image.blob, target
            elif shape.has_text_frame and shape.text:
                yield 'text', shape.text, target

    for number, slide in enumerate(deck.slides, 1):
        yield from walk(slide.shapes, number)


def _pdf(raw, focus=False):
    from pypdf import PdfReader

    for number, page in enumerate(PdfReader(io.BytesIO(raw)).pages, 1):
        boxes = {}

        def record_image(operator, args, matrix, _text_matrix):
            if operator != b'Do' or not args:
                return
            # PDF draws the unit square in bottom-left coordinates. Map all
            # four corners through the transformation, crop and page rotation.
            crop = page.cropbox
            a, b, c, d, e, f = matrix
            points = []
            for x, y in ((0, 0), (0, 1), (1, 0), (1, 1)):
                u = (a * x + c * y + e - crop.left) / crop.width
                v = 1 - (b * x + d * y + f - crop.bottom) / crop.height
                for _ in range((page.rotation % 360) // 90):
                    u, v = 1 - v, u
                points.append((u, v))
            xs, ys = zip(*points)
            boxes.setdefault(args[0], [min(xs), min(ys), max(xs) - min(xs), max(ys) - min(ys)])

        if text := page.extract_text(visitor_operand_before=record_image if focus else None):
            yield 'text', text, {'type': 'pdf_page', 'page': number}
        for name, picture in page.images.items():
            target = {'type': 'pdf_page', 'page': number}
            if isinstance(name, str) and name in boxes:
                target['box'] = boxes[name]
            yield 'image', picture.data, target


def _eml(raw):
    mail = BytesParser(policy=policy.default).parsebytes(raw)
    body = mail.get_body(preferencelist=('plain', 'html'))
    if body and body.get_content_subtype() == 'html':
        yield from _markup(body.get_content())
    elif body:
        yield 'text', body.get_content()
    for part in mail.walk():
        if part.get_content_maintype() == 'image':
            yield 'image', part.get_payload(decode=True)


def _decode_text(raw, ext):
    try:
        text = raw.decode('utf-8-sig')
    except UnicodeDecodeError:
        if ext not in ('txt', 'md', 'markdown'):
            raise
        text = raw.decode('cp1251')
    return text


def _text(raw, ext):
    text = _decode_text(raw, ext)
    if ext in ('md', 'markdown'):
        yield from _markdown(text)
    elif text:
        yield 'text', text


# Keep Markdown and HTML image references in source order. Match the reference
# syntax accepted by RelRAG, but keep examples and unavailable sources as text.
_MARKDOWN_TOKEN = re.compile(
    r'(?m)^ {0,3}(?P<fence>(?P<marker>[\x60~])(?P=marker){2,})[^\n]*\n'
    r'(?s:.*?)(?:^ {0,3}(?P=fence)(?P=marker)*[ \t]*\r?$|\Z)'
    r'|(?<!\x60)(?P<ticks>\x60+)(?!\x60)[^\r\n]*?(?<!\x60)(?P=ticks)(?!\x60)'
    r'|^ {0,3}\[(?P<label>[^\]\r\n]+)\]:[ \t]*<?(?P<url>[^\s>]+)>?(?:[ \t]+["\x27(][^\r\n]*)?[ \t]*\r?$'
    r'|!\[(?P<alt>[^\]\r\n]*)\](?:\[(?P<ref>[^\]\r\n]*)\]|\([ \t]*(?:<(?P<path>[^>\r\n]+)>|(?P<src>[^\s)]+))'
    r'(?:[ \t]+["\x27][^"\x27\r\n]*["\x27])?[ \t]*\))?'
    r'|(?P<html><img\b[^<>]*>)',
    re.I,
)


def _markdown(text, asset=None):
    references = {m['label'].strip().casefold(): m['url'] for m in _MARKDOWN_TOKEN.finditer(text) if m['label']}
    last = 0
    for match in _MARKDOWN_TOKEN.finditer(text):
        if match['html']:
            parts = _markup(match[0], asset)
        elif match['alt'] is not None:
            src_url = match['path'] or match['src'] or references.get((match['ref'] or match['alt']).strip().casefold())
            if not src_url:
                continue
            if src_url.lower().startswith('data:'):
                parts = _inline(src_url)
            elif asset:
                parts = asset(src_url)
            else:
                continue
        else:
            continue
        item = next(parts, None)
        if item is None:
            continue
        if match.start() > last:
            yield 'text', text[last : match.start()]
        yield item
        last = match.end()
    if text[last:]:
        yield 'text', text[last:]


def _archive_assets(raw, epub):
    import posixpath
    from urllib.parse import unquote, urlsplit

    with zipfile.ZipFile(io.BytesIO(raw)) as src:
        names = src.namelist()
        if len(names) > 5000 or len(set(names)) != len(names) or sum(f.file_size for f in src.filelist) > 128 * 1024**2:
            raise ValueError('Invalid or oversized source archive')
        budget = 64 * 1024**2

        def asset(uri):
            nonlocal budget
            url = urlsplit(uri)
            path = unquote(url.path)
            if url.scheme or url.netloc or path.startswith('/') or '\\' in path:
                return
            key = posixpath.normpath(posixpath.join(directory, path))
            if key.startswith('../') or key not in src.NameToInfo:
                return
            suffix = Path(key).suffix.lower()[1:]
            if suffix not in PICTURES | {'svg'}:
                return
            budget -= src.getinfo(key).file_size
            if budget < 0:
                raise ValueError('Image budget exceeded')
            yield ('svg' if suffix == 'svg' else 'image'), src.read(key)

        for name in names:
            if not name.lower().endswith(('.xhtml', '.htm', '.html') if epub else ('.md', '.markdown')):
                continue
            directory = posixpath.dirname(name)
            text = _decode_text(src.read(name), 'html' if epub else 'md')
            if epub:
                yield from _markup(text, asset)
                continue
            yield from _markdown(text, asset)


def _fictionbook(raw):
    from lxml import etree

    root = etree.fromstring(raw, parser=etree.XMLParser(resolve_entities=False, load_dtd=False, no_network=True))
    binaries = {node.get('id'): node for node in root.iter('{*}binary') if node.get('id')}
    remaining = 64 * 1024**2
    for body in root.iter('{*}body'):
        for node in body.iter():
            if not isinstance(node.tag, str):
                continue
            if etree.QName(node.tag).localname == 'image':
                ref = node.get('{http://www.w3.org/1999/xlink}href') or node.get('href', '')
                item = binaries.get(ref[1:]) if ref.startswith('#') else None
                if item is not None and item.text:
                    remaining -= len(item.text)
                    if remaining < 0:
                        raise ValueError('Image budget exceeded')
                    yield from _inline('data:' + item.get('content-type', '') + ';base64,' + item.text)
            elif etree.QName(node.tag).localname == 'p':
                text = ''.join(node.itertext()).strip()
                if text:
                    yield 'text', text


def _tiff_frames(raw):
    from PIL import Image, ImageOps

    with Image.open(io.BytesIO(raw), formats=['TIFF']) as source:
        remaining = 64_000_000
        if source.n_frames > 128:
            raise ValueError('Too many TIFF frames')
        for index in range(source.n_frames):
            source.seek(index)
            pixels = source.width * source.height
            remaining -= pixels
            if pixels > 25_000_000 or remaining < 0:
                raise ValueError('TIFF pixel budget exceeded')
            output = io.BytesIO()
            ImageOps.exif_transpose(source).convert('RGB').save(output, 'PNG')
            yield 'image', output.getvalue()


def _elements(name, raw, focus=False):
    ext = Path(name).suffix.lower().lstrip('.')
    if ext in ('docx', 'xlsx', 'pptx'):
        with zipfile.ZipFile(io.BytesIO(raw)) as src:
            if len(src.filelist) > 5000 or sum(f.file_size for f in src.filelist) > 128 * 1024**2:
                raise ValueError('Source archive too large')
        yield from {'docx': _word, 'xlsx': _sheets, 'pptx': _slides}[ext](raw)
    elif ext in ('zip', 'epub'):
        yield from _archive_assets(raw, ext == 'epub')
    elif ext == 'fb2':
        yield from _fictionbook(raw)
    elif ext in ('tif', 'tiff'):
        yield from _tiff_frames(raw)
    elif ext in PICTURES:
        yield 'image', raw
    elif ext == 'svg':
        yield 'svg', raw
    elif ext == 'pdf':
        yield from _pdf(raw, focus)
    elif ext == 'eml':
        yield from _eml(raw)
    elif ext in ('html', 'htm'):
        yield from _markup(raw.decode('utf-8-sig'))
    elif ext in ('csv', 'tsv'):
        stream = io.StringIO(raw.decode('utf-8-sig'), newline='')
        yield 'rows', rows_of(list(csv.reader(stream, delimiter='\t' if ext == 'tsv' else ',')))
    elif ext in ('md', 'markdown', 'txt', 'ics', 'json', 'xml', 'log'):
        yield from _text(raw, ext)


def _inventory(info, archive):
    if 'elements' not in info:
        keys = {}
        counts = Counter()
        converted = info.get('converted')
        elements = _elements(
            info['name'] + ('x' if converted else ''),
            archive.read(converted or info['slot']),
            focus='locations' in info,
        )
        for kind, value, *coordinates in elements:
            label = {'rows': 'table', 'svg': 'image'}.get(kind, kind)
            counts[label] += 1
            key = f'{label}:{counts[label]}'
            keys[key] = (kind, value)
            if coordinates and 'locations' in info and not converted:
                info['locations'][key] = coordinates[0]
            if len(keys) > 10000:
                raise ValueError('Too many source elements')
        info['elements'] = keys
    return info['elements']


def _indexed(info, archive):
    key = info['slot'] + '.txt'
    if key in archive.namelist():
        return archive.read(key).decode()
    return ''


def catalog(job, archive):
    info = next(iter(job['sources'].values()))
    start = max(0, int(job['offset']))
    items = []
    if text := _indexed(info, archive):
        items.append({'element': 'indexed', 'characters': len(text)})
    for key, (kind, value) in _inventory(info, archive).items():
        item = {'element': key}
        if kind == 'text':
            item.update(characters=len(value), label=value[:54])
        elif kind == 'rows':
            item.update(rows=len(value), columns=max(map(len, value)), label=str(value[0][0])[:54])
        else:
            item.update(bytes=len(value))
        items.append(item)
    return {
        'name': info['name'],
        'version': info['version'],
        'total': len(items),
        'elements': items[start : start + 30],
    }


def _validate_quote(block, key, value):
    if not key or not all(k in block for k in ('version', 'start', 'end')):
        raise ValueError('Choose a version and explicit start and end for a RelRAG quotation')
    if int(block['start']) == 0 and int(block['end']) == len(value):
        raise ValueError('Choose a passage instead of the complete text')


def select(job, archive, block):
    info = job['sources'][block['source']]
    if block.get('version', info['version']) != info['version']:
        raise ValueError('Source changed. Refresh list_document_elements.')
    if info.get('reference', {}).get('core'):
        # The worker received one authorized element, never the whole document.
        if (
            block.get('element') != 'indexed'
            or block.get('version') != info['version']
            or set(block) - {'source', 'version', 'element', 'cite_only'}
        ):
            raise ValueError('Use the exact RelRAG chat element and version without offsets')
        yield 'text', _indexed(info, archive)
        return
    if block.get('attachment'):
        if job['format'] != 'eml' or 'element' in block:
            raise ValueError('Use attachment only for complete files in EML')
        yield 'attachment', (info['name'], archive.read(info['slot']))
        return
    key = block.get('element')
    if key == 'indexed':
        text = _indexed(info, archive)
        if not text:
            raise ValueError('No RelRAG text available')
        selected = [('text', text)]
    else:
        entries = _inventory(info, archive)
        if not entries or (key is not None and key not in entries):
            raise ValueError('Unknown element. Check list_document_elements or attach the file to a draft.')
        selected = [entries[key]] if key else entries.values()
    for kind, value in selected:
        if kind == 'text' and 'reference' in info and block.get('cite_only') not in (True, 'true'):
            _validate_quote(block, key, value)
        value = _slice(kind, value, key, block)
        if kind == 'svg' and job['format'] not in ('svg', 'png', 'jpg'):
            yield 'image', raster(value, vector=True)
        elif kind == 'image':
            yield 'image', raster(value)
        else:
            yield kind, value


def _slice(kind, value, key, block):
    if 'start' in block or 'end' in block:
        if not key or kind not in ('rows', 'text'):
            raise ValueError('Select one text or table element for a range')
        start, end = int(block.get('start', 0)), int(block.get('end', len(value)))
        if not 0 <= start < end <= len(value):
            raise ValueError('Invalid element range')
        value = value[start:end]
    return value
