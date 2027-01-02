"""Static image conversion. Never follow references from a chat document."""

import base64
import io
import re
import textwrap

from lxml import etree
from PIL import Image, ImageOps

_TAGS = set(
    'svg defs title desc g symbol use rect circle ellipse line polyline polygon path text tspan textPath '
    'linearGradient radialGradient stop pattern clipPath mask marker style'.split()
)


def svg(source):
    try:
        root = etree.fromstring(
            source,
            parser=etree.XMLParser(
                resolve_entities=False, load_dtd=False, no_network=True, remove_comments=True, remove_pis=True
            ),
        )
    except etree.XMLSyntaxError as exc:
        raise ValueError('Supply well-formed SVG') from exc
    if root.getroottree().docinfo.doctype or etree.QName(root).localname != 'svg':
        raise ValueError('Supply a static SVG without DTD')
    # Reuse only the picture when a generated figure is copied into a later document.
    if root.get('data-relrag-figure') == '1' and len(root) and etree.QName(root[0]).localname == 'svg':
        root = root[0]
    _check_elements(root)
    box = re.split(r'[\s,]+', root.get('viewBox', '').strip())
    w, h = box[2:] if len(box) == 4 else (1024, 768)

    def dimension(key, fallback):
        dim = root.get(key, '').removesuffix('px')
        return round(float(fallback if not dim or dim.endswith('%') else dim))

    width, height = dimension('width', w), dimension('height', h)
    if not (1 <= width <= 4096 and 1 <= height <= 4096):
        raise ValueError('SVG size must be between 1 and 4096 pixels per side')
    root.set('width', str(width))
    root.set('height', str(height))
    if not etree.QName(root).namespace:
        root.set('xmlns', 'http://www.w3.org/2000/svg')
    return etree.tostring(root, encoding='UTF-8'), width, height


def linked_svg(data, bitmap, references):
    namespace = 'http://www.w3.org/2000/svg'
    if bitmap:
        with Image.open(io.BytesIO(data)) as im:
            w, h = im.size
        figure = etree.Element('svg', width=str(w), height=str(h))
        etree.SubElement(
            figure,
            'image',
            width=str(w),
            height=str(h),
            href='data:image/png;base64,' + base64.b64encode(data).decode(),
        )
        data = etree.tostring(figure)
    picture, width, height = svg(data)
    page_width = max(420, width)
    root = etree.Element('svg', nsmap={None: namespace}, width=str(page_width))
    root.set('data-relrag-figure', '1')
    root.append(etree.fromstring(picture))
    y = height + 22
    etree.SubElement(root, 'text', x='8', y=str(y), fill='#163b61').text = 'Список источников'
    for link in references:
        anchor = etree.SubElement(root, 'a', href=link['url'], target='_blank', rel='noopener noreferrer')
        for line in textwrap.wrap(link['label'], (page_width - 16) // 10):
            y += 20
            text = etree.SubElement(anchor, 'text', x='8', y=str(y), fill='#135994')
            text.set('font-size', '13')
            text.set('text-decoration', 'underline')
            text.text = line
    if y + 12 > 4096:
        raise ValueError('Reduce the SVG height to fit the bibliography')
    root.set('height', str(y + 12))
    return etree.tostring(root, encoding='UTF-8')


def raster(data, *, vector=False, jpeg=False, references=None):
    if vector:
        import pypdfium2 as pdfium
        from open_webui.utils.document_render import pdf

        markup, width, height = svg(data)
        uri = 'data:image/svg+xml;base64,' + base64.b64encode(markup).decode()
        page = pdf(
            f'<style>@page{{size:{width}px {height}px;margin:0}}body{{margin:0}}'
            f'img{{display:block;width:{width}px;height:{height}px}}</style><img src="{uri}">'
        )
        with pdfium.PdfDocument(page) as doc:
            bitmap = doc[0].render(scale=4 / 3, fill_color=(0, 0, 0, 0))
            image = bitmap.to_pil().convert('RGBA').crop((0, 0, width, height))
    else:
        with Image.open(io.BytesIO(data), formats=['PNG', 'JPEG', 'GIF', 'WEBP', 'BMP', 'TIFF']) as original:
            if original.width * original.height > 25_000_000:
                raise ValueError('Image too large')
            image = ImageOps.exif_transpose(original).convert('RGBA')
    buf = io.BytesIO()
    metadata = {}
    if references:
        description = '\n'.join(f'{item["label"]} {item["url"]}' for item in references)
        if jpeg:
            metadata['comment'] = description.encode()[:65000]
        else:
            from PIL.PngImagePlugin import PngInfo

            metadata['pnginfo'] = PngInfo()
            metadata['pnginfo'].add_itxt('Description', description)
    if jpeg:
        background = Image.new('RGB', image.size, 'white')
        background.paste(image, mask=image.getchannel('A'))
        background.save(buf, 'JPEG', quality=94, **metadata)
    else:
        image.save(buf, 'PNG', **metadata)
    return buf.getvalue()


def _check_elements(root):
    for node in root.iter():
        tag = etree.QName(node)
        if (
            tag.namespace in (None, 'http://www.w3.org/2000/svg')
            and tag.localname == 'image'
            and set(node.attrib) == {'width', 'height', 'href'}
            and not len(node)
            and node.get('href').startswith('data:image/png;base64,')
            and all(re.fullmatch('[0-9]{1,5}', node.get(k)) for k in ('width', 'height'))
        ):
            data = base64.b64decode(node.get('href').split(',', 1)[1], validate=True)
            if not data.startswith(b'\x89PNG\r\n\x1a\n'):
                raise ValueError('Invalid embedded PNG')
            node.set('href', 'data:image/png;base64,' + base64.b64encode(raster(data)).decode())
            continue
        if tag.namespace not in (None, 'http://www.w3.org/2000/svg') or tag.localname not in _TAGS:
            raise ValueError('Use only static SVG shapes, text and gradients')
        for key, value in node.attrib.items():
            name = etree.QName(key).localname.lower()
            if name.startswith('on') or name in ('src', 'base') or (name == 'href' and not value.startswith('#')):
                raise ValueError('External references and event handlers are not supported')
        styles = ' '.join([*node.attrib.values(), node.text if tag.localname == 'style' and node.text else ''])
        if re.search(r'@|\\|/\*|url\s*\((?!#[\w.-]+\))', styles, re.I):
            raise ValueError('Use local SVG references only')
