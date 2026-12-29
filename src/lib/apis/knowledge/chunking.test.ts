import { afterEach, expect, it, vi } from 'vitest';
import { requestRelragChunking } from './storage';

vi.mock('$lib/constants', () => ({ WEBUI_API_BASE_URL: '/api/v1' }));
vi.mock('$lib/utils', () => ({ splitStream: vi.fn() }));

afterEach(() => {
	vi.unstubAllGlobals();
});

const scope = { knowledge_id: 'trials', connection_id: 'managed' };
const config = {
	knowledge_id: 'trials',
	collection_id: 'shared',
	formats: { md: ['headings'], pdf: ['pages'] },
	profiles: {},
	group_modes: ['pages'],
	encoding: 'cl100k_base'
};

it('reads, changes and resets just the selected knowledge and format', async () => {
	const calls: object[] = [];
	const md = { mode: 'headings', heading_depth: 2, max_tokens: 1000 };
	const pdf = { mode: 'pages', group_size: 2, max_tokens: 900 };
	vi.stubGlobal('fetch', async (url: string, options: RequestInit) => {
		expect(url).toBe('/api/v1/knowledge/config/storage/chunking');
		expect(options.method).toBe('POST');
		calls.push(JSON.parse(String(options.body)));
		return Response.json({ ...config, profiles: calls.length === 2 ? { md, pdf } : { pdf } });
	});
	await requestRelragChunking('session', scope);
	const change = { file_type: 'md', profile: md };
	expect((await requestRelragChunking('session', scope, change)).profiles.md).toEqual(md);
	const reset = { file_type: 'md', profile: { mode: 'collection' } };
	expect((await requestRelragChunking('session', scope, reset)).profiles).toEqual({ pdf });
	expect(calls).toEqual([scope, { ...scope, ...change }, { ...scope, ...reset }]);
});

it('rejects a different knowledge base or an unconfirmed ceiling', async () => {
	const change = { file_type: 'pdf', profile: { mode: 'pages', max_tokens: 800, group_size: 1 } };
	vi.stubGlobal('fetch', async () => Response.json({ ...config, knowledge_id: 'other' }));
	await expect(requestRelragChunking('session', scope)).rejects.toThrow(/Invalid/);
	vi.stubGlobal('fetch', async () => Response.json(config));
	await expect(requestRelragChunking('session', scope, change)).rejects.toThrow(/confirm/);
});
