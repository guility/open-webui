<script lang="ts">
	import { getAccessToken } from '$lib/stores/session';
	import { getContext, onMount } from 'svelte';
	import { toast } from 'svelte-sonner';

	import {
		requestReindexJob,
		type ReindexJob,
		type ReindexMode
	} from '$lib/apis/knowledge/reindex';
	import type { KnowledgeStorageConfig } from '$lib/apis/knowledge/storage';
	import ConfirmDialog from '$lib/components/common/ConfirmDialog.svelte';
	import SettingsSelect from '$lib/components/common/SettingsSelect.svelte';
	import Spinner from '$lib/components/common/Spinner.svelte';
	import AdminSettingRow from './AdminSettingRow.svelte';
	import AssistantBindingReport from './AssistantBindingReport.svelte';

	export let selection: () => KnowledgeStorageConfig | null | undefined;
	export let buttonClass: string;

	const i18n: any = getContext('i18n');
	let showConfirm = false;
	let reindexChoice: KnowledgeStorageConfig | null = null;
	let mode: ReindexMode = 'full';
	let knowledgeOnly = false;
	let job: ReindexJob | null = null;
	let checking = true;
	let pollError = '';
	let mounted = false;
	let timer: ReturnType<typeof setTimeout>;

	$: running = job?.status === 'running';
	$: busy = checking || running || !!pollError;
	$: completed = job?.status === 'completed' && job.report;
	$: stage =
		job &&
		{
			knowledge: job.knowledge_only
				? $i18n.t('settings.admin.documents.reindexJob.knowledgeOnly')
				: $i18n.t('settings.admin.documents.reindexJob.knowledge'),
			metadata: $i18n.t('settings.admin.documents.reindexJob.metadata'),
			memories: $i18n.t('settings.admin.documents.reindexJob.memories')
		}[job.stage];

	// Keep this as a job monitor on upgrade. Only a confirmed selection may start a job.
	async function update(choice?: KnowledgeStorageConfig) {
		if (choice) checking = true;
		try {
			const current = await requestReindexJob(getAccessToken(), choice, mode, knowledgeOnly);
			if (!mounted) return;
			// Never replay notifications for an earlier run when reopening Settings.
			const notify = choice || (job?.status === 'running' && job.id === current?.id);
			job = current;
			pollError = '';
			if (job?.status === 'running') {
				timer = setTimeout(() => update(), 2000);
			} else if (job && notify) {
				if (job.status === 'completed' && job.report) {
					if (job.report.assistant_bindings?.unresolved) {
						toast.warning($i18n.t('settings.admin.documents.assistantBindings.warning'));
					} else {
						toast.success($i18n.t('settings.admin.documents.reindexJob.completed'));
					}
				} else {
					toast.error(job.error || $i18n.t('settings.admin.documents.knowledgeStorage.incomplete'));
				}
			}
		} catch (error) {
			if (!mounted) return;
			const message = error instanceof Error ? error.message : String(error);
			if (choice) toast.error(message);
			pollError = message;
			// A POST may have succeeded before the connection failed. Retry only the GET.
			timer = setTimeout(() => update(), choice ? 0 : 5000);
		} finally {
			checking = false;
		}
	}

	onMount(() => {
		mounted = true;
		update();
		return () => {
			mounted = false;
			clearTimeout(timer);
		};
	});
</script>

<ConfirmDialog
	bind:show={showConfirm}
	title={$i18n.t('Reindex Embedding Data')}
	on:cancel={() => (reindexChoice = null)}
	on:confirm={() => {
		const choice = reindexChoice;
		reindexChoice = null;
		if (choice && !busy) update(choice);
	}}
>
	{#if reindexChoice}
		{@const choice = reindexChoice}
		<!-- Use escaped text to prevent connection names from injecting dialog Markdown. -->
		<div class="space-y-2 break-words text-sm text-gray-600 dark:text-gray-300">
			{#if choice.provider === 'relrag'}
				<div class="flex flex-wrap items-center justify-between gap-2">
					<label for="knowledge-reindex-mode">
						{$i18n.t('settings.admin.documents.reindexJob.mode')}
					</label>
					<!-- Keep Enter on the select from triggering ConfirmDialog's window shortcut. -->
					<SettingsSelect
						id="knowledge-reindex-mode"
						bind:value={mode}
						onkeydown={(event: KeyboardEvent) => {
							if (event.key === 'Enter') event.stopPropagation();
						}}
					>
						<option value="full">{$i18n.t('settings.admin.documents.reindexJob.full')}</option>
						<option value="incremental">
							{$i18n.t('settings.admin.documents.reindexJob.incremental')}
						</option>
					</SettingsSelect>
				</div>
				<label class="flex items-center gap-2">
					<input
						id="knowledge-reindex-only"
						type="checkbox"
						bind:checked={knowledgeOnly}
						on:keydown={(event) => {
							if (event.key === 'Enter') event.stopPropagation();
						}}
					/>
					{$i18n.t('settings.admin.documents.reindexJob.knowledgeOnly')}
				</label>
				<p class="font-medium text-gray-900 dark:text-white">
					{$i18n.t('settings.admin.documents.knowledgeStorage.confirmMigration', {
						connection: choice.connections.find((item) => item.id === choice.connection_id)?.name
					})}
				</p>
			{:else}
				<p>{$i18n.t('settings.admin.documents.knowledgeStorage.keepStorage')}</p>
			{/if}
			<p>{$i18n.t('settings.admin.documents.assistantBindings.confirm')}</p>
			<p>
				{$i18n.t(
					knowledgeOnly
						? 'settings.admin.documents.reindexJob.confirmKnowledgeOnly'
						: mode === 'incremental'
							? 'settings.admin.documents.reindexJob.confirmIncremental'
							: 'settings.admin.documents.knowledgeStorage.confirmReindex',
					{
						provider: choice.private_provider === 'relrag' ? 'RelRAG' : 'Open WebUI'
					}
				)}
			</p>
		</div>
	{/if}
</ConfirmDialog>

<AdminSettingRow
	description={job || pollError
		? ''
		: $i18n.t('settings.admin.documents.reindexKnowledgeAndMemoryVectors.description')}
	labelClassName="flex-1"
>
	<svelte:fragment slot="label">
		{$i18n.t('settings.admin.documents.reindexKnowledgeAndMemoryVectors.label')}
		{#if job}
			<div
				id="knowledge-reindex-status"
				data-job-id={job.id}
				data-resumptions={job.resumptions ?? 0}
				data-mode={job.mode ?? 'full'}
				data-unchanged-files={job.report?.unchanged_files}
				data-status={job.status}
				role="status"
				class="mt-1.5 space-y-1 break-words text-xs"
			>
				{#if job.mode === 'incremental'}
					<p class="font-medium">{$i18n.t('settings.admin.documents.reindexJob.incremental')}</p>
				{/if}
				{#if job.resumptions}
					<p>
						{$i18n.t('settings.admin.documents.reindexJob.resumed', {
							attempts: job.resumptions
						})}
					</p>
				{/if}
				{#if job.status === 'running'}
					<div
						class="flex flex-wrap items-center justify-between gap-1 font-medium text-gray-800 dark:text-gray-200"
					>
						<span>{stage}</span>
						{#if job.total > 0}
							<span class="tabular-nums">{job.processed} / {job.total}</span>
						{/if}
					</div>
					<progress
						class="block h-1.5 w-full accent-blue-600 dark:accent-blue-400"
						aria-label={stage}
						value={job.total > 0 ? job.processed : undefined}
						max={job.total || 1}
					></progress>
					<p>{$i18n.t('settings.admin.documents.reindexJob.background')}</p>
				{:else if completed}
					<p class="font-medium text-emerald-700 dark:text-emerald-400">
						{$i18n.t('settings.admin.documents.reindexJob.completed')}
					</p>
					<p>
						{$i18n.t(
							job.knowledge_only
								? 'settings.admin.documents.reindexJob.knowledgeOnlyReport'
								: job.mode === 'incremental'
									? 'settings.admin.documents.reindexJob.incrementalReport'
									: 'settings.admin.documents.knowledgeStorage.report',
							{
								bases: completed.relrag_bases,
								migrated: completed.migrated_bases,
								files: completed.relrag_files,
								unchanged: completed.unchanged_files ?? 0,
								native: completed.native_bases,
								skipped: completed.skipped,
								memories: completed.memories
							}
						)}
					</p>
					{#if completed.assistant_bindings}
						<AssistantBindingReport report={completed.assistant_bindings} />
					{/if}
				{:else}
					<p class="font-medium text-red-700 dark:text-red-400">
						{$i18n.t('settings.admin.documents.reindexJob.failed', { stage })}
					</p>
					<p>{job.error || $i18n.t('settings.admin.documents.knowledgeStorage.incomplete')}</p>
				{/if}
			</div>
		{/if}
		{#if pollError}
			<p role="alert" class="mt-1 break-words text-amber-700 dark:text-amber-400">
				{$i18n.t('settings.admin.documents.reindexJob.retry')}
				{pollError}
			</p>
		{/if}
	</svelte:fragment>
	<button
		id="knowledge-reindex"
		disabled={busy}
		class="{buttonClass} flex items-center gap-1.5 disabled:opacity-60"
		type="button"
		on:click={() => {
			const choice = selection();
			if (!choice)
				return toast.error($i18n.t('settings.admin.documents.knowledgeStorage.applyFirst'));
			reindexChoice = { ...choice };
			mode = 'full';
			knowledgeOnly = false;
			showConfirm = true;
		}}
	>
		{#if checking || running}<Spinner className="size-3" />{/if}
		{$i18n.t('settings.admin.documents.reindex.label')}
	</button>
</AdminSettingRow>
