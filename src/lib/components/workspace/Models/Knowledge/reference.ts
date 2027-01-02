export const toModelKnowledgeReference = (item: any) => {
	if (!item || typeof item !== 'object') return item;

	const reference = Object.fromEntries(
		[
			'id',
			'name',
			'type',
			'description',
			'context',
			'legacy',
			'collection_name',
			'collection_names'
		]
			.filter((key) => item[key] !== undefined && item[key] !== null && item[key] !== '')
			.map((key) => [key, item[key]])
	);
	// Keep on Open WebUI upgrades. Reindexing needs the parent KB and digests to
	// identify a replacement without granting the assistant the entire collection.
	const knowledgeId = item.knowledge_id ?? item.collection?.id;
	if (item.type === 'file' && typeof knowledgeId === 'string' && knowledgeId) {
		reference.knowledge_id = knowledgeId;
		const hash = item.hash ?? item.file?.hash;
		const fileHash = item.file_hash ?? item.meta?.file_hash ?? item.file?.meta?.file_hash;
		if (typeof hash === 'string' && hash) reference.hash = hash;
		if (typeof fileHash === 'string' && fileHash) reference.file_hash = fileHash;
	}
	return reference;
};
