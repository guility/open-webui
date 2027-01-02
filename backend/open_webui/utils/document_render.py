"""Offline document worker. Inputs are literals and authorized bytes, never paths or URLs."""

import base64
import csv
import io
import json
import re
import sys
import zipfile
from html import escape
from pathlib import Path


def rows_of(value):
    if not isinstance(value, list) or not value or len(value) > 10000:
        raise ValueError('Supply a table of 1 to 10000 rows')
    for row in value:
        if (
            not isinstance(row, list)
            or not 1 <= len(row) <= 256
            or any(not isinstance(cell, (int, str, float, bool, type(None))) for cell in row)
        ):
            raise ValueError('Use arrays of scalar cells, up to 256 columns')
    return [['' if cell is None else cell for cell in row] for row in value]


def literal_table(fmt, rows):
    rows = rows_of(rows)
    if fmt == 'xlsx':
        # Tool calls can stringify all JSON values. Only infer numbers for numeric columns,
        # never for identifiers, pasted source cells, long integers or leading zeroes.
        for j, title in enumerate(rows[0]):
            if not re.search(r'(?i)\b(сумма|цена|количество|итого|выручка|amount|price|quantity|total)\b', str(title)):
                continue
            for row in rows[1:]:
                if j < len(row) and isinstance(row[j], str) and len(row[j]) <= 15:
                    if re.fullmatch(r'-?(?:0|[1-9]\d*)(?:\.\d+)?', row[j]):
                        row[j] = float(row[j]) if '.' in row[j] else int(row[j])
    return rows


def literal_blocks(fmt, content):
    if fmt in ('csv', 'xlsx'):
        yield (
            'rows',
            literal_table(fmt, list(csv.reader(io.StringIO(content.lstrip('\ufeff'), newline=''), strict=True))),
        )
    elif fmt == 'pptx':
        for slide in re.split(r'(?m)^---[ \t]*\r?$', content):
            title, _, text = slide.strip().partition('\n')
            if title:
                yield 'slide', title.lstrip('# ').strip()
            if text:
                yield 'text', text
    elif fmt in ('docx', 'pdf'):
        for line in content.splitlines():
            if line.startswith(('# ', '## ', '### ')):
                yield 'heading', line.lstrip('# ')
            else:
                yield 'text', line
    else:
        yield 'text', content


def _source_blocks(job, archive, block, index):
    from open_webui.utils.document_elements import select

    citation = job.get('citations', {}).get(str(index))
    cite_only = block.get('cite_only', False)
    if cite_only not in (True, False, 'true', 'false'):
        raise ValueError('Use true or false for cite_only')
    if cite_only in (True, 'true'):
        if not citation or block.get('attachment'):
            raise ValueError('Use cite_only with a specific RelRAG element')
        # Validate the selection and version for paraphrases, too.
        next(select(job, archive, block))
    else:
        yield from select(job, archive, block)
    if citation:
        yield 'link', citation


def build_blocks(job, archive):
    fmt = job['format']
    if job['content']:
        yield from literal_blocks(fmt, job['content'])
    for index, block in enumerate(job['blocks']):
        if 'source' in block:
            yield from _source_blocks(job, archive, block, index)
        elif set(block) == {'rows'}:
            yield 'rows', literal_table(fmt, block['rows'])
        elif len(block) == 1 and next(iter(block)) in ('text', 'heading', 'slide'):
            kind, text = next(iter(block.items()))
            if not isinstance(text, str):
                raise ValueError('Text blocks require strings')
            yield kind, text
        else:
            raise ValueError('Use one of text, heading, slide, rows or source per block')
    if job.get('bibliography') and fmt not in ('png', 'jpg', 'svg'):
        from open_webui.utils.document_references import HEADING

        yield 'bibliography', HEADING
        for link in job['bibliography']:
            yield 'link', link


def _word_link(paragraph, link):
    from docx.opc.constants import RELATIONSHIP_TYPE as RT
    from docx.oxml import OxmlElement
    from docx.oxml.ns import qn
    from docx.shared import RGBColor

    target = paragraph.part.relate_to(link['url'], RT.HYPERLINK, is_external=True)
    node = OxmlElement('w:hyperlink')
    node.set(qn('r:id'), target)
    run = paragraph.add_run(link['label'])
    run.underline = True
    run.font.color.rgb = RGBColor.from_string('135994')
    node.append(run._r)
    paragraph._p.append(node)


def word(blocks, out):
    from docx import Document
    from docx.shared import Inches

    doc = Document()
    for kind, value in blocks:
        if kind == 'rows':
            table = doc.add_table(rows=0, cols=max(map(len, value)), style='Table Grid')
            for i, row in enumerate(value):
                for cell, field in zip(table.add_row().cells, row):
                    cell.paragraphs[0].add_run(str(field)).bold = i == 0
        elif kind == 'image':
            doc.add_picture(io.BytesIO(value), width=Inches(5.7))
        elif kind == 'text':
            doc.add_paragraph(value)
        elif kind == 'link':
            _word_link(doc.add_paragraph(), value)
        else:
            doc.add_heading(value, level=1)
    doc.save(out)


def _sheet_link(sheet, line, value):
    from openpyxl.styles import Alignment

    cell = sheet.cell(line, 1, value['label'])
    cell.data_type = 's'
    cell.hyperlink = value['url']
    cell.style = 'Hyperlink'
    cell.alignment = Alignment(wrap_text=True, vertical='center')
    dim = sheet.column_dimensions['A']
    dim.width = max(dim.width, 42)
    sheet.row_dimensions[line].height = 18 * (1 + len(value['label']) // int(dim.width * 0.85))


def _excel_cell(sheet, line, column, field):
    if isinstance(field, str) and len(field) > 32767:
        raise ValueError('An Excel cell exceeds 32767 characters')
    cell = sheet.cell(line, column, field)
    if isinstance(field, str):
        cell.data_type = 's'  # Copied values are data, including formula-looking text.
    return cell


def workbook(blocks, out):
    from openpyxl import Workbook
    from openpyxl.drawing.image import Image
    from openpyxl.styles import Font, PatternFill
    from openpyxl.utils import get_column_letter

    book = Workbook()
    sheet = book.active
    line = 1
    for kind, value in blocks:
        if kind == 'bibliography':
            sheet = book.create_sheet(value)
            sheet.column_dimensions['A'].width = 90
            sheet.cell(1, 1, value).font = Font(bold=True)
            line = 2
            continue
        if kind == 'link':
            _sheet_link(sheet, line, value)
            line += 1
            continue
        if kind == 'image':
            image = Image(io.BytesIO(value))
            ratio = min(1, 640 / image.width, 420 / image.height)
            image.width = int(image.width * ratio)
            image.height = int(image.height * ratio)
            sheet.add_image(image, f'A{line}')
            line += 1 + image.height // 19
            continue
        if kind == 'slide' and line > 1:
            sheet = book.create_sheet()
            line = 1
        for i, row in enumerate(value if kind == 'rows' else [[value]]):
            for column, field in enumerate(row, 1):
                cell = _excel_cell(sheet, line, column, field)
                if not i and kind != 'text':
                    cell.font = Font(bold=True, color='FFFFFF')
                    cell.fill = PatternFill('solid', fgColor='164C75')
                dim = sheet.column_dimensions[get_column_letter(column)]
                dim.width = min(65, max(dim.width, len(str(field)) + 4))
            line += 1
    book.save(out)


def presentation(blocks, out):

    from PIL import Image
    from pptx import Presentation
    from pptx.util import Inches

    deck = Presentation()
    deck.slide_width, deck.slide_height = Inches(13.333), Inches(7.5)
    slide = None
    y = 0

    def space(height, new=False):
        nonlocal slide, y
        if height > 6.7:
            raise ValueError('Split this slide into smaller blocks')
        if slide is None or new or y + height > 7.1:
            if len(deck.slides) >= 150:
                raise ValueError('Too many slides')
            slide = deck.slides.add_slide(deck.slide_layouts[6])
            y = 0.4
        top = y
        y += height + 0.14
        return slide.shapes, Inches(top)

    for kind, value in blocks:
        if kind == 'image':
            with Image.open(io.BytesIO(value)) as image:
                ratio = image.width / image.height
            height = min(4.45, 11.8 / ratio)
            shapes, top = space(height)
            shapes.add_picture(io.BytesIO(value), Inches((13.333 - height * ratio) / 2), top, height=Inches(height))
        elif kind == 'rows':
            _slide_table(space, value)
        elif kind == 'link':
            from pptx.util import Pt

            height = 0.32 * (1 + len(value['label']) // 95) + 0.12
            shapes, top = space(height)
            frame = shapes.add_textbox(Inches(0.68), top, Inches(12), Inches(height)).text_frame
            frame.word_wrap = True
            run = frame.paragraphs[0].add_run()
            run.text = value['label']
            run.font.size = Pt(13)
            run.hyperlink.address = value['url']
        else:
            _slide_text(space, 'slide' if kind == 'bibliography' else kind, value)
    deck.save(out)


def _slide_table(space, value):
    import textwrap

    from pptx.util import Inches, Pt

    cols = max(map(len, value))
    if cols > 16:
        raise ValueError('Split wide tables into at most 16 columns')
    for first in range(0, len(value), 10):
        page = value[first : first + 10]
        heights = [
            0.15 + 0.28 * max(max(1, len(textwrap.wrap(str(v), max(3, 95 // cols)))) for v in row) for row in page
        ]
        shapes, top = space(sum(heights))
        table = shapes.add_table(len(page), cols, Inches(0.68), top, Inches(12), Inches(sum(heights))).table
        table.first_row = first == 0
        for i, row in enumerate(page):
            table.rows[i].height = Inches(heights[i])
            for j, v in enumerate(row):
                cell = table.cell(i, j)
                cell.text = str(v)
                for para in cell.text_frame.paragraphs:
                    para.font.size = Pt(14)


def _slide_text(space, kind, value):
    import textwrap

    from pptx.dml.color import RGBColor
    from pptx.util import Inches, Pt

    heading = kind != 'text'
    lines = [
        part
        for line in value.split('\n')
        for part in (
            textwrap.wrap(line, 42 if heading else 73, replace_whitespace=False, drop_whitespace=False) or ['']
        )
    ]
    per_page = 8 if heading else 14
    for first in range(0, len(lines), per_page):
        page = lines[first : first + per_page]
        height = len(page) * (0.68 if heading else 0.43) + 0.10
        shapes, top = space(height, kind == 'slide' and not first)
        frame = shapes.add_textbox(Inches(0.65), top, Inches(12), Inches(height)).text_frame
        frame.word_wrap = True
        frame.auto_size = None
        frame.text = '\n'.join(page)
        for p in frame.paragraphs:
            p.font.size = Pt(30 if heading else 18)
            p.font.bold = heading
            p.font.color.rgb = RGBColor.from_string('12476F' if heading else '26394C')


def html_body(blocks):
    from open_webui.utils.document_references import anchor

    parts = []
    for kind, value in blocks:
        if kind == 'link':
            parts.append(f'<p>{anchor(value)}</p>')
        elif kind == 'image':
            data = base64.b64encode(value).decode('ascii')
            parts.append(f'<img alt="" src="data:image/png;base64,{data}">')
        elif kind == 'rows':
            parts.append('<table>')
            for i, row in enumerate(value):
                tag = 'td' if i else 'th'
                parts.append('<tr>' + ''.join(f'<{tag}>{escape(str(v))}</{tag}>' for v in row) + '</tr>')
            parts.append('</table>')
        else:
            tag = 'p' if kind == 'text' else 'h2'
            parts.append(f'<{tag}>{escape(value)}</{tag}>')
    return '\n'.join(parts)


def html_document(title, body):
    return (
        '<!DOCTYPE html><html><head><meta charset="utf-8"><title>'
        + escape(title)
        + '</title><style>body{font:12pt "Liberation Sans",sans-serif;color:#23384a;line-height:1.4}'
        'h1,h2,th{color:#134c78}img{max-width:100%;max-height:220mm}table{border-collapse:collapse}'
        'a{color:#135994}body{max-width:62rem;margin:2em auto;padding:0 1em}'
        'th,td{border:1px solid #c6d4df;padding:6px}p,td,th{white-space:pre-wrap;overflow-wrap:anywhere}'
        '</style></head><body>' + body + '</body></html>'
    )


def pdf(html):
    from weasyprint import HTML
    from weasyprint.urls import URLFetcher

    # This applies to nested SVG references and font or stylesheet requests too.
    class InlineImages(URLFetcher):
        def fetch(self, url, headers=None):
            if not url.startswith('data:image/'):
                raise ValueError('Expected an inline image')
            return super().fetch(url, headers)

    return HTML(string=html, url_fetcher=InlineImages(allowed_protocols=('data',))).write_pdf()


def _text_table(rows, markdown):
    for i, row in enumerate(rows):
        if markdown:
            cells = (str(c).replace('|', r'\|').replace('\n', '<br>') for c in row)
            yield '| ' + ' | '.join(cells) + ' |'
            if not i:
                yield '|' + ' --- |' * len(row)
        else:
            yield '\t'.join(map(str, row))


def plaintext(blocks, markdown=False):
    parts = []
    for kind, value in blocks:
        if kind == 'rows':
            parts.extend(_text_table(value, markdown))
        elif kind == 'link':
            label, url = value['label'], value['url']
            if markdown:
                label = re.sub(r'([\\`\[\]*_<>])', r'\\\1', label)
                parts.append(f'\n[{label}]({url})\n')
            else:
                parts.append(f'{label} {url}')
        elif kind == 'image':
            if not markdown:
                raise ValueError('This format cannot embed images. Use an attachment for email.')
            parts.append('![image](data:image/png;base64,' + base64.b64encode(value).decode() + ')')
        elif kind != 'attachment':
            parts.append(('## ' if markdown and kind != 'text' else '') + value)
    return '\n'.join(parts)


def draft(job, blocks):
    import mimetypes
    from email.message import EmailMessage
    from email.policy import SMTPUTF8

    mail = EmailMessage(policy=SMTPUTF8)
    mail['X-Unsent'] = '1'
    mail['Subject'] = job['title']
    _addresses(job, mail)
    body = [part for part in blocks if part[0] != 'attachment']
    mail.set_content(plaintext([part for part in body if part[0] != 'image']), cte='8bit')
    if any(k in ('image', 'link') for k, _ in body):
        from email.utils import make_msgid

        parts, images = [], []
        for kind, value in body:
            if kind == 'image':
                cid = make_msgid(domain='openwebui.invalid')
                parts.append(f'<img alt="" src="cid:{cid[1:-1]}">')
                images.append((cid, value))
            else:
                parts.append(html_body([(kind, value)]))
        mail.add_alternative(''.join(parts), subtype='html')
        html = mail.get_payload()[-1]
        for cid, data in images:
            html.add_related(data, maintype='image', subtype='png', cid=cid)
    for kind, value in blocks:
        if kind == 'attachment':
            name, data = value
            media = mimetypes.guess_type(name)[0] or 'application/octet-stream'
            main_type, sub_type = media.split('/', 1)
            mail.add_attachment(data, maintype=main_type, subtype=sub_type, filename=name)
    return mail.as_bytes()


def calendar_file(job, blocks):
    import datetime as dt
    from uuid import uuid4
    from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

    from icalendar import Calendar, Event

    def when(s):
        if len(s) == 10:
            return dt.date.fromisoformat(s)
        parsed = dt.datetime.fromisoformat(s)
        if parsed.tzinfo and not job.get('timezone'):
            return parsed.astimezone(dt.UTC)
        try:
            zone = ZoneInfo(job.get('timezone') or '')
        except (ZoneInfoNotFoundError, ValueError):
            raise ValueError('Use a UTC offset or an IANA timezone')
        if parsed.tzinfo:
            return parsed.astimezone(zone)
        local = parsed.replace(tzinfo=zone)
        if local.utcoffset() != local.replace(fold=1).utcoffset():
            raise ValueError('Use an explicit offset for this clock change')
        return local

    start, end = when(job.get('start', '')), when(job.get('end', ''))
    if type(start) is not type(end) or end <= start:
        raise ValueError('Event end must follow start and have the same date type')
    cal = Calendar()
    cal.add('prodid', '-//Open WebUI//Calendar//EN')
    cal.add('version', '2.0')
    event = Event()
    event.add('uid', f'{uuid4()}@openwebui.invalid')
    event.add('dtstamp', dt.datetime.now(dt.UTC))
    event.add('dtstart', start)
    event.add('dtend', end)
    event.add('summary', job['title'])
    event.add('description', plaintext(blocks))
    if job.get('bibliography'):
        from icalendar import vText, vUri

        event.add('url', vUri(job['bibliography'][0]['url']))
        event.add('x-alt-desc', vText(html_body(blocks)), parameters={'FMTTYPE': 'text/html'})
    if job.get('location'):
        event.add('location', job['location'])
    cal.add_component(event)
    cal.add_missing_timezones()
    return cal.to_ical()


def delimited(blocks):
    def cell(field):
        if isinstance(field, str) and re.match(r'^[\s\ufeff]*[=+@-]', field):
            return "'" + field
        return field

    out = io.StringIO(newline='')
    writer = csv.writer(out)
    for kind, value in blocks:
        if kind == 'image':
            raise ValueError('Use XLSX for a spreadsheet with images')
        if kind == 'link':
            writer.writerow([cell(value['label']), value['url']])
            continue
        for row in value if kind == 'rows' else [[value]]:
            writer.writerow([cell(v) for v in row])
    return out.getvalue().encode('utf-8-sig')


def static_html(job, blocks):
    from bs4 import BeautifulSoup

    markup = job['content'] or ''
    page = BeautifulSoup(html_document(job['title'], markup), 'html.parser')
    for node in page.find_all(['script', 'iframe', 'object', 'embed', 'link', 'base', 'form', 'meta']):
        node.decompose()
    for node in page.find_all(True):
        for key in list(node.attrs):
            if key.startswith('on') or key in ('srcdoc', 'srcset', 'action', 'href', 'xlink:href'):
                del node[key]
    # Only append escaped blocks and server-generated anchors after sanitizing model HTML.
    if body := html_body(blocks[1:] if markup else blocks):
        page.body.append(BeautifulSoup(body, 'html.parser'))
    page.head.insert(0, page.new_tag('meta', charset='utf-8'))
    page.head.insert(
        1,
        page.new_tag(
            'meta',
            attrs={
                'http-equiv': 'Content-Security-Policy',
                'content': (
                    "default-src 'none'; img-src data:; style-src 'unsafe-inline'; base-uri 'none'; form-action 'none'"
                ),
            },
        ),
    )
    return str(page).encode()


def create(job, archive):
    fmt = job['format']
    blocks = list(build_blocks(job, archive))
    if not blocks and fmt not in ('ics', 'eml'):
        raise ValueError('Provide content or blocks')
    if fmt in ('svg', 'png', 'jpg'):
        return _graphic(fmt, [item for item in blocks if item[0] != 'link'], job.get('bibliography'))
    if fmt in ('docx', 'xlsx', 'pptx'):
        out = io.BytesIO()
        {'docx': word, 'xlsx': workbook, 'pptx': presentation}[fmt](blocks, out)
        return out.getvalue()
    if fmt == 'pdf':
        return pdf(html_document(job['title'], html_body(blocks)))
    if fmt == 'html':
        return static_html(job, blocks)
    if fmt == 'md':
        return plaintext(blocks, markdown=True).encode()
    if fmt == 'csv':
        return delimited(blocks)
    if fmt == 'eml':
        return draft(job, blocks)
    if fmt == 'ics':
        return calendar_file(job, blocks)
    raise ValueError('Unsupported format')


def main():
    import resource

    resource.setrlimit(resource.RLIMIT_CPU, (25, 26))
    resource.setrlimit(resource.RLIMIT_AS, (1024**3, 1024**3))
    with zipfile.ZipFile(io.BytesIO(sys.stdin.buffer.read())) as archive:
        job = json.loads(archive.read('job.json'))
        if 'format' in job:
            data = create(job, archive)
        elif 'focus' in job:
            from open_webui.utils.document_focus import locate

            data = json.dumps(locate(job, archive), ensure_ascii=False).encode()
        else:
            from open_webui.utils.document_elements import catalog

            data = json.dumps(catalog(job, archive), ensure_ascii=False).encode()
    if len(data) > 40 * 1024**2:
        sys.exit(2)
    sys.stdout.buffer.write(data)


def _addresses(job, mail):
    for key in ('To', 'Cc'):
        field = job.get(key.lower())
        if field:
            if re.search(r'[\r\n\0]', field):
                raise ValueError('Invalid email address')
            mail[key] = field
            if mail[key].defects or any(not a.domain or not a.username for a in mail[key].addresses):
                raise ValueError('Invalid email address')


def _graphic(fmt, blocks, references=None):
    from open_webui.utils.document_images import linked_svg, raster, svg

    if len(blocks) != 1 or blocks[0][0] not in ('text', 'image', 'svg'):
        raise ValueError('Provide one SVG or image')
    kind, data = blocks[0]
    if kind == 'text':
        data = data.encode()
    if fmt == 'svg':
        if references:
            return linked_svg(data, kind == 'image', references)
        return svg(data)[0]
    return raster(data, vector=kind != 'image', jpeg=fmt == 'jpg', references=references)


if __name__ == '__main__':
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
    try:
        main()
    except (ValueError, csv.Error) as exc:
        sys.stdout.buffer.write(str(exc).encode('utf-8')[:240])
        sys.exit(3)
