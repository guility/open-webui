import { afterEach, describe, expect, it, vi } from 'vitest';
import {
	createExternalKnowledgeSource,
	testExternalKnowledgeRetrieval,
	testExternalKnowledgeSource,
	updateExternalKnowledgeSource
} from './index';

vi.mock('$lib/constants', () => ({ WEBUI_API_BASE_URL: '/api/v1' }));

describe('external knowledge source requests', () => {
	afterEach(() => {
		vi.unstubAllGlobals();
	});

	it.each([
		() => testExternalKnowledgeSource('', {}),
		() => createExternalKnowledgeSource('', {}),
		() => updateExternalKnowledgeSource('', 'id', {}),
		() => testExternalKnowledgeRetrieval('', 'id', {})
	])('keeps the HTTP status and explanation for request %#', async (send) => {
		vi.stubGlobal('fetch', async () => Response.json({ detail: 'Access denied' }, { status: 403 }));
		await expect(send()).rejects.toMatch(/HTTP 403.*Access denied/);
	});

	it('shows validation messages without echoing submitted fields', async () => {
		const detail = [{ msg: 'Field required', input: 'private' }];
		vi.stubGlobal('fetch', async () => Response.json({ detail }, { status: 422 }));
		await expect(testExternalKnowledgeSource('', {})).rejects.toMatch(/^HTTP 422.*Field required$/);
	});

	it('does not expose HTML from a failed gateway', async () => {
		vi.stubGlobal('fetch', async () => new Response('<html>private</html>', { status: 502 }));
		await expect(testExternalKnowledgeSource('', {})).rejects.toBe('HTTP 502');
	});

	it('preserves the result of a scoped probe without exposing documents', async () => {
		const result = { documents: [], can_save: true };
		vi.stubGlobal('fetch', async () => Response.json(result));
		await expect(testExternalKnowledgeSource('', {})).resolves.toEqual(result);
	});
});
