import { describe, expect, it } from 'vitest';
import { findSpreadsheetRange } from './spreadsheetAnchor';

describe('spreadsheet citation ranges', () => {
	it('returns the populated cells in the matching row', () => {
		const rows = [
			['Название', 'Статус', 'Выполнение', ''],
			['Внедрение ИИ', 'В работе', 75, '']
		];

		expect(findSpreadsheetRange(rows, ['Внедрение ИИ выполнено на 75 процентов'])).toBe('A2:C2');
	});

	it('accounts for worksheet offsets when returning the range', () => {
		expect(
			findSpreadsheetRange([['ИИ и роботизация', '2 из 6']], ['ИИ и роботизация охватывает 2 из 6'], 8, 3)
		).toBe(
			'C8:D8'
		);
	});

	it('returns null when no row matches', () => {
		expect(findSpreadsheetRange([['Обычная строка']], ['совсем другое'])).toBe(null);
	});
});
