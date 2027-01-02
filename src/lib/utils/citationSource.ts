import { documentContainsAnchorText } from './documentAnchor';
import { getSourcePage, parseSourceLocation } from './sourceLocation';

// RelRAG numbers passages in the model context. Keep this precedence in sync
// with get_source_context and Citations.svelte on every Open WebUI upgrade.
type CitationSourceMetadata = {
	citation?: unknown;
	citation_key?: unknown;
	file_id?: unknown;
	source?: unknown;
	knowledge_id?: unknown;
	source_file_name?: unknown;
	filename?: unknown;
	document_title?: unknown;
	name?: unknown;
	location?: unknown;
	page?: unknown;
	content_type?: string;
};

export type CitationSource = {
	document?: unknown[];
	metadata?: CitationSourceMetadata[];
	source?: { id?: unknown; name?: unknown; type?: unknown };
};

const text = (value: unknown) => (typeof value === 'string' ? value.trim() : '');

const legacyFile = (metadata?: CitationSourceMetadata | null) =>
	!text(metadata?.citation_key) &&
	!!text(metadata?.file_id) &&
	!!text(metadata?.knowledge_id) &&
	(metadata?.location !== undefined || !!text(metadata?.source_file_name));

const fileName = (metadata: CitationSourceMetadata) =>
	text(metadata.source_file_name) ||
	text(metadata.filename) ||
	text(metadata.document_title) ||
	(text(metadata.citation_key) && text(metadata.name));

// Called only on opening a file. Older saved citations can lack the original file name.
export const getCitationFile = async (
	metadata: CitationSourceMetadata,
	load: (id: string) => Promise<{ filename?: string } | null>
) => {
	const id = text(metadata.file_id);
	const filename = fileName(metadata) || text((await load(id).catch(() => null))?.filename);
	return {
		id,
		filename,
		has_original: true,
		meta: {
			name: filename,
			content_type: metadata.content_type,
			relrag_managed: Boolean(metadata.citation_key || legacyFile(metadata))
		}
	};
};

/** Group new RelRAG citations by passage. Keep the legacy keys for saved chats on upgrades. */
export const getCitationSourceKey = (
	metadata: CitationSourceMetadata | null | undefined,
	source: CitationSource | null | undefined
): string => {
	for (const value of [
		metadata?.citation_key,
		metadata?.knowledge_id,
		metadata?.file_id,
		metadata?.source,
		source?.source?.id
	]) {
		if (typeof value === 'string' && value.length > 0) return value;
	}
	return 'N/A';
};

export function hasCitationPreview(
	metadata?: CitationSourceMetadata | null
): metadata is CitationSourceMetadata {
	return !!text(metadata?.file_id) && (!!text(metadata?.citation_key) || legacyFile(metadata));
}

export function resolveCitation<T extends CitationSource & { number: number; paragraphs?: unknown[][] }>(
	citations: T[], sourceId: string | number
) {
	const number = parseInt(String(sourceId), 10);
	const source = citations.find((citation) => citation.number === number);
	const block = /^\d+#([1-9]\d*)$/.exec(String(sourceId))?.[1];
	const origin = source?.metadata?.[0];
	// A full-file answer can use [source#block] even though RelRAG emits
	// separate sources per passage. Never reinterpret native paragraph ids.
	if (!block || !origin?.citation_key || !origin.file_id || !origin.knowledge_id ||
		source?.paragraphs?.some((ids) => ids?.length)) return source;

	// A file and KB identify the document. All chunks of a block open the same anchor.
	const match = citations.find(({ metadata }) => {
		const item = metadata?.[0];
		if (!item?.citation_key || item.file_id !== origin.file_id ||
			item.knowledge_id !== origin.knowledge_id) return false;
		const location = parseSourceLocation(item.location);
		return location?.type === 'text_block' && location.block === Number(block);
	});
	return match ?? source;
}

// Keep on Open WebUI upgrades. Tabs identifies a document by file.id, while
// each click must carry its own anchor, even when the same file is already open.
export function getCitationTab(citation: CitationSource) {
	const metadata = citation.metadata?.[0];
	if (!hasCitationPreview(metadata)) return null;
	return {
		title: fileName(metadata) || text(citation.source?.name),
		file: {
			id: text(metadata.file_id),
			citation: { metadata: [metadata], document: [text(citation.document?.[0])] }
		}
	};
}

export function getCitationPreview(
	citation: CitationSource | null,
	load: (id: string) => Promise<{ filename?: string } | null>
) {
	const metadata = citation?.metadata?.[0];
	if (!hasCitationPreview(metadata)) {
		return null;
	}
	const targetLocation = parseSourceLocation(metadata.location);
	const missing = metadata.location === undefined;
	const page = Number(metadata.page);
	const legacyPage =
		missing &&
		metadata.page != null &&
		metadata.page !== '' &&
		Number.isSafeInteger(page) &&
		page >= 0
			? page + 1
			: null;
	const targetPage = getSourcePage(targetLocation) ?? legacyPage;
	const passage = text(citation?.document?.[0]);
	// Scans and Vision captions have structural anchors but no selectable text in Word.
	const generated = targetLocation?.ocr === true || targetLocation?.image === true ||
		passage.includes('[Изображение: ');
	const verifyPassage =
		(targetLocation?.type === 'docx_paragraph' && !generated && metadata.citation_key) ||
		(targetLocation?.type === 'text_block' && /\.html?$/i.test(fileName(metadata)));
	return {
		key: text(metadata.citation_key) || text(metadata.source) || text(metadata.file_id),
		file: getCitationFile(metadata, load),
		invalidLocation: !missing && !targetLocation,
		targetLocation,
		targetPage,
		anchorText: (verifyPassage || missing ? passage : text(targetLocation?.quote)) || null,
		pageSearchTexts: missing && !targetPage && passage ? [passage] : []
	};
}

type LegacyPassage = { id: number; content?: string };
type CitationView = {
	sources: CitationSource[];
	formatLegacyCitations?: (segment: string) => string;
};

// Some saved answers number entire collections. Remap only their displayed references,
// keeping the original text, tool parameters and chat history untouched.
function legacyFormatter(groups: LegacyPassage[][]) {
	const passages = groups.flat().filter((passage) => passage.content);
	return (segment: string) => {
		let afterPrevious = 0;
		return segment.replace(
			/(?:\[(?:\d+(?:#[^,\]\s]+)?(?:,\s*\d+(?:#[^,\]\s]+)?)*)\])+/g,
			(raw, index: number) => {
				const start = Math.max(afterPrevious, segment.lastIndexOf('\n', index) + 1, index - 600);
				const context = segment.slice(start, index).trim();
				afterPrevious = index + raw.length;
				return raw.replace(/(\[|,\s*)(\d+)/g, (_, prefix, number) => {
					const group = groups[Number(number) - 1];
					const match =
						context &&
						(group ?? passages).find(
							(passage) => passage.content && documentContainsAnchorText(passage.content, context)
						);
					return prefix + ((match && match.id) || group?.[0].id || number);
				});
			}
		);
	};
}

export function prepareCitationSources(sources: CitationSource[] = []): CitationView {
	if (!Array.isArray(sources)) return { sources: [] };
	const needsAdapter = sources.some(
		(source) =>
			Array.isArray(source.metadata) &&
			source.metadata.some(
				(metadata) =>
					legacyFile(metadata) ||
					(text(metadata?.citation_key) &&
						(metadata.source !== metadata.citation_key || metadata.name !== fileName(metadata)))
			)
	);
	if (!needsAdapter) return { sources };

	const groups = new Map<string, LegacyPassage[]>();
	const numbers = new Map<string, number>();
	let legacy = false;
	const normalized = sources.map((source, batch) => {
		const metadata = Array.isArray(source.metadata) ? source.metadata.slice() : [];
		source.document?.forEach((document, index) => {
			const item = metadata[index];
			const key = text(item?.citation_key);
			const old = legacyFile(item);
			const original = old
				? getCitationSourceKey(item, source)
				: key || text(item?.source) || text(source.source?.id) || 'N/A';
			const id = old ? `legacy:${batch}:${index}` : original;
			if (old) legacy = true;
			if (old || key) {
				metadata[index] = { ...item, source: id, name: fileName(item) || 'Source document' };
			}
			if (!numbers.has(id)) numbers.set(id, numbers.size + 1);
			const group = groups.get(original) ?? [];
			group.push({
				id: numbers.get(id)!,
				content: old && typeof document === 'string' ? document : undefined
			});
			groups.set(original, group);
		});
		return { ...source, metadata };
	});
	return {
		sources: normalized,
		formatLegacyCitations: legacy ? legacyFormatter([...groups.values()]) : undefined
	};
}
