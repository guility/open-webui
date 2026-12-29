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


def _markup(text):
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
            yield from _inline(node.get('src', ''))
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


def _text(raw, ext):
    text = raw.decode('utf-8-sig')
    if ext in ('md', 'markdown'):
        start = 0
        for match in re.finditer(r'!\[[^\]]*\]\((data:image/[^)]+)\)', text):
            if start < match.start():
                yield 'text', text[start : match.start()]
            yield from _inline(match[1])
            start = match.end()
        text = text[start:]
    if text:
        yield 'text', text


def _elements(name, raw, focus=False):
    ext = Path(name).suffix.lower().lstrip('.')
    if ext in ('docx', 'xlsx', 'pptx'):
        with zipfile.ZipFile(io.BytesIO(raw)) as src:
            if len(src.filelist) > 5000 or sum(f.file_size for f in src.filelist) > 128 * 1024**2:
                raise ValueError('Source archive too large')
        yield from {'docx': _word, 'xlsx': _sheets, 'pptx': _slides}[ext](raw)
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
        elements = _elements(info['name'], archive.read(info['slot']), focus='locations' in info)
        for kind, value, *coordinates in elements:
            label = {'rows': 'table', 'svg': 'image'}.get(kind, kind)
            counts[label] += 1
            key = f'{label}:{counts[label]}'
            keys[key] = (kind, value)
            if coordinates and 'locations' in info:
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


def select(job, archive, block):
    info = job['sources'][block['source']]
    if block.get('version', info['version']) != info['version']:
        raise ValueError('Source changed. Refresh list_document_elements.')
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
