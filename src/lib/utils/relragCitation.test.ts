import { afterEach, expect, it, vi } from 'vitest';
import { openCitationVersion, resolveCitationLink } from './relragCitation';

const location = { type: 'text_block', version: 1, block: 3 };
const path = '/v1/knowledge-bases/k/files/f/versions/v';
const citation = {
	knowledge_id: 'k', file_id: 'f', version_id: 'v', element_id: 'e',
	location, href: path + '/elements/e'
};
const metadata = { knowledge_id: 'k', file_id: 'f', location, citation };
const open = (input = metadata) =>
	openCitationVersion('/prefix/api/v1', input, () => 'session', new AbortController().signal);

afterEach(() => { vi.unstubAllGlobals(); });

it('opens a document bibliography link using only its validated versioned element path', async () => {
	const params = { kb: 'k', file: 'f', version: 'v', element: 'e' };
	const service = vi.fn().mockResolvedValueOnce(Response.json({ citation }));
	vi.stubGlobal('fetch', service);
	const resolve = (input = params) =>
		resolveCitationLink('/api/v1', input, () => 'session', new AbortController().signal);
	await expect(resolve({ ...params, file: '..' })).rejects.toThrow();
	await expect(resolve({ ...params, element: 'x/y' })).rejects.toThrow();
	expect(service).not.toHaveBeenCalled();
	expect(await resolve()).toEqual(metadata);
	expect(service.mock.calls[0][0]).toBe('/api/v1/knowledge/relrag' + citation.href);
});

it('resolves an element, loads only its original and checks access again before display', async () => {
	const service = vi.fn()
		.mockResolvedValueOnce(Response.json({ citation, bibliography: { title: 'notes.txt' }, text: 'term' }))
		.mockResolvedValueOnce(new Response('document'))
		.mockResolvedValueOnce(Response.json({ citation }))
		.mockResolvedValueOnce(new Response(null, { status: 403 }));
	vi.stubGlobal('fetch', service);
	const result = await open();
	expect(result.file.filename).toBe('notes.txt');
	expect(await result.snapshot.blob.text()).toBe('document');
	expect(result.target).toEqual(location);
	expect(service.mock.calls.map(([url]) => url)).toEqual(
		[citation.href, path + '/original', citation.href].map((url) => '/prefix/api/v1/knowledge/relrag' + url)
	);
	expect(service.mock.calls[0][1]).toMatchObject({
		headers: { Authorization: 'Bearer session' }, cache: 'no-store', redirect: 'error'
	});
	expect(await result.probe(new AbortController().signal)).toBe(false);
});

it('rejects untrusted hrefs, conflicting versions, or altered coordinates without fallback', async () => {
	const service = vi.fn().mockResolvedValueOnce(Response.json({ citation: { ...citation, version_id: 'v2' } }));
	vi.stubGlobal('fetch', service);
	for (const href of ['https://other.test', path + '/elements/other', '../files/f']) {
		await expect(open({ ...metadata, citation: { ...citation, href } })).rejects.toThrow();
	}
	await expect(open({ ...metadata, file_id: 'wrong' })).rejects.toThrow();
	await expect(open({ ...metadata, location: { ...location, block: 4 } })).rejects.toThrow();
	expect(service).not.toHaveBeenCalled();
	await expect(open()).rejects.toThrow();
	expect(service).toHaveBeenCalledTimes(1);
});
