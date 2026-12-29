const normalizePageText = (value: string) =>
	value
		.normalize('NFKC')
		.toLocaleLowerCase()
		.replace(/[\u00ad\u2010-\u2015]/g, '-')
		.replace(/[^\p{L}\p{N}]+/gu, ' ')
		.trim();

const STOP_WORDS = new Set([
	'а',
	'без',
	'бы',
	'в',
	'во',
	'для',
	'до',
	'же',
	'за',
	'и',
	'из',
	'или',
	'к',
	'как',
	'на',
	'над',
	'не',
	'но',
	'о',
	'об',
	'от',
	'по',
	'под',
	'при',
	'с',
	'со',
	'у',
	'что',
	'это',
	'раздел',
	'глава',
	'section',
	'chapter'
]);

const tokenize = (value: string) => normalizePageText(value).split(' ').filter(Boolean);

const getPhraseCandidates = (tokens: string[]) => {
	const phrases = new Set<string>();
	for (const size of [12, 10, 8, 6, 5, 4, 3, 2]) {
		if (tokens.length < size) continue;
		const lastStart = tokens.length - size;
		const step = Math.max(1, Math.ceil((lastStart + 1) / 48));
		for (let start = 0; start <= lastStart; start += step) {
			phrases.add(tokens.slice(start, start + size).join(' '));
		}
		phrases.add(tokens.slice(lastStart).join(' '));
	}
	return [...phrases];
};

/** Return a 1-based PDF page containing the strongest text match, if one is clear. */
export const findDocumentPage = (pages: string[], targetTexts: string[]) => {
	if (pages.length === 0) return null;
	const normalizedPages = pages.map(normalizePageText);
	const pageTokens = normalizedPages.map((page) => new Set(page.split(' ').filter(Boolean)));

	for (const target of targetTexts) {
		const tokens = tokenize(target);
		if (tokens.length === 0) continue;

		const phraseScores = pages.map(() => 0);
		for (const phrase of getPhraseCandidates(tokens)) {
			const size = phrase.split(' ').length;
			for (let pageIndex = 0; pageIndex < normalizedPages.length; pageIndex++) {
				if (normalizedPages[pageIndex].includes(phrase)) {
					phraseScores[pageIndex] = Math.max(phraseScores[pageIndex], size);
				}
			}
		}
		const bestPhraseSize = Math.max(...phraseScores);
		if (bestPhraseSize >= 3) {
			const bestPages = phraseScores
				.map((score, index) => ({ score, index }))
				.filter(({ score }) => score === bestPhraseSize);
			if (bestPages.length === 1) return bestPages[0].index + 1;
		}

		const informativeTokens = [...new Set(tokens)].filter(
			(token) => !STOP_WORDS.has(token) && (token.length >= 2 || /^\d+$/.test(token))
		);
		if (informativeTokens.length === 0) continue;

		const pageFrequency = new Map<string, number>();
		for (const token of informativeTokens) {
			pageFrequency.set(
				token,
				pageTokens.reduce((count, page) => count + Number(page.has(token)), 0)
			);
		}

		const uniqueNumericToken = informativeTokens.find(
			(token) => /^\d+$/.test(token) && pageFrequency.get(token) === 1
		);
		if (uniqueNumericToken) {
			const pageIndex = pageTokens.findIndex((page) => page.has(uniqueNumericToken));
			if (pageIndex >= 0) return pageIndex + 1;
		}

		const scores = pageTokens.map((page) => {
			const matched = informativeTokens.filter((token) => page.has(token));
			const weight = matched.reduce((total, token) => {
				const frequency = pageFrequency.get(token) ?? 0;
				return total + 1 + Math.log((pages.length + 1) / (frequency + 1));
			}, 0);
			return { matched: matched.length, weight };
		});
		const bestScore = Math.max(...scores.map(({ weight }) => weight));
		const bestPages = scores
			.map((score, index) => ({ ...score, index }))
			.filter(({ weight }) => weight === bestScore);
		if (bestPages.length === 1 && bestPages[0].matched >= 2) return bestPages[0].index + 1;
	}

	return null;
};
