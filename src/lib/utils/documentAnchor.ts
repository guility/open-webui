type TranscriptPart = string | { src: string; alt: string };

// Keep the same ordinal as the original file. Never render markup or follow a link
// from the transcript. Only data URLs for supported browser raster formats become images.
export const transcriptBlocks = (text: string): TranscriptPart[][] => {
	const lines = text.split(/\r\n?|\n/).filter((line) => line.trim());
	const raster = /^data:image\/(?:png|jpe?g|webp|gif|bmp);base64,[a-z0-9+/]+={0,2}$/i;
	const references = new Map<string, string>();
	const labels = new Map<number, string>();
	for (const [i, line] of lines.entries()) {
		const def = /^ {0,3}\[([^\]]+)\]:\s*<?([^\s>]+)>?(?:\s+["'(].*)?\s*$/.exec(line);
		if (def && raster.test(def[2])) {
			references.set(def[1].toLowerCase(), def[2]);
			labels.set(i, '[' + def[1] + ']');
		}
	}
	const picture = /!\[([^\]]*)\](?:\[([^\]]*)\]|\(\s*<?([^\s)>]+)>?(?:\s+["'][^"']*["'])?\s*\))?|<img\b[^<>]*>|data:image\/[\w.+-]+;base64,[a-z0-9+/=]+/gi;
	return lines.map((line, i) => {
		const definition = labels.get(i);
		if (definition) return [definition];
		const parts: TranscriptPart[] = [];
		let start = 0;
		for (const match of line.matchAll(picture)) {
			const [raw, label, key, direct] = match;
			let src = raw;
			let alt = '';
			if (label !== undefined) {
				src = direct ?? references.get((key || label).toLowerCase()) ?? '';
				alt = label;
			} else if (raw.startsWith('<')) {
				src = /\ssrc\s*=\s*["']?([^"'\s>]+)/i.exec(raw)?.[1] ?? '';
				alt = /\salt\s*=\s*["']([^"']*)/i.exec(raw)?.[1] ?? '';
			}
			if (!raster.test(src)) continue;
			if (match.index > start) parts.push(line.slice(start, match.index));
			parts.push({ src, alt });
			start = match.index + raw.length;
		}
		if (start < line.length) parts.push(line.slice(start));
		return parts;
	});
};

// RelRAG counts occurrences of whole normalized lines, not mentions inside
// neighbouring lines. Keep this rule when porting the HTML viewer to a new version.
export const findHtmlBlock = (
	root: ParentNode, quote: string, occurrence: number, passage = '', imageIndex?: unknown
) => {
	// The parser counts the original image elements, including unprocessed remote links.
	if (Number.isSafeInteger(imageIndex) && Number(imageIndex) > 0) {
		return root.querySelectorAll<HTMLElement>('img, image, svg\\:image')[Number(imageIndex) - 1] ?? null;
	}
	if (passage.includes('[Изображение: ')) {
		const images = root.querySelectorAll<HTMLElement>('img, image, svg\\:image');
		if (images.length === 1) return images[0];
	}
	const normalize = (text: string) => text.replace(/\s+/g, ' ').trim();
	const prefix = normalize(quote);
	if (!prefix) return null;
	const full = normalize(passage);
	const truncated = Array.from(quote).length === 180;
	const needle = truncated && full.startsWith(prefix) ? full : prefix;
	const matches: HTMLElement[] = [];
	for (const node of root.querySelectorAll<HTMLElement>('*')) {
		const text = normalize(node.textContent ?? '');
		if (text !== needle && !(truncated && text.startsWith(needle))) continue;
		// DOM order places a matching wrapper immediately before its first matching child.
		if (matches.at(-1)?.contains(node)) matches.pop();
		matches.push(node);
	}
	if (truncated && new Set(matches.map((node) => normalize(node.textContent ?? ''))).size > 1)
		return null;
	return matches[occurrence - 1] ?? null;
};

const normalizeText = (value: string) =>
	value
		.normalize('NFKC')
		.toLocaleLowerCase()
		.replace(/[\u00ad\u2010-\u2015]/g, '-')
		.replace(/[^\p{L}\p{N}]+/gu, ' ')
		.trim();

const getAnchorPhrases = (target: string) => {
	const words = normalizeText(target).split(' ').filter(Boolean);
	const phrases: string[] = [];
	const seen = new Set<string>();

	for (const size of [12, 10, 8, 6, 5, 4, 3]) {
		if (words.length < size) continue;
		const step = size >= 8 ? 6 : size >= 5 ? 4 : 3;
		const lastStart = Math.min(words.length - size, 36);
		for (let start = 0; start <= lastStart; start += step) {
			const phrase = words.slice(start, start + size).join(' ');
			if (!seen.has(phrase)) {
				seen.add(phrase);
				phrases.push(phrase);
			}
		}
	}

	return phrases;
};

// Preserve on Open WebUI upgrades. Word may expand page breaks into extra
// paragraphs or hide headings when rendering. Validate the server ordinal
// against this exact passage and prefer the closest duplicate when it shifts.
export const verifiedParagraphIndex = (blocks: string[], ordinal: number, passage: string) => {
	const needle = normalizeText(passage);
	if (!needle) return ordinal;
	const texts = blocks.map(normalizeText);
	const nearest = (match: (text: string) => boolean) => {
		let best = -1;
		for (const [i, text] of texts.entries()) {
			if (match(text) && (best < 0 || Math.abs(i - ordinal) < Math.abs(best - ordinal))) best = i;
		}
		return best;
	};
	const exact = nearest((text) => text.includes(needle));
	if (exact >= 0) return exact;
	for (const phrase of getAnchorPhrases(needle)) {
		const found = nearest((text) => text.includes(phrase));
		if (found >= 0) return found;
	}
	return -1;
};

export const documentContainsAnchorText = (content: string, target: string) => {
	const normalizedContent = normalizeText(content);
	const phrases = getAnchorPhrases(target);
	return phrases.length > 0
		? phrases.some((phrase) => normalizedContent.includes(phrase))
		: normalizeText(target).length > 0 && normalizedContent.includes(normalizeText(target));
};

export const getCitationAnchorText = (context: string | null, indexedText: string) => {
	if (!context?.trim()) return indexedText;
	const quotedSegments = Array.from(
		context.matchAll(/(?:«([^»]+)»|“([^”]+)”|"([^"]+)")/gu),
		(match) => (match[1] ?? match[2] ?? match[3] ?? '').trim()
	).filter(Boolean);
	const normalizedDocument = normalizeText(indexedText);
	const matchScore = (candidate: string) => {
		const phrase = getAnchorPhrases(candidate).find((item) => normalizedDocument.includes(item));
		if (phrase) return phrase.split(' ').length;
		const normalizedCandidate = normalizeText(candidate);
		return normalizedCandidate && normalizedDocument.includes(normalizedCandidate)
			? normalizedCandidate.split(' ').length
			: 0;
	};

	const contextScore = matchScore(context);
	const bestQuote = quotedSegments
		.map((text) => ({ text, score: matchScore(text) }))
		.sort((left, right) => right.score - left.score || right.text.length - left.text.length)[0];

	// Prefer the longest matching run in the clicked sentence. A shorter quoted phrase may
	// occur in another section of the same HTML document and send the preview to the wrong block.
	if (contextScore > (bestQuote?.score ?? 0)) return context;
	if (bestQuote?.score) return bestQuote.text;
	return contextScore ? context : indexedText;
};

// Keep on upgrade. Match citation words literally and retain the original UTF-16
// offsets for DOM Range, even when punctuation separates words or a chunk cuts a word.
export const findAnchorSpan = (texts: string[], target: string) => {
	const phrases = getAnchorPhrases(target).map((phrase) => phrase.split(' '));
	let bestRank = phrases.length;
	let best: { index: number; start: number; end: number } | null = null;
	for (const [index, text] of texts.entries()) {
		if (!bestRank) break;
		const words = Array.from(text.matchAll(/[\p{L}\p{N}]+/gu), (match) => ({
			value: match[0].toLocaleLowerCase(),
			start: match.index,
			end: match.index + match[0].length
		}));
		// A later text node can only win with a higher-priority phrase.
		for (let rank = 0; rank < bestRank; rank++) {
			const phrase = phrases[rank];
			const last = phrase.length - 1;
			const middle = phrase.slice(1, last);
			for (let i = 0; i + last < words.length; i++) {
				if (!words[i].value.endsWith(phrase[0])) continue;
				if (!words[i + last].value.startsWith(phrase[last])) continue;
				if (!middle.every((word, j) => word === words[i + j + 1].value)) continue;
				bestRank = rank;
				best = {
					index,
					start: words[i].end - phrase[0].length,
					end: words[i + last].start + phrase[last].length
				};
				break;
			}
		}
	}
	return best;
};

const findTextRange = (root: ParentNode, target: string) => {
	const rootNode = root as Node;
	const doc =
		rootNode.nodeType === Node.DOCUMENT_NODE ? (rootNode as Document) : rootNode.ownerDocument;
	if (!doc) return null;
	const walker = doc.createTreeWalker(root, NodeFilter.SHOW_TEXT);
	const textNodes: Text[] = [];
	while (walker.nextNode()) {
		const node = walker.currentNode as Text;
		if (node.parentElement?.closest('script, style, noscript')) continue;
		if (node.data.trim()) textNodes.push(node);
	}

	const match = findAnchorSpan(textNodes.map((node) => node.data), target);
	if (!match) return null;
	const range = doc.createRange();
	range.setStart(textNodes[match.index], match.start);
	range.setEnd(textNodes[match.index], match.end);
	return range;
};

export const findDocumentAnchor = (root: ParentNode | null, target: string): HTMLElement | null => {
	if (!root || !target.trim()) return null;

	const elements = Array.from(
		root.querySelectorAll<HTMLElement>(
			'h1, h2, h3, h4, h5, h6, p, li, td, th, tr, section, article, blockquote, pre, div'
		)
	)
		.map((element) => ({ element, text: normalizeText(element.textContent ?? '') }))
		.filter(({ text }) => text.length > 0);
	const candidates: Array<{ element: HTMLElement; textLength: number; phraseLength: number }> = [];

	for (const phrase of getAnchorPhrases(target)) {
		const phraseLength = phrase.split(' ').length;
		for (const item of elements) {
			if (item.text.includes(phrase)) {
				candidates.push({
					element: item.element,
					textLength: item.text.length,
					phraseLength
				});
			}
		}
	}

	candidates.sort(
		(left, right) => left.textLength - right.textLength || right.phraseLength - left.phraseLength
	);
	return candidates[0]?.element ?? null;
};

export const focusDocumentAnchor = (root: ParentNode | null, target: string) => {
	const range = root ? findTextRange(root, target) : null;
	const element = range?.startContainer.parentElement ?? findDocumentAnchor(root, target);
	if (!element) return null;

	element.dataset.relragCitationTarget = 'true';
	element.style.outline = '3px solid #f59e0b';
	element.style.outlineOffset = '4px';
	element.style.borderRadius = '3px';
	element.scrollIntoView({ block: 'center', inline: 'nearest', behavior: 'auto' });

	if (range) {
		const doc = element.ownerDocument;
		const view = doc.defaultView;
		const targetRect = range.getBoundingClientRect();
		let scroller = element.parentElement;
		while (scroller && scroller !== doc.body) {
			const style = view?.getComputedStyle(scroller);
			if (
				style &&
				/(auto|scroll)/.test(style.overflowY) &&
				scroller.scrollHeight > scroller.clientHeight
			) {
				break;
			}
			scroller = scroller.parentElement;
		}

		if (scroller && scroller !== doc.body) {
			const containerRect = scroller.getBoundingClientRect();
			scroller.scrollTop +=
				targetRect.top - containerRect.top - Math.max(24, scroller.clientHeight * 0.3);
		} else if (view) {
			view.scrollTo({
				top: view.scrollY + targetRect.top - Math.max(24, view.innerHeight * 0.3),
				behavior: 'auto'
			});
		}
	}
	return element;
};
