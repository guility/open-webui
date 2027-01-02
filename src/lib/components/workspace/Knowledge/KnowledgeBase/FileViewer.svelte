<script lang="ts">
	import { getAccessToken } from '$lib/stores/session';
	import { getContext, onDestroy, onMount } from 'svelte';
	import { watchFileAccess } from '$lib/utils/citationAccess';
	import { WEBUI_API_BASE_URL } from '$lib/constants';
	import { toast } from 'svelte-sonner';
	import { settings } from '$lib/stores';
	import { isCodeFile } from '$lib/utils/codeHighlight';
	import {
		FileContentError,
		getFileBlobById,
		getFileIndexedText,
		updateFileDataContentById
	} from '$lib/apis/files';
	import FilePreview from '$lib/components/chat/FileNav/FilePreview.svelte';
	import FileCodeEditor from '$lib/components/chat/FileNav/FileCodeEditor.svelte';
	import { findSpreadsheetRange } from '$lib/utils/spreadsheetAnchor';
	import type { SourceLocation } from '$lib/utils/sourceLocation';
	import { transcriptBlocks } from '$lib/utils/documentAnchor';
	import Dropdown from '$lib/components/common/Dropdown.svelte';
	import DropdownMenu from '$lib/components/common/DropdownMenu.svelte';
	import Spinner from '$lib/components/common/Spinner.svelte';
	import ChevronLeft from '$lib/components/icons/ChevronLeft.svelte';
	import EllipsisHorizontal from '$lib/components/icons/EllipsisHorizontal.svelte';
	import { fileName, type KnowledgeFile, type ViewerState, newViewerState } from './types';

	export let file: KnowledgeFile;
	// Direct bibliography links pin both views to a single authorized version.
	export let verifySnapshot: (() => Promise<boolean>) | undefined = undefined;
	export let snapshot: { blob: Blob; indexed: string } | null = null;
	export let writeAccess = false;
	export let mobile = false;
	export let state: ViewerState = newViewerState();
	export let onClose = () => {};
	export let onSaved = async () => {};
	export let saving = false;
	export let targetPage: number | null = null;
	// RelRAG's versioned source coordinate from citation metadata; keep forwarding it to
	// FilePreview across Open WebUI updates so citations still focus the original file.
	export let targetLocation: SourceLocation | null = null;
	export let anchorText: string | null = null;
	export let pageSearchTexts: string[] = [];
	const i18n = getContext<any>('i18n');
	let previewData: Record<string, any> = {};
	let loading = false;
	let indexedLoading = false;
	let previewError = '';
	let indexedError = '';
	let sourceToggle = false;
	let showRaw = false;
	let previewName = fileName(file);
	let request = 0;
	let originalLoaded = false;
	let controller: AbortController;
	let indexedController: AbortController;
	let objectUrl = '';
	let selectedExcelSheet = '';
	let workbook: import('xlsx').WorkBook | null = null;
	let targetExcelSheet: string | null = null;
	let targetExcelRange: string | null = null;
	let targetCsvRange: string | null = null;
	let lastSpreadsheetSearchSignature = '';
	let spreadsheetTargetRequest = 0;
	let indexedEditor: FileCodeEditor;
	let mounted = false;
	// RelRAG owns conversion, coordinates and readiness. Preserve this authenticated
	// bridge and its abort-on-close behavior when upgrading Open WebUI.
	let blocks: ReturnType<typeof transcriptBlocks> | null = null;
	let indexState = '';
	let extracted = false;
	let waitingForPreview = false;
	const statusController = new AbortController();
	let statusTimer: ReturnType<typeof setTimeout>;
	const statusRequest = (signal: AbortSignal) =>
		fetch(WEBUI_API_BASE_URL + '/files/' + encodeURIComponent(file.id!) + '/relrag/status', {
			headers: { ...(getAccessToken() && { Authorization: `Bearer ${getAccessToken()}` }) },
			cache: 'no-store', signal
		});
	const statusLabel: Record<string, string> = {
		parsing: 'Извлечение текста', pending: 'Индексация', retrying: 'Повтор индексации',
		ready: 'Проиндексирован', failed: 'Ошибка индексации', unavailable: 'Статус недоступен'
	};
	const refreshStatus = async (attempt = 0) => {
		clearTimeout(statusTimer);
		const { signal } = statusController;
		if (signal.aborted || !file.id) return;
		try {
			const response = await statusRequest(signal);
			if (response.status === 404 || signal.aborted) return;
			if (!response.ok && response.status !== 409) throw new Error();
			const result = response.ok ? await response.json() : { status: 'parsing' };
			if (signal.aborted) return;
			indexState = result.status;
			extracted = Boolean(result.has_text);
			if (extracted && indexedError && !indexedLoading) indexedError = '';
			if (result.has_preview && waitingForPreview && !loading) {
				waitingForPreview = false;
				previewError = '';
			}
		} catch {
			if (signal.aborted) return;
			indexState = 'unavailable';
		}
		if (attempt < 150 && !['ready', 'failed'].includes(indexState))
			statusTimer = setTimeout(() => refreshStatus(attempt + 1), Math.min(10000, 1500 + attempt * 500));
	};
	const focusBlock = (node: HTMLElement) => {
		if (node.dataset.relragCitationTarget === 'true') {
			const frame = requestAnimationFrame(() => node.scrollIntoView({ block: 'center' }));
			return { destroy: () => cancelAnimationFrame(frame) };
		}
	};
	$: name = fileName(file);
	// RelRAG owns the extracted text. Keep file creation and uploads separate
	// from local editing when updating Open WebUI's knowledge workspace.
	$: managed = file.meta?.relrag_managed === true || file.meta?.relrag_chat === true;
	$: canEditText = writeAccess && !managed;
	$: noOriginal = file.has_original === false || !!state.originalUnavailable;
	$: targetCsvRange =
		targetLocation?.type === 'spreadsheet_range' &&
		targetLocation.sheet === 'CSV' &&
		typeof targetLocation.range === 'string' &&
		/\.(csv|tsv)$/i.test(name)
			? targetLocation.range
			: null;
	$: if (
		mounted &&
		state.mode === 'indexed' &&
		state.indexed === null &&
		!indexedLoading &&
		!indexedError
	)
		loadIndexed();
	$: if (
		mounted &&
		state.mode === 'preview' &&
		!noOriginal &&
		!originalLoaded &&
		!loading &&
		!previewError
	)
		loadOriginal();
	$: if (noOriginal) state.mode = 'indexed';
	$: if (workbook && !loading) {
		const signature = JSON.stringify([anchorText, pageSearchTexts, targetLocation]);
		if (signature !== lastSpreadsheetSearchSignature) {
			lastSpreadsheetSearchSignature = signature;
			void locateSpreadsheetTarget();
		}
	}

	const message = (error: unknown) => (error instanceof Error ? error.message : String(error));
	const loadIndexed = async () => {
		indexedController?.abort();
		indexedController = new AbortController();
		const signal = indexedController.signal;
		indexedLoading = true;
		indexedError = '';
		try {
			const content = snapshot?.indexed ?? await getFileIndexedText(getAccessToken(), file.id!, signal);
			if (!signal.aborted)
				state = {
					...state,
					indexed: content,
					draft: state.editing && state.indexed !== null ? state.draft : content
				};
		} catch (error) {
			if (!signal.aborted) {
				indexedError = message(error);
				toast.error($i18n.t('Failed to load file content.'));
			}
		} finally {
			if (!signal.aborted) indexedLoading = false;
		}
	};
	const locateSpreadsheetTarget = async () => {
		const workbookAtStart = workbook;
		const key = ++spreadsheetTargetRequest;
		if (!workbookAtStart) return;

		const XLSX = await import('xlsx');
		const targetTexts = [anchorText, ...pageSearchTexts].filter(
			(text): text is string => typeof text === 'string' && text.trim().length > 0
		);
		let location: { sheet: string; range: string } | null = null;
		if (
			targetLocation?.type === 'spreadsheet_range' &&
			typeof targetLocation.sheet === 'string' &&
			typeof targetLocation.range === 'string' &&
			(workbookAtStart.SheetNames as string[]).includes(targetLocation.sheet)
		) {
			location = { sheet: targetLocation.sheet, range: targetLocation.range };
		} else if (targetTexts.length > 0) {
			for (const sheet of workbookAtStart.SheetNames as string[]) {
				const worksheet = workbookAtStart.Sheets[sheet];
				if (!worksheet || worksheet['!tooLarge']) continue;
				const rows: unknown[][] = XLSX.utils.sheet_to_json(worksheet, {
					header: 1,
					defval: ''
				});
				const start = worksheet['!ref']
					? XLSX.utils.decode_range(worksheet['!ref']).s
					: { r: 0, c: 0 };
				const range = findSpreadsheetRange(rows, targetTexts, start.r + 1, start.c + 1);
				if (range) {
					location = { sheet, range };
					break;
				}
			}
		}
		if (key !== spreadsheetTargetRequest || workbookAtStart !== workbook) return;

		targetExcelSheet = location?.sheet ?? null;
		targetExcelRange = location?.range ?? null;
		if (location && location.sheet !== selectedExcelSheet) selectedExcelSheet = location.sheet;
	};
	const loadOriginal = async (reload = false) => {
		controller?.abort();
		controller = new AbortController();
		const signal = controller.signal;
		const key = ++request;
		loading = true;
		previewError = '';
		previewData = {};
		workbook = null;
		targetExcelSheet = null;
		targetExcelRange = null;
		lastSpreadsheetSearchSignature = '';
		spreadsheetTargetRequest += 1;
		sourceToggle = false;
		if (objectUrl) URL.revokeObjectURL(objectUrl);
		objectUrl = '';
		try {
			blocks = null;
			const ext = name.split('.').pop()?.toLowerCase() || '';
			let blob: Blob | null = snapshot?.blob ?? null;
			if (!snapshot && managed && /^(doc|tiff?|eml|fb2|epub)$/.test(ext)) {
				try {
					blob = await getFileBlobById(getAccessToken(), file.id!, {
						preview: 'converted', signal, reload
					});
				} catch (error) {
					if (!(error instanceof FileContentError)) throw error;
					if (error.status === 409) {
						waitingForPreview = true;
						throw new Error('Предпросмотр ещё не готов. Оригинал доступен в меню файла.');
					}
					if (error.status !== 404) throw error;
				}
			}
			const proxyLoaded = !snapshot && blob !== null;
			blob ??= await getFileBlobById(getAccessToken(), file.id!, {
				preview: 'original', signal, reload
			});
			if (signal.aborted || key !== request) return;
			const mime = (file.meta?.content_type || blob.type).split(';')[0].toLowerCase();
			const codeFile = isCodeFile(name);
			let data: Record<string, any>;
			previewName = name;
			if (snapshot && targetLocation?.type === 'flow') {
				previewName = 'citation.html';
				data = { fileContent: targetLocation.html };
			} else if (proxyLoaded && /^(eml|epub|fb2)$/.test(ext)) {
				const rendition = JSON.parse(await blob.text());
				if (signal.aborted || key !== request) return;
				blocks = rendition.blocks.map((text: string) => [text]);
				data = {};
			} else if (proxyLoaded && /^tiff?$/.test(ext) && (await blob.slice(0, 5).text()) === '%PDF-') {
				previewName = name + '.pdf';
				data = { filePdfData: await blob.arrayBuffer() };
			} else if (proxyLoaded && ext === 'doc') {
				previewName = name + 'x';
				data = { fileDocxData: await blob.arrayBuffer() };
			} else if (targetLocation?.type === 'text_block' && /^(txt|md)$/.test(ext)) {
				const text = await blob.text();
				if (signal.aborted || key !== request) return;
				blocks = transcriptBlocks(text);
				data = {};
			} else if (mime === 'application/pdf' || ext === 'pdf')
				data = { filePdfData: await blob.arrayBuffer() };
			else if (ext === 'svg' || mime === 'image/svg+xml') {
				previewName = `${name}.svg`;
				data = { fileContent: managed ? await blob.text() : await getFileIndexedText(getAccessToken(), file.id!, signal) };
				sourceToggle = true;
			} else if (
				mime.startsWith('image/') ||
				/^(png|jpe?g|gif|webp|avif|bmp|ico|tiff?)$/.test(ext)
			) {
				objectUrl = URL.createObjectURL(proxyLoaded ? blob.slice(0, blob.size, 'image/png') : blob);
				data = { fileImageUrl: objectUrl };
			} else if (mime.startsWith('audio/') || /^(mp3|wav|ogg|m4a|flac)$/.test(ext)) {
				objectUrl = URL.createObjectURL(blob);
				data = { fileAudioUrl: objectUrl };
			} else if ((!codeFile && mime.startsWith('video/')) || /^(mp4|webm|mov)$/.test(ext)) {
				objectUrl = URL.createObjectURL(blob);
				data = { fileVideoUrl: objectUrl };
			} else if (ext === 'docx' || mime.includes('wordprocessingml'))
				data = { fileDocxData: await blob.arrayBuffer() };
			else if (
				ext === 'xlsx' ||
				ext === 'xls' ||
				mime.includes('spreadsheetml') ||
				mime === 'application/vnd.ms-excel'
			) {
				const { readExcelWorkbook } = await import('$lib/utils/excelToTable');
				const bytes = await blob.arrayBuffer();
				if (signal.aborted || key !== request) return;
				const result = await readExcelWorkbook(bytes);
				if (signal.aborted || key !== request) return;
				workbook = result;
				if (!workbook.SheetNames.length) throw new Error($i18n.t('This workbook has no sheets.'));
				selectedExcelSheet = workbook.SheetNames[0];
				data = { excelWorkbook: workbook };
			} else if (ext === 'pptx' || mime.includes('presentationml')) {
				const { pptxToImages } = await import('$lib/utils/pptxToHtml');
				const result = await pptxToImages(await blob.arrayBuffer());
				data = { fileOfficeSlides: result.images };
			} else if (
				mime.startsWith('text/') ||
				mime === 'message/rfc822' ||
				mime === 'application/x-fictionbook+xml' ||
				codeFile ||
				/^(md|markdown|mdx|txt|csv|tsv|json|jsonc|jsonl|json5|eml|fb2|html?|xml|ya?ml|toml|ini|log|py|js|ts|tsx|jsx|css|sh|sql|rs|go|java|c|cpp|h|ipynb)$/.test(
					ext
				) ||
				mime.includes('json')
			) {
				data = { fileContent: managed ? await blob.text() : await getFileIndexedText(getAccessToken(), file.id!, signal) };
				if (mime === 'text/csv' && ext !== 'csv') previewName = `${name}.csv`;
				if (mime === 'text/html' && !/^html?$/.test(ext)) previewName = `${name}.html`;
				if (mime.includes('json') && !/^(json|jsonc|jsonl|json5|ipynb)$/.test(ext))
					previewName = `${name}.json`;
				sourceToggle = /\.(md|markdown|mdx|csv|tsv|json|jsonc|jsonl|json5|html?|svg|ipynb)$/i.test(
					previewName
				);
			} else throw new Error($i18n.t('Preview is not available for this file type.'));
			if (signal.aborted || key !== request) return;
			previewData = data;
			originalLoaded = true;
		} catch (error) {
			if (!signal.aborted && key === request) {
				if (error instanceof FileContentError && error.status === 404)
					state = { ...state, originalUnavailable: true, mode: 'indexed' };
				else previewError = message(error);
			}
		} finally {
			if (!signal.aborted && key === request) loading = false;
		}
	};
	let access: ReturnType<typeof watchFileAccess> | undefined;
	let revoked = false;
	const release = () => {
		mounted = false;
		access?.stop();
		clearTimeout(statusTimer);
		statusController.abort();
		++request;
		++spreadsheetTargetRequest;
		controller?.abort();
		indexedController?.abort();
		if (objectUrl) URL.revokeObjectURL(objectUrl);
	};
	const revoke = () => {
		revoked = true;
		release();
		previewData = {};
		blocks = null;
		workbook = null;
		state = newViewerState();
		onClose();
	};
	const download = async () => {
		try {
			if (snapshot && verifySnapshot && !(await verifySnapshot())) return;
			const blob = snapshot?.blob ?? await getFileBlobById(
				getAccessToken(),
				file.id!,
				noOriginal ? { filename: name } : { attachment: true }
			);
			if (!mounted || revoked || (access && !(await access.check()))) return;
			const url = URL.createObjectURL(blob);
			const link = document.createElement('a');
			link.href = url;
			link.download = noOriginal && !name.endsWith('.txt') ? `${name}.txt` : name;
			link.click();
			setTimeout(() => URL.revokeObjectURL(url), 1000);
		} catch (error) {
			toast.error(message(error));
		}
	};
	const save = async () => {
		if (!canEditText || saving || !state.editing || state.indexed === null) return;
		state.draft = indexedEditor?.getValue() ?? state.draft;
		saving = true;
		try {
			const result = await updateFileDataContentById(getAccessToken(), file.id!, state.draft);
			state = { ...state, indexed: result.content, draft: result.content, editing: false };
			toast.success($i18n.t('File content updated successfully.'));
			await onSaved();
		} catch (error) {
			toast.error(message(error));
		} finally {
			if (!noOriginal && (loading || 'fileContent' in previewData)) await loadOriginal(true);
			saving = false;
		}
	};
	onMount(() => {
		if (snapshot && targetLocation?.type === 'indexed') state.mode = 'indexed';
		mounted = true;
		if (managed && !snapshot && file.id) {
			access = watchFileAccess(WEBUI_API_BASE_URL, file.id, getAccessToken, revoke);
			void refreshStatus();
			const recheck = () => { if (!document.hidden) void access?.check(); };
			document.addEventListener('visibilitychange', recheck);
			window.addEventListener('pageshow', recheck);
			return () => {
				document.removeEventListener('visibilitychange', recheck);
				window.removeEventListener('pageshow', recheck);
			};
		}
	});
	onDestroy(release);
</script>

{#if revoked}
	<p role="status">Доступ к документу отозван.</p>
{:else}
<div class="flex h-full min-h-0 min-w-0 flex-1 flex-col bg-base-0 dark:bg-base-900">
	<div class="flex min-h-8 shrink-0 flex-wrap items-center gap-1 px-2.5 py-1 text-xs">
		{#if mobile}<button
				type="button"
				aria-label={$i18n.t('Back to files')}
				class="flex shrink-0 items-center gap-1 whitespace-nowrap pe-1 text-base-500"
				on:click={onClose}><ChevronLeft className="size-3.5" />{$i18n.t('Back')}</button
			>{/if}
		<span class="min-w-0 flex-[1_1_8rem] truncate text-base-600 dark:text-base-300" title={name}>{name}</span>
		{#if state.mode === 'preview' && (targetCsvRange || (targetExcelRange && targetExcelSheet === selectedExcelSheet))}
			<!-- Keep on upgrade. Include the sheet in a citation address even if its tab is offscreen. -->
			{@const address = targetCsvRange ?? `${targetExcelSheet}!${targetExcelRange}`}
			<span
				data-relrag-range
				title={address}
				class="max-w-full break-all rounded bg-amber-100 px-1.5 font-mono text-amber-950 dark:bg-[#54370f] dark:text-amber-100"
			>
				{address}
			</span>
		{/if}
		{#if indexState}
			<button type="button" class="text-xs text-gray-500" on:click={() => refreshStatus()}
				data-relrag-status={indexState} title="Обновить статус индексации">{statusLabel[indexState]}</button>
		{/if}
		{#if !noOriginal && (snapshot || originalLoaded || previewError)}<button
				type="button"
				class="shrink-0 px-1 py-0.5 {state.mode === 'preview' ? '' : 'text-base-400'}"
				aria-pressed={state.mode === 'preview'}
				on:click={() => (state.mode = 'preview')}>{$i18n.t('Preview')}</button
			>{/if}
		<button
			type="button"
			class="shrink-0 px-1 py-0.5 {state.mode === 'indexed' ? '' : 'text-base-400'}"
			aria-pressed={state.mode === 'indexed'}
			on:click={() => (state.mode = 'indexed')}>{indexState && indexState !== 'ready' ? 'Извлечённый текст' : $i18n.t('Indexed text')}</button
		>
		{#if canEditText}
			{#if state.editing}
				<button
					type="button"
					class="flex h-7 shrink-0 items-center justify-center gap-1.5 rounded-lg px-2.5 text-xs font-normal text-base-600 transition hover:bg-base-100 hover:text-base-900 disabled:opacity-60 dark:text-base-400 dark:hover:bg-base-850 dark:hover:text-base-0"
					disabled={saving}
					on:click={() => (state = { ...state, draft: state.indexed ?? '', editing: false })}
					>{$i18n.t('Cancel')}</button
				>
				<button
					type="button"
					class="flex h-7 shrink-0 items-center justify-center gap-1.5 rounded-lg bg-base-900 px-2.5 text-xs font-normal text-base-0 transition hover:bg-base-1000 disabled:opacity-60 dark:bg-base-100 dark:text-base-900 dark:hover:bg-base-0"
					disabled={saving || state.indexed === null}
					on:click={save}
				>
					{$i18n.t('Save')}{#if saving}<Spinner className="size-3" />{/if}
				</button>
			{:else}
				<button
					type="button"
					class="flex h-7 shrink-0 items-center justify-center gap-1.5 rounded-lg px-2.5 text-xs font-normal text-base-600 transition hover:bg-base-100 hover:text-base-900 disabled:opacity-60 dark:text-base-400 dark:hover:bg-base-850 dark:hover:text-base-0"
					on:click={() => {
						state = { ...state, mode: 'indexed', editing: true, draft: state.indexed ?? '' };
					}}>{$i18n.t('Edit')}</button
				>
			{/if}
		{/if}
		<Dropdown closeOnSelect align="end"
			><button
				type="button"
				aria-label={$i18n.t('File actions')}
				class="shrink-0 {($settings?.highContrastMode ?? false)
					? 'flex size-6 items-center justify-center'
					: 'p-1'} text-base-500"><EllipsisHorizontal className="size-3.5" /></button
			>
			<div slot="content">
				<DropdownMenu
					><button type="button" on:click={download}>{$i18n.t('Download')}</button
					>{#if state.mode === 'preview' && !noOriginal}<button
							type="button"
							on:click={() => snapshot ? window.location.reload() : loadOriginal(true)}>{$i18n.t('Reload preview')}</button
						>{/if}
					{#if state.mode === 'preview' && sourceToggle}<button
							type="button"
							on:click={() => (showRaw = !showRaw)}
							>{showRaw ? $i18n.t('Rendered preview') : $i18n.t('View source')}</button
						>{/if}</DropdownMenu
				>
			</div></Dropdown
		>
	</div>
	{#if state.mode === 'preview'}
		{#if previewError}<div class="p-4 text-xs text-base-500">
				<p role="alert">{previewError}</p>
				<button class="mt-2" type="button" on:click={() => loadOriginal(true)}>{$i18n.t('Retry')}</button>
			</div>
		{:else if blocks}
			<article class="min-h-0 overflow-y-auto p-6 whitespace-pre-wrap break-words leading-relaxed">
				{#each blocks as parts, i}
					{@const active = targetLocation?.type === 'text_block' && targetLocation.block === i + 1}
					<p data-relrag-citation-target={active ? 'true' : undefined}
						use:focusBlock class="py-2 px-3 {active ? 'ring-2 ring-amber-500 rounded' : ''}">
						{#each parts as part}
							{#if typeof part === 'string'}{part}{:else}
								<img src={part.src} alt={part.alt} loading="lazy"
									class="block my-2 w-full h-[min(45vh,26rem)] object-contain" />
							{/if}
						{/each}
					</p>
				{/each}
			</article>
		{:else}<FilePreview
				selectedFile={previewName}
				fileLoading={loading || !originalLoaded}
				targetPage={targetLocation?.type === 'image_region' && previewData.filePdfData
					? Number(targetLocation.frame) : targetPage}
				{targetLocation}
				{...previewData}
				readOnly
				allowScripts={false}
				{anchorText}
				{pageSearchTexts}
				targetRange={targetExcelSheet === selectedExcelSheet ? targetExcelRange : targetCsvRange}
				bind:showRaw
				bind:selectedExcelSheet
			/>{/if}
	{:else if indexState && !extracted && ['parsing', 'pending', 'retrying'].includes(indexState)}
		<p role="status" class="p-4 text-sm">{statusLabel[indexState]}</p>
	{:else if indexedLoading}<div class="p-4"><Spinner className="size-4" /></div>
	{:else if indexedError}<div class="p-4 text-xs">
			<p role="alert">{indexedError}</p>
			<button type="button" on:click={loadIndexed}>{$i18n.t('Retry')}</button>
		</div>
	{:else if snapshot && targetLocation?.type === 'indexed'}
		{@const chars = Array.from(snapshot.indexed)}
		{@const first = Number(targetLocation.start)}
		{@const last = Number(targetLocation.end)}
		<p class="px-4 py-2 text-xs" role="status">Точное место найдено в индексированном тексте. Оригинал доступен на вкладке предпросмотра.</p>
		<article class="min-h-0 overflow-y-auto p-6 whitespace-pre-wrap break-words leading-relaxed">{chars.slice(0, first).join('')}<mark data-relrag-citation-target="true" use:focusBlock class="bg-amber-200 text-black">{chars.slice(first, last).join('')}</mark>{chars.slice(last).join('')}</article>
	{:else if state.indexed !== null}
		<div class="min-h-0 flex-1">
			<FileCodeEditor
				bind:this={indexedEditor}
				bind:value={state.draft}
				filePath="indexed.txt"
				ariaLabel={$i18n.t('File content')}
				placeholder={state.editing ? $i18n.t('Add content here') : ''}
				readOnly={!canEditText || !state.editing || saving}
				onSave={save}
			/>
		</div>
		{#if !state.indexed && !state.editing}<p class="px-3 py-2 text-xs text-base-500">
				{$i18n.t('No content found')}
			</p>{/if}
	{/if}
</div>
{/if}
