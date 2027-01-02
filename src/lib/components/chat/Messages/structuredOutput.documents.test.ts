import { describe, expect, it } from 'vitest';
import { buildOutputDisplayItems } from './structuredOutput';
import { documentPreview } from './documentPreview';

function cards(name: string, result: unknown) {
	return buildOutputDisplayItems([
		{ type: 'function_call', call_id: 'c', name, arguments: '{"format":"docx"}', status: 'completed' },
		{ type: 'function_call_output', call_id: 'c', output: [{ type: 'input_text', text: JSON.stringify(result) }] }
	]).filter((item) => item.type === 'file');
}

describe('saved document cards', () => {
	const file = {
		type: 'file',
		source: 'open_webui',
		name: 'Сводка.docx',
		path: '/api/v1/files/uuid/content',
		displayed: true,
		exists: true
	};
	it('displays a native download once without an additional model call', () => {
		expect(cards('create_document', file)).toMatchObject([{ item: file }]);
		expect(cards('display_file', file)).toMatchObject([{ item: file }]);
	});
	it('keeps the bibliography available on cards after chat history is loaded', () => {
		const image = { ...file, name: 'Схема.png', bibliography: true };
		expect(cards('create_document', image)).toMatchObject([{ item: image }]);
		expect(cards('display_file', image)).toMatchObject([{ item: image }]);
	});
	it('does not show an error or an unrelated result as a download', () => {
		expect(cards('create_document', { error: 'denied' })).toHaveLength(0);
		expect(cards('other', file)).toHaveLength(0);
	});
});


it('shows the draft body and attachment names without MIME data', () => {
	const preview = documentPreview('eml',
		'Subject: Сводка\r\nContent-Type: multipart/mixed; boundary="part"\r\n\r\n' +
		'--part\r\nContent-Type: text/plain; charset="utf-8"\r\n\r\nТекст\r\n--part\r\n' +
		'Content-Disposition: attachment; filename="example.pdf"\r\n\r\nBASE64\r\n--part--');
	expect(preview).toContain('Сводка');
	expect(preview).toContain('Текст');
	expect(preview).toContain('example.pdf');
	expect(preview).not.toContain('BASE64');
});

it('unfolds calendar text, ignoring time zone component dates', () => {
	const preview = documentPreview('ics',
		'DTSTART:19701001\r\nBEGIN:VEVENT\r\nDTSTART;TZID=Europe/Moscow:20270304T110000\r\n' +
		'SUMMARY:Прове\r\n рка\r\nEND:VEVENT\r\n');
	expect(preview).toBe('Проверка\n\n04.03.2027 11:00 Europe/Moscow');
});
