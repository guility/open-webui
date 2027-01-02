<script lang="ts">
	import { getAccessToken } from '$lib/stores/session';
	import { getFileById } from '$lib/apis/files';
	import { getCitationPreview, type CitationSource } from '$lib/utils/citationSource';
	import FileViewer from '$lib/components/workspace/Knowledge/KnowledgeBase/FileViewer.svelte';
	import type { KnowledgeFile } from '$lib/components/workspace/Knowledge/KnowledgeBase/types';
	import Spinner from '$lib/components/common/Spinner.svelte';
	import VersionedCitation from './VersionedCitation.svelte';

	let {
		citation = null,
		attachment = null
	}: { citation?: CitationSource | null; attachment?: KnowledgeFile | null } = $props();

	// Keep on upgrade. Use the same read-only viewer as Knowledge so converted
	// originals, cached downloads and one-based RelRAG coordinates stay in sync.
	// A legacy Svelte object key remounts on tab focus and discards zoom/selection.
	// Compare the click payload by reference before creating a new preview promise.
	const source = $derived(citation);
	const preview = $derived(getCitationPreview(source, (id) => getFileById(getAccessToken(), id)));
</script>

<div
	class="flex h-full min-h-0 min-w-0 flex-col overflow-hidden"
	data-testid={preview ? 'citation-preview' : 'attachment-preview'}
	data-citation-key={preview?.key}
>
	{#if source?.metadata?.[0]?.citation !== undefined}
		{#key source}
			<VersionedCitation metadata={source.metadata[0]} />
		{/key}
	{:else if preview}
		{#if preview.invalidLocation}
			<p role="status" class="px-3 py-2 text-sm dark:text-gray-300">
				Координаты цитаты повреждены. Документ открыт без выделения.
			</p>
		{/if}
		{#key source}
			{#await preview.file}
				<div class="m-auto"><Spinner className="size-4" /></div>
			{:then file}
				<FileViewer
					{file}
					writeAccess={false}
					targetPage={preview.targetPage}
					targetLocation={preview.targetLocation}
					anchorText={preview.anchorText}
					pageSearchTexts={preview.pageSearchTexts}
				/>
			{/await}
		{/key}
	{:else if attachment}
		{#key attachment.id}<FileViewer file={attachment} writeAccess={false} />{/key}
	{/if}
</div>
