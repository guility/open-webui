<script lang="ts">
	import { getContext } from 'svelte';
	import type { Writable } from 'svelte/store';
	import type { i18n as I18n } from 'i18next';
	import { validEfSearch, type RelragSearchConfig } from '$lib/apis/knowledge/storage';
	import SettingsSelect from '$lib/components/common/SettingsSelect.svelte';
	import Switch from '$lib/components/common/Switch.svelte';
	import Tooltip from '$lib/components/common/Tooltip.svelte';
	import QuestionMarkCircle from '$lib/components/icons/QuestionMarkCircle.svelte';
	import AdminSettingRow from './AdminSettingRow.svelte';

	export let idPrefix: string;
	export let search: RelragSearchConfig;
	export let disabled = false;

	const i18n = getContext<Writable<I18n>>('i18n');
	// Preserve this shared control on Open WebUI upgrades so both forms use connection-level settings.
	// SberQUAD, RelRAG 2b87e49, 256 queries, 1k passages, Russian FTS, GIN pending lists flushed.
	// These are measured reference values, independent of the connected server.
	const benchmark = {
		hybrid: {
			ru: { first: 250, top10: 254, mrr: 0.980664, p50: 21.48, p95: 30.61 },
			raw: { first: 248, top10: 252, mrr: 0.974414, p50: 20.5, p95: 34.4 }
		},
		vector: {
			ru: { first: 236, top10: 251, mrr: 0.940983, p50: 13.8, p95: 15.47 },
			raw: { first: 225, top10: 247, mrr: 0.909961, p50: 13.9, p95: 15.73 }
		},
		fts: { first: 136, top10: 138, mrr: 0.533984, p50: 6.85, p95: 10.62 },
		trigram: { first: 191, top10: 193, mrr: 0.749023, p50: 12.33, p95: 21.71 }
	};
	const cosineFirst = { ru: 236, raw: 225 };
	let profile: keyof typeof cosineFirst;

	$: mode = search.retrieval_mode;
	$: profile = search.use_query_instruction ? 'ru' : 'raw';
	$: rows = mode === 'hybrid' || mode === 'vector' ? benchmark[mode] : null;
	$: result = mode === 'hybrid' || mode === 'vector' ? benchmark[mode][profile] : benchmark[mode];
	$: method = { hybrid: 'RelRAG RRF', vector: 'RelRAG HNSW', fts: 'FTS', trigram: 'pg_trgm' }[mode];
	$: modeHelp =
		$i18n.t('settings.admin.documents.relrag.benchmark', {
			method,
			first: result.first,
			percent: ((100 * result.first) / 256).toLocaleString($i18n.language, {
				maximumFractionDigits: 2
			}),
			top10: result.top10,
			mrr: result.mrr.toLocaleString($i18n.language, { maximumFractionDigits: 4 }),
			p50: result.p50.toLocaleString($i18n.language),
			p95: result.p95.toLocaleString($i18n.language)
		}) +
		(rows ? ' ' + $i18n.t('settings.admin.documents.relrag.cosine', { cosine: cosineFirst[profile] }) : '');
	$: instructionHelp = rows
		? $i18n.t('settings.admin.documents.relrag.compare', {
				withInstruction: rows.ru.first,
				withoutInstruction: rows.raw.first
			})
		: $i18n.t('settings.admin.documents.relrag.lexical');
</script>

{#snippet help(id: string, content: string)}
	<Tooltip {content} allowHTML={false} tippyOptions={{ trigger: 'mouseenter focusin' }}>
		<button
			type="button"
			id={idPrefix + '-' + id + '-help'}
			class="focus-ring rounded-full p-1 hover:text-gray-900 dark:hover:text-gray-100"
			aria-label={content}
		>
			<QuestionMarkCircle />
		</button>
	</Tooltip>
{/snippet}

<AdminSettingRow description={$i18n.t('settings.admin.documents.relrag.scope')}>
	<div slot="label" class="flex items-center gap-1">
		<label for={idPrefix + '-mode'}>{$i18n.t('settings.admin.documents.relrag.mode')}</label>
		{@render help('mode', modeHelp)}
	</div>
	<SettingsSelect id={idPrefix + '-mode'} {disabled} bind:value={search.retrieval_mode} on:change>
		<option value="hybrid">{$i18n.t('settings.admin.documents.relrag.hybrid')}</option>
		<option value="vector">{$i18n.t('settings.admin.documents.relrag.vector')}</option>
		<option value="fts">{$i18n.t('settings.admin.documents.relrag.fts')}</option>
		<option value="trigram">{$i18n.t('settings.admin.documents.relrag.trigram')}</option>
	</SettingsSelect>
</AdminSettingRow>
<AdminSettingRow>
	<div slot="label" class="flex items-center gap-1">
		<label for={idPrefix + '-instruction'}
			>{$i18n.t('settings.admin.documents.relrag.instruction')}</label
		>
		{@render help('instruction', instructionHelp)}
	</div>
	<Switch
		id={idPrefix + '-instruction'}
		disabled={disabled || !rows}
		bind:state={search.use_query_instruction}
		on:change
	/>
</AdminSettingRow>
<AdminSettingRow>
	<div slot="label" class="flex items-center gap-1">
		<label for={idPrefix + '-ef-search'}>HNSW · ef_search</label>
		{@render help('ef-search', $i18n.t('settings.admin.documents.relrag.efHelp'))}
	</div>
	<input
		id={idPrefix + '-ef-search'}
		class="h-7 w-32 rounded-lg border border-gray-200 bg-transparent px-2 text-xs focus:border-blue-400 dark:border-gray-700"
		type="number"
		min="40"
		max="1000"
		step="1"
		placeholder={$i18n.t('settings.admin.documents.relrag.efAuto')}
		aria-invalid={!validEfSearch(search.ef_search)}
		disabled={disabled || !rows}
		bind:value={search.ef_search}
		on:input
	/>
</AdminSettingRow>
{#if !validEfSearch(search.ef_search)}
	<p class="text-xs text-red-600 dark:text-red-400" role="alert">
		{$i18n.t('settings.admin.documents.relrag.efInvalid')}
	</p>
{/if}
