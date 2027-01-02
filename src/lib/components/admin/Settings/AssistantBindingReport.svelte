<script lang="ts">
	import { getContext } from 'svelte';
	import type { AssistantBindings } from '$lib/apis/knowledge/reindex';

	export let report: AssistantBindings;
	const i18n = getContext<any>('i18n');
</script>

<p
	class="font-medium"
	class:text-amber-800={report.unresolved > 0}
	class:dark:text-amber-300={report.unresolved > 0}
>
	{$i18n.t('settings.admin.documents.assistantBindings.summary', {
		checked: report.checked,
		repaired: report.repaired,
		unresolved: report.unresolved
	})}
</p>
{#if report.items.length}
	<details open={report.unresolved > 0}>
		<summary class="cursor-pointer"
			>{$i18n.t('settings.admin.documents.assistantBindings.details')}</summary
		>
		{#if report.unresolved}
			<p class="mt-1">{$i18n.t('settings.admin.documents.assistantBindings.help')}</p>
		{/if}
		<ul class="mt-1 max-h-60 divide-y divide-gray-200 overflow-auto dark:divide-gray-700">
			{#each report.items as item}
				<li class="space-y-0.5 py-2">
					<a
						class="font-medium underline"
						href={`/workspace/models/edit?id=${encodeURIComponent(item.model_id)}`}
						target="_blank"
						rel="noopener noreferrer">{item.model_name || item.model_id}</a
					>
					<p>{$i18n.t(`settings.admin.documents.assistantBindings.${item.reason}`)}</p>
					{#if item.knowledge_id && item.file_id}
						<a
							class="block underline"
							href={`/workspace/knowledge/${encodeURIComponent(item.knowledge_id)}`}
							target="_blank"
							rel="noopener noreferrer"
						>
							{$i18n.t('Knowledge Base')} · {item.knowledge_id}
						</a>
					{:else if item.knowledge_id}
						<p>{$i18n.t('Knowledge Base')} · {item.knowledge_id}</p>
					{/if}
					{#if item.file_id}
						<p>{$i18n.t('File')} · {item.file_id}</p>
					{/if}
					{#if item.candidate_ids.length}
						<p>
							{$i18n.t(
								item.reason === 'repaired'
									? 'settings.admin.documents.assistantBindings.replacement'
									: 'settings.admin.documents.assistantBindings.candidates'
							)} · {item.candidate_ids.join(', ')}
						</p>
					{/if}
				</li>
			{/each}
		</ul>
	</details>
{/if}
