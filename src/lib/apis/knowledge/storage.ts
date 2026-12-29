import { WEBUI_API_BASE_URL } from '$lib/constants';
import { splitStream } from '$lib/utils';

// Keep these RelRAG connection settings in sync across both admin forms on Open WebUI upgrades.
export type RelragSearchConfig = {
	retrieval_mode: 'hybrid' | 'vector' | 'fts' | 'trigram';
	use_query_instruction: boolean;
	ef_search: number | null;
};

export const relragSearchOptions = (config?: Partial<RelragSearchConfig>): RelragSearchConfig => ({
	retrieval_mode: config?.retrieval_mode ?? 'hybrid',
	use_query_instruction: config?.use_query_instruction ?? true,
	ef_search: config?.ef_search ?? null
});

export const validEfSearch = (value: number | null) =>
	value === null || (Number.isInteger(value) && value >= 40 && value <= 1000);

export type KnowledgeStorageChoice = {
	provider: 'openwebui' | 'relrag';
	connection_id: string | null;
	private_provider?: 'openwebui' | 'relrag';
};

export type KnowledgeStorageConfig = Required<KnowledgeStorageChoice> & {
	available: boolean;
	private_available: boolean;
	collection_id: string | null;
	connections: ({
		id: string;
		name: string;
		provider: 'relrag' | 'litellm';
	} & RelragSearchConfig)[];
	benchmark_knowledge: { id: string; name: string; connection_id: string }[];
};

export type RelragFileProfile = {
	mode: string;
	max_tokens?: number;
	heading_depth?: number;
	group_size?: number;
};

export type RelragChunking = {
	knowledge_id: string;
	collection_id: string;
	encoding: string;
	formats: Record<string, string[]>;
	group_modes: string[];
	profiles: Record<string, RelragFileProfile>;
};

type SearchLatency = {
	p50_ms: number;
	p95_ms: number;
};

export type RelragBenchmarkMode = 'fast' | 'full';
export type RelragBenchmarkUpdate = {
	benchmark_mode: RelragBenchmarkMode;
	samples: number;
	total: number;
	embedding_once_ms: number | null;
} & (
	| { type: 'warmup' }
	| (SearchLatency & {
			type: 'progress' | 'complete';
			ef_search: number | null;
			stages: (SearchLatency & { id: string })[];
	  })
);

const requestStorage = async (
	token: string,
	path: string,
	payload?: object,
	signal?: AbortSignal
) => {
	const response = await fetch(`${WEBUI_API_BASE_URL}/knowledge/config/storage${path}`, {
		method: payload ? 'POST' : 'GET',
		headers: {
			...(token && { Authorization: `Bearer ${token}` }),
			'Content-Type': 'application/json',
			Accept: path === '/benchmark' ? 'application/x-ndjson' : 'application/json'
		},
		body: JSON.stringify(payload),
		signal
	});
	if (!response.ok) {
		const body = await response.json().catch(() => null);
		const detail = typeof body?.detail === 'string' ? ` — ${body.detail}` : '';
		throw new Error(`HTTP ${response.status}${detail}`);
	}
	return response;
};

export const requestKnowledgeStorage = async (
	token: string,
	choice?: KnowledgeStorageChoice & Partial<RelragSearchConfig>
): Promise<KnowledgeStorageConfig> => (await requestStorage(token, '', choice)).json();

export const requestRelragChunking = async (
	token: string,
	scope: { connection_id: string; knowledge_id: string },
	change?: { file_type: string; profile: RelragFileProfile },
	signal?: AbortSignal
): Promise<RelragChunking> => {
	const response = await requestStorage(token, '/chunking', { ...scope, ...change }, signal);
	const result: RelragChunking = await response.json();
	if (result.knowledge_id !== scope.knowledge_id || !result.formats || !result.profiles) {
		throw new Error('Invalid RelRAG chunking response');
	}
	if (change) {
		const actual = result.profiles[change.file_type] ?? { mode: 'collection' };
		if (Object.entries(change.profile).some(([k, v]) => actual[k as keyof RelragFileProfile] !== v)) {
			throw new Error('RelRAG did not confirm the selected profile');
		}
	}
	return result;
};

// Keep the streaming contract on Open WebUI upgrades. Only a complete event finalizes a run.
export async function* benchmarkRelragSearch(
	token: string,
	draft: RelragSearchConfig & {
		benchmark_mode: RelragBenchmarkMode;
		connection_id: string;
		knowledge_id: string;
		query: string;
		top_k: number;
	},
	signal: AbortSignal
): AsyncGenerator<RelragBenchmarkUpdate> {
	const response = await requestStorage(token, '/benchmark', draft, signal);
	if (!response.body) throw new Error('Empty benchmark stream');
	const reader = response.body
		.pipeThrough(new TextDecoderStream())
		.pipeThrough(splitStream('\n'))
		.getReader();
	let completed = false;
	try {
		while (true) {
			const { done, value } = await reader.read();
			if (done && completed) return;
			if (done) throw new Error('Incomplete benchmark stream');
			if (!value.trim()) continue;
			const event = JSON.parse(value);
			if (event.type === 'error') {
				throw new Error(`HTTP ${event.status} — ${event.detail}`);
			}
			if (
				completed ||
				event.benchmark_mode !== draft.benchmark_mode ||
				!['warmup', 'progress', 'complete'].includes(event.type) ||
				(event.type !== 'warmup' && !Array.isArray(event.stages)) ||
				(event.type === 'complete' && event.samples !== event.total)
			)
				throw new Error('Invalid benchmark stream');
			completed = event.type === 'complete';
			yield event;
		}
	} finally {
		if (!completed) await reader.cancel().catch(() => {});
		reader.releaseLock();
	}
}
