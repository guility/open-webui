<script lang="ts">
	import { onMount } from 'svelte';
	import { page } from '$app/stores';
	import { WEBUI_API_BASE_URL } from '$lib/constants';
	import { getAccessToken } from '$lib/stores/session';
	import { resolveCitationLink } from '$lib/utils/relragCitation';
	import VersionedCitation from '$lib/components/chat/Messages/Citations/VersionedCitation.svelte';
	import Spinner from '$lib/components/common/Spinner.svelte';

	let pending: AbortController | undefined;
	let source: ReturnType<typeof resolveCitationLink> | undefined;
	let mounted = false;
	function begin(params: Record<string, string>) {
		pending?.abort();
		pending = new AbortController();
		source = resolveCitationLink(WEBUI_API_BASE_URL, params, getAccessToken, pending.signal);
	}
	onMount(() => {
		mounted = true;
		return () => pending?.abort();
	});
	// WEBUI_URL may include a single reverse-proxy path prefix.
	$: if (mounted) begin($page.params);
</script>

<svelte:head><meta name="referrer" content="no-referrer" /></svelte:head>

<main class="flex h-full min-h-0 flex-1 flex-col">
	{#if source}
		{#await source}
			<div class="m-auto"><Spinner className="size-4" /></div>
		{:then metadata}
			{#key metadata}
				<VersionedCitation {metadata} />
			{/key}
		{:catch}
			<p role="alert" class="m-auto p-4">Источник недоступен или версия цитаты изменилась.</p>
		{/await}
	{/if}
</main>
