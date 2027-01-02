# RelRAG knowledge and citations

The adapter integrates [RelRAG](https://github.com/guility/RelRAG) via HTTP.
The two programs are distributed separately under their respective licenses.
This fork keeps Open WebUI's license, branding and default storage. Test new
settings against an isolated database and dedicated buckets first.

## Independent knowledge bases

Set `RELRAG_COMPATIBLE_API=true` on the server to opt in to the RelRAG
Compatible API 0.2.0-draft catalogue. Use the trusted gateway root in
`RELRAG_API_URL` and set `RELRAG_PASSTHROUGH_API_KEY`,
`RELRAG_OBO_OAUTH_PROVIDER` and `RELRAG_OBO_HMAC_SECRET` server-side.
For Vector Store search set `RELRAG_LITELLM_URL` to the same root with
`/v1` appended. Leave it unset for native search. The gateway must pass
through both the signed identity and conditional headers and disable caching.
The interface requires no object storage credentials for these bases.

Open **Workspace → Knowledge** as a linked user. Entries from the live
catalogue have IDs beginning with `ext:relrag-core:`. They can be selected
in chat and tested using **Test Query**. Opening a saved citation checks
the exact version and element, then displays the original in the standard
viewer. The browser rechecks the reference periodically and before download.
Closing the connection in Open WebUI leaves the upstream catalogue intact.

To quote a saved search result, call `list_document_elements(source="chat")`
and pass the returned `relrag:` source, element and version to
`create_document`. This copies only that element's indexed text. Open WebUI
checks the current chat branch, rereads the exact element with the caller's
identity and inserts a link and bibliography in the target format.
Core handles do not require character offsets or a copy of the original.
Set `WEBUI_URL` to the public origin, optionally with a single path prefix,
so readers can follow the links in downloaded documents.

The authenticated API at `/api/v1/knowledge/relrag/v1` mirrors the Core
knowledge-base operations, including upload, operation batches, permission
management, versioned downloads, retention and restore. The workspace
exposes these entries as read-only external sources. Management uses the
API. Use the service's returned role, ETags and operation IDs. JSON request
bodies have a 256 KiB limit. Stream uploads as multipart with two named parts,
`metadata` (JSON with filename `metadata.json`) and `file` (original bytes).
No user-supplied URL, service key or delegation header is forwarded.

### Check the browser path

Use a disposable, network-isolated test stack. The Playwright test creates
data in the configured stack. It expects a loopback Nginx origin with
`/open-webui/` for OIDC and API access, the public SPA at the same origin's
root and the local Keycloak realm behind that proxy. Enable OIDC signup
and grant the first account workspace access and the second account the user
role. The two synthetic accounts in the private realm import must have
stable IDs, emails under `example.test`,
and test-only passwords. Do not commit the import. Both accounts must have
completed any required profile actions before starting the test.

Run the following from a test runner with Playwright 1.64.1, its Chromium
binary and the same loopback network as the proxy. Set `RELRAG_E2E_URL` to
the local entry point, for example `http://127.0.0.1:8080/open-webui`, and
`RELRAG_E2E_REALM` to the private realm import file.

```sh
node tests/e2e/relrag-compatible.cjs
```

The test uses two fresh browser contexts and the authenticated Open WebUI
API. A synthetic assistant message contains real retrieval metadata. The
test opens its citation in the chat viewer and via a bibliography link,
verifies the highlighted block and downloaded bytes, revokes access and
checks both already open tabs.

## Configure the legacy adapter

1. Back up the database and versioned objects. Apply the RelRAG schema through
   migration 021 and start its API and S3 worker. Upgrade the Open WebUI database
   without dropping the reindex job or retained file tables.
2. Set `WEBUI_URL` to the canonical public origin, including any proxy prefix.
   Set `RELRAG_OBO_OAUTH_PROVIDER` to the configured OAuth provider whose
   subject identifies the user in RelRAG. Supply the same randomly generated
   `RELRAG_OBO_HMAC_SECRET` (at least 32 bytes) to both services. Do not expose it
   to the browser. A local user ID is not a substitute for an OIDC subject.
3. Point `RELRAG_API_URL` to the trusted API root. For LiteLLM passthrough
   set this explicitly to the gateway route and supply
   `RELRAG_PASSTHROUGH_API_KEY` server-side. Forward the signed assertion using
   the gateway's pass-through headers. Disable response caching for these
   routes. `RELRAG_PASSTHROUGH_RESPONSE_FORMAT` defaults to `json` and
   also accepts `msgpack`. Set `RELRAG_LITELLM_URL` to the exact approved
   LiteLLM connection endpoint for vector store search.
4. For managed files configure Open WebUI S3 storage, using the RelRAG blob
   bucket for `S3_BUCKET_NAME`. Configure `RELRAG_S3_INGRESS_BUCKET`,
   `RELRAG_S3_COLLECTION_ID`, `RELRAG_S3_DOMAIN` and `RELRAG_S3_DEDUP_SECRET`
   to match the RelRAG domain. Keep this second secret separate from the
   signing secret. Enable `RELRAG_MANAGED_STORAGE=true`. Private memory and
   saved chat attachments have a separate `RELRAG_PRIVATE_STORAGE` setting.
   Enable versioning on the ingress bucket only. Allow the adapter to copy
   within the blob bucket. Each accepted manifest has a recovery copy under
   `pending/openwebui/` until the worker commits its reference. Upgrade the
   worker first. After an interrupted publication, reconcile pending keys
   against outstanding manifests before removing any abandoned copies.
5. In the admin settings choose the external connection and storage under
   Documents. Check its collection and access before reindexing. Persisted
   choices can override environment defaults. Keep original files available
   until the job and assistant binding report have been checked.

## Verify as two users

Upload a document with an image and two different passages. Ask for the
passages, open a numbered citation and confirm that it highlights the matching
location in the full preview. For a new document, use `list_document_elements`
and `create_document` to reference a selection, table or image by ID and
range. Choose a citation style in the interface settings. Links carry the file,
version and locator. Reopening a link requires access to the current version.
Formats without a hyperlink model use textual URLs or an accompanying
bibliography. Downloaded copies cannot be recalled.

Link the file to two knowledge bases. Remove it from one and confirm that
only users with remaining access can read it. Keep the viewer open while
revoking access. Remove the last membership and check that the source is
hidden. Before expiry, a current editor of that knowledge base can call
`POST /api/v1/knowledge/{knowledge_id}/file/restore` with
`{"file_id":"<file id>"}`. The administrator controls the grace period in
RelRAG (45 days by default). Object collection runs asynchronously.
Restoration requires that this knowledge base still exists. Deleting the
knowledge base itself also archives unique uploads, but does not recreate a
deleted knowledge base. There is no additional restoration control in the interface.

## Local checks

Run `uv run pytest -c tests/pytest.ini tests/unit` in an isolated environment
with the backend dependencies and Pango installed. Run `npm run test:frontend -- --run`
and `npm run build` for the client. Tests use local fixtures and temporary
databases. They do not require a live OIDC provider, LiteLLM or S3.

To roll back, stop new writes and preserve both databases, the original
objects and the matching application versions. Reconcile migrated knowledge
bases before reverting storage choices. Changing a default does not copy the
contents of a managed knowledge base back to local storage.
