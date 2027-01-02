"""Map a checked element to the same one-based coordinates used by FileViewer."""

from html import escape
from pathlib import Path

from open_webui.utils.document_elements import PICTURES, _indexed, _inventory, _slice
from open_webui.utils.document_images import raster
from open_webui.utils.document_references import selection
from open_webui.utils.document_render import html_body, html_document


def _original_match(entries, indexed, start, quote):
    # Project offsets only if the whole sequence of occurrences agrees. For
    # OCR, artificial separators or ambiguous repeats, retain the exact index.
    if not quote.strip():
        return None
    count = indexed.count(quote)
    ordinal = indexed.count(quote, 0, start)
    if indexed.count(quote, 0, start + len(quote)) != ordinal + 1:
        return None
    found = 0
    match = None
    for key, (kind, value) in entries.items():
        if kind != 'text':
            continue
        occurrences = value.count(quote)
        if found <= ordinal < found + occurrences:
            offset = 0
            for _ in range(ordinal - found + 1):
                offset = value.index(quote, offset) + len(quote)
            match = (key, offset - len(quote), offset)
        found += occurrences
    return match if found == count else None


def _flow(entries, key, start, end):
    # For mixed text, mail, transcripts and embedded spreadsheet images, keep
    # every element in order. Only our own markup and rasterized bytes enter the frame.
    parts = []
    for item, (kind, value) in entries.items():
        active = item == key
        if kind == 'text' and active:
            part = f'<p>{escape(value[:start])}<mark id="open-webui-citation-anchor">'
            part += f'{escape(value[start:end])}</mark>{escape(value[end:])}</p>'
        elif kind == 'rows' and active:
            part = '<table>'
            for i, row in enumerate(value):
                attrs = ' id="open-webui-citation-anchor"' if i == start else ''
                if start <= i < end:
                    attrs += ' style="background:#fde68a"'
                part += f'<tr{attrs}>' + ''.join(f'<td>{escape(str(v))}</td>' for v in row) + '</tr>'
            part += '</table>'
        else:
            if kind in ('svg', 'image'):
                value = raster(value, vector=kind == 'svg')
                kind = 'image'
            part = html_body([(kind, value)])
            if active:
                part = f'<div id="open-webui-citation-anchor">{part}</div>'
        parts.append(part)
    # An inline mark has no scroll container target in Chromium. Give it a
    # layout box even for a short quote deep inside a multiline transcript.
    return html_document('', ''.join(parts)).replace(
        '</style>', 'mark{display:inline-block;max-width:100%;vertical-align:top}</style>', 1
    )


def _target(location, kind, value, start, end):
    if kind == 'text':
        location.update(
            start=start, quote=value[start:end], prefix=value[max(0, start - 64) : start], suffix=value[end : end + 64]
        )
    if location['type'] == 'docx_table_row':
        location['row'] += start
        location['count'] = end - start
    if location['type'] == 'spreadsheet_range':
        from openpyxl.utils import get_column_letter

        location['range'] = f'A{start + 1}:{get_column_letter(max(map(len, value)))}{end}'
    heights = location.pop('heights', None)
    if heights and 'box' in location and sum(heights):
        box = location['box']
        box[1] += box[3] * sum(heights[:start]) / sum(heights)
        box[3] *= sum(heights[start:end]) / sum(heights)
    return dict(version=1, **location)


def locate(job, archive):
    info = next(iter(job['sources'].values()))
    if job['focus'] == 'file':
        return None
    block = selection(job['focus'])
    key = block['element']
    ext = Path(info['name']).suffix.lower().lstrip('.')
    locations = info['locations'] = {}
    entries = _inventory(info, archive)
    start = block.get('start', 0)
    if key == 'indexed':
        text = _indexed(info, archive)
        if not text:
            raise ValueError('Empty index')
        quote = _slice('text', text, key, block)
        match = _original_match(entries, text, start, quote)
        if not match:
            return {'type': 'indexed', 'start': start, 'end': start + len(quote)}
        key, start, end = match
    else:
        if key not in entries:
            raise ValueError('Unknown element')
        kind, value = entries[key]
        _slice(kind, value, key, block)
        end = block.get('end', len(value))

    kind, value = entries[key]
    if ext in ('csv', 'tsv'):
        locations[key] = {'type': 'spreadsheet_range', 'sheet': 'CSV'}
    if key in locations:
        return _target(locations[key], kind, value, start, end)
    if ext in PICTURES - {'tiff', 'tif'}:
        return {'version': 1, 'type': 'image_region', 'frame': 1, 'rect': [0, 0, 1, 1]}
    return {'type': 'flow', 'html': _flow(entries, key, start, end)}
