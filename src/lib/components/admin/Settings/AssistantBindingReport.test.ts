import { render } from 'svelte/server';
import { readable } from 'svelte/store';
import { expect, it, vi } from 'vitest';
import AssistantBindingReport from './AssistantBindingReport.svelte';
import type { AssistantBindings } from '$lib/apis/knowledge/reindex';
import ru from '$lib/i18n/locales/ru-RU/translation.json';
import en from '$lib/i18n/locales/en-US/translation.json';


const view = (report: AssistantBindings, dictionary: Record<string, string>) => {
	const t = (key: string) => dictionary[key] || key;
	const context = new Map([['i18n', readable({ t })]]);
	return render(AssistantBindingReport, { props: { report }, context }).body;
};

it('shows a safe link to the model, the original KB, and all ambiguous replacements', () => {
	const html = view(
		{
			checked: 2,
			unresolved: 1,
			repaired: 0,
			items: [
				{
					model_id: 'model&x',
					model_name: '<script>',
					file_id: 'old',
					knowledge_id: 'kb',
					reason: 'ambiguous',
					candidate_ids: ['first', 'second']
				}
			]
		},
		ru
	);
	expect(html).toContain('<details open');
	expect(html).toContain('/workspace/models/edit?id=model%26x');
	expect(html).toContain('/workspace/knowledge/kb');
	expect(html).not.toContain('<script>');
	expect(html).toContain('Найдено несколько возможных замен.');
	expect(html).toContain('first, second');
	expect(html).toContain('Откройте ассистента');
});

it('shows the ID of a missing knowledge base without a broken link or an empty file label', () => {
	const html = view(
		{
			checked: 1,
			unresolved: 1,
			repaired: 0,
			items: [
				{
					model_id: 'model',
					model_name: 'Onboarding',
					file_id: '',
					knowledge_id: 'deleted-kb',
					reason: 'missing',
					candidate_ids: []
				}
			]
		},
		en
	);
	expect(html).toContain('Knowledge base or matching file not found.');
	expect(html).toContain('deleted-kb');
	expect(html).not.toContain('/workspace/knowledge/');
	expect(html).not.toContain('File ·');
});

it('shows repairs without prompting for manual intervention', () => {
	const html = view(
		{
			checked: 1,
			unresolved: 0,
			repaired: 1,
			items: [
				{
					model_id: 'model',
					model_name: 'Onboarding',
					file_id: 'old',
					knowledge_id: 'kb',
					reason: 'repaired',
					candidate_ids: ['new']
				}
			]
		},
		en
	);
	expect(html).not.toContain('<details open');
	expect(html).not.toContain('Open the assistant');
	expect(html).toContain('Link restored.');
	expect(html).toContain('Replacement file');
	expect(html).toContain('new');
});
