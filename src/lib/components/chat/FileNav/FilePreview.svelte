<script lang="ts">
	import type { MachineTarget } from '$lib/apis/machines';
	export let target: MachineTarget | null = null;
	import ExcelPreview from '$lib/components/common/ExcelPreview.svelte';
	import { getContext, tick, onDestroy } from 'svelte';
	import { downloadFileBlob, machineRequest } from '$lib/apis/machines';
	import MarkdownFileEditor from './MarkdownFileEditor.svelte';
	import MarkdownDocument from './MarkdownDocument.svelte';
	import { settings, config } from '$lib/stores';
	import { injectCsp } from '$lib/utils/csp';
	import DOMPurify from 'dompurify';
	import { findDocumentAnchor, findHtmlBlock, focusDocumentAnchor } from '$lib/utils/documentAnchor';
	import { findSpreadsheetRange } from '$lib/utils/spreadsheetAnchor';
	import { cellCoordinates, type SourceLocation } from '$lib/utils/sourceLocation';
	import { parseCsv, sanitizeSvg } from '$lib/utils';
	import Spinner from '../../common/Spinner.svelte';
	import PdfPagesPreview from '../../common/PdfPagesPreview.svelte';
	import PanzoomContainer from '../../common/PanzoomContainer.svelte';
	import DocxPreview from '../../common/DocxPreview.svelte';
	import PptxPreview from '../../common/PptxPreview.svelte';
	import JsonTreeView from './JsonTreeView.svelte';
	import NotebookView from './NotebookView.svelte';
	import SqliteView from './SqliteView.svelte';
	import FileCodeEditor from './FileCodeEditor.svelte';

	let pdfPagesPreviewRef: PdfPagesPreview;
	let fileCodeEditorRef: FileCodeEditor;
	let previewRoot: HTMLDivElement;
	let markdownEditorRef: MarkdownFileEditor;

	const i18n: any = getContext('i18n');

	export let selectedFile: string | null = null;
	export let fileLoading = false;
	export let fileImageUrl: string | null = null;
	export let fileVideoUrl: string | null = null;
	export let fileAudioUrl: string | null = null;
	export let filePdfData: ArrayBuffer | null = null;
	export let fileSqliteData: ArrayBuffer | null = null;
	export let fileModelData: ArrayBuffer | null = null;
	export let fileDocxData: ArrayBuffer | null = null;
	export let fileContent: string | null = null;
	// RelRAG coordinates are mapped to the native preview target: page, slide, cell range,
	// or DOCX block. Carry this prop and its handlers forward when upgrading Open WebUI.
	export let targetLocation: SourceLocation | null = null;
	export let anchorText: string | null = null;
	export let pageSearchTexts: string[] = [];
	export let gitBaseContent: string | null = null;

	// Machine connection for notebook execution
	export let chatId: string | null = null;
	export let resourceVersion = 0;
	export let onLocalLink: (path: string) => void = () => {};
	export let dirty = false;
	let codeValue = '';
	let lastLoaded: string | null = null;
	let bufferPath: string | null = null;
	const syncContent = (content: string | null, path: string | null) => {
		if (bufferPath !== path || codeValue === (lastLoaded ?? '')) codeValue = content ?? '';
		bufferPath = path;
		lastLoaded = content;
	};
	$: syncContent(fileContent, selectedFile);
	$: dirty = codeValue !== (fileContent ?? '');
	export const getSelection = () =>
		isMarkdown && !showRaw && !searchTarget
			? markdownEditorRef?.getSelection()
			: fileCodeEditorRef?.getSelection();
	export const save = () => saveCodeFile();

	export const captureView = () => ({
		baseText: fileContent ?? '',
		text: codeValue,
		dirty,
		showRaw,
		editor: fileCodeEditorRef?.captureView()
	});
	export async function restoreView(view: any) {
		if (!view) return;
		showRaw = view.showRaw;
		codeValue = view.text;
		lastLoaded = fileContent;
		bufferPath = selectedFile;
		await tick();
		fileCodeEditorRef?.restoreView(view.editor);
	}

	// Office preview props
	export let excelWorkbook: import('xlsx').WorkBook | null = null;
	export let fileOfficeSlides: string[] | null = null;
	export let targetRange: string | null = null;
	export let currentSlide = 0;
	export let targetPage: number | null = null;
	$: docxTargetParagraph =
		targetLocation?.type === 'docx_paragraph' &&
		typeof targetLocation.paragraph === 'number' &&
		Number.isInteger(targetLocation.paragraph) &&
		targetLocation.paragraph >= 1
			? targetLocation.paragraph
			: null;
	$: docxTargetTableRow =
		targetLocation?.type === 'docx_table_row' &&
		typeof targetLocation.row === 'number' &&
		Number.isInteger(targetLocation.row) &&
		targetLocation.row >= 1
			? targetLocation.row
			: null;
	export let selectedExcelSheet = '';

	export let overlay = false;
	export let readOnly = false;
	export let allowScripts: boolean | undefined = undefined;

	export let onSave: ((content: string) => Promise<void>) | null = null;
	export let searchTarget: {
		line: number;
		column: number;
		length: number;
		requestId: number;
	} | null = null;

	export let wrapLines = false;
	export let saving = false;

	export const discard = () => {
		codeValue = fileContent ?? '';
		fileCodeEditorRef?.setValue(codeValue);
		dirty = false;
	};

	/** Save code file directly from CodeMirror */
	export const saveCodeFile = async () => {
		if (!onSave || readOnly) return;
		saving = true;
		try {
			if (isMarkdown && !showRaw && !searchTarget) await markdownEditorRef?.flushUploads();
			const content =
				isMarkdown && !showRaw && !searchTarget
					? codeValue
					: (fileCodeEditorRef?.getValue() ?? codeValue);
			await onSave(content);
		} finally {
			saving = false;
		}
	};

	$: isTextFile = fileContent !== null && fileImageUrl === null && filePdfData === null;

	const MD_EXTS = new Set(['md', 'markdown', 'mdx']);
	const CSV_EXTS = new Set(['csv', 'tsv']);
	const HTML_EXTS = new Set(['html', 'htm']);
	const JSON_EXTS = new Set(['json', 'jsonc', 'jsonl', 'json5']);
	const getExt = (path: string | null) => path?.split('.').pop()?.toLowerCase() ?? '';

	$: isMarkdown = MD_EXTS.has(getExt(selectedFile));
	$: isCsv = CSV_EXTS.has(getExt(selectedFile));
	$: isHtml = HTML_EXTS.has(getExt(selectedFile));
	$: isJson = JSON_EXTS.has(getExt(selectedFile));
	$: isSvg = getExt(selectedFile) === 'svg';
	$: isNotebook = getExt(selectedFile) === 'ipynb';
	$: csvDelimiter = getExt(selectedFile) === 'tsv' ? '\t' : ',';
	$: isPptx = getExt(selectedFile) === 'pptx';
	$: previewTargetRange = targetRange ?? csvTargetRange;
	$: if (
		(anchorText || pageSearchTexts.length > 0) &&
		!fileLoading &&
		!showRaw &&
		!previewTargetRange &&
		!isHtml &&
		fileDocxData === null &&
		(fileContent !== null || excelWorkbook !== null)
	) {
		const targets = pageSearchTexts.length > 0 ? pageSearchTexts : anchorText ? [anchorText] : [];
		void tick().then(() => {
			for (const target of targets) {
				if (findDocumentAnchor(previewRoot, target)) {
					focusDocumentAnchor(previewRoot, target);
					break;
				}
			}
		});
	}

	const spreadsheetCellAddress = (index: number, row: number) => {
		let column = index;
		let name = '';
		while (column >= 0) {
			name = String.fromCharCode(65 + (column % 26)) + name;
			column = Math.floor(column / 26) - 1;
		}
		return `${name}${row}`;
	};

	// Keep this RelRAG marker and its theme styles together when upgrading Open WebUI.
	const clearSpreadsheetRange = () => {
		for (const cell of previewRoot?.querySelectorAll('[data-relrag-range-cell]') ?? []) {
			cell.removeAttribute('data-relrag-range-cell');
		}
	};

	const focusSpreadsheetRange = (range: string) => {
		if (!previewRoot) return;
		clearSpreadsheetRange();

		const [startAddress, endAddress = startAddress] = range.split(':');
		const start = cellCoordinates(startAddress);
		const end = cellCoordinates(endAddress);
		if (!start || !end) return;

		const cells = Array.from(previewRoot.querySelectorAll<HTMLElement>('[data-cell]'));
		let firstCell: HTMLElement | null = null;
		for (const cell of cells) {
			const position = cellCoordinates(cell.dataset.cell ?? '');
			if (
				!position ||
				position.row < start.row ||
				position.row > end.row ||
				position.column < start.column ||
				position.column > end.column
			)
				continue;
			firstCell ??= cell;
			cell.setAttribute('data-relrag-range-cell', '');
		}
		firstCell?.scrollIntoView({ block: 'center', inline: 'nearest' });
	};

	// Keep on upgrade. Only CSV uses a static table. ExcelPreview owns the live selection.
	$: if (!fileLoading && isCsv && fileContent !== null) {
		const range = previewTargetRange;
		void tick().then(() => (range ? focusSpreadsheetRange(range) : clearSpreadsheetRange()));
	}

	// RelRAG supplies the occurrence within the original document. Preserve the
	// sandbox and fragment navigation when carrying this over to a new Open WebUI.
	const getAnchoredHtml = (content: string, target: string | null, location = targetLocation) => {
		const parsed = new DOMParser().parseFromString(content, 'text/html');
		const targets = pageSearchTexts.length > 0 ? pageSearchTexts : target ? [target] : [];
		let element: HTMLElement | undefined | null;
		if (location?.type === 'flow') {
			element = parsed.getElementById('open-webui-citation-anchor');
		} else if (location?.type === 'text_block' && typeof location.quote === 'string') {
			element = findHtmlBlock(
				parsed.body, location.quote, Number(location.occurrence ?? 1), target ?? '', location.image_index
			);
		} else {
			element = targets.map((text) => findDocumentAnchor(parsed.body, text)).find(Boolean);
		}
		if (!element) return content;

		parsed.querySelectorAll('[autofocus]').forEach((node) => node.removeAttribute('autofocus'));
		parsed.getElementById('open-webui-citation-anchor')?.removeAttribute('id');
		element.id = 'open-webui-citation-anchor';
		element.tabIndex = -1;
		element.setAttribute('autofocus', '');
		element.style.outline = '3px solid #f59e0b';
		element.style.outlineOffset = '4px';
		element.style.borderRadius = '3px';
		element.style.scrollMarginBlock = '35vh';
		if (location?.type === 'text_block' || location?.type === 'flow') {
			element.style.setProperty('scroll-initial-target', 'nearest');
			element.style.scrollSnapAlign = 'center';
		}
		return `<!doctype html>${parsed.documentElement.outerHTML}`;
	};

	// Keep on upgrade. Some embedded browsers leave blob: frames blank. Let CSS
	// position the RelRAG quote in srcdoc without scripts or same-origin access.
	const anchoredFrame = (node: HTMLIFrameElement, html: string) => {
		const safe = DOMPurify.sanitize(html, { WHOLE_DOCUMENT: true, FORBID_TAGS: ['base', 'form', 'iframe'] });
		const content = injectCsp(safe, "default-src 'none'; style-src 'unsafe-inline'; img-src data:; font-src data:; base-uri 'none'");
		if (CSS.supports('scroll-initial-target', 'nearest')) {
			node.srcdoc = content;
			return;
		}
		// Older engines still need a fragment navigation for the initial scroll.
		const url = URL.createObjectURL(new Blob([content], { type: 'text/html;charset=utf-8' }));
		node.src = url + '#open-webui-citation-anchor';
		return { destroy: () => URL.revokeObjectURL(url) };
	};

	$: rect = targetLocation?.type === 'image_region' && Array.isArray(targetLocation.rect) &&
		targetLocation.rect.length === 4 && targetLocation.rect.every((n) => Number.isFinite(n) && n >= 0 && n <= 1)
			? targetLocation.rect as number[] : null;

	let serveUrl: string | null = null;
	let previewError = '';
	let previewPending = false;
	let previewGeneration = 0;
	const configurePreview = async (_key: string) => {
		const generation = ++previewGeneration;
		serveUrl = null;
		previewError = '';
		previewPending = false;
		if (!isHtml || !selectedFile || !target?.system) return;
		const path = selectedFile.replace(/^\//, '').split('/').map(encodeURIComponent).join('/');
		if (!target.selector.startsWith('template:')) {
			serveUrl = `${target.baseUrl}${target.context.chatId ? `/chats/${encodeURIComponent(target.context.chatId)}` : ''}/files/serve/${path}`;
			return;
		}
		previewPending = true;
		try {
			const result = await machineRequest<{ url: string }>(target, '/files/preview', {
				method: 'POST'
			});
			if (generation === previewGeneration) serveUrl = result.url + path;
		} catch (error) {
			if (generation === previewGeneration) previewError = String(error);
		} finally {
			if (generation === previewGeneration) previewPending = false;
		}
	};
	$: void configurePreview(
		JSON.stringify([isHtml, selectedFile, target?.baseUrl, target?.context])
	);
	onDestroy(() => previewGeneration++);

	$: csvRows =
		isCsv && fileContent
			? // Keep physical row numbers for RelRAG citations, including empty rows.
				parseCsv(fileContent, csvDelimiter)
			: [];
	$: csvHeader = csvRows.length > 0 ? csvRows[0] : [];
	$: csvBody = csvRows.length > 1 ? csvRows.slice(1) : [];
	$: csvTargetRange =
		isCsv && csvRows.length > 0
			? findSpreadsheetRange(
					csvRows,
					[anchorText, ...pageSearchTexts].filter(Boolean) as string[]
				)
			: null;

	// Retired errors: keep their translations.
	// $i18n.t('Invalid JSON')
	// $i18n.t('JSON parse error: {{error}}')
	// JSON parsing
	let parsedJson: unknown = undefined;

	$: if (isJson && fileContent !== null) {
		try {
			parsedJson = JSON.parse(fileContent);
		} catch (e) {
			parsedJson = undefined;
		}
	} else {
		parsedJson = undefined;
	}

	// Notebook parsing
	let parsedNotebook: Record<string, unknown> | null = null;

	$: if (isNotebook && fileContent !== null) {
		try {
			parsedNotebook = JSON.parse(fileContent);
		} catch {
			parsedNotebook = null;
		}
	} else {
		parsedNotebook = null;
	}

	export let showRaw = false;
	$: (selectedFile, (showRaw = false)); // reset to preview mode when switching files

	// Auto-switch to raw/editor mode for empty previewable files so the user
	// can start editing immediately instead of seeing a blank preview.
	$: if (fileContent !== null && fileContent.trim() === '' && (isCsv || isJson)) {
		showRaw = true;
	}

	let panzoomRef: PanzoomContainer;
	let pptxPreviewRef: PptxPreview;
	let imageZoomLevel = 1;
	$: svgPreview = isSvg && !showRaw && !searchTarget && !!fileContent;
	export const resetImageView = () => {
		panzoomRef?.reset();
		pptxPreviewRef?.resetView();
	};

	export const resetPdfView = () => {
		pdfPagesPreviewRef?.resetView();
	};
</script>

<div
	bind:this={previewRoot}
	class="flex-1 {fileImageUrl !== null ||
	svgPreview ||
	fileVideoUrl !== null ||
	fileDocxData !== null ||
	excelWorkbook !== null ||
	fileModelData !== null ||
	filePdfData !== null ||
	(fileOfficeSlides !== null && fileOfficeSlides.length > 0)
		? 'overflow-hidden'
		: 'overflow-y-auto'} min-h-0 min-w-0 relative h-full"
>
	<!-- File preview -->
	{#if fileLoading}
		<div class="flex items-center justify-center h-full">
			<Spinner className="size-3.5 text-base-400 dark:text-base-500" />
		</div>
	{:else if fileImageUrl !== null}
		<PanzoomContainer
			bind:this={panzoomRef}
			bind:zoomLevel={imageZoomLevel}
			className="w-full h-full flex items-center justify-center"
			options={{ zoomDoubleClickSpeed: 1 }}
		>
			{#if rect}
				<div class="relative max-w-full max-h-full" style="width: fit-content; height: fit-content;">
					<img src={fileImageUrl} alt={selectedFile ?? ''} draggable="false"
						class="block max-w-full" style="max-height: 60vh; width: auto;" />
					<span data-relrag-citation-target="true" class="absolute pointer-events-none ring-2 ring-amber-500 bg-amber-400/20"
						style:left={rect[0]*100+'%'} style:top={rect[1]*100+'%'}
						style:width={(rect[2]-rect[0])*100+'%'} style:height={(rect[3]-rect[1])*100+'%'}></span>
				</div>
			{:else}
			<img
				src={fileImageUrl}
				alt={selectedFile?.split('/').pop()}
				class="max-w-full max-h-full object-contain p-3"
				draggable="false"
			/>
			{/if}
		</PanzoomContainer>
	{:else if fileVideoUrl !== null}
		<div class="w-full h-full flex items-center justify-center bg-base-1000">
			<!-- svelte-ignore a11y-media-has-caption -->
			<video src={fileVideoUrl} controls class="w-full h-full object-contain">
				{$i18n.t('Your browser does not support the video tag.')}
			</video>
		</div>
	{:else if fileAudioUrl !== null}
		<div class="w-full h-full flex items-center justify-center p-6">
			<audio src={fileAudioUrl} controls class="w-full max-w-md">
				{$i18n.t('Your browser does not support the audio tag.')}
			</audio>
		</div>
	{:else if filePdfData !== null}
		<PdfPagesPreview
			bind:this={pdfPagesPreviewRef}
			data={filePdfData}
			bind:currentSlide
			{targetPage}
			singlePage={isPptx}
			citationRegion={targetPage && Array.isArray(targetLocation?.box)
				? { page: targetPage, box: targetLocation.box } : null}
			highlightQuotes={targetLocation?.type === 'pdf_page' && targetLocation.start !== undefined
				? [{ type: 'TextQuoteSelector', exact: String(targetLocation.quote),
					prefix: String(targetLocation.prefix), suffix: String(targetLocation.suffix),
					page: Number(targetLocation.page) }] : null}
			itemLabel={isPptx ? 'Slide' : 'Page'}
			listLabel={isPptx ? 'Slides' : 'Pages'}
			className="w-full h-full"
		/>
	{:else if fileModelData !== null}
		{#key fileModelData}
			{#await import('../../common/ModelPreview.svelte')}
				<div class="flex h-full items-center justify-center">
					<Spinner className="size-3.5 text-base-400 dark:text-base-500" />
				</div>
			{:then { default: ModelPreview }}
				<ModelPreview
					data={fileModelData}
					path={selectedFile ?? ''}
					loadResource={target?.baseUrl
						? async (path, signal) => {
								const result = await downloadFileBlob(target, path, signal);
								if (!result) throw new Error('Could not load model resource.');
								return result.blob;
							}
						: undefined}
				/>
			{:catch}
				<div
					class="flex h-full items-center justify-center p-4 text-center text-sm text-base-500 dark:text-base-400"
				>
					{$i18n.t('Preview failed')}
				</div>
			{/await}
		{/key}
	{:else if fileSqliteData !== null}
		<SqliteView data={fileSqliteData} />
	{:else if fileDocxData !== null}
		<DocxPreview
			data={fileDocxData}
			{targetPage}
			targetParagraph={docxTargetParagraph}
			targetTableRow={docxTargetTableRow}
			selection={targetLocation}
			{anchorText}
			{pageSearchTexts}
			className="w-full h-full"
		>
			<slot name="toolbar" slot="toolbar" />
		</DocxPreview>
	{:else if excelWorkbook !== null}
		<div class="office-preview h-full">
			<ExcelPreview workbook={excelWorkbook} bind:selectedSheet={selectedExcelSheet} {targetRange}>
				<slot name="toolbar" slot="toolbar" />
			</ExcelPreview>
		</div>
	{:else if fileOfficeSlides !== null && fileOfficeSlides.length > 0}
		<PptxPreview
			bind:this={pptxPreviewRef}
			slides={fileOfficeSlides}
			citationBox={Array.isArray(targetLocation?.box) ? targetLocation.box : null}
			bind:currentSlide
			{targetPage}
			className="w-full h-full"
		>
			<slot name="toolbar" slot="toolbar" />
		</PptxPreview>
	{:else if fileContent !== null}
		{#if searchTarget || showRaw}
			<div class="absolute inset-0">
				<FileCodeEditor
					{gitBaseContent}
					readOnly={readOnly || !onSave}
					{wrapLines}
					bind:this={fileCodeEditorRef}
					bind:value={codeValue}
					filePath={selectedFile}
					onSave={readOnly ? null : saveCodeFile}
					{searchTarget}
				/>
			</div>
		{:else if isHtml && !showRaw && (previewPending || previewError)}
			{#if previewError}<p role="alert">{previewError}</p>{:else}<Spinner />{/if}
		{:else if isHtml && !showRaw && serveUrl}
			{#if overlay}
				<div class="absolute top-0 start-0 end-0 bottom-0 z-10"></div>
			{/if}
			<iframe
				src={serveUrl}
				sandbox="{(allowScripts ?? $settings?.iframeSandboxAllowScripts ?? true)
					? 'allow-scripts'
					: ''}{($settings?.iframeSandboxAllowDownloads ?? true)
					? ' allow-downloads'
					: ''}{($settings?.iframeSandboxAllowForms ?? true)
					? ' allow-forms'
					: ''}{($settings?.iframeSandboxAllowSameOrigin ?? false) ? ' allow-same-origin' : ''}"
				class="w-full h-full border-none bg-base-0"
				title={$i18n.t('HTML Preview')}
			/>
		{:else if isHtml && !showRaw && (targetLocation?.type === 'text_block' || targetLocation?.type === 'flow')}
			<iframe use:anchoredFrame={getAnchoredHtml(fileContent, anchorText, targetLocation)}
				sandbox="" class="w-full h-full border-none bg-white" title={$i18n.t('HTML Preview')}></iframe>
		{:else if isHtml && !showRaw}
			{#if overlay}
				<div class="absolute top-0 start-0 end-0 bottom-0 z-10"></div>
			{/if}
			<iframe
			srcdoc={injectCsp(getAnchoredHtml(fileContent, anchorText), $config?.ui?.iframe_csp ?? '')}
				sandbox="{(allowScripts ?? $settings?.iframeSandboxAllowScripts ?? true)
					? 'allow-scripts'
					: ''}{($settings?.iframeSandboxAllowDownloads ?? true)
					? ' allow-downloads'
					: ''}{($settings?.iframeSandboxAllowForms ?? true)
					? ' allow-forms'
					: ''}{($settings?.iframeSandboxAllowSameOrigin ?? false) ? ' allow-same-origin' : ''}"
				class="w-full h-full border-none bg-base-0"
				title={$i18n.t('HTML Preview')}
			/>
		{:else if isMarkdown && !showRaw && onSave && !readOnly}
			{#key selectedFile}
				<MarkdownFileEditor
					bind:this={markdownEditorRef}
					bind:value={codeValue}
					path={selectedFile ?? ''}
					{target}
					{chatId}
					{readOnly}
					onSave={readOnly ? null : saveCodeFile}
				/>
			{/key}
		{:else if isMarkdown && !showRaw}
			{#key selectedFile}
				<MarkdownDocument
					content={codeValue}
					id={`file-${selectedFile}`}
					path={selectedFile ?? ''}
					{target}
					{chatId}
					{resourceVersion}
					{onLocalLink}
				/>
			{/key}
		{:else if isCsv && !showRaw && csvRows.length > 0}
			<div class="absolute inset-0 overflow-auto px-3 pb-3">
				<table class="csv-table text-xs font-mono border-collapse">
					<thead>
						<tr>
							<th class="csv-row-num">1</th>
							{#each csvHeader as cell, columnIndex}
								<th data-cell={spreadsheetCellAddress(columnIndex, 1)}>{cell}</th>
							{/each}
						</tr>
					</thead>
					<tbody>
						{#each csvBody as row, i}
							<tr>
								<td class="csv-row-num">{i + 2}</td>
								{#each row as cell, columnIndex}
									<td data-cell={spreadsheetCellAddress(columnIndex, i + 2)}>{cell}</td>
								{/each}
								<!-- Pad missing columns -->
								{#each Array(Math.max(0, csvHeader.length - row.length)) as _, padIndex}
									<td data-cell={spreadsheetCellAddress(row.length + padIndex, i + 2)}></td>
								{/each}
							</tr>
						{/each}
					</tbody>
				</table>
			</div>
		{:else if isNotebook && !showRaw && parsedNotebook}
			<div class="overflow-auto h-full">
				<NotebookView notebook={parsedNotebook} filePath={selectedFile ?? ''} {target} {readOnly} />
			</div>
		{:else if isJson && !showRaw && parsedJson !== undefined}
			<div class="overflow-auto h-full">
				<JsonTreeView data={parsedJson} />
			</div>
		{:else if isSvg && !showRaw && fileContent}
			{#key selectedFile}
				<PanzoomContainer
					bind:this={panzoomRef}
					bind:zoomLevel={imageZoomLevel}
					className="svg-preview w-full h-full flex items-center justify-center p-3"
					options={{ zoomDoubleClickSpeed: 1 }}
				>
					{@html sanitizeSvg(fileContent)}
				</PanzoomContainer>
			{/key}
		{:else}
			<div class="absolute inset-0">
				<FileCodeEditor
					{gitBaseContent}
					readOnly={readOnly || !onSave}
					{wrapLines}
					bind:this={fileCodeEditorRef}
					bind:value={codeValue}
					filePath={selectedFile}
					onSave={readOnly ? null : saveCodeFile}
				/>
			</div>
		{/if}
	{:else}
		<div class="flex h-full items-center justify-center p-4 text-center text-xs text-base-400">
			{$i18n.t('Could not read file.')}
		</div>
	{/if}

	{#if !fileLoading && (fileImageUrl !== null || svgPreview)}
		<div
			class="absolute bottom-3 left-1/2 z-10 flex -translate-x-1/2 items-center gap-0.5 rounded-lg border border-base-200/60 bg-base-0/90 px-1 py-0.5 shadow-lg backdrop-blur-sm dark:border-base-700/60 dark:bg-base-850/90"
		>
			<!-- Pinch covers in/out on coarse pointers; reset has no gesture, so it stays -->
			<button
				type="button"
				class="inline-flex h-7 min-w-7 shrink-0 items-center justify-center rounded-md p-1.5 text-base-500 transition hover:bg-base-100 dark:text-base-400 dark:hover:bg-base-800 {($settings?.highContrastMode ??
				false)
					? ''
					: 'pointer-coarse:hidden'}"
				on:click={() => panzoomRef?.zoomOut()}
				aria-label={$i18n.t('Zoom out')}
			>
				<svg
					xmlns="http://www.w3.org/2000/svg"
					viewBox="0 0 20 20"
					fill="currentColor"
					class="size-3.5"
				>
					<path
						fill-rule="evenodd"
						d="M4 10a.75.75 0 0 1 .75-.75h10.5a.75.75 0 0 1 0 1.5H4.75A.75.75 0 0 1 4 10Z"
						clip-rule="evenodd"
					/>
				</svg>
			</button>
			<button
				type="button"
				class="h-7 min-w-12 shrink-0 rounded-md px-1.5 py-1 text-center text-[0.6875rem] font-normal tabular-nums text-base-500 transition hover:bg-base-100 dark:text-base-400 dark:hover:bg-base-800"
				on:click={() => panzoomRef?.reset()}
				aria-label={$i18n.t('Reset zoom')}
			>
				{Math.round(imageZoomLevel * 100)}%
			</button>
			<button
				type="button"
				class="inline-flex h-7 min-w-7 shrink-0 items-center justify-center rounded-md p-1.5 text-base-500 transition hover:bg-base-100 dark:text-base-400 dark:hover:bg-base-800 {($settings?.highContrastMode ??
				false)
					? ''
					: 'pointer-coarse:hidden'}"
				on:click={() => panzoomRef?.zoomIn()}
				aria-label={$i18n.t('Zoom in')}
			>
				<svg
					xmlns="http://www.w3.org/2000/svg"
					viewBox="0 0 20 20"
					fill="currentColor"
					class="size-3.5"
				>
					<path
						d="M10.75 4.75a.75.75 0 0 0-1.5 0v4.5h-4.5a.75.75 0 0 0 0 1.5h4.5v4.5a.75.75 0 0 0 1.5 0v-4.5h4.5a.75.75 0 0 0 0-1.5h-4.5v-4.5Z"
					/>
				</svg>
			</button>
			<slot name="toolbar" />
		</div>
	{/if}
</div>

<style>
	/* Cited cells keep their contrast over striped rows, sticky headers and hover backgrounds. */
	.office-preview :global([data-relrag-range-cell]),
	.csv-table :global([data-relrag-range-cell]) {
		color: #451a03 !important;
		background-color: #fef3c7 !important;
		background-image: none !important;
		box-shadow: inset 0 0 0 1px #b45309;
	}
	:global(.dark) .office-preview :global([data-relrag-range-cell]),
	:global(.dark) .csv-table :global([data-relrag-range-cell]) {
		color: #fef3c7 !important;
		background-color: #54370f !important;
		box-shadow: inset 0 0 0 1px #fbbf24;
	}

	.csv-table {
		font-size: 0.7rem;
		line-height: 1.4;
	}
	.csv-table th,
	.csv-table td {
		padding: 0.25rem 0.5rem;
		text-align: left;
		white-space: nowrap;
		border: 1px solid rgba(128, 128, 128, 0.15);
	}
	.csv-table thead th {
		position: sticky;
		top: 0;
		background: color-mix(in oklab, var(--color-base-100) 95%, transparent);
		backdrop-filter: blur(4px);
		font-weight: 600;
		color: var(--color-base-700);
		border-bottom: 2px solid rgba(128, 128, 128, 0.25);
		z-index: 1;
	}
	:global(.dark) .csv-table thead th {
		background: color-mix(in oklab, var(--color-base-800) 95%, transparent);
		color: var(--color-base-300);
	}
	.csv-table tbody tr:nth-child(even) {
		background: rgba(128, 128, 128, 0.04);
	}
	.csv-table tbody tr:hover {
		background: rgba(59, 130, 246, 0.06);
	}
	:global(.dark) .csv-table tbody tr:hover {
		background: rgba(59, 130, 246, 0.1);
	}
	.csv-table td {
		color: var(--color-base-700);
	}
	:global(.dark) .csv-table td {
		color: var(--color-base-300);
	}
	.csv-row-num {
		color: var(--color-base-500);
		font-size: 0.6rem;
		text-align: right !important;
		user-select: none;
		width: 1px;
		padding-right: 0.375rem !important;
	}
	:global(.dark) .csv-row-num {
		color: var(--color-base-600);
	}
	/* DOCX / generic office styles */
	:global(.office-preview img) {
		max-width: 100%;
		height: auto;
	}
	:global(.office-preview h1) {
		font-size: 1.5rem;
		font-weight: 700;
		margin: 0.75em 0 0.5em;
	}
	:global(.office-preview h2) {
		font-size: 1.25rem;
		font-weight: 600;
		margin: 0.75em 0 0.5em;
	}
	:global(.office-preview h3) {
		font-size: 1.1rem;
		font-weight: 600;
		margin: 0.5em 0 0.25em;
	}
	:global(.office-preview p) {
		margin: 0.25em 0;
	}
	:global(.office-preview ul),
	:global(.office-preview ol) {
		padding-left: 1.5em;
		margin: 0.5em 0;
	}
</style>
