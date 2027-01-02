<script lang="ts">
	import { onMount } from 'svelte';
	import { WEBUI_API_BASE_URL } from '$lib/constants';
	import { getAccessToken } from '$lib/stores/session';
	import { openCitationVersion } from '$lib/utils/relragCitation';
	import { watchCitation } from '$lib/utils/citationAccess';
	import FileViewer from '$lib/components/workspace/Knowledge/KnowledgeBase/FileViewer.svelte';
	import Spinner from '$lib/components/common/Spinner.svelte';

	export let metadata: Parameters<typeof openCitationVersion>[1];
	let source: Awaited<ReturnType<typeof openCitationVersion>> | null = null;
	let watch: ReturnType<typeof watchCitation> | undefined;
	let retired = false;
	let hidden = false;

	onMount(() => {
		const controller = new AbortController();
		const retire = () => {
			controller.abort();
			watch?.stop();
			source = null;
			retired = true;
		};
		const refresh = async () => {
			if (document.hidden) hidden = true;
			else if (watch && await watch.check()) hidden = false;
		};
		openCitationVersion(WEBUI_API_BASE_URL, metadata, getAccessToken, controller.signal)
			.then((value) => {
				if (controller.signal.aborted) return;
				source = value;
				watch = watchCitation(value.probe, retire);
				hidden = document.hidden;
			}).catch(retire);
		document.addEventListener('visibilitychange', refresh);
		window.addEventListener('focus', refresh);
		window.addEventListener('pagehide', retire);
		return () => {
			document.removeEventListener('visibilitychange', refresh);
			window.removeEventListener('focus', refresh);
			window.removeEventListener('pagehide', retire);
			retire();
		};
	});
</script>

{#if retired}
	<p role="alert" class="m-auto p-4">Источник недоступен или версия цитаты изменилась.</p>
{:else if source}
	<div class:invisible={hidden} class="flex min-h-0 flex-1 flex-col">
		<FileViewer
			file={source.file}
			snapshot={source.snapshot}
			verifySnapshot={watch?.check}
			targetLocation={source.target}
			targetPage={source.page}
			anchorText={source.snapshot.indexed}
			writeAccess={false}
		/>
	</div>
{:else}
	<div class="m-auto"><Spinner className="size-4" /></div>
{/if}
