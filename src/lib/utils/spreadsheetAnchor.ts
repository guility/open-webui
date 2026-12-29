const normalize = (value: string) =>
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
	'глава'
]);

const tokenize = (value: string) => normalize(value).split(' ').filter(Boolean);

const getPhraseCandidates = (tokens: string[]) => {
	const phrases = new Set<string>();
	for (const size of [8, 6, 5, 4, 3, 2]) {
		if (tokens.length < size) continue;
		const lastStart = tokens.length - size;
		const step = Math.max(1, Math.ceil((lastStart + 1) / 32));
		for (let start = 0; start <= lastStart; start += step) {
			phrases.add(tokens.slice(start, start + size).join(' '));
		}
		phrases.add(tokens.slice(lastStart).join(' '));
	}
	return [...phrases];
};

const findMatchingRow = (rows: unknown[][], targetTexts: string[]) => {
	const normalizedRows = rows.map((row) =>
		row.map((cell) => normalize(cell === null || cell === undefined ? '' : String(cell))).join(' ')
	);

	for (const target of targetTexts) {
		const tokens = tokenize(target);
		if (tokens.length === 0) continue;
		for (const phrase of getPhraseCandidates(tokens)) {
			const matches: number[] = [];
			for (let index = 0; index < normalizedRows.length; index++) {
				if (normalizedRows[index].includes(phrase)) matches.push(index);
			}
			if (matches.length === 1) return { index: matches[0], tokens };
		}

		let informativeTokens = [...new Set(tokens)].filter(
			(token) => !STOP_WORDS.has(token) && (token.length >= 2 || /^\d+$/.test(token))
		);
		if (informativeTokens.length > 128) {
			const step = informativeTokens.length / 128;
			informativeTokens = Array.from({ length: 128 }, (_, index) =>
				informativeTokens[Math.floor(index * step)]
			);
		}
		if (informativeTokens.length < 2) continue;

		const frequencies = informativeTokens.map((token) =>
			normalizedRows.reduce((count, row) => count + Number(row.includes(token)), 0)
		);
		const scores = normalizedRows.map((row) => {
			let matched = 0;
			let score = 0;
			for (let index = 0; index < informativeTokens.length; index++) {
				if (!row.includes(informativeTokens[index])) continue;
				matched += 1;
				score += 1 + Math.log((normalizedRows.length + 1) / (frequencies[index] + 1));
			}
			return { matched, score };
		});
		const bestScore = Math.max(...scores.map(({ score }) => score));
		const bestRows = scores
			.map((result, index) => ({ ...result, index }))
			.filter(({ score }) => score === bestScore);
		if (bestRows.length === 1 && bestRows[0].matched >= 2) {
			return { index: bestRows[0].index, tokens };
		}
	}

	return null;
};

const columnName = (index: number) => {
	let value = index;
	let name = '';
	while (value >= 0) {
		name = String.fromCharCode(65 + (value % 26)) + name;
		value = Math.floor(value / 26) - 1;
	}
	return name;
};

/** Find the populated cell range in the row that best matches a citation. */
export const findSpreadsheetRange = (
	rows: unknown[][],
	targetTexts: string[],
	startRow = 1,
	startColumn = 1
) => {
	const match = findMatchingRow(rows, targetTexts);
	if (!match) return null;

	const row = rows[match.index] ?? [];
	const informativeTokens = [...new Set(match.tokens)].filter(
		(token) => !STOP_WORDS.has(token) && (token.length >= 2 || /^\d+$/.test(token))
	);
	const matchedColumns = row
		.map((value, index) => ({ value, index, text: normalize(value === null || value === undefined ? '' : String(value)) }))
		.filter(
			({ value, text }) =>
				value !== null &&
				value !== undefined &&
				String(value).trim().length > 0 &&
				informativeTokens.some((token) => text.includes(token))
		)
		.map(({ index }) => index);
	const populatedColumns = row
		.map((value, index) => ({ value, index }))
		.filter(({ value }) => value !== null && value !== undefined && String(value).trim().length > 0)
		.map(({ index }) => index);
	const columns = matchedColumns.length > 0 ? matchedColumns : populatedColumns;
	if (columns.length === 0) return null;

	const firstColumn = startColumn + Math.min(...columns) - 1;
	const lastColumn = startColumn + Math.max(...columns) - 1;
	const rowNumber = startRow + match.index;
	return `${columnName(firstColumn)}${rowNumber}:${columnName(lastColumn)}${rowNumber}`;
};
