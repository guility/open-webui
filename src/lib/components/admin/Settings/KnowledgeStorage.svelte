<script lang="ts">
	import { getAccessToken } from '$lib/stores/session';
	import { getContext, onMount } from 'svelte';
	import { toast } from 'svelte-sonner';
	import {
		relragSearchOptions,
		requestKnowledgeStorage,
		validEfSearch,
		type KnowledgeStorageConfig
	} from '$lib/apis/knowledge/storage';
	import SettingsSelect from '$lib/components/common/SettingsSelect.svelte';
	import Spinner from '$lib/components/common/Spinner.svelte';
	import AdminSettingRow from './AdminSettingRow.svelte';
	import AdminSettingSection from './AdminSettingSection.svelte';
	import RelragSearchSettings from './RelragSearchSettings.svelte';
	import RelragChunkSettings from './RelragChunkSettings.svelte';
	import RelragSearchBenchmark from './RelragSearchBenchmark.svelte';

	export let topK: number;

	const i18n: any = getContext('i18n');
	let saved: KnowledgeStorageConfig | null = null;
	let provider: KnowledgeStorageConfig['provider'] = 'openwebui';
	let privateProvider: KnowledgeStorageConfig['private_provider'] = 'openwebui';
	let connectionId = '';
	let error = '';
	let busy = false;

	$: selected = provider === 'relrag' ? connectionId || null : null;
	// Port on Open WebUI upgrades. Only the selected trusted connection owns these search options.
	$: connection = saved?.connections.find((item) => item.id === selected);
	$: savedSearch = relragSearchOptions(connection);
	$: search = { ...savedSearch };
	$: changed = saved && (
		provider !== saved.provider ||
		selected !== saved.connection_id ||
		privateProvider !== saved.private_provider ||
		search.retrieval_mode !== savedSearch.retrieval_mode ||
		search.use_query_instruction !== savedSearch.use_query_instruction ||
		search.ef_search !== savedSearch.ef_search
	);
	$: validConnection = provider === 'openwebui' || (saved?.available && !!connection);
	$: valid =
		validConnection &&
		validEfSearch(search.ef_search) &&
		(privateProvider === 'openwebui' || saved?.private_available);

	async function loadOrSave(save = false) {
		error = '';
		busy = true;
		try {
			saved = await requestKnowledgeStorage(
				getAccessToken(),
				save ? {
					provider,
					connection_id: selected,
					...(connection ? search : {}),
					private_provider: privateProvider !== saved?.private_provider ? privateProvider : undefined
				} : undefined
			);
			provider = saved.provider;
			privateProvider = saved.private_provider;
			connectionId = saved.connection_id ?? '';
			if (save) toast.success($i18n.t('Settings saved successfully!'));
			return true;
		} catch (err) {
			error = err instanceof Error ? err.message : String(err);
			return false;
		} finally {
			busy = false;
		}
	}

	export async function saveIfChanged() {
		if (!changed) return true;
		if (busy || !valid) return false;
		return loadOrSave(true);
	}

	// Only confirm reindexing against a saved configuration, including after an upgrade.
	export function reindexSelection() {
		return !busy && valid && !changed ? saved : null;
	}

	onMount(() => {
		loadOrSave();
	});
</script>

<AdminSettingSection title={$i18n.t('settings.admin.documents.knowledgeStorage.title')} first>
	{#if saved}
		<AdminSettingRow
			label={$i18n.t('settings.admin.documents.knowledgeStorage.provider')}
			description={$i18n.t('settings.admin.documents.knowledgeStorage.description')}
			let:labelId
		>
			<SettingsSelect
				id="knowledge-storage-provider"
				aria-labelledby={labelId}
				bind:value={provider}
				disabled={busy}
			>
				<option value="openwebui">Open WebUI</option>
				<option value="relrag" disabled={!saved.available}>RelRAG</option>
			</SettingsSelect>
		</AdminSettingRow>
		{#if provider === 'relrag'}
			<AdminSettingRow
				label={$i18n.t('settings.admin.documents.knowledgeStorage.connection')}
				let:labelId
			>
				<SettingsSelect
					id="knowledge-storage-connection"
					aria-labelledby={labelId}
					bind:value={connectionId}
					disabled={busy || !saved.available || !saved.connections.length}
				>
					{#if !validConnection}
						<option value={connectionId} disabled>
							{$i18n.t('settings.admin.documents.knowledgeStorage.choose')}
						</option>
					{/if}
					{#each saved.connections as item (item.id)}
						<option value={item.id}>
							{item.provider === 'relrag' ? 'RelRAG' : 'LiteLLM Vector Store'} · {item.name}
						</option>
					{/each}
				</SettingsSelect>
			</AdminSettingRow>
			{#if saved.collection_id}
				<div class="text-xs text-gray-500 break-all">
					{$i18n.t('settings.admin.documents.knowledgeStorage.index')} · {saved.collection_id}
				</div>
			{/if}
			{#if validConnection && connection}
				<RelragSearchSettings idPrefix="knowledge-storage" bind:search disabled={busy} />
				{#key connection.id}
					<RelragChunkSettings
						connectionId={connection.id}
						knowledge={saved.benchmark_knowledge ?? []}
						disabled={busy}
					/>
					<RelragSearchBenchmark
						connectionId={connection.id}
						knowledge={saved.benchmark_knowledge ?? []}
						{topK}
						{search}
						disabled={busy}
					/>
				{/key}
			{/if}
		{/if}
		{#if !saved.available || !saved.connections.length || (selected && !validConnection)}
			<p class="text-xs text-amber-700 dark:text-amber-400" role="status">
				{$i18n.t(!saved.available
					? 'settings.admin.documents.knowledgeStorage.unavailable'
					: 'settings.admin.documents.knowledgeStorage.missing')}
			</p>
		{/if}
		<AdminSettingRow
			label={$i18n.t('settings.admin.documents.knowledgeStorage.private')}
			description={$i18n.t('settings.admin.documents.knowledgeStorage.privateDescription')}
			let:labelId
		>
			<SettingsSelect
				id="knowledge-storage-private"
				aria-labelledby={labelId}
				bind:value={privateProvider}
				disabled={busy}
			>
				<option value="openwebui">Open WebUI</option>
				<option value="relrag" disabled={!saved.private_available}>RelRAG</option>
			</SettingsSelect>
		</AdminSettingRow>
		{#if !saved.private_available}
			<p class="text-xs text-amber-700 dark:text-amber-400" role="status">
				{$i18n.t('settings.admin.documents.knowledgeStorage.privateUnavailable')}
			</p>
		{/if}
		<div class="flex items-center justify-between gap-2 text-xs">
			<a
				href={'/settings/admin/integrations'}
				class="text-gray-600 underline underline-offset-2 dark:text-gray-400"
			>
				{$i18n.t('settings.admin.documents.knowledgeStorage.configure')}
			</a>
			<button
				id="knowledge-storage-save"
				type="button"
				class="flex h-7 items-center gap-1.5 rounded-lg bg-gray-900 px-2.5 text-white disabled:opacity-40 dark:bg-gray-100 dark:text-gray-900"
				disabled={busy || !changed || !valid}
				on:click={saveIfChanged}
			>
				{#if busy}<Spinner className="size-3" />{/if}
				{$i18n.t('Apply')}
			</button>
		</div>
	{:else if busy}
		<Spinner className="size-4" />
	{/if}
	{#if error}
		<p class="text-xs text-red-600 dark:text-red-400" role="alert">
			{error}
			{#if !saved}
				<button type="button" class="underline" on:click={() => loadOrSave()}>
					{$i18n.t('Retry')}
				</button>
			{/if}
		</p>
	{/if}
</AdminSettingSection>
