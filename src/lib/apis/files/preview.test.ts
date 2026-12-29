import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { user } from '$lib/stores';
import { getFileBlobById } from './index';

vi.mock('$lib/constants', () => ({ WEBUI_API_BASE_URL: '/api/v1' }));
vi.mock('$lib/utils', () => ({ splitStream: vi.fn() }));
vi.mock('$lib/stores', async () => ({ user: (await import('svelte/store')).writable() }));

const request = vi.fn();
const login = (id: string) =>
	user.set({
		id,
		name: id,
		role: 'user',
		email: '',
		profile_image_url: '',
		permissions: {}
	});
const open = (id = 'a') => getFileBlobById('token', id, { preview: 'original' });
const full = (text = 'first') => new Response(text, { headers: { ETag: '"' + text + '"' } });
const match = () => new Response(null, { status: 304 });
const validator = (n: number) => new Headers(request.mock.calls[n][1].headers).get('If-None-Match');

describe('document preview in one tab', () => {
	beforeEach(() => {
		vi.stubGlobal('fetch', request.mockReset());
		login('alice');
	});
	afterEach(() => {
		user.set(undefined);
		vi.unstubAllGlobals();
	});

	it('reuses the same bytes across citations but creates independent reader buffers', async () => {
		request
			.mockResolvedValueOnce(full())
			.mockResolvedValueOnce(match())
			.mockResolvedValueOnce(full('updated'));
		const first = await open();
		const buffer = await first.arrayBuffer();
		structuredClone(buffer, { transfer: [buffer] }); // PDF worker takes ownership.
		const second = await open();
		expect(second).toBe(first);
		expect(new TextDecoder().decode(await second.arrayBuffer())).toBe('first');
		expect(request.mock.calls[0][0]).toBe('/api/v1/files/a/content?preview=true');
		expect(validator(1)).toBe('"first"');
		expect(request.mock.calls[1][1].cache).toBe('no-store');
		expect(await (await open()).text()).toBe('updated');
	});

	it('keeps files, converted copies, downloads, reloads and accounts separate', async () => {
		request.mockImplementation(async () => full());
		await open();
		await open('b');
		await getFileBlobById('token', 'a', { preview: 'converted' });
		expect(request.mock.calls[2][0]).toBe('/api/v1/files/a/relrag/preview');
		await getFileBlobById('token', 'a', { attachment: true });
		await getFileBlobById('token', 'a', { preview: 'original', reload: true });
		login('bob');
		await open();
		expect(request.mock.calls.map((_, i) => validator(i))).toEqual(Array(6).fill(null));
	});

	it.each([401, 403, 404, 409, 503])('does not serve stale data on HTTP %i', async (status) => {
		request
			.mockResolvedValueOnce(full())
			.mockResolvedValueOnce(new Response(null, { status }))
			.mockResolvedValueOnce(full());
		await open();
		await expect(open()).rejects.toMatchObject({ status });
		await open();
		expect(validator(2)).toBeNull();
	});

	it('does not use stale data on network failure or store unversioned responses', async () => {
		request
			.mockResolvedValueOnce(full())
			.mockRejectedValueOnce(new Error('offline'))
			.mockResolvedValueOnce(new Response('untagged'))
			.mockResolvedValueOnce(full());
		await open();
		await expect(open()).rejects.toThrow('offline');
		await open();
		await open();
		expect(validator(3)).toBeNull();
	});

	it('evicts the least recently used of eight files', async () => {
		request.mockImplementation(async () => full());
		for (let i = 0; i < 8; i++) await open(String(i));
		request.mockResolvedValueOnce(match());
		await open('0');
		await open('8');
		await open('1');
		expect(validator(8)).toBe('"first"');
		expect(validator(10)).toBeNull();
	});

	it('drops late results on logout or cancellation, even after a match', async () => {
		const controller = new AbortController();
		request
			.mockResolvedValueOnce(full())
			.mockResolvedValueOnce(match())
			.mockResolvedValueOnce(full());
		await open();
		const cancelled = getFileBlobById('token', 'a', {
			preview: 'original',
			signal: controller.signal
		});
		controller.abort();
		await expect(cancelled).rejects.toMatchObject({ name: 'AbortError' });
		const pending = open();
		user.set(undefined);
		await expect(pending).rejects.toMatchObject({ name: 'AbortError' });
	});

	it('limits the combined size and never stores an oversized file', async () => {
		const large = (mb: number) => {
			const response = full();
			const blob = new Blob(['fixture']);
			Object.defineProperty(blob, 'size', { value: mb * 1024 * 1024 });
			vi.spyOn(response, 'blob').mockResolvedValue(blob);
			return response;
		};
		request
			.mockResolvedValueOnce(large(40))
			.mockResolvedValueOnce(large(30))
			.mockResolvedValueOnce(large(65))
			.mockResolvedValueOnce(full())
			.mockResolvedValueOnce(full());
		await open('first');
		await open('second');
		await open('oversized');
		await open('first');
		await open('oversized');
		expect(validator(3)).toBeNull();
		expect(validator(4)).toBeNull();
	});
});
