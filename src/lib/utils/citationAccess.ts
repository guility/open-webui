/** A failed check permanently retires this snapshot, including pending download callbacks. */
export function watchCitation(probe: (signal: AbortSignal) => Promise<boolean>, revoke: () => void) {
	let stopped = false;
	const pending = new Set<AbortController>();
	const stop = () => {
		stopped = true;
		clearInterval(timer);
		for (const controller of pending) controller.abort();
		pending.clear();
	};
	const check = async () => {
		if (stopped) return false;
		const controller = new AbortController();
		pending.add(controller);
		const timeout = setTimeout(() => controller.abort(), 8000);
		try {
			if ((await probe(controller.signal)) && !controller.signal.aborted) return !stopped;
		} catch {
			// A disconnected client cannot assume continued access.
		} finally {
			clearTimeout(timeout);
			pending.delete(controller);
		}
		if (!stopped) {
			stop();
			revoke();
		}
		return false;
	};
	const timer = setInterval(() => {
		if (!pending.size) void check();
	}, 5000);
	return { check, stop };
}
