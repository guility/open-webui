<script lang="ts">
	import { page } from '$app/stores';
	import { WEBUI_API_BASE_URL } from '$lib/constants';
	import { onMount } from 'svelte';
	import { showSidebar, socket } from '$lib/stores';
	import { watchCitation } from '$lib/utils/citationAccess';
	import { getAccessToken } from '$lib/stores/session';
	import { getSourcePage } from '$lib/utils/sourceLocation';
	import FileViewer from '$lib/components/workspace/Knowledge/KnowledgeBase/FileViewer.svelte';
	import Spinner from '$lib/components/common/Spinner.svelte';

	let revision = 0;
	const open = async ({ id, version, locator }: Record<string, string>, signal: AbortSignal) => {
		const path = [id, 'cite', version, locator].map(encodeURIComponent).join('/');
		const token = getAccessToken();
		const response = await fetch(`${WEBUI_API_BASE_URL}/files/${path}?viewer=true`, {
			signal,
			cache: 'no-store',
			headers: token ? { Authorization: `Bearer ${token}` } : {}
		});
		if (!response.ok) {
			if (response.status === 409) throw new Error('Версия источника изменилась. Обновите ссылку в документе.');
			if ([401, 403, 404].includes(response.status)) throw new Error('Источник не найден или нет доступа.');
			throw new Error('Источник временно недоступен.');
		}
		const { name, caption, original, indexed, target } = await response.json();
		const bytes = Uint8Array.from(atob(original), (char) => char.charCodeAt(0));
		return {
			file: { id, filename: name, has_original: true, meta: { relrag_managed: true } },
			caption,
			target,
			snapshot: { blob: new Blob([bytes]), indexed }
		};
	};
	let request: ReturnType<typeof open> | null = null;
	let watch: ReturnType<typeof watchCitation> | undefined;
	let pending: AbortController | undefined;
	let mounted = false;
	let concealed = false;
	const retire = () => {
		pending?.abort();
		watch?.stop();
		request = null;
		concealed = false;
	};
	const start = (params: Record<string, string>) => {
		retire();
		pending = new AbortController();
		request = open(params, pending.signal);
		const url = `${WEBUI_API_BASE_URL}/files/${encodeURIComponent(params.id)}/citation-access`;
		watch = watchCitation(async (signal) => {
			const token = getAccessToken();
			const response = await fetch(url, {
				method: 'HEAD', cache: 'no-store', redirect: 'error', signal,
				headers: token ? { Authorization: `Bearer ${token}` } : {}
			});
			return response.status === 204;
		}, retire);
	};
	$: if (mounted) start($page.params);

	onMount(() => {
		mounted = true;
		const check = () => { void watch?.check(); };
		const foreground = async () => {
			const current = watch;
			if (current && await current.check() && watch === current) concealed = false;
		};
		const visibility = () => {
			if (document.hidden) concealed = true;
			else void foreground();
		};
		const restore = (event: PageTransitionEvent) => {
			if (event.persisted) start($page.params);
		};
		let disconnect = () => {};
		const unsubscribe = socket.subscribe((client) => {
			disconnect();
			if (!client) return;
			const join = () => {
				client.emit('citation:watch');
				check();
			};
			client.on('connect', join);
			client.on('citation:recheck', check);
			if (client.connected) join();
			disconnect = () => {
				client.off('connect', join);
				client.off('citation:recheck', check);
				if (client.connected) client.emit('citation:leave');
			};
		});
		document.addEventListener('visibilitychange', visibility);
		window.addEventListener('focus', check);
		window.addEventListener('pagehide', retire);
		window.addEventListener('pageshow', restore);
		return () => {
			unsubscribe();
			disconnect();
			document.removeEventListener('visibilitychange', visibility);
			window.removeEventListener('focus', check);
			window.removeEventListener('pagehide', retire);
			window.removeEventListener('pageshow', restore);
			retire();
		};
	});
</script>

<svelte:head>
	<title>Источник RelRAG · Open WebUI</title>
	<meta name="referrer" content="no-referrer" />
</svelte:head>

<main class:invisible={concealed} class="flex h-full w-full min-w-0 flex-col bg-base-0 dark:bg-base-900 {$showSidebar ? 'md:max-w-[calc(100%-var(--sidebar-width))]' : ''}">
	{#if !request}
		<p role="alert" class="m-auto p-4">Источник не найден или нет доступа.</p>
	{:else}
	{#await request}
		<div class="m-auto"><Spinner className="size-5" /></div>
	{:then source}
		<header class="flex flex-wrap items-center justify-between gap-2 border-b border-base-100 px-4 py-3 text-sm dark:border-base-800">
			<span>{source.caption}</span>
			{#if source.target}
				<button class="rounded-lg bg-amber-100 px-3 py-1 text-amber-950" on:click={() => revision++}>
					К цитате
				</button>
			{/if}
		</header>
		{#key revision}
			<FileViewer
				file={source.file}
				snapshot={source.snapshot}
				verifySnapshot={watch?.check}
				targetLocation={source.target}
				targetPage={getSourcePage(source.target)}
				writeAccess={false}
			/>
		{/key}
	{:catch error}
		<p role="alert" class="m-auto p-4">{error.message}</p>
	{/await}
	{/if}
</main>
