import { afterEach, expect, it, vi } from 'vitest';
import { requestReindexJob } from './reindex';
import type { KnowledgeStorageConfig } from './storage';

vi.mock('$lib/constants', () => ({ WEBUI_API_BASE_URL: '/api/v1' }));

afterEach(() => {
	vi.unstubAllGlobals();
});

it('sends the knowledge-only flag only on explicit RelRAG starts', async () => {
	const choice: KnowledgeStorageConfig = {
		provider: 'relrag',
		private_provider: 'openwebui',
		available: true,
		private_available: true,
		connection_id: 'local',
		collection_id: 'managed',
		connections: [],
		benchmark_knowledge: []
	};
	const calls: URL[] = [];
	vi.stubGlobal('fetch', async (url: string) => {
		calls.push(new URL(url, 'http://localhost'));
		return Response.json(null);
	});
	await requestReindexJob('', choice);
	await requestReindexJob('', choice, 'incremental', true);
	await requestReindexJob('', undefined, 'incremental', true);
	expect(calls.map((url) => url.searchParams.get('knowledge_only'))).toEqual([null, 'true', null]);
	expect(calls[1].searchParams.get('mode')).toBe('incremental');
	expect(calls[1].searchParams.get('expected_connection_id')).toBe('local');
	expect(calls[2].pathname).toBe('/api/v1/knowledge/reindex/jobs/current');
});
