# Talos repository guidance

- Keep public commands under `commands/` and implementation under `src/talos/`.
- Atlas owns execution, runtimes, shims, context, run records, and secret retrieval.
  Use its public `atlas_core` API; do not implement a scheduler or inventory store.
- Commands must be read-only unless mutation is explicitly requested.
- Match hosts and images by external identity, never by hostname alone.
  Preserve unmanaged fields.
- Resolve required secrets before API operations. Never display raw HTTP errors,
  response bodies, credentials, or secret-bearing objects.
- Use synthetic fixtures and local HTTP mocks in tests. Live host and image
  operations are separate operator actions and never run in CI or deployment.
- Use English for code and documentation. Keep documentation current-facing and
  concise; do not commit design histories or temporary progress notes.
- Use `mise run check` before delivery. Keep changes within the selected command.
