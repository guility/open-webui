import { getSourcePage, parseSourceLocation } from './sourceLocation';
import type { CitationSource } from './citationSource';

type Metadata = NonNullable<CitationSource['metadata']>[number];
const identifier = (value: unknown) =>
	typeof value === 'string' && /^[a-zA-Z0-9_~-][a-zA-Z0-9._~-]{0,254}$/.test(value);

function sameLocation(left: unknown, right: unknown) {
	const a = parseSourceLocation(left);
	const b = parseSourceLocation(right);
	return !!a && !!b && Object.keys(a).length === Object.keys(b).length &&
		Object.keys(a).every((key) => JSON.stringify(a[key]) === JSON.stringify(b[key]));
}

/** Bibliographies carry IDs only. Coordinates and content come from a fresh ACL-checked read. */
export async function resolveCitationLink(
	base: string, params: Record<string, string>, token: () => string | null | undefined,
	signal: AbortSignal
): Promise<Metadata> {
	const { kb, file, version, element } = params;
	const fail = () => new Error('Источник недоступен или версия цитаты изменилась.');
	if (![kb, file, version, element].every(identifier)) throw fail();
	const href = `/v1/knowledge-bases/${kb}/files/${file}/versions/${version}/elements/${element}`;
	const access = token();
	const response = await fetch(`${base}/knowledge/relrag${href}`, {
		headers: access ? { Authorization: `Bearer ${access}` } : {},
		signal, cache: 'no-store', redirect: 'error'
	});
	if (response.status !== 200) throw fail();
	const { citation } = await response.json();
	if (
		citation?.href !== href || citation.knowledge_id !== kb || citation.file_id !== file ||
		citation.version_id !== version || citation.element_id !== element ||
		!parseSourceLocation(citation.location)
	) throw fail();
	return { knowledge_id: kb, file_id: file, location: citation.location, citation };
}

/** Resolve an immutable reference from saved chat metadata through our own backend only. */
export async function openCitationVersion(
	base: string, metadata: Metadata, token: () => string | null | undefined, signal: AbortSignal
) {
	const fail = () => new Error('Источник недоступен или версия цитаты изменилась.');
	const entry = metadata.citation as Record<string, unknown>;
	const kb = metadata.knowledge_id;
	const file = metadata.file_id;
	const version = entry?.version_id;
	const element = entry?.element_id;
	if (![kb, file, version, element].every(identifier)) throw fail();
	const path = `/v1/knowledge-bases/${kb}/files/${file}/versions/${version}`;
	const href = `${path}/elements/${element}`;
	const matches = (item: Record<string, unknown>) =>
		item?.knowledge_id === kb && item.file_id === file && item.version_id === version &&
		item.element_id === element && item.href === href && sameLocation(metadata.location, item.location);
	if (!matches(entry)) throw fail();
	const read = (path: string, signal: AbortSignal) => {
		const access = token();
		return fetch(`${base}/knowledge/relrag${path}`, {
			headers: access ? { Authorization: `Bearer ${access}` } : {},
			signal, cache: 'no-store', redirect: 'error'
		});
	};
	const probe = async (signal: AbortSignal) => {
		const response = await read(href, signal);
		return response.status === 200 && matches((await response.json()).citation);
	};
	const response = await read(href, signal);
	if (response.status !== 200) throw fail();
	const data = await response.json();
	if (!matches(data.citation)) throw fail();
	const original = await read(path + '/original', signal);
	if (original.status !== 200) throw fail();
	const blob = await original.blob();
	if (!(await probe(signal)) || signal.aborted) throw fail();
	const target = parseSourceLocation(data.citation.location);
	return {
		file: {
			id: String(file), filename: String(data.bibliography.title), has_original: true,
			meta: { relrag_managed: true }
		},
		snapshot: { blob, indexed: typeof data.text === 'string' ? data.text : '' },
		target, page: getSourcePage(target), probe
	};
}
