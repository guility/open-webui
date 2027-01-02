<script lang="ts">
	import { getAccessToken } from '$lib/stores/session';
	import { getContext, onDestroy } from 'svelte';
	import type { Writable } from 'svelte/store';
	import type { i18n as I18n } from 'i18next';
	import {
		benchmarkRelragSearch,
		validEfSearch,
		type KnowledgeStorageConfig,
		type RelragBenchmarkMode,
		type RelragBenchmarkUpdate,
		type RelragSearchConfig
	} from '$lib/apis/knowledge/storage';
	import SettingsSelect from '$lib/components/common/SettingsSelect.svelte';
	import Spinner from '$lib/components/common/Spinner.svelte';

	export let connectionId: string;
	export let knowledge: KnowledgeStorageConfig['benchmark_knowledge'];
	export let search: RelragSearchConfig;
	export let topK: number;
	export let disabled = false;

	const i18n = getContext<Writable<I18n>>('i18n');
	let knowledgeId = '';
	let query = '';
	let benchmarkMode: RelragBenchmarkMode = 'fast';
	let active: AbortController | null = null;
	let update: RelragBenchmarkUpdate | null = null;
	let error = '';

	$: running = active !== null;
	$: result = update && update.type !== 'warmup' ? update : null;
	$: choices = knowledge.filter((item) => item.connection_id === connectionId);
	$: if (!choices.some((item) => item.id === knowledgeId)) knowledgeId = choices[0]?.id ?? '';
	$: vectorSearch = search.retrieval_mode === 'hybrid' || search.retrieval_mode === 'vector';
	$: validLimit = Number.isInteger(topK) && topK >= 1 && topK <= 100;
	$: formatter = new Intl.NumberFormat($i18n.language, { maximumFractionDigits: 2 });
	// Keep the benchmark scoped to one authorized KB and the unsaved form on Open WebUI upgrades.
	$: draft = {
		...search,
		benchmark_mode: benchmarkMode,
		ef_search: vectorSearch ? search.ef_search : null,
		top_k: topK,
		connection_id: connectionId,
		knowledge_id: knowledgeId,
		query: query.trim()
	};
	$: if (draft) resetMeasure();
	$: validDraft =
		!disabled &&
		validLimit &&
		validEfSearch(draft.ef_search) &&
		!!draft.knowledge_id &&
		!!draft.query;

	function resetMeasure() {
		active?.abort();
		active = null;
		update = null;
		error = '';
	}
	onDestroy(resetMeasure);

	async function measure() {
		if (!validDraft || active) return;
		resetMeasure();
		const controller = new AbortController();
		active = controller;
		try {
			for await (const event of benchmarkRelragSearch(
				getAccessToken(),
				draft,
				controller.signal
			)) {
				if (controller.signal.aborted) return;
				update = event;
			}
		} catch (err) {
			if (controller.signal.aborted) return;
			update = null;
			error =
				err instanceof Error && err.message.startsWith('HTTP ')
					? err.message
					: $i18n.t('settings.admin.documents.relrag.interrupted');
		} finally {
			if (active === controller) active = null;
		}
	}
</script>

<div class="space-y-1.5 text-xs">
	<div class="flex flex-wrap items-center gap-2">
		<SettingsSelect
			id="knowledge-storage-benchmark-knowledge"
			className="min-w-0 flex-1 basis-40"
			bind:value={knowledgeId}
			ariaLabel={$i18n.t('settings.admin.documents.relrag.measureKnowledge')}
			disabled={disabled || !choices.length}
		>
			{#each choices as item}
				<option value={item.id}>{item.name}</option>
			{:else}
				<option value="">{$i18n.t('settings.admin.documents.relrag.noKnowledge')}</option>
			{/each}
		</SettingsSelect>
		<input
			id="knowledge-storage-benchmark-query"
			class="h-7 min-w-0 flex-1 basis-48 rounded-lg border border-gray-200 bg-transparent px-2 text-xs focus:border-blue-400 dark:border-gray-700"
			aria-label={$i18n.t('settings.admin.documents.relrag.measureQuery')}
			placeholder={$i18n.t('settings.admin.documents.relrag.measureQuery')}
			maxlength="512"
			autocomplete="off"
			disabled={disabled || !choices.length}
			bind:value={query}
			on:keydown={(event) => {
				if (event.key === 'Enter' && !event.isComposing) {
					event.preventDefault();
					measure();
				}
			}}
		/>
		<SettingsSelect
			id="knowledge-storage-benchmark-mode"
			bind:value={benchmarkMode}
			ariaLabel={$i18n.t('settings.admin.documents.relrag.measureMode')}
			{disabled}
		>
			<option value="fast">{$i18n.t('settings.admin.documents.relrag.fast')}</option>
			<option value="full">{$i18n.t('settings.admin.documents.relrag.full')}</option>
		</SettingsSelect>
		<button
			id="knowledge-storage-benchmark-run"
			class="flex h-7 items-center gap-1.5 rounded-lg border border-gray-200 px-2.5 hover:bg-gray-50 disabled:opacity-50 dark:border-gray-700 dark:hover:bg-gray-800"
			type="button"
			disabled={running || !validDraft}
			aria-busy={running}
			on:click={measure}
		>
			{#if running}<Spinner className="size-3" />{/if}
			{$i18n.t('settings.admin.documents.relrag.measure')}
		</button>
	</div>
	{#if !validLimit}
		<p role="alert" class="text-red-600 dark:text-red-400">
			{$i18n.t('settings.admin.documents.relrag.limitInvalid')}
		</p>
	{:else if choices.length}
		<p class="text-[0.6875rem] text-gray-500 dark:text-gray-400">
			{$i18n.t('settings.admin.documents.relrag.measureHelp', { topK })}
			{#if vectorSearch}
				{benchmarkMode === 'fast'
					? $i18n.t('settings.admin.documents.relrag.fastHelp')
					: $i18n.t('settings.admin.documents.relrag.fullHelp')}
			{:else}
				{$i18n.t('settings.admin.documents.relrag.noEmbedding')}
			{/if}
		</p>
	{/if}
	{#if running || update}
		<div id="knowledge-storage-benchmark-progress" class="flex items-center gap-2 tabular-nums">
			<span>
				{#if !update}
					{$i18n.t('settings.admin.documents.relrag.warmup')}
				{:else}
					{update.type === 'complete'
						? $i18n.t('settings.admin.documents.relrag.complete')
						: $i18n.t('settings.admin.documents.relrag.measuring')}
					{update.samples}/{update.total}
				{/if}
			</span>
			<progress
				class="h-1.5 min-w-0 flex-1 accent-blue-600 dark:accent-blue-400"
				aria-label={$i18n.t('settings.admin.documents.relrag.measure')}
				max={update?.total ?? 20}
				value={update?.samples}
			></progress>
			{#if running}
				<button type="button" class="rounded px-1 py-0.5 hover:underline" on:click={resetMeasure}>
					{$i18n.t('Stop')}
				</button>
			{/if}
		</div>
	{/if}
	{#if update?.embedding_once_ms != null}
		<div class="tabular-nums text-gray-600 dark:text-gray-300">
			{$i18n.t('settings.admin.documents.relrag.embeddingOnce', {
				ms: formatter.format(update.embedding_once_ms)
			})}
		</div>
	{/if}
	{#if result}
		<output id="knowledge-storage-benchmark-result" class="block font-medium tabular-nums">
			{#if result.type === 'progress'}{$i18n.t('settings.admin.documents.relrag.interim')} ·
			{/if}
			{#if result.ef_search !== null}ef_search = {result.ef_search} ·
			{/if}
			{$i18n.t('settings.admin.documents.relrag.measureResult', {
				p50: formatter.format(result.p50_ms),
				p95: formatter.format(result.p95_ms)
			})}
		</output>
		<table id="knowledge-storage-benchmark-stages" class="w-full text-right tabular-nums">
			<thead class="text-gray-500 dark:text-gray-400">
				<tr>
					<th scope="col" class="py-1 text-left font-normal"
						>{$i18n.t('settings.admin.documents.relrag.stage')}</th
					>
					<th scope="col" class="px-2 font-normal">p50</th>
					<th scope="col" class="font-normal">p95</th>
				</tr>
			</thead>
			<tbody>
				{#each result.stages as stage}
					<tr data-stage={stage.id} class="border-t border-gray-100 dark:border-gray-800">
						<th scope="row" class="py-1 text-left font-normal">
							{$i18n.t('settings.admin.documents.relrag.stage.' + stage.id, {
								defaultValue: stage.id
							})}
						</th>
						<td class="px-2">{formatter.format(stage.p50_ms)}</td>
						<td>{formatter.format(stage.p95_ms)}</td>
					</tr>
				{/each}
			</tbody>
		</table>
		<p class="text-[0.6875rem] text-gray-500 dark:text-gray-400">
			{$i18n.t('settings.admin.documents.relrag.stageHelp')}
		</p>
	{:else if error}
		<p id="knowledge-storage-benchmark-error" class="text-red-600 dark:text-red-400" role="alert">
			{error}
		</p>
	{/if}
</div>
