import { describe, expect, it } from 'vitest';
import {
	documentContainsAnchorText,
	transcriptBlocks,
	findAnchorSpan,
	findHtmlBlock,
	findDocumentAnchor,
	getCitationAnchorText,
	verifiedParagraphIndex
} from './documentAnchor';

describe('citation document anchors', () => {
	it('keeps original block positions while showing only embedded raster images', () => {
		const image = 'data:image/png;base64,QUJDRA==';
		const lines = [
			'# Meeting', '[s]: ' + image, '', '[00:12] ![One][S]',
			'![Two](' + image + ')', '<img alt="Three" src="' + image + '">',
			image, '![ignored](https://example.invalid/file)', 'data:image/svg+xml;base64,QUJD'
		];
		const blocks = transcriptBlocks(lines.join('\r\n'));
		expect(blocks).toHaveLength(8);
		expect(blocks[1]).toEqual(['[s]']);
		expect(blocks[2]).toEqual(['[00:12] ', { src: image, alt: 'One' }]);
		expect(blocks[3]).toEqual([{ src: image, alt: 'Two' }]);
		expect(blocks[4]).toEqual([{ src: image, alt: 'Three' }]);
		expect(blocks[5]).toEqual([{ src: image, alt: '' }]);
		expect(blocks.slice(-2)).toEqual(lines.slice(-2).map((line) => [line]));
	});
	it('keeps surrounding text and matches repeated references after the picture', () => {
		const image = 'data:image/jpeg;base64,AAAA';
		expect(transcriptBlocks('before ![s][] after ![s]\n[s]: ' + image)[0]).toEqual([
			'before ', { src: image, alt: 's' }, ' after ', { src: image, alt: 's' }
		]);
	});
	it('positions a generated caption at its embedded image even if the DOM has no caption', () => {
		const nodes = [{ textContent: '' }, { textContent: '' }];
		const root = { querySelectorAll: () => nodes } as unknown as ParentNode;
		expect(findHtmlBlock(root, 'generated', 1, '', 2)).toBe(nodes[1]);
		expect(findHtmlBlock(root, 'generated', 1, '', 3)).toBeNull();
	});
	it('counts exact HTML blocks, ignoring substring matches and their parent containers', () => {
		const nodes = ['Архив ANI', 'ANI', 'Ошибка ANI', 'ANI'].map((textContent) => ({
			textContent, contains: () => false
		}));
		const wrapper = { textContent: 'ANI', contains: (item: unknown) => item === nodes[1] };
		const root = { querySelectorAll: () => [wrapper, ...nodes] } as unknown as ParentNode;
		expect(findHtmlBlock(root, 'ANI', 1)).toBe(nodes[1]);
		expect(findHtmlBlock(root, 'ANI', 2)).toBe(nodes[3]);
		expect(findHtmlBlock(root, 'ANI', 3)).toBeNull();
	});

	it('uses the passage to distinguish HTML blocks with the same truncated quote', () => {
		const quote = 'a'.repeat(180);
		const nodes = ['one', 'two'].map((suffix) => ({ textContent: quote + suffix, contains: () => false }));
		const root = { querySelectorAll: () => nodes } as unknown as ParentNode;
		expect(findHtmlBlock(root, quote, 1, quote + 'two')).toBe(nodes[1]);
		expect(findHtmlBlock(root, quote, 1)).toBeNull();
	});

	it('finds the smallest document section containing the indexed passage', () => {
		const exactSection = {
			textContent:
				'Тезисы: ключевые направления развития. На первом слайде представлены цели и сроки проекта.',
			style: {}
		};
		const wholeDocument = {
			textContent: `Введение. ${exactSection.textContent} Следующий раздел содержит другие сведения.`,
			style: {}
		};
		const root = {
			querySelectorAll: () => [wholeDocument, exactSection]
		} as unknown as ParentNode;

		expect(
			findDocumentAnchor(
				root,
				'Тезисы — ключевые направления развития; на первом слайде представлены цели и сроки проекта.'
			)
		).toBe(exactSection);
	});

	it('keeps the original UTF-16 range of the strongest phrase across mixed separators', () => {
		const prefix = '📄  Пояснение: ';
		const quote = 'ИТОГИ\t(этапа) — 42\nдня';
		const texts = ['Итоги этапа 42', prefix + quote + '. Другой текст.'];
		const match = findAnchorSpan(texts, 'Итоги этапа 42 дня');
		expect(match).toEqual({ index: 1, start: prefix.length, end: prefix.length + quote.length });
	});

	it('allows clipped words at passage edges but never skips a word inside the phrase', () => {
		const texts = ['prefix middle extra suffix', 'prefix [middle] suffix'];
		expect(findAnchorSpan(texts, 'fix (middle) suf')).toEqual({ index: 1, start: 3, end: 19 });
		expect(findAnchorSpan(texts, 'fix mid suf')).toBeNull();
	});

	it('matches citation text against normalized spreadsheet text', () => {
		expect(
			documentContainsAnchorText(
				'Показатели; средний срок ответа — 12 рабочих дней',
				'Показатели: средний срок ответа — 12 рабочих дней'
			)
		).toBe(true);
	});

	it('does not select a section when the citation passage is absent', () => {
		const root = {
			querySelectorAll: () => [{ textContent: 'Текст другого раздела.' }]
		} as unknown as ParentNode;

		expect(findDocumentAnchor(root, 'Уникальный фрагмент цитаты отсутствует')).toBeNull();
	});

	it('prefers a quoted passage from the clicked answer sentence over the full retrieved chunk', () => {
		const indexedText =
			'Тезисы Deck верны как факты. 4 сервиса: Chat/Work · Перевод РД · Протоколы ВКС · ИИ на своём ПК. Инфраструктура в пром. эксплуатации: нагрузка ×8–×12 от плана.';

		expect(
			getCitationAnchorText(
				'Слайд указывает: «4 сервиса: Chat/Work · Перевод РД · Протоколы ВКС · ИИ на своём ПК».',
				indexedText
			)
		).toBe('4 сервиса: Chat/Work · Перевод РД · Протоколы ВКС · ИИ на своём ПК');
	});

	it('uses the longer matching claim when a shorter quote points to another section', () => {
		const context =
			'HTML-слайд — прямой ответ на тезис «Востребованность сервисов неясна». Ключевой посыл: тезисы Deck верны как факты, но это не проблемы — программе менее 6 месяцев.';
		const indexedText =
			'Тезисы Deck верны как факты, но это не проблемы: программе менее 6 месяцев. В разделе тезисов Deck сказано: «Востребованность сервисов неясна».';

		expect(getCitationAnchorText(context, indexedText)).toBe(context);
	});
});

it('checks the cited Word paragraph after a layout shift and keeps duplicate ordinals', () => {
	const blocks = ['first', 'Data extraction strategy.', 'Lastly, we implemented a tool.', 'first'];
	expect(verifiedParagraphIndex(blocks, 1, 'we implemented a tool')).toBe(2);
	expect(verifiedParagraphIndex(blocks, 3, 'first')).toBe(3);
	expect(verifiedParagraphIndex(blocks, 2, 'absent')).toBe(-1);
});
