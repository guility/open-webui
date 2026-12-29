import { afterEach, describe, expect, it, vi } from 'vitest';
import { watchCitation, watchFileAccess } from './citationAccess';

afterEach(() => { vi.useRealTimers(); vi.unstubAllGlobals(); });

it('revalidates the current file and identity even after indexing finished', async () => {
	vi.useFakeTimers();
	const head = vi.fn().mockResolvedValueOnce({ status: 204 }).mockResolvedValueOnce({ status: 404 });
	vi.stubGlobal('fetch', head);
	const revoke = vi.fn();
	const watch = watchFileAccess('/api', 'a/b', () => 'test', revoke);
	expect(await watch.check()).toBe(true);
	expect(head).toHaveBeenCalledWith('/api/files/a%2Fb/citation-access',
		expect.objectContaining({ method: 'HEAD', cache: 'no-store', redirect: 'error' }));
	await vi.advanceTimersByTimeAsync(5000);
	expect(revoke).toHaveBeenCalledOnce();
	expect(await watch.check()).toBe(false);
});

describe('access in an open citation tab', () => {
	it('keeps another readable membership and revokes the snapshot on the last removal', async () => {
		vi.useFakeTimers();
		const revoke = vi.fn();
		const head = vi.fn().mockResolvedValueOnce(true).mockResolvedValueOnce(false);
		const watch = watchCitation(head, revoke);
		expect(await watch.check()).toBe(true);
		expect(revoke).not.toHaveBeenCalled();
		expect(await watch.check()).toBe(false);
		expect(revoke).toHaveBeenCalledOnce();
		expect(await watch.check()).toBe(false);
		expect(head).toHaveBeenCalledTimes(2);
		expect(vi.getTimerCount()).toBe(0);
	});

	it('fails closed if a push event was missed or access cannot be verified', async () => {
		vi.useFakeTimers();
		const revoke = vi.fn();
		watchCitation(() => Promise.reject(new Error('offline')), revoke);
		await vi.advanceTimersByTimeAsync(5500);
		expect(revoke).toHaveBeenCalledOnce();
	});

	it('does not allow a late success to re-enable download or revoke the next page', async () => {
		vi.useFakeTimers();
		const revoke = vi.fn();
		let finish: (ok: boolean) => void;
		const delayed = new Promise<boolean>((resolve) => (finish = resolve));
		const watch = watchCitation(() => delayed, revoke);
		const result = watch.check();
		watch.stop();
		finish!(true);
		expect(await result).toBe(false);
		expect(revoke).not.toHaveBeenCalled();
		expect(vi.getTimerCount()).toBe(0);
	});
});
