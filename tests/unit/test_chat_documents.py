"""Chat documents keep their native file type and use the authenticated file card."""

import asyncio
import csv
import io
import json
import os
import secrets
import zipfile
from email import policy
from email.parser import BytesParser
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

os.environ.setdefault('WEBUI_SECRET_KEY', secrets.token_hex(32))

from open_webui.tools import builtin
from open_webui.utils.document_worker import render_document
from open_webui.utils.tools import get_builtin_tool_spec

pytestmark = pytest.mark.unit


def test_model_can_choose_native_files_without_an_html_intermediate():
    artifact = get_builtin_tool_spec(builtin.manage_artifact)['description']
    assert 'For downloadable documents, write the finished content in self-contained index.html' not in artifact
    assert 'create_document' in artifact and 'format pptx' in artifact and 'Download PPTX' not in artifact
    spec = get_builtin_tool_spec(builtin.create_document)
    assert set(spec['parameters']['properties']['format']['enum']) == {
        'docx',
        'xlsx',
        'pptx',
        'pdf',
        'eml',
        'md',
        'ics',
        'csv',
        'html',
        'svg',
        'png',
        'jpg',
    }
    assert '__user__' not in spec['parameters']['properties']


async def render(fmt, content='', blocks=None, **options):
    out = io.BytesIO()
    with zipfile.ZipFile(out, 'w') as archive:
        job = dict(format=fmt, content=content, title='Сводка', blocks=blocks or [], sources={}, **options)
        archive.writestr('job.json', json.dumps(job))
    return await render_document(out.getvalue())


@pytest.mark.asyncio
async def test_xlsx_worker_bounds_blas_threads_without_changing_server_settings(monkeypatch):
    # openpyxl imports NumPy. A thread pool sized for the host can exceed the worker's address limit.
    monkeypatch.setenv('OPENBLAS_NUM_THREADS', '64')
    spawn = asyncio.create_subprocess_exec

    async def check_environment(*args, **kwargs):
        assert kwargs['env'].get('OPENBLAS_NUM_THREADS') == '1'
        return await spawn(*args, **kwargs)

    monkeypatch.setattr(asyncio, 'create_subprocess_exec', check_environment)
    assert zipfile.is_zipfile(io.BytesIO(await render('xlsx', 'Сумма\n42')))
    assert os.environ['OPENBLAS_NUM_THREADS'] == '64'


@pytest.mark.asyncio
async def test_native_office_and_pdf():
    from docx import Document
    from openpyxl import load_workbook
    from pptx import Presentation
    from pypdf import PdfReader

    rows = [['Показатель', 'Значение'], ['Март', 42]]
    blocks = [{'heading': 'Отчёт'}, {'text': 'Итоги'}, {'rows': rows}]
    doc = Document(io.BytesIO(await render('docx', blocks=blocks)))
    assert 'Итоги' in [p.text for p in doc.paragraphs]
    assert doc.tables[0].cell(1, 1).text == '42'
    sheet = load_workbook(io.BytesIO(await render('xlsx', blocks=[{'rows': rows}]))).active
    assert sheet['B2'].value == 42
    deck = Presentation(io.BytesIO(await render('pptx', blocks=[*blocks, {'slide': 'Планы'}])))
    assert len(deck.slides) == 2
    assert any(s.has_table and s.table.cell(1, 0).text == 'Март' for s in deck.slides[0].shapes)
    assert any(s.has_text_frame and s.text == 'Планы' for s in deck.slides[1].shapes)
    pdf = PdfReader(io.BytesIO(await render('pdf', blocks=blocks)))
    assert 'Март' in pdf.pages[0].extract_text()


@pytest.mark.asyncio
async def test_plain_formats_and_drafts():
    from icalendar import Calendar

    raw = '# Список\n\n* Один\n* Два\n'
    assert (await render('md', raw)).decode() == raw
    rows = [['Имя', 'Текст'], ['А, Б', '"строка"\nвторая'], ['=1+1', 12]]
    data = (await render('csv', blocks=[{'rows': rows}])).decode('utf-8-sig')
    assert list(csv.reader(io.StringIO(data))) == rows[:2] + [["'=1+1", '12']]
    page = await render('html', '<h1>Проба</h1>')
    assert '<h1>Проба</h1>' in page.decode()
    data = await render('eml', 'Новая строка\nПривет', to='demo@example.invalid')
    mail = BytesParser(policy=policy.default).parsebytes(data)
    assert (mail['X-Unsent'], mail['To'], mail['Subject']) == ('1', 'demo@example.invalid', 'Сводка')
    assert 'Привет' in mail.get_content() and not mail['From']
    with pytest.raises(ValueError):
        await render('eml', 'text', to='a@example.invalid\r\nBcc: hidden@example.invalid')
    params = dict(start='2027-03-04T11:00', end='2027-03-04T11:30', timezone='Europe/Moscow')
    data = await render('ics', 'Обсуждение', location='Зал А', **params)
    event = Calendar.from_ical(data).walk('VEVENT')[0]
    assert event.start.hour == 11 and event.start.utcoffset().total_seconds() == 10800
    assert str(event['SUMMARY']) == 'Сводка' and 'ATTENDEE' not in event
    assert b'METHOD:REQUEST' not in data and str(event['LOCATION']) == 'Зал А'
    with pytest.raises(ValueError):
        await render('ics', start='2027-02-03', end='2027-02-01')


SVG = """<svg xmlns="http://www.w3.org/2000/svg" width="300" height="180" viewBox="0 0 300 180">
<rect width="180" height="180" fill="#117733"/><text x="10" y="35">Тест</text></svg>"""


@pytest.mark.asyncio
async def test_active_svg_is_rejected_and_rasterization_keeps_size_color_and_alpha():
    from PIL import Image

    assert 'Тест' in (await render('svg', SVG)).decode()
    for fmt in ('png', 'jpg'):
        image = Image.open(io.BytesIO(await render(fmt, SVG)))
        assert image.size == (300, 180)
        r, g, b = image.convert('RGB').getpixel((50, 85))
        assert g > 100 and r < 30 and b < 70
        if fmt == 'png':
            assert image.getpixel((250, 85))[-1] == 0
        else:
            assert min(image.getpixel((250, 85))) > 248
    for markup in ('<script>bad()</script>', '<image href="https://invalid.example/p.png"/>', '<g onload="x"/>'):
        with pytest.raises(ValueError):
            await render('png', SVG.replace('</svg>', markup + '</svg>'))


OWNER = dict(
    id='owner', email='owner@example.invalid', role='user', name='Example', last_active_at=1, created_at=1, updated_at=1
)


@pytest.fixture
def chat(monkeypatch, tmp_path):
    from open_webui.retrieval import relrag_chat
    from open_webui.routers import files as routes
    from open_webui.tools import documents

    records = {}
    spans = {}

    async def store(request, upload, *, metadata, process, user, document_references=None):
        assert not process and user.id == 'owner'
        item = add(upload.filename, await upload.read(), mime=upload.content_type)
        if document_references:
            item.meta['document_references'] = document_references
        return item

    def add(name, data, *, mime='', indexed=None):
        path = tmp_path / str(len(records))
        path.write_bytes(data)
        item = SimpleNamespace(
            id=path.name,
            filename=name,
            user_id='owner',
            path=str(path),
            meta={'content_type': mime, 'relrag_chat': indexed is not None},
        )
        records[item.id] = item
        if indexed is not None:
            spans[item.id] = indexed
        return item

    async def read(file, user):
        assert file.user_id == user.id
        return spans[file.id]

    monkeypatch.setattr('open_webui.config.WEBUI_URL', 'https://example.test/open-webui')
    monkeypatch.setattr(routes, 'upload_file_handler', store)
    monkeypatch.setattr(documents.Files, 'get_file_by_id', AsyncMock(side_effect=records.get))
    monkeypatch.setattr(documents.Storage, 'get_file', lambda path: path)
    monkeypatch.setattr(relrag_chat, 'content', read)

    async def call(tool, user=OWNER, **kwargs):
        return json.loads(await tool(__request__=object(), __user__=user, **kwargs))

    async def make(fmt, blocks, **kwargs):
        card = await call(builtin.create_document, format=fmt, title='Пример', blocks=blocks, **kwargs)
        assert card.get('source') == 'open_webui' and card['displayed'], card
        item = records[card['path'].split('/')[-2]]
        assert item.filename == 'Пример.' + fmt
        return card, item

    return SimpleNamespace(records=records, add=add, make=make, call=call, spans=spans)


@pytest.mark.asyncio
async def test_relrag_copy_is_versioned_and_does_not_echo_payload(chat):
    from pathlib import Path

    from docx import Document

    indexed = 'До\n' + 'Точный исходный фрагмент ' * 200 + '\nПосле'
    svg, _ = await chat.make('svg', [], content=SVG)
    url = svg['path']
    _, src = await chat.make('docx', [{'text': 'Заметка'}, {'rows': [['Код', 'Факт'], ['А', 42]]}, {'source': url}])
    item = chat.add('source.docx', Path(src.path).read_bytes(), indexed=indexed)
    info = await chat.call(builtin.list_document_elements, source=item.id)
    assert 'error' not in info, info
    assert {'indexed', 'text:1', 'image:1', 'table:1'} <= {x['element'] for x in info['elements']}
    assert 'фрагмент ' * 20 not in str(info) and len(str(info)) < 1300
    ref = {'source': item.id, 'version': info['version']}
    blocks = [
        {**ref, 'element': 'indexed', 'start': 3, 'end': len(indexed) - 6},
        {**ref, 'element': 'image:1'},
        {**ref, 'element': 'table:1'},
    ]
    _, output = await chat.make('docx', blocks)
    doc = Document(output.path)
    assert doc.paragraphs[0].text == indexed[3:-6]
    assert doc.tables[0].cell(1, 1).text == '42' and len(doc.inline_shapes) == 1
    other = {**OWNER, 'id': 'stranger', 'role': 'admin'}
    assert 'error' in await chat.call(builtin.list_document_elements, other, source=item.id)
    opts = dict(format='docx', title='Сводка', blocks=blocks)
    assert 'error' in await chat.call(builtin.create_document, other, **opts)
    Path(item.path).write_bytes(Path(output.path).read_bytes())
    assert 'error' in await chat.call(builtin.create_document, **opts)
    assert len(chat.records) == 4


@pytest.mark.asyncio
async def test_generated_image_reused_and_arbitrary_attachment_is_byte_exact(chat):
    from pathlib import Path

    from PIL import Image
    from pptx import Presentation

    img = chat.add('photo.png', await render('png', SVG))
    ref = {'source': f'/api/v1/files/{img.id}/content'}
    card, item = await chat.make('pptx', [{'slide': 'Мой слайд'}, ref])
    slide = Presentation(item.path).slides[0]
    assert any(shape.shape_type == 13 for shape in slide.shapes)
    _, jpg = await chat.make('jpg', [ref])
    assert Image.open(jpg.path).format == 'JPEG'
    _, eml = await chat.make('eml', [{'source': card['path'], 'attachment': True}], content='Слайды')
    mail = BytesParser(policy=policy.default).parsebytes(Path(eml.path).read_bytes())
    assert next(mail.iter_attachments()).get_payload(decode=True) == Path(item.path).read_bytes()
    for key in ('https://example.invalid/foo', '../tmp', '/api/v1/files/not-a-file/content'):
        assert 'error' in await chat.call(builtin.list_document_elements, source=key)


@pytest.mark.asyncio
async def test_qwen_string_numbers_preserve_codes_and_ics_timezone():
    from icalendar import Calendar
    from openpyxl import load_workbook

    rows = [['Месяц', 'Сумма', 'Код'], ['Март', '42', '00042'], ['Апрель', '77', '=1+1']]
    wb = load_workbook(io.BytesIO(await render('xlsx', blocks=[{'rows': rows}])))
    assert wb.active['B2'].value == 42 and wb.active['C2'].value == '00042'
    assert wb.active['C3'].data_type == 's'
    data = await render(
        'ics', start='2027-03-04T11:00:00+03:00', end='2027-03-04T11:30:00+03:00', timezone='Europe/Moscow'
    )
    assert Calendar.from_ical(data).walk('VEVENT')[0].start.hour == 11


@pytest.mark.asyncio
async def test_chat_object_catalog_reuses_saved_outputs_without_exposing_other_chats(chat, monkeypatch):
    from open_webui.models.chats import Chats

    doc, file = await chat.make('md', [], content='# Long document')
    history = {
        'currentId': 'm',
        'messages': {
            'm': {
                'id': 'm',
                'role': 'assistant',
                'content': 'Подпись для отчёта',
                'output': [
                    {'type': 'function_call', 'name': 'render_visualization', 'arguments': json.dumps({'html': SVG})},
                    {'type': 'function_call_output', 'output': [{'type': 'input_text', 'text': json.dumps(doc)}]},
                ],
            }
        },
    }

    async def accessible(cid, uid):
        if (cid, uid) == ('chat1', 'owner'):
            return SimpleNamespace(chat={'history': history})

    monkeypatch.setattr(Chats, 'get_chat_by_id_and_user_id', accessible)
    args = dict(__chat_id__='chat1', source='chat')
    info = await chat.call(builtin.list_document_elements, **args)
    assert {doc['path'], 'message:m', 'visualization:m:1'} <= {x['source'] for x in info['elements']}
    assert 'error' in await chat.call(builtin.list_document_elements, {**OWNER, 'id': 'other'}, **args)
    _, copied = await chat.make('docx', [{'source': 'message:m'}, {'source': 'visualization:m:1'}], __chat_id__='chat1')
    from docx import Document

    dest = Document(copied.path)
    assert dest.paragraphs[0].text == 'Подпись для отчёта'
    assert len(dest.inline_shapes) == 1


@pytest.mark.asyncio
async def test_compatible_element_copies_only_live_text_and_links_native_docx(chat, monkeypatch):
    import httpx
    from docx import Document
    from open_webui import config
    from open_webui.models.chats import Chats
    from open_webui.retrieval import relrag_compatible, relrag_obo

    monkeypatch.setattr(config, 'RELRAG_COMPATIBLE_API', True)
    monkeypatch.setattr(config, 'RELRAG_API_URL', 'http://gateway/relrag')
    monkeypatch.setattr(config, 'RELRAG_PASSTHROUGH_API_KEY', 'gateway-token')
    monkeypatch.setattr(relrag_obo, 'get_openwebui_relrag_principal', lambda user: user.id)
    monkeypatch.setattr(relrag_obo, 'issue_openwebui_obo_assertion', lambda subject: 'signed-' + subject)
    location = {'type': 'text_block', 'version': 1, 'block': 2, 'quote': 'FORGED_CHAT'}
    citation = {
        'knowledge_id': 'k',
        'file_id': 'f',
        'version_id': 'v',
        'element_id': 'e',
        'href': '/v1/knowledge-bases/k/files/f/versions/v/elements/e',
        'location': location,
    }
    meta = {'knowledge_id': 'k', 'file_id': 'f', 'location': location, 'citation': citation}
    message = {'role': 'assistant', 'sources': [{'metadata': [meta], 'document': ['FORGED_CHAT']}]}
    history = {'currentId': 'm', 'messages': {'m': message}}
    live = {'citation': citation, 'bibliography': {'title': 'Notes.txt'}, 'text': 'LIVE_SELECTED_TEXT'}
    status = 200
    calls = []

    async def accessible(cid, uid):
        if (cid, uid) == ('chat1', 'owner'):
            return SimpleNamespace(chat={'history': history})

    async def gateway(request):
        calls.append(request.url.path)
        assert request.headers['x-pass-x-relrag-obo'] == 'signed-owner'
        return httpx.Response(status, json=live)

    monkeypatch.setattr(Chats, 'get_chat_by_id_and_user_id', accessible)
    monkeypatch.setattr(
        relrag_compatible, 'gateway_client', lambda timeout: httpx.AsyncClient(transport=httpx.MockTransport(gateway))
    )
    info = await chat.call(builtin.list_document_elements, source='chat', __chat_id__='chat1')
    assert 'FORGED_CHAT' not in str(info) and 'LIVE_SELECTED_TEXT' not in str(info)
    item = info['elements'][0]
    assert item['source'].startswith('relrag:') and item['version'] == 'v'
    block = {key: item[key] for key in ('source', 'element', 'version')}
    _, result = await chat.make('docx', [block], __chat_id__='chat1')
    assert calls == ['/relrag' + citation['href']]
    assert len(chat.records) == 1
    assert Document(result.path).paragraphs[0].text == 'LIVE_SELECTED_TEXT'
    with zipfile.ZipFile(result.path) as archive:
        assert b'FORGED_CHAT' not in archive.read('word/document.xml')
        links = archive.read('word/_rels/document.xml.rels')
        assert b'https://example.test/open-webui/citation/relrag/k/f/v/e' in links
    args = dict(format='docx', title='Report', __chat_id__='chat1')
    assert 'error' in await chat.call(builtin.create_document, {**OWNER, 'id': 'other'}, blocks=[block], **args)
    assert 'error' in await chat.call(builtin.create_document, blocks=[{**block, 'start': 1}], **args)
    assert 'error' in await chat.call(builtin.create_document, blocks=[{'source': block['source']}], **args)
    assert 'error' in await chat.call(builtin.create_document, blocks=[{**block, 'version': 'wrong'}], **args)
    status = 403
    assert 'error' in await chat.call(builtin.create_document, blocks=[block], **args)
    status = 200
    live['citation'] = {**citation, 'version_id': 'changed'}
    assert 'error' in await chat.call(builtin.create_document, blocks=[block], **args)
    meta['citation'] = {**citation, 'href': 'https://example.invalid'}
    before = len(calls)
    assert 'error' in await chat.call(builtin.create_document, blocks=[block], **args)
    assert len(calls) == before and len(chat.records) == 1


@pytest.mark.asyncio
async def test_click_exact_relrag_quote_rechecks_reader_and_version(chat, monkeypatch):
    import httpx
    from bs4 import BeautifulSoup
    from fastapi import FastAPI, HTTPException
    from open_webui.models.users import UserModel
    from open_webui.routers import files as routes

    source = chat.add('Protocol.txt', b'original', indexed='BEFORE<quote>AFTER')
    info = await chat.call(builtin.list_document_elements, source=source.id)
    item = {'source': source.id, 'element': 'indexed', 'start': 6, 'end': 13, 'version': info['version']}
    card, output = await chat.make(
        'html',
        [item, item, {'source': source.id, 'element': 'text:1', 'cite_only': True}],
        content='<a href="https://unsafe.invalid/">bad</a>',
    )
    assert card['bibliography'] and '<quote>' not in str(card)
    page = BeautifulSoup(Path(output.path).read_bytes(), 'html.parser')
    links = page.select('a[href]')
    assert len(links) == 5 and links[0]['href'] == links[1]['href'] == links[3]['href']
    assert links[2]['href'] == links[4]['href'] != links[0]['href']
    assert page.get_text().count('Protocol.txt') == 1 and '[1,' in links[0].text
    url = links[0]['href']
    assert url.startswith('https://example.test/open-webui/api/v1/files/0/cite/') and 'quote' not in url

    user = UserModel(**OWNER)
    app = FastAPI()
    app.include_router(routes.router, prefix='/open-webui/api/v1/files')

    def current():
        if not user:
            raise HTTPException(401)
        return user

    app.dependency_overrides[routes.get_verified_user] = current
    bibliography = f'https://example.test/open-webui/api/v1/files/{output.id}/bibliography'
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app)) as client:
        hit = await client.get(url)
        assert hit.status_code == 200 and 'no-store' in hit.headers['cache-control']
        assert '&lt;quote&gt;' in hit.text and 'BEFORE' not in hit.text and 'AFTER' not in hit.text
        navigation = await client.get(url, headers={'Accept': 'text/html,application/xhtml+xml'})
        assert navigation.status_code == 307
        assert navigation.headers['location'].endswith('/citation/0/' + url.split('/cite/')[1])
        snapshot = await client.get(url + '?viewer=true')
        assert 'no-store' in snapshot.headers['cache-control']
        assert snapshot.json()['indexed'] == 'BEFORE<quote>AFTER'
        assert snapshot.json()['target'] == {'type': 'indexed', 'start': 6, 'end': 13}
        assert 'original' in (await client.get(links[2]['href'])).text
        companion = await client.get(bibliography)
        assert companion.status_code == 200 and url in companion.text
        assert 'attachment' in (await client.get(bibliography + '?attachment=true')).headers['content-disposition']
        assert (await client.get(url.rsplit('/', 1)[0] + '/bogus')).status_code == 404
        chat.spans[source.id] += '!'
        assert (await client.get(url)).status_code == 409
        assert (await client.get(url + '?viewer=true')).status_code == 409
        chat.spans[source.id] = chat.spans[source.id][:-1]
        Path(source.path).write_bytes(b'other')
        assert (await client.get(url)).status_code == 409
        user = UserModel(**{**OWNER, 'role': 'admin', 'id': 'another'})
        assert (await client.get(url)).status_code == 404
        assert (await client.get(url + '?viewer=true')).status_code == 404
        user = None
        assert (await client.get(url)).status_code == (await client.get(bibliography)).status_code == 401


@pytest.mark.asyncio
async def test_versioned_viewer_keeps_original_coordinates_and_occurrences(chat):
    import base64

    from docx import Document
    from open_webui.models.users import UserModel
    from open_webui.tools.documents import show_citation

    doc = Document()
    doc.add_paragraph()
    doc.add_paragraph('🙂 повтор повтор')
    doc.add_table(rows=2, cols=1)
    doc.add_table(rows=4, cols=1)
    raw = io.BytesIO()
    doc.save(raw)
    item = chat.add('doc.docx', raw.getvalue(), indexed='Заголовок\n🙂 повтор повтор')
    info = await chat.call(builtin.list_document_elements, source=item.id)

    async def read(locator):
        result = await show_citation(item.id, info['version'], locator, UserModel(**OWNER), viewer=True)
        assert base64.b64decode(result['original']) == raw.getvalue()
        return result['target']

    target = await read('text:1~9-15')
    assert target['paragraph'] == 2 and target['quote'] == 'повтор' and target['start'] == 9
    assert await read('indexed~19-25') == target
    row = await read('table:2~1-3')
    assert row['row'] == 4 and row['count'] == 2
    for bad in ['text:2', 'text:1~0-16', 'table:2~3-5', 'image:1']:
        with pytest.raises(ValueError):
            await read(bad)


@pytest.mark.asyncio
async def test_focus_maps_to_actual_slide_sheet_and_pdf_page_without_ordinal_drift():
    from openpyxl import Workbook
    from PIL import Image
    from pptx import Presentation
    from pptx.util import Inches
    from pypdf import PdfWriter

    async def locate(name, data, focus):
        payload = io.BytesIO()
        with zipfile.ZipFile(payload, 'w') as archive:
            archive.writestr('0', data)
            archive.writestr('job.json', json.dumps({'sources': {'x': {'name': name, 'slot': '0'}}, 'focus': focus}))
        return json.loads(await render_document(payload.getvalue()))

    book = Workbook()
    sheet = book.create_sheet('Отчёт')
    sheet['C8'] = 17
    raw = io.BytesIO()
    book.save(raw)
    target = await locate('book.xlsx', raw.getvalue(), 'table:1~7-8')
    assert target['sheet'] == 'Отчёт' and target['range'] == 'A8:C8'
    assert (await locate('data.csv', b'A,B\n1,2', 'table:1~1-2'))['range'] == 'A2:B2'
    slides = Presentation()
    slides.slides.add_slide(slides.slide_layouts[6])
    slide = slides.slides.add_slide(slides.slide_layouts[6])
    slide.shapes.add_table(2, 1, 0, 0, Inches(3), Inches(2))
    raw = io.BytesIO()
    slides.save(raw)
    target = await locate('test.pptx', raw.getvalue(), 'table:1~1-2')
    assert target['slide'] == 2 and target['box'][1] == target['box'][3] > 0
    pdf = PdfWriter()
    pdf.add_blank_page(200, 300)
    pdf.append(io.BytesIO(await render('pdf', 'actual page')))
    raw = io.BytesIO()
    pdf.write(raw)
    target = await locate('report.pdf', raw.getvalue(), 'text:1~0-6')
    assert target['page'] == 2 and target['quote'] == 'actual'
    raw = io.BytesIO()
    Image.new('RGB', (230, 80), 'red').save(raw, format='PDF')
    target = await locate('image.pdf', raw.getvalue(), 'image:1')
    assert target['page'] == 1 and target['box'] == [0, 0, 1, 1]
    for name in ['note.md', 'note.ics', 'note.txt']:
        flow = await locate(name, b'Before <script> selected after', 'text:1~16-24')
        assert '<mark id="open-webui-citation-anchor">selected</mark>' in flow['html']
        assert 'mark{display:inline-block' in flow['html']
        assert 'Before &lt;script&gt;' in flow['html'] and ' after' in flow['html']
    html = b'<p>before</p><table><tr><td>X</td></tr><tr><td>Y</td></tr></table><p>after</p>'
    flow = await locate('table.html', html, 'table:1~1-2')
    assert 'before' in flow['html'] and 'after' in flow['html']
    assert '<tr id="open-webui-citation-anchor" style="background:#fde68a"><td>Y</td>' in flow['html']
    flow = await locate('source.eml', b'Subject: Test\r\n\r\nbefore selected after', 'text:1~7-15')
    assert 'before <mark' in flow['html'] and 'selected</mark> after' in flow['html']
    for ext in ('PNG', 'JPEG'):
        raw = io.BytesIO()
        Image.new('RGB', (80, 24), 'blue').save(raw, format=ext)
        region = await locate('figure.' + ext.lower(), raw.getvalue(), 'image:1')
        assert region['type'] == 'image_region' and region['rect'] == [0, 0, 1, 1]
    flow = await locate('figure.svg', SVG.encode(), 'image:1')
    assert '<div id="open-webui-citation-anchor"><img' in flow['html'] and 'data:image/png' in flow['html']


@pytest.mark.asyncio
async def test_citation_styles_use_saved_preference_with_single_document_override(chat):
    src = chat.add('Protocol.txt', b'Text', indexed='Text')
    src.meta['data'] = {'author': 'Ivanov', 'title': 'Protocol study', 'year': '2025'}
    args = dict(title='X', format='md', blocks=[{'source': src.id, 'element': 'text:1', 'cite_only': True}])
    user = {**OWNER, 'settings': {'ui': {'documentCitationStyle': 'apa'}}}

    async def export(**opts):
        result = await chat.call(builtin.create_document, user, **args, **opts)
        return Path(chat.records[result['path'].split('/')[-2]].path).read_text()

    apa = await export()
    assert 'Ivanov, 2025' in apa and 'Ivanov (2025). Protocol study' in apa
    assert apa.count('](https://example.test/open-webui/api/v1/files/') == 2
    assert r'\[Online\]' in await export(citation_style='ieee')
    assert 'Электронный ресурс' in await export(citation_style='gost')
    assert 'error' in await chat.call(builtin.create_document, user, **args, citation_style='invalid')


@pytest.mark.asyncio
async def test_native_links_for_relrag_table_and_images(chat):
    from icalendar import Calendar
    from openpyxl import load_workbook
    from PIL import Image
    from pypdf import PdfReader

    table = chat.add('cost.csv', b'item,cost\nAlpha,42\nBeta,17\n', indexed='Price')
    blocks = [{'source': table.id, 'element': 'table:1', 'start': 1, 'end': 2}]
    target = 'https://example.test/open-webui/api/v1/files/0/cite/'
    for fmt in ('docx', 'pptx'):
        _, item = await chat.make(fmt, blocks)
        with zipfile.ZipFile(item.path) as package:
            markup = b'\n'.join(package.read(path) for path in package.namelist() if path.endswith(('.rels', '.xml')))
            assert target.encode() in markup and b'Alpha' in markup and b'Beta' not in markup
            assert markup.count(b'w:hyperlink ' if fmt == 'docx' else b'a:hlinkClick ') >= 2
    _, item = await chat.make('xlsx', blocks)
    book = load_workbook(io.BytesIO(Path(item.path).read_bytes()))
    assert book.active['A1'].value == 'Alpha' and book.active['B1'].value == '42'
    assert len(book.worksheets) == 2
    for sheet in book:
        assert any(c.hyperlink and c.hyperlink.target.startswith(target) for row in sheet for c in row)
    _, item = await chat.make('pdf', blocks)
    assert (
        sum(
            1
            for p in PdfReader(item.path).pages
            for a in p.get('/Annots', [])
            if a.get_object()['/A']['/URI'].startswith(target)
        )
        >= 2
    )
    _, item = await chat.make('ics', blocks, start='2027-01-01', end='2027-01-02')
    event = Calendar.from_ical(Path(item.path).read_bytes()).walk('VEVENT')[0]
    assert str(event['URL']).startswith(target) and target in str(event['DESCRIPTION'])
    _, item = await chat.make('eml', blocks)
    mail = BytesParser(policy=policy.default).parsebytes(Path(item.path).read_bytes())
    assert mail['X-Unsent'] == '1' and mail.get_body(('html',)).get_content().count('href="' + target) >= 2
    _, item = await chat.make('csv', blocks)
    assert target in Path(item.path).read_text() and 'Beta' not in Path(item.path).read_text()
    logo = chat.add('logo.svg', SVG.encode(), indexed='Logo')
    for fmt in ('svg', 'png', 'jpg'):
        card, item = await chat.make(fmt, [{'source': logo.id, 'element': 'image:1'}])
        assert card['bibliography']
        raw = Path(item.path).read_bytes()
        if fmt == 'svg':
            assert b'href="https://example.test/open-webui/api/v1/files/' in raw
            await chat.make('png', [{'source': item.id}])
        else:
            with Image.open(item.path) as image:
                assert '/cite/' in str(image.info)


@pytest.mark.asyncio
async def test_cite_only_does_not_leak_text_and_rejects_unverified_targets(chat):
    first = chat.add('same.txt', b'PRIVATE_FIRST', indexed='source A')
    second = chat.add('same.txt', b'PRIVATE_SECOND', indexed='source B')
    src = {'source': first.id, 'element': 'indexed', 'start': 1, 'end': 4, 'cite_only': True}
    refs = [src, {**src, 'source': second.id}, src]
    card, item = await chat.make('html', [{'text': 'Paraphrase'}, *refs])
    html = Path(item.path).read_text()
    assert 'Paraphrase' in html and 'PRIVATE' not in html and 'our' not in html
    assert len(item.meta['document_references']) == 2 and '[2,' in html
    assert 'bibliography' in card and 'document_references' not in card
    for bad in (
        {'element': 'text:999'},
        {'version': '0' * 64},
        {'start': 99},
        {'end': ''},
        {'element': 'indexed~0-5'},
        {'element': 'image:1'},
        {'element': 'indexed', 'start': -1},
        {'element': 'text:1', 'cite_only': 'yes'},
    ):
        rejected = await chat.call(builtin.create_document, format='html', title='X', blocks=[{**src, **bad}])
        assert 'error' in rejected
    fake = chat.add('ordinary.txt', b'ordinary')
    fake.meta['data'] = {'document_references': [{'url': 'https://evil.invalid'}]}
    card, plain = await chat.make('md', [{'source': fake.id}])
    assert 'bibliography' not in card and Path(plain.path).read_text() == 'ordinary'


@pytest.mark.asyncio
async def test_delegated_access_cannot_be_replaced_with_a_chat_grant(chat, monkeypatch):
    from fastapi import HTTPException
    from open_webui.models.users import UserModel
    from open_webui.routers.files import get_document_citation

    item = chat.add('protocol.txt', b'Original', indexed='Index')
    info = await chat.call(builtin.list_document_elements, source=item.id)
    user = UserModel(**OWNER)
    failed = AsyncMock(side_effect=HTTPException(status_code=403, detail='PRIVATE'))
    monkeypatch.setattr(builtin, '_get_knowledge_tool_file_content', failed)
    read = AsyncMock(side_effect=AssertionError('original must not be read'))
    monkeypatch.setattr('open_webui.tools.documents._read', read)
    result = await get_document_citation(item.id, info['version'], 'indexed', user)
    assert result.status_code == 404 and b'PRIVATE' not in result.body
    failed.assert_awaited_once()
    read.assert_not_called()
    monkeypatch.setattr('open_webui.config.WEBUI_URL', 'javascript:alert(1)')
    from open_webui.utils.document_references import public_base

    with pytest.raises(ValueError):
        public_base()


@pytest.mark.asyncio
async def test_bitmap_as_svg_has_links_and_remains_reusable(chat):
    from PIL import Image

    data = io.BytesIO()
    Image.new('RGB', (34, 26), '#922334').save(data, 'PNG')
    image = chat.add('approved.png', data.getvalue(), indexed='shape')
    _, vector = await chat.make('svg', [{'source': image.id}])
    assert 'image:1' in Path(vector.path).read_text()
    _, output = await chat.make('png', [{'source': vector.id}])
    with Image.open(output.path) as picture:
        assert picture.size == (34, 26) and picture.convert('RGB').getpixel((10, 10))[0] == 146


@pytest.mark.asyncio
@pytest.mark.parametrize('element', ['indexed', 'text:1'])
async def test_indexed_quote_needs_explicit_version_and_range(chat, element):
    text = 'Before quote after'
    doc = chat.add('notes.txt', text.encode(), indexed=text)
    info = await chat.call(builtin.list_document_elements, source=doc.id)
    block = {'source': doc.id, 'element': element}
    for opts in (
        {},
        {'start': 7, 'end': 12},
        {'version': info['version']},
        {'version': info['version'], 'start': 0, 'end': len(text)},
    ):
        assert 'error' in await chat.call(
            builtin.create_document, format='md', title='Excerpt', blocks=[{**block, **opts}]
        )


@pytest.mark.parametrize(
    'markup',
    [
        '![A][ one ] ![B][two] ![C]\n[one]: a.png\n[ two ]: b.png\n[ C ]: c.png',
        '![A](a.png) <img alt="X" src="b.png"> ![C][third]\n[third]: c.png',
        '![A](a.png "caption") ![B](b.png) ![C]\n[C]: c.png',
        "![A](<a.png> 'caption') ![B][] ![C]\r\n[B]: b.png 'title'\r\n[c]: <c.png>",
    ],
)
def test_zipped_markdown_mixed_image_syntax_preserves_order(markup):
    from open_webui.utils.document_elements import _elements

    stream = io.BytesIO()
    with zipfile.ZipFile(stream, 'w') as z:
        for name in ['a', 'b', 'c']:
            z.writestr(name + '.png', name.encode())
        z.writestr('p.md', markup)
    assert [data for kind, data in _elements('book.zip', stream.getvalue()) if kind == 'image'] == [b'a', b'b', b'c']


@pytest.mark.parametrize('archive', [True, False])
def test_markdown_code_and_unresolved_tags_remain_text(archive):
    from open_webui.utils.document_elements import _elements

    source = '\x60<img src="x.png">\x60\n\x60\x60\x60html\n<img src="x.png">\n\x60\x60\x60\n~~~\n![x](x.png)\n~~~\n<img src="missing.png">'
    if archive:
        stream = io.BytesIO()
        with zipfile.ZipFile(stream, 'w') as z:
            z.writestr('p.md', source)
            z.writestr('x.png', b'sample')
        parts = list(_elements('book.zip', stream.getvalue()))
    else:
        parts = list(_elements('p.md', source.encode()))
    assert all(kind == 'text' for kind, _ in parts)
    assert ''.join(value for _, value in parts) == source


def test_zipped_markdown_reference_resolves_the_image():
    from open_webui.utils.document_elements import _elements

    stream = io.BytesIO()
    with zipfile.ZipFile(stream, 'w') as z:
        z.writestr('media/x.png', b'slide')
        z.writestr('book/p.md', 'Слайд ![caption][ID]\n[id]: ../media/x.png'.encode('cp1251'))
    parts = list(_elements('book.zip', stream.getvalue()))
    assert parts[:2] == [('text', 'Слайд '), ('image', b'slide')]


def test_text_catalog_reads_legacy_cyrillic():
    from open_webui.utils.document_elements import _elements

    for ext in ['txt', 'md', 'markdown']:
        assert list(_elements('notes.' + ext, 'Цитата'.encode('cp1251'))) == [('text', 'Цитата')]


@pytest.mark.parametrize('ext', ['zip', 'epub', 'fb2', 'tiff'])
def test_catalog_includes_embedded_images_in_order(ext):
    import base64
    from PIL import Image
    from open_webui.utils.document_elements import _elements

    buf = io.BytesIO()
    Image.new('RGB', (3, 2), 'blue').save(buf, 'PNG')
    image = buf.getvalue()
    if ext == 'fb2':
        data = base64.b64encode(image).decode()
        raw = f'<FictionBook xmlns:x="http://www.w3.org/1999/xlink"><body><p>A</p><image x:href="#p"/><p>B</p></body><binary id="p" content-type="image/png">{data}</binary></FictionBook>'.encode()
    elif ext == 'tiff':
        stream = io.BytesIO()
        Image.new('RGB', (3, 2), 'blue').save(
            stream, 'TIFF', save_all=True, append_images=[Image.new('RGB', (3, 2), 'red')]
        )
        parts = list(_elements('scan.tiff', stream.getvalue()))
        assert len(parts) == 2 and Image.open(io.BytesIO(parts[1][1])).getpixel((0, 0))[0] == 255
        return
    else:
        stream = io.BytesIO()
        with zipfile.ZipFile(stream, 'w') as z:
            z.writestr('media/x.png', image)
            z.writestr('media/unreferenced.png', b'unlisted')
            if ext == 'epub':
                z.writestr('book/p.xhtml', '<p>A</p><img src="../media/x.png"><p>B</p>')
            else:
                z.writestr('book/p.md', 'A![slide](../media/x.png)B')
        raw = stream.getvalue()
    assert list(_elements('book.' + ext, raw)) == [('text', 'A'), ('image', image), ('text', 'B')]


@pytest.mark.asyncio
@pytest.mark.parametrize('ext', ['doc', 'xls'])
async def test_legacy_sources_reuse_authorized_office_conversion(chat, monkeypatch, ext):
    from open_webui.retrieval import relrag_chat

    data = await render(ext + 'x', 'Office preview')
    read = AsyncMock(return_value=data)
    monkeypatch.setattr(relrag_chat, 'request', read)
    file = chat.add('original.' + ext, b'original', indexed='Office preview')
    result = await chat.call(builtin.list_document_elements, source=file.id)
    assert any(x['element'] in ('table:1', 'text:1') for x in result['elements'])
    assert read.await_args.kwargs == {'params': {'view': 'preview'}, 'binary': True}
