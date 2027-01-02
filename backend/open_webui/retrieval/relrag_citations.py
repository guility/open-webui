"""RelRAG file and passage identity shared by retrieval, tools and chat."""

import json
import re


def _cell(address: str) -> tuple[int, int] | None:
    match = re.fullmatch(r'([A-Z]{1,3})([1-9][0-9]{0,6})', address.upper())
    if not match:
        return None
    column = 0
    for char in match[1]:
        column = column * 26 + ord(char) - ord('A') + 1
    row = int(match[2])
    return (column, row) if column <= 16384 and row <= 1048576 else None


def source_location(value) -> dict | None:
    """Discard malformed coordinates without changing the addressed file or chunk."""
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except (ValueError, RecursionError):
            return None
    if not isinstance(value, dict) or type(value.get('version')) is not int or value['version'] != 1:
        return None
    kind = value.get('type')
    if not isinstance(kind, str):
        return None
    if kind == 'spreadsheet_range':
        sheet, address = value.get('sheet'), value.get('range')
        if not isinstance(sheet, str) or not sheet.strip() or not isinstance(address, str):
            return None
        first, _, last = address.partition(':')
        start = _cell(first)
        end = _cell(last) if ':' in address else start
        if start and end and start[0] <= end[0] and start[1] <= end[1]:
            return value
        return None
    index_key = {
        'pdf_page': 'page',
        'pptx_slide': 'slide',
        'docx_paragraph': 'paragraph',
        'docx_table_row': 'row',
        'text_block': 'block',
        'image_region': 'frame',
    }.get(kind)
    index = value.get(index_key)
    if not index_key or type(index) is not int or not 1 <= index <= 2**53 - 1:
        return None
    if kind == 'text_block':
        occurrence = value.get('occurrence', 1)
        if type(occurrence) is not int or not 1 <= occurrence <= 2**53 - 1:
            return None
        if not isinstance(value.get('quote', ''), str):
            return None
    if kind == 'image_region' and 'rect' in value:
        rect = value['rect']
        if not (
            isinstance(rect, list)
            and len(rect) == 4
            and all(type(n) in (float, int) and 0 <= n <= 1 for n in rect)
            and rect[0] < rect[2]
            and rect[1] < rect[3]
        ):
            return None
    return value


def passage_metadata(knowledge_id: str, file_id: str, filename: str, passage: dict) -> dict:
    """Use Open WebUI's native source/name pair and retain the saved-chat aliases."""
    chunk_id = passage.get('chunk_id')
    if not all(isinstance(part, str) and part.strip() for part in (knowledge_id, file_id, filename, chunk_id)):
        raise ValueError('Missing RelRAG passage identity')
    key = f'{knowledge_id}:{file_id}:{chunk_id}'
    return {
        'knowledge_id': knowledge_id,
        'file_id': file_id,
        'chunk_id': chunk_id,
        'source': key,
        'citation_key': key,
        'name': filename,
        'source_file_name': filename,
        'location': source_location(passage.get('location')),
    }
