import { rangeOf, textIndex } from './comments/highlights';
import type { SourceLocation } from './sourceLocation';

// Python offsets count Unicode code points. DOM ranges count UTF-16 units and
// a single quote can cross multiple styled Word runs. Preserve each run.
export function markWordQuote(block: HTMLElement, location: SourceLocation) {
	const quote = String(location.quote ?? '');
	if (!quote) return null;
	const text = block.textContent ?? '';
	let first = Array.from(text).slice(0, Number(location.start)).join('').length;
	let last = first + quote.length;
	const walker = document.createTreeWalker(block, NodeFilter.SHOW_TEXT);
	const nodes: Text[] = [];
	for (let current = walker.nextNode(); current; current = walker.nextNode())
		nodes.push(current as Text);
	if (text.slice(first, last) !== quote) {
		// docx-preview can expand tabs and split runs. Never guess among repeated phrases.
		const range = rangeOf(textIndex(block, null), {
			type: 'TextQuoteSelector', exact: quote,
			prefix: String(location.prefix ?? ''), suffix: String(location.suffix ?? '')
		});
		if (!range) return null;
		const offset = (node: Node) => nodes.slice(0, nodes.indexOf(node as Text))
			.reduce((n, item) => n + item.length, 0);
		first = offset(range.startContainer) + range.startOffset;
		last = offset(range.endContainer) + range.endOffset;
	}
	let start = 0;
	let target: HTMLElement | null = null;
	for (const node of nodes) {
		const end = start + node.length;
		if (start < last && end > first && node.length) {
			const range = document.createRange();
			range.setStart(node, Math.max(0, first - start));
			range.setEnd(node, Math.min(node.length, last - start));
			const mark = document.createElement('mark');
			mark.style.cssText = 'background:#fde68a;color:#171717;border-bottom:2px solid #f59e0b';
			mark.dataset.relragCitationTarget = 'true';
			range.surroundContents(mark);
			target ??= mark;
		}
		start = end;
		if (end >= last) break;
	}
	return target;
}

export function focusWordObject(root: ParentNode, location: SourceLocation) {
	const picture = location.type === 'docx_image';
	const blocks = Array.from(root.querySelectorAll<HTMLElement>(picture ? 'img, svg image' : 'tr'))
		.filter((el) => !el.closest('header, footer') && (picture || !el.parentElement?.closest('tr')));
	const start = Number(picture ? location.picture : location.row) - 1;
	const targets = blocks.slice(start, start + Number(location.count ?? 1));
	for (const el of targets) {
		el.dataset.relragCitationTarget = 'true';
		el.style.outline = '3px solid #f59e0b';
		el.style.outlineOffset = picture ? '4px' : '-2px';
		if (!picture) el.style.background = '#fde68a';
	}
	targets[0]?.scrollIntoView({ block: 'center' });
}
