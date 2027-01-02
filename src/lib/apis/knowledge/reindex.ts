import { WEBUI_API_BASE_URL } from '$lib/constants';
import type { KnowledgeStorageConfig } from './storage';

export type ReindexMode = 'full' | 'incremental';

export type AssistantBindings = {
	checked: number;
	repaired: number;
	unresolved: number;
	items: {
		model_id: string;
		model_name: string;
		file_id: string;
		knowledge_id?: string | null;
		reason: 'repaired' | 'missing' | 'ambiguous' | 'denied' | 'changed';
		candidate_ids: string[];
	}[];
};

export type ReindexJob = {
	id: string;
	mode: ReindexMode;
	knowledge_only: boolean;
	status: 'running' | 'completed' | 'failed';
	stage: 'knowledge' | 'metadata' | 'memories';
	processed: number;
	resumptions?: number;
	total: number;
	report: {
		relrag_bases: number;
		relrag_files: number;
		unchanged_files: number;
		native_bases: number;
		migrated_bases: number;
		skipped: number;
		memories?: number;
		assistant_bindings?: AssistantBindings;
	} | null;
	error: string | null;
};

export const requestReindexJob = async (
	token: string,
	choice?: KnowledgeStorageConfig,
	mode: ReindexMode = 'full',
	knowledgeOnly = false
): Promise<ReindexJob | null> => {
	let path = '/current';
	if (choice) {
		const params = new URLSearchParams({
			expected_provider: choice.provider,
			expected_private_provider: choice.private_provider
		});
		if (choice.connection_id) params.set('expected_connection_id', choice.connection_id);
		if (choice.provider === 'relrag' && mode === 'incremental') params.set('mode', mode);
		if (choice.provider === 'relrag' && knowledgeOnly) params.set('knowledge_only', 'true');
		path = `?${params}`;
	}
	const response = await fetch(`${WEBUI_API_BASE_URL}/knowledge/reindex/jobs${path}`, {
		method: choice ? 'POST' : 'GET',
		headers: { ...(token && { Authorization: `Bearer ${token}` }), Accept: 'application/json' },
		cache: 'no-store',
		signal: AbortSignal.timeout(15000)
	});
	if (!response.ok) {
		const body = await response.json().catch(() => null);
		const detail = typeof body?.detail === 'string' ? ` — ${body.detail}` : '';
		throw new Error(`HTTP ${response.status}${detail}`);
	}
	return response.json();
};
