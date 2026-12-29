import { afterEach, expect, it, vi } from 'vitest';
import { getKnowledgeFileDependencyCount } from './index';

vi.mock('$lib/constants', () => ({ WEBUI_API_BASE_URL: '/open-webui/api/v1' }));

afterEach(() => {
	vi.unstubAllGlobals();
});

it.each([0, 3])('checks the selected file before deletion (%i links)', async (count) => {
	const fetch = vi.fn(async () => Response.json({ count }));
	vi.stubGlobal('fetch', fetch);
	await expect(getKnowledgeFileDependencyCount('demo', 'kb/#', 'file?')).resolves.toBe(count);
	expect(fetch).toHaveBeenCalledWith(
		'/open-webui/api/v1/knowledge/kb%2F%23/file/file%3F/dependencies',
		expect.objectContaining({
			cache: 'no-store',
			headers: expect.objectContaining({ Authorization: 'Bearer demo' })
		})
	);
});

it.each([403, 503, 200])(
	'does not mistake a failed dependency check for zero links (%i)',
	async (status) => {
		vi.stubGlobal('fetch', async () => Response.json({ detail: 'private' }, { status }));
		await expect(getKnowledgeFileDependencyCount('', 'kb', 'f')).rejects.toThrow(
			status === 200 ? 'Invalid dependency count' : `HTTP ${status}`
		);
	}
);
