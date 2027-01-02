export type SourceLocation = Record<string, unknown> & {
	version: 1;
	type: string;
};

// Keep validation at the RelRAG boundary on Open WebUI upgrades. The native
// viewers accept one-based coordinates and otherwise silently clamp bad values.
const positive = (value: unknown) => Number.isSafeInteger(value) && Number(value) > 0;

export const cellCoordinates = (address: string) => {
	const match = /^([A-Z]+)([1-9]\d*)$/i.exec(address);
	if (!match) return null;
	let column = 0;
	for (const character of match[1].toUpperCase()) {
		column = column * 26 + character.charCodeAt(0) - 64;
	}
	const row = Number(match[2]);
	return positive(row) && row <= 1048576 && positive(column) && column <= 16384
		? { column, row }
		: null;
};

const validCoordinate = (location: SourceLocation) => {
	switch (location.type) {
		case 'pdf_page':
			return positive(location.page);
		case 'pptx_slide':
			return positive(location.slide);
		case 'docx_paragraph':
			return positive(location.paragraph);
		case 'docx_table_row':
			return positive(location.row);
		case 'text_block':
			return positive(location.block) &&
				(location.occurrence === undefined || positive(location.occurrence)) &&
				(location.quote === undefined || typeof location.quote === 'string');
		case 'spreadsheet_range': {
			if (typeof location.sheet !== 'string' || !location.sheet.trim() ||
				typeof location.range !== 'string') return false;
			const [start, end = start, extra] = location.range.split(':');
			const a = cellCoordinates(start);
			const b = cellCoordinates(end);
			return extra === undefined && !!a && !!b && a.column <= b.column && a.row <= b.row;
		}
		case 'image_region': {
			const { rect } = location;
			return positive(location.frame) && (rect === undefined || (
				Array.isArray(rect) && rect.length === 4 &&
				rect.every((n) => Number.isFinite(n) && n >= 0 && n <= 1) &&
				rect[0] < rect[2] && rect[1] < rect[3]
			));
		}
		default:
			return false;
	}
};

export const parseSourceLocation = (value: unknown): SourceLocation | null => {
	let location = value;
	if (typeof location === 'string') {
		try {
			location = JSON.parse(location);
		} catch {
			return null;
		}
	}

	if (
		!location ||
		typeof location !== 'object' ||
		Array.isArray(location) ||
		(location as Record<string, unknown>).version !== 1 ||
		!validCoordinate(location as SourceLocation)
	) {
		return null;
	}

	return location as SourceLocation;
};

/** Return the one-based page or slide represented by a RelRAG location. */
export const getSourcePage = (location: SourceLocation | null): number | null => {
	if (!location) return null;
	const value =
		location.type === 'pdf_page'
			? location.page
			: location.type === 'pptx_slide'
				? location.slide
				: null;
	return typeof value === 'number' && Number.isInteger(value) && value >= 1 ? value : null;
};
