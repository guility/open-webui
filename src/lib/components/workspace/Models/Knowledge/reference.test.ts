import { expect, it } from 'vitest';
import { toModelKnowledgeReference } from './reference';

it('keeps the original KB and both digests across edits without embedding the file or ACLs', () => {
	const ref = toModelKnowledgeReference({
		type: 'file',
		id: 'old',
		context: 'full',
		collection: { id: 'kb', access_grants: [{ principal_id: 'private' }] },
		file: { hash: 'text', meta: { file_hash: 'bytes' }, data: { content: 'private' } }
	});
	expect(ref).toEqual({
		type: 'file',
		id: 'old',
		context: 'full',
		knowledge_id: 'kb',
		hash: 'text',
		file_hash: 'bytes'
	});
	expect(toModelKnowledgeReference(ref)).toEqual(ref);
});

it('keeps the flat search result digests separate and ignores unrelated files', () => {
	const file = { type: 'file', id: 'f', hash: 'text', meta: { file_hash: 'bytes' } };
	expect(toModelKnowledgeReference({ ...file, collection: { id: 'kb' } })).toEqual({
		type: 'file',
		id: 'f',
		knowledge_id: 'kb',
		hash: 'text',
		file_hash: 'bytes'
	});
	expect(toModelKnowledgeReference(file)).toEqual({ type: 'file', id: 'f' });
	expect(toModelKnowledgeReference({ ...file, type: 'collection', id: 'kb' })).toEqual({
		type: 'collection',
		id: 'kb'
	});
});
