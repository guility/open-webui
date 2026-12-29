<script lang="ts">
	import { getContext, onDestroy } from 'svelte';
	import type { Writable } from 'svelte/store';
	import type { i18n as I18n } from 'i18next';
	import { getAccessToken } from '$lib/stores/session';
	import {
		requestRelragChunking,
		type KnowledgeStorageConfig,
		type RelragChunking,
		type RelragFileProfile
	} from '$lib/apis/knowledge/storage';
	import SettingsSelect from '$lib/components/common/SettingsSelect.svelte';

	export let connectionId: string;
	export let knowledge: KnowledgeStorageConfig['benchmark_knowledge'];
	export let disabled = false;

	const i18n = getContext<Writable<I18n>>('i18n');
	const key = 'settings.admin.documents.chunking.';
	const inRange = (value: number, low: number, high: number) =>
		Number.isInteger(value) && value >= low && value <= high;

	let opened = false;
	let knowledgeId = '';
	let extension = 'md';
	let settings: RelragChunking | null = null;
	let mode = 'collection';
	let limit = 1000;
	let depth = 2;
	let size = 1;
	let active: AbortController | null = null;
	let saved = false;
	let error = '';

	$: choices = knowledge.filter((item) => item.connection_id === connectionId);
	$: if (!choices.some((item) => item.id === knowledgeId)) knowledgeId = choices[0]?.id ?? '';
	$: if (opened && knowledgeId) exchange(knowledgeId, connectionId);
	$: grouped = settings?.group_modes.includes(mode) ?? false;
	$: heading = mode === 'headings';
	$: valid =
		mode === 'collection' ||
		(inRange(limit, 64, 1000) &&
			(!heading || inRange(depth, 1, 6)) &&
			(!grouped || inRange(size, 1, 100)));
	$: draft = {
		mode,
		...(mode !== 'collection' && { max_tokens: limit }),
		...(heading && { heading_depth: depth }),
		...(grouped && { group_size: size })
	};
	$: current = settings?.profiles[extension] ?? { mode: 'collection' };
	$: changed = Object.entries(draft).some(
		([field, value]) => current[field as keyof RelragFileProfile] !== value
	);
	$: locked = disabled || !!active;

	function selectFormat(type: string) {
		extension = type;
		const rule = settings?.profiles[type];
		mode = rule?.mode ?? 'collection';
		limit = rule?.max_tokens ?? 1000;
		depth = rule?.heading_depth ?? 2;
		size = rule?.group_size ?? 1;
		saved = false;
		error = '';
	}

	async function exchange(id: string, connection: string, profile?: RelragFileProfile) {
		active?.abort();
		const request = new AbortController();
		active = request;
		if (!profile) settings = null;
		saved = false;
		error = '';
		try {
			const response = await requestRelragChunking(
				getAccessToken(),
				{ connection_id: connection, knowledge_id: id },
				profile ? { file_type: extension, profile } : undefined,
				request.signal
			);
			if (request !== active) return;
			settings = response;
			selectFormat(response.formats[extension] ? extension : Object.keys(response.formats)[0]);
			saved = !!profile;
		} catch (e) {
			if (request === active) error = e instanceof Error ? e.message : String(e);
		} finally {
			if (request === active) active = null;
		}
	}
	onDestroy(() => active?.abort());
</script>

<details
	class="my-2 rounded-xl border border-gray-200 p-3 dark:border-gray-800"
	on:toggle={(event) => (opened = event.currentTarget.open)}
>
	<summary class="cursor-pointer text-sm font-medium">{$i18n.t(key + 'title')}</summary>
	<div class="mt-3 space-y-3 text-xs">
		<label class="flex flex-col gap-1">
			{$i18n.t(key + 'base')}
			<SettingsSelect
				className="w-full"
				ariaLabel={$i18n.t(key + 'base')}
				bind:value={knowledgeId}
				disabled={locked || !choices.length}
			>
				{#each choices as item}
					<option value={item.id}>{item.name}</option>
				{:else}
					<option value="">{$i18n.t('settings.admin.documents.relrag.noKnowledge')}</option>
				{/each}
			</SettingsSelect>
		</label>
		{#if settings && settings.knowledge_id === knowledgeId}
			<div class="grid grid-cols-1 gap-3 sm:grid-cols-2">
				<label class="flex flex-col gap-1">
					{$i18n.t(key + 'format')}
					<SettingsSelect
						className="w-full"
						ariaLabel={$i18n.t(key + 'format')}
						value={extension}
						disabled={locked}
						on:change={(event) => selectFormat((event.target as HTMLSelectElement).value)}
					>
						{#each Object.keys(settings.formats).sort() as ext}
							<option value={ext}
								>.{ext}{settings.profiles[ext]
									? ' · ' + $i18n.t(key + settings.profiles[ext].mode)
									: ''}</option
							>
						{/each}
					</SettingsSelect>
				</label>
				<label class="flex flex-col gap-1">
					{$i18n.t(key + 'boundary')}
					<SettingsSelect
						className="w-full"
						ariaLabel={$i18n.t(key + 'boundary')}
						bind:value={mode}
						disabled={locked}
					>
						{#each ['collection', ...settings.formats[extension]] as option}
							<option value={option}>{$i18n.t(key + option)}</option>
						{/each}
					</SettingsSelect>
				</label>
				{#if heading}
					<label class="flex flex-col gap-1">
						{$i18n.t(key + 'depth')}
						<SettingsSelect
							className="w-full"
							ariaLabel={$i18n.t(key + 'depth')}
							bind:value={depth}
							disabled={locked}
						>
							{#each [1, 2, 3, 4, 5, 6] as level}
								<option value={level}>{level === 1 ? 'H1' : 'H1 – H' + level}</option>
							{/each}
						</SettingsSelect>
					</label>
				{:else if grouped}
					<label class="flex flex-col gap-1">
						{$i18n.t(key + 'size')} (1–100)
						<input
							class="rounded-lg border border-gray-200 bg-transparent px-2 py-1.5 dark:border-gray-700"
							type="number"
							min="1"
							max="100"
							step="1"
							bind:value={size}
							disabled={locked}
						/>
					</label>
				{/if}
				{#if mode !== 'collection'}
					<label class="flex flex-col gap-1">
						{$i18n.t(key + 'limit')} (64–1000 · {settings.encoding})
						<input
							class="rounded-lg border border-gray-200 bg-transparent px-2 py-1.5 dark:border-gray-700"
							type="number"
							min="64"
							max="1000"
							step="1"
							bind:value={limit}
							disabled={locked}
						/>
					</label>
				{/if}
			</div>
			<p class="text-gray-500 dark:text-gray-400">{$i18n.t(key + 'hint')}</p>
			<div class="flex items-center gap-2">
				<button
					type="button"
					class="rounded-lg bg-gray-900 px-3 py-2 font-medium text-white disabled:opacity-40 dark:bg-white dark:text-gray-900"
					disabled={locked || !valid || !changed}
					on:click={() => exchange(knowledgeId, connectionId, draft)}
					>{$i18n.t(key + 'save')} .{extension}</button
				>
				{#if saved && !changed}<span class="text-green-700 dark:text-green-400" role="status"
						>{$i18n.t(key + 'saved')}</span
					>{/if}
			</div>
		{/if}
		{#if active}<span role="status">{$i18n.t('Loading...')}</span>{/if}
		{#if error}
			<p class="text-red-600 dark:text-red-400" role="alert">{$i18n.t(key + 'error')} {error}</p>
			<button
				type="button"
				class="underline"
				disabled={locked}
				on:click={() => exchange(knowledgeId, connectionId)}>{$i18n.t('Retry')}</button
			>
		{/if}
	</div>
</details>
