# RelRAG knowledge and citations

The adapter integrates [RelRAG](https://github.com/guility/RelRAG) via HTTP.
The two programs are distributed separately under their respective licenses.
This fork keeps Open WebUI's license, branding and default storage. Test new
settings against an isolated database and dedicated buckets first.

## Configure the adapter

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
