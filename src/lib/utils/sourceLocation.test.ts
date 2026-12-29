import { describe, expect, it } from 'vitest';
import { getSourcePage, parseSourceLocation } from './sourceLocation';

describe('RelRAG source locations', () => {
	it.each([
		{ type: 'pdf_page', page: 0 },
		{ type: 'pptx_slide', slide: '3' },
		{ type: 'docx_paragraph', paragraph: 2.5 },
		{ type: 'docx_table_row', row: -1 },
		{ type: 'text_block', block: 1, occurrence: 0 },
		{ type: 'spreadsheet_range', sheet: 'Data', range: 'B5:A2' },
		{ type: 'spreadsheet_range', sheet: '', range: 'A1' },
		{ type: 'spreadsheet_range', sheet: 'Data', range: 'B2:' },
		{ type: 'spreadsheet_range', sheet: 'Data', range: 'A1048577' },
		{ type: 'spreadsheet_range', sheet: 'Data', range: 'XFE1' },
		{ type: 'image_region', frame: 1, rect: [0.5, 0, 0.4, 1] }
	])('rejects broken coordinates %j', (location) => {
		expect(parseSourceLocation({ version: 1, ...location })).toBeNull();
	});

	it('preserves the physical PDF page even if the printed number differs', () => {
		expect(getSourcePage(parseSourceLocation({ version: 1, type: 'pdf_page', page: 10, label: '09' }))).toBe(10);
	});

	it('accepts a versioned PDF page from object metadata', () => {
		const location = parseSourceLocation({ version: 1, type: 'pdf_page', page: 9 });

		expect(getSourcePage(location)).toBe(9);
	});

	it('accepts a versioned slide location serialized as JSON', () => {
		const location = parseSourceLocation('{"version":1,"type":"pptx_slide","slide":3}');

		expect(getSourcePage(location)).toBe(3);
	});

	it('does not interpret unsupported locations as pages', () => {
		const location = parseSourceLocation({
			version: 1,
			type: 'spreadsheet_range',
			sheet: 'Study notes',
			range: 'B7:D7'
		});

		expect(getSourcePage(location)).toBeNull();
	});

	it('rejects an unknown contract version', () => {
		expect(parseSourceLocation({ version: 2, type: 'pdf_page', page: 9 })).toBeNull();
	});

	it('keeps unsupported location types on the legacy text fallback', () => {
		expect(parseSourceLocation({ version: 1, type: 'unknown', anchor: 'section-7' })).toBeNull();
	});
});
