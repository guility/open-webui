import { describe, expect, it, vi } from 'vitest';
import { citationExtension } from './marked/citation-extension';
import {
	prepareCitationSources,
	hasCitationPreview,
	getCitationPreview,
	getCitationTab,
	resolveCitation,
	getCitationFile,
	getCitationSourceKey
} from './citationSource';

describe('native citation rendering', () => {
	it('opens the cited block within the referenced RelRAG file, even with nonsequential ids', () => {
		const citation = (number: number, file: string, block: number, kb = 'kb') => ({
			number,
			document: [`block ${block}`],
			metadata: [{
				citation_key: `${kb}:${file}:${number}`,
				file_id: file,
				knowledge_id: kb,
				location: { version: 1, type: 'text_block', block }
			}]
		});
		const header = citation(1, 'file', 1);
		const target = citation(17, 'file', 5);
		const items = [header, citation(5, 'other', 5), citation(6, 'file', 5, 'other'), target];
		expect(resolveCitation(items, '1#5')).toBe(target);
		expect(resolveCitation(items, '1#9')).toBe(header);
		expect(resolveCitation(items, '1#page')).toBe(header);
		expect(resolveCitation(items, 1)).toBe(header);
		expect(resolveCitation(items, '17')).toBe(target);
		expect(resolveCitation(items, '2#5')).toBeUndefined();
		// A long caption can produce multiple chunks at the same original block.
		expect(resolveCitation([...items, citation(18, 'file', 5)], '1#5')).toBe(target);
		const native = { ...header, paragraphs: [[{ id: 5 }]] };
		expect(resolveCitation([native, target], '1#5')).toBe(native);
	});

	const metadata = ['a:2', 'a:3', 'b:2', 'a:2'].map((key) => ({
		citation_key: key,
		source: key,
		name: 'table.xlsx',
		source_file_name: 'table.xlsx',
		knowledge_id: 'kb',
		file_id: key[0],
		location: { version: 1, type: 'spreadsheet_range', sheet: 'Data', range: 'A' + key[2] }
	}));

	it('routes anchored files to the viewer without intercepting native file or web previews', () => {
		expect(hasCitationPreview(metadata[0])).toBe(true);
		expect(hasCitationPreview({ file_id: 'b', knowledge_id: 'kb', location: {} })).toBe(true);
		expect(hasCitationPreview({ file_id: 'b', name: 'memo.txt' })).toBe(false);
		expect(hasCitationPreview({ source: 'https://example.test' })).toBe(false);
		expect(hasCitationPreview({ citation_key: 'b:2' })).toBe(false);
	});

	it('reuses the file tab but passes only the clicked RelRAG passage on each open', () => {
		const tab = (i: number) => getCitationTab({ metadata: [metadata[i]], document: ['same'] });
		const first = tab(0)!;
		expect(first.title).toBe('table.xlsx');
		expect(first.file.id).toBe('a');
		expect(tab(1)?.file.id).toBe(first.file.id);
		expect(tab(1)?.file.citation.metadata[0].location).toEqual(metadata[1].location);
		expect(tab(0)?.file).not.toBe(first.file);
		expect(tab(2)?.file.id).toBe('b');
		expect(getCitationTab({ metadata: [{ file_id: 'a', name: 'ordinary.pdf' }] })).toBeNull();
		expect(getCitationTab({ metadata: [{ source: 'https://example.test' }] })).toBeNull();
	});

	it('leaves current passages, ordinary attachments, web and tool sources intact', () => {
		const sources = [
			{ metadata, document: metadata.map(() => 'identical') },
			{ document: [''], metadata: [{ file_id: 'file', source: 'memo.txt', name: 'memo.txt' }] },
			{ document: ['page'], metadata: [{ source: 'https://example.org', name: 'page' }] },
			{ document: ['result'], source: { type: 'tool', id: 'tool', name: 'tool' } }
		];
		const view = prepareCitationSources(sources);
		expect(view.sources).toBe(sources);
		expect(view.formatLegacyCitations).toBeUndefined();
		expect(citationExtension().tokenizer('[1][2, 3#ref]')?.citationIdentifiers).toEqual([
			'1',
			'2',
			'3#ref'
		]);
	});

	it('repairs saved keys without overwriting history, merging names or matching text', () => {
		const saved = metadata.map((item) => ({ ...item, source: 'table.xlsx', name: 'kb' }));
		const view = prepareCitationSources([{ document: saved.map(() => 'same'), metadata: saved }]);
		const rows = view.sources[0].metadata!;
		expect([...new Set(rows.map((row) => row.source))]).toEqual(['a:2', 'a:3', 'b:2']);
		expect(rows.map((row) => row.name)).toEqual(saved.map(() => 'table.xlsx'));
		expect(rows[1].location).toEqual(metadata[1].location);
		expect(rows[2].file_id).toBe('b');
		expect(view.formatLegacyCitations).toBeUndefined();
		expect(saved[0]).toMatchObject({ name: 'kb', source: 'table.xlsx' });
	});

	it('resolves duplicate legacy numbers inside nested formatting and preserves later sources', () => {
		const labels = ['clinical trial endpoints', 'clinical review results'];
		const view = prepareCitationSources([
			{
				document: labels,
				metadata: labels.map((_, i) => ({
					knowledge_id: 'kb',
					file_id: String(i),
					source_file_name: 'same.docx'
				}))
			},
			{ document: ['other'], metadata: [{ source: 'https://example.org' }] }
		]);
		const format = view.formatLegacyCitations!;
		expect(format('| **clinical trial endpoints [1]** |')).toBe(
			'| **clinical trial endpoints [1]** |'
		);
		expect(format('- *clinical review results [1#part][2]*')).toBe(
			'- *clinical review results [2#part][3]*'
		);
		expect(format('clinical review results [1, 2]')).toBe('clinical review results [2, 3]');
		expect(format('clinical trial endpoints [1]. clinical review results [1]')).toBe(
			'clinical trial endpoints [1]. clinical review results [2]'
		);
	});
});

describe('opening a file citation', () => {
	const citation = (name: string, location: unknown) => ({
		document: ['Complete passage ' + 'x'.repeat(200)],
		metadata: [
			{ file_id: 'id', citation_key: 'kb:id:1', source_file_name: name, page: 3, location }
		]
	});

	it('keeps ordinary files, notes, tools and web results on the native preview', () => {
		const load = vi.fn();
		for (const type of ['file', 'note', 'tool', 'web']) {
			expect(
				getCitationPreview(
					{
						source: { type },
						document: ['excerpt'],
						metadata: [{ file_id: 'id', name: 'report.pdf' }]
					},
					load
				)
			).toBeNull();
		}
		expect(
			getCitationPreview(
				{
					document: ['ordinary result'],
					metadata: [{ file_id: 'file', name: 'local.pdf', location: { page: 7 } }]
				},
				load
			)
		).toBeNull();
		expect(load).not.toHaveBeenCalled();
	});

	it('uses the exact physical page even if the printed number differs', () => {
		const target = getCitationPreview(
			citation('x.pdf', '{"version":1,"type":"pdf_page","page":10}'),
			vi.fn()
		);
		expect(target).toMatchObject({ targetPage: 10, invalidLocation: false, anchorText: null });
	});

	it.each(['bad json', { version: 1, type: 'pdf_page', page: -1 }, null])(
		'reports invalid location %j without guessing a page or a search phrase',
		(value) => {
			const preview = getCitationPreview(citation('x.pdf', value), vi.fn());
			expect(preview).toMatchObject({
				invalidLocation: true,
				targetLocation: null,
				targetPage: null,
				anchorText: null,
				pageSearchTexts: []
			});
		}
	);

	it.each([
		['a.html', { type: 'text_block', block: 10 }],
		['b.HTM', { type: 'text_block', block: 15 }],
		['c.docx', { type: 'docx_paragraph', paragraph: 7 }]
	])('checks the whole passage for %s', (name, location) => {
		const source = citation(name, { version: 1, quote: 'short', ...location });
		expect(getCitationPreview(source, vi.fn())?.anchorText).toBe(source.document[0]);
	});

	it('uses Word paragraph coordinates for image descriptions without matching synthetic text', () => {
		const location = { version: 1, type: 'docx_paragraph', paragraph: 3, image: true };
		const preview = getCitationPreview(citation('chart.docx', location), vi.fn());
		expect(preview?.anchorText).toBeNull();
		expect(preview?.targetLocation).toEqual(location);
	});

	it('opens an OCR scan at the Word paragraph even though its text is absent from the DOM', () => {
		const location = { version: 1, type: 'docx_paragraph', paragraph: 2, ocr: true };
		const preview = getCitationPreview(citation('scan.docx', location), vi.fn());
		expect(preview?.anchorText).toBeNull();
		expect(preview?.targetLocation).toEqual(location);
	});

	it('uses the supplied file name without loading file metadata', async () => {
		const load = vi.fn();
		const file = await getCitationFile(
			{ citation_key: 'kb:id:1', file_id: 'id', name: 'book.xlsx', source_file_name: 'book.xlsx' },
			load
		);
		expect(load).not.toHaveBeenCalled();
		expect(file).toMatchObject({ id: 'id', filename: 'book.xlsx', meta: { relrag_managed: true } });
	});

	it('only looks up the selected unnamed legacy file', async () => {
		const load = vi.fn().mockResolvedValue({ filename: 'report.pdf' });
		const file = await getCitationFile({ file_id: 'id', knowledge_id: 'kb', location: {} }, load);
		expect(load).toHaveBeenCalledTimes(1);
		expect(load).toHaveBeenCalledWith('id');
		expect(file).toMatchObject({
			id: 'id',
			filename: 'report.pdf',
			meta: { relrag_managed: true }
		});
	});
});

describe('citation source identity and labels', () => {
	it('groups a citation by its Open WebUI Knowledge ID', () => {
		expect(
			getCitationSourceKey(
				{
					knowledge_id: 'knowledge-id',
					file_id: 'owui-file-id',
					source: 'slide.html'
				},
				{ source: { id: 'relrag-document-id' } }
			)
		).toBe('knowledge-id');
	});

	it('uses the file name for the inline label instead of the Knowledge name', () => {
		expect(
			prepareCitationSources([
				{
					source: { id: 'knowledge-id', name: 'RelRAG local LiteLLM' },
					document: ['Text from the answer slide.'],
					metadata: [
						{
							knowledge_id: 'knowledge-id',
							file_id: 'html-file-id',
							name: 'RelRAG local LiteLLM',
							source_file_name: 'Слайд ИИ - ответный.html'
						}
					]
				}
			]).sources[0].metadata?.[0].name
		).toBe('Слайд ИИ - ответный.html');
	});

	it('resolves repeated citation numbers to the document matching the cited passage', () => {
		const sources = [
			{
				source: { id: 'knowledge-id', name: 'Clinical evidence', type: 'collection' },
				document: [
					'CLASMOD-AI was used to classify clinical medicine applications in the systematic review.',
					'NCT06533527 is a phase 2 clinical trial evaluating a GLP-1 receptor agonist.'
				],
				metadata: [
					{
						knowledge_id: 'knowledge-id',
						file_id: 'docx-id',
						source_file_name: 'Morone-2025-AI-clinical-medicine.docx'
					},
					{
						knowledge_id: 'knowledge-id',
						file_id: 'xlsx-id',
						source_file_name: 'ClinicalTrials-GLP1-registry-census.xlsx'
					}
				]
			}
		];

		const view = prepareCitationSources(sources);
		const review = 'The review describes CLASMOD-AI for clinical medicine applications [1].';
		const trial = 'Trial NCT06533527 evaluates a GLP-1 receptor agonist [1].';
		expect(view.formatLegacyCitations!(review + '\n\n' + trial)).toBe(
			review + '\n\n' + trial.replace('[1]', '[2]')
		);
		expect(view.sources[0].metadata?.map((item) => item.name)).toEqual([
			'Morone-2025-AI-clinical-medicine.docx',
			'ClinicalTrials-GLP1-registry-census.xlsx'
		]);
	});

	it('maps an out-of-range inline reference to the document matching its passage', () => {
		const answer =
			'Ключевой посыл: тезисы Deck верны как факты, но это не проблемы — программе менее 6 месяцев [3].';
		const view = prepareCitationSources([
			{
				source: { id: 'knowledge-id', name: 'RelRAG local LiteLLM' },
				document: [
					'Тезисы Deck верны как факты, но это не проблемы: программе менее 6 месяцев. Первый год строит платформу и сервисы для всех.',
					'Год 2 посвящён обучению и росту зрелости.',
					'PDF сообщает о проектах и текущих проблемах цифровизации.'
				],
				metadata: [
					{
						knowledge_id: 'knowledge-id',
						file_id: 'html-file-id',
						source_file_name: 'Слайд ИИ - ответный.html'
					},
					{
						knowledge_id: 'knowledge-id',
						file_id: 'html-file-id',
						source_file_name: 'Слайд ИИ - ответный.html'
					},
					{
						knowledge_id: 'knowledge-id',
						file_id: 'pdf-file-id',
						source_file_name: 'Статус ИИ.pdf'
					}
				]
			}
		]);

		expect(view.formatLegacyCitations!(answer)).toBe(answer.replace('[3]', '[1]'));
		expect(view.sources[0].metadata?.[0].name).toBe('Слайд ИИ - ответный.html');
	});

	it('keeps the source fallback for legacy citations without Knowledge or file IDs', () => {
		expect(
			getCitationSourceKey({ source: 'legacy-source' }, { source: { id: 'document-id' } })
		).toBe('legacy-source');
	});
});

it('keeps numbered passages separate despite repeated names, KB and context', () => {
	const metadata = ['row2', 'row3', 'pdf'].map((id, i) => ({
		citation_key: 'kb:' + id,
		knowledge_id: 'kb',
		file_id: i === 2 ? 'pdf' : 'sheet',
		source_file_name: i === 2 ? 'file.pdf' : 'file.xlsx'
	}));
	const sources = [{ metadata, document: ['same', 'same', 'same'] }];
	const view = prepareCitationSources(sources);
	expect(view.formatLegacyCitations).toBeUndefined();
	const labels = view.sources[0].metadata!.map((item) => item.name);
	expect(labels).toEqual(['file.xlsx', 'file.xlsx', 'file.pdf']);
	const ids = citationExtension().tokenizer('[1][2][3]')!.ids;
	expect(ids.map((id) => labels[id - 1])).toEqual(labels);
	expect(labels[3]).toBeUndefined();
});
