/**
 * Run only against an isolated disposable realm and empty test databases.
 * Creates a knowledge base, a document and a saved chat. Never uses a host browser profile.
 */
const { strict: assert } = require('node:assert');
const { createHash, randomUUID } = require('node:crypto');
const { readFileSync } = require('node:fs');
const { chromium } = require('playwright');

const entry = process.env.RELRAG_E2E_URL;
if (!/^http:\/\/127\.0\.0\.1:\d{1,5}\/open-webui$/.test(entry)) {
	throw Error('Use an isolated loopback URL ending in /open-webui');
}
const { origin } = new URL(entry);
const api = entry + '/api/v1';
const bases = api + '/knowledge/relrag/v1/knowledge-bases';
const { users } = JSON.parse(readFileSync(process.env.RELRAG_E2E_REALM));
if (users.length !== 2 || users.some((user) => !user.email.endsWith('@example.test'))) {
	throw Error('The isolated realm must contain two synthetic identities');
}

function request(page, url, options = {}) {
	return page.evaluate(async ({ url, options }) => {
		const response = await fetch(url, { cache: 'no-store', redirect: 'error', ...options });
		const json = response.headers.get('content-type')?.includes('json');
		return {
			status: response.status,
			etag: response.headers.get('etag'),
			cache: response.headers.get('cache-control'),
			data: json ? await response.json() : await response.text()
		};
	}, { url, options });
}

function send(page, url, method, body, headers = {}) {
	return request(page, url, {
		method, headers: { 'Content-Type': 'application/json', ...headers }, body: JSON.stringify(body)
	});
}

function expectStatus(response, code = 200) {
	assert.equal(response.status, code);
	return response.data;
}

async function signIn(browser, user) {
	const context = await browser.newContext({ serviceWorkers: 'block', locale: 'en-US' });
	await context.route('**/*', (route) =>
		route.request().url().startsWith(origin + '/') ? route.continue() : route.abort()
	);
	const page = await context.newPage();
	page.setDefaultTimeout(20000);
	await page.goto(entry + '/oauth/oidc/login');
	await page.locator('#username').fill(user.username);
	await page.locator('#password').fill(user.credentials[0].value);
	await Promise.all([
		page.waitForResponse((r) => new URL(r.url()).pathname.endsWith('/api/v1/auths/') && r.ok()),
		page.locator('#kc-login').click()
	]);
	const capabilities = expectStatus(await request(page, api + '/knowledge/relrag/v1/capabilities'));
	assert.equal(capabilities.version, '0.2.0-draft');
	return page;
}

async function upload(owner, url, body) {
	const op = randomUUID();
	const meta = {
		external_id: randomUUID(), source_version: '1', filename: 'annex.txt', media_type: 'text/plain',
		size_bytes: Buffer.byteLength(body), sha256: createHash('sha256').update(body).digest('hex')
	};
	const status = await owner.evaluate(async ({ url, body, meta }) => {
		const form = new FormData();
		form.set('metadata', new Blob([JSON.stringify(meta)], { type: 'application/json' }), 'metadata.json');
		form.set('file', new Blob([body], { type: 'application/octet-stream' }), meta.filename);
		return (await fetch(url, { method: 'PUT', body: form })).status;
	}, { url: url + '/uploads/' + op, body, meta });
	assert.equal(status, 202);
	for (let i = 0; i < 80; i++) {
		const receipt = expectStatus(await request(owner, url + '/operations/' + op));
		if (receipt.state === 'published') return receipt;
		if (receipt.state === 'failed') throw Error('Ingestion failed');
		await new Promise((resolve) => setTimeout(resolve, 500));
	}
	throw Error('Publication timeout');
}

async function saveEvidence(reader, source) {
	// Persist an actual retrieval result alongside a deterministic assistant message.
	const timestamp = Math.floor(Date.now() / 1000);
	const question = {
		id: 'q', parentId: null, childrenIds: ['a'], role: 'user',
		content: 'Find evidence', models: ['local-qa'], timestamp
	};
	const answer = {
		id: 'a', parentId: 'q', childrenIds: [], role: 'assistant', model: 'local-qa', modelName: 'Local QA',
		modelIdx: 0, content: 'Confirmed [1]', done: true, sources: [source], timestamp
	};
	const chat = {
		title: 'Local UI regression', models: ['local-qa'], messages: [question, answer], timestamp: Date.now(),
		history: { messages: { q: question, a: answer }, currentId: 'a' }
	};
	const saved = expectStatus(await send(reader, api + '/chats/new', 'POST', { chat }));
	await reader.goto(origin + '/c/' + saved.id);
	await reader.getByText('annex.txt', { exact: true }).first().click();
}

async function run(browser) {
	const owner = await signIn(browser, users[0]);
	const reader = await signIn(browser, users[1]);
	const marker = 'FROSTQUARTZ473';
	const body = 'Section one\n' + marker + ' confirms April edition.\nSection three';
	const name = 'Browser QA ' + randomUUID().slice(0, 8);
	const created = await send(owner, bases, 'POST', { name }, { 'Idempotency-Key': randomUUID() });
	const kb = expectStatus(created, 201);
	const url = bases + '/' + kb.knowledge_id;
	const policy = url + '/permissions';
	const grant = async (enabled) => {
		const before = await request(owner, policy);
		expectStatus(before);
		const grants = { [users[0].id]: 'admin', ...(enabled ? { [users[1].id]: 'viewer' } : {}) };
		expectStatus(await send(owner, policy, 'PUT', { grants }, { 'If-Match': before.etag }));
	};
	assert.ok([403, 404].includes((await request(reader, url)).status));
	await grant(true);
	try {
		assert.equal(expectStatus(await request(reader, url)).effective_role, 'viewer');
		const op = await upload(owner, url, body);
		const id = 'ext:relrag-core:' + kb.knowledge_id;
		const list = expectStatus(await request(reader, api + '/knowledge/'));
		const item = list.items.find((entry) => entry.id === id);
		assert.equal(item.name, name);
		await owner.goto(origin + '/workspace/knowledge/' + id);
		const inquiry = owner.getByRole('textbox', { name: 'Test Query' });
		await inquiry.fill(marker);
		await owner.keyboard.press('Escape');
		await owner.getByRole('button', { name: 'Test', exact: true }).click();
		await owner.getByText(marker, { exact: false }).first().waitFor({ state: 'visible' });
		const test = api + '/knowledge/external/connections/relrag-core/retrieve-test';
		const results = expectStatus(await send(reader, test, 'POST', {
			query: marker, source: item.meta.external.source, count: 5
		}));
		const n = results.documents.findIndex((doc) => doc.includes(marker));
		assert.ok(n >= 0);
		const metadata = results.metadatas[n];
		assert.equal(metadata.citation.version_id, op.version_id);
		assert.equal(metadata.citation.location.block, 2);
		const ref = api + '/knowledge/relrag' + metadata.citation.href;
		const original = ref.split('/elements/')[0] + '/original';
		expectStatus(await request(reader, ref));
		const bytes = await request(reader, original);
		assert.equal(bytes.cache, 'private, no-store');
		assert.equal(expectStatus(bytes), body);
		await saveEvidence(reader, {
			source: { id, name, type: 'collection' }, document: [results.documents[n]],
			metadata: [metadata], distances: [results.distances[n]]
		});
		const target = reader.locator('[data-relrag-citation-target=true]').first();
		await target.waitFor({ state: 'visible' });
		assert.ok((await target.innerText()).includes(marker));
		assert.equal(await reader.locator('[data-testid=citation-preview] article p').count(), 3);
		await reader.getByRole('button', { name: 'File actions' }).first().click();
		const [download] = await Promise.all([
			reader.waitForEvent('download'),
			reader.getByRole('menuitem', { name: 'Download', exact: true }).last().click()
		]);
		assert.equal(readFileSync(await download.path(), 'utf8'), body);
		const { knowledge_id, file_id, version_id, element_id } = metadata.citation;
		const direct = await reader.context().newPage();
		await direct.goto(entry + '/citation/relrag/' + [knowledge_id, file_id, version_id, element_id].join('/'));
		const linked = direct.locator('[data-relrag-citation-target=true]').first();
		await linked.waitFor({ state: 'visible', timeout: 10000 });
		assert.ok((await linked.innerText()).includes(marker));
		await grant(false);
		for (const path of [ref, original]) {
			assert.ok([403, 404].includes((await request(reader, path)).status));
		}
		await target.waitFor({ state: 'detached', timeout: 10000 });
		await linked.waitFor({ state: 'detached', timeout: 10000 });
		assert.equal(await reader.locator('[data-testid=citation-preview] article').count(), 0);
		expectStatus(await request(owner, ref));
		console.log('PASS OIDC, catalogue, publication, saved citation, link, highlighted original, download and revocation');
	} finally {
		const current = expectStatus(await request(owner, policy));
		if (current.grants[users[1].id]) await grant(false);
	}
}

(async () => {
	const browser = await chromium.launch({ headless: true, args: ['--disable-background-networking'] });
	try {
		await run(browser);
	} finally {
		await browser.close();
	}
})().catch((error) => {
	// Browser diagnostics and OIDC callback URLs can contain credentials.
	console.error('RelRAG E2E failed', error.name, error.stack?.split('\n').filter((s) => s.includes('.cjs:')));
	process.exitCode = 1;
});
