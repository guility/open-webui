// A text-only preview of the SMTPUTF8 draft and VEVENT written by create_document.
// Never interpret email markup or use an attachment URL as a preview source.
export function documentPreview(ext: string, source: string): string {
	const text = source.replace(/\r\n/g, '\n');
	if (ext === 'eml') {
		const split = text.indexOf('\n\n');
		if (split === -1) return source;
		const headers = text.slice(0, split).replace(/\n[ \t]/g, ' ');
		const fields = headers.split('\n').filter((line) => /^(Subject|To|Cc): /i.test(line));
		const boundary = headers.match(/boundary="([^"]+)"/i)?.[1];
		let body = text.slice(split + 2);
		if (boundary) {
			// The plain text alternative always comes first, including inside multipart/mixed.
			const plain = body.match(/Content-Type: text\/plain[^\n]*\n(?:[^\n]+\n)*\n([\s\S]*?)(?=\n--)/i);
			if (!plain) return source;
			body = plain[1];
		}
		const files = Array.from(text.matchAll(/Content-Disposition: attachment;\s+filename="([^"]+)"/gi));
		return [...fields, '', body, ...files.map((match) => '📎 ' + match[1])].join('\n');
	}
	if (ext === 'ics') {
		const event = text.replace(/\n[ \t]/g, '').split('BEGIN:VEVENT\n')[1]?.split('\nEND:VEVENT')[0];
		if (!event) return source;
		const fields = new Map<string, string>();
		for (const line of event.split('\n')) {
			const match = line.match(/^(\w+)([^:]*):(.*)$/);
			if (!match) continue;
			const [, name, params, raw] = match;
			const tz = params.match(/TZID=([^;]+)/)?.[1];
			const date = raw.match(/^(\d{4})(\d\d)(\d\d)(?:T(\d\d)(\d\d)\d\d(Z)?)?$/);
			if (date && (name === 'DTSTART' || name === 'DTEND')) {
				const [, y, m, d, h, min, utc] = date;
				const time = h ? ' ' + h + ':' + min + (utc ? ' UTC' : tz ? ' ' + tz : '') : '';
				fields.set(name, [d, m, y].join('.') + time);
			} else {
				fields.set(name, raw.replace(/\\([,;\\nN])/g, (_, c) => /[nN]/.test(c) ? '\n' : c));
			}
		}
		return [
			fields.get('SUMMARY'),
			[fields.get('DTSTART'), fields.get('DTEND')].filter(Boolean).join(' – '),
			fields.get('LOCATION'),
			fields.get('DESCRIPTION')
		].filter(Boolean).join('\n\n');
	}
	return source;
}
