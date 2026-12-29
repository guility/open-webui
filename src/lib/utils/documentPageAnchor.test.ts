import { describe, expect, it } from 'vitest';
import { findDocumentPage } from './documentPageAnchor';

describe('PDF citation page matching', () => {
	it('uses a section number from citation context when page metadata is missing', () => {
		const pages = [
			'Цифровизация и информационные технологии. Текущее состояние и приоритеты развития.',
			'01 ЦТ и ИТ в цифрах. Бюджет и численность.',
			'08 Производство. Графики составляются вручную.',
			'09 ЦТ и ИТ. Искусственный интеллект и роботизация.'
		];

		expect(
			findDocumentPage(pages, [
				'Раздел, непосредственно об ИИ (раздел 09)',
				'Цифровизация и информационные технологии. Текущее состояние и приоритеты развития.'
			])
		).toBe(4);
	});

	it('prefers an exact passage over a broader source excerpt', () => {
		const pages = [
			'Цифровизация и информационные технологии. Текущее состояние и приоритеты развития.',
			'Проверки ИБ проводятся регулярно. Пентесты проводятся ежегодно.',
			'09 ЦТ и ИТ. Искусственный интеллект и роботизация.'
		];

		expect(
			findDocumentPage(pages, [
				'Проверки информационной безопасности проводятся регулярно. Пентесты проводятся ежегодно.',
				'Цифровизация и информационные технологии. Текущее состояние и приоритеты развития.'
			])
		).toBe(2);
	});

	it('returns null when no page has enough matching text', () => {
		expect(
			findDocumentPage(['Обзор цифровизации.', 'Развитие инфраструктуры.'], ['несвязанный текст'])
		).toBe(null);
	});
});
