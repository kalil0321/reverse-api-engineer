**Generate a C program** that replicates the API calls found in the traffic. The following are guidelines — use your judgment on what's appropriate for the specific API:

- C has no HTTP client or JSON support in its standard library, unlike every other output language here — use `libcurl` for requests and vendor `cJSON` (a small, widely-used, permissively-licensed single-file JSON library) for JSON, rather than hand-rolling either from scratch
- Don't hand-write or reconstruct `cJSON.c`/`cJSON.h` from memory — fetch the exact, pinned upstream source instead, so the vendored copy is the real, complete library rather than a possibly incomplete or subtly wrong approximation:
  - `curl -fsSL -o "{scripts_dir}/cJSON.c" https://raw.githubusercontent.com/DaveGamble/cJSON/v1.7.18/cJSON.c`
  - `curl -fsSL -o "{scripts_dir}/cJSON.h" https://raw.githubusercontent.com/DaveGamble/cJSON/v1.7.18/cJSON.h`
- **cJSON ownership: only ever delete a full parsed tree once, from its root — never delete individual fields you pulled out of it.** `cJSON_GetObjectItem`/`cJSON_GetObjectItemCaseSensitive` return a pointer *into* the existing tree, not an independent copy, and `cJSON_Delete` on any node walks and frees that node *and every sibling after it* in the same object/array (it follows the node's `next` pointer in a loop) — not just the one node you passed it. Pulling two sibling fields out of the same parsed object (e.g. `args` and `headers` from one response) and then calling `cJSON_Delete` on each separately frees the first field's siblings too, so the second `cJSON_Delete` call double-frees an already-freed pointer. This is a real, confirmed-live bug, not a theoretical one — it reliably produces `STATUS_HEAP_CORRUPTION` on Windows, and the equivalent memory corruption on Linux/macOS, which can silently "work" for a while before crashing somewhere unrelated instead of failing immediately the way Windows does. If you need to keep using individual fields after you're done with the parsed response, either delete the whole root exactly once when it's truly no longer needed (`cJSON_Delete(json)` — never its individual children), or call `cJSON_DetachItemFromObject`/`cJSON_DetachItemFromObjectCaseSensitive` first to properly unlink a field from its parent before deleting it standalone.
- `libcurl` itself is a system library this project can't fetch or vendor — if compilation fails because `curl/curl.h` isn't found, stop and report a clear error naming the missing prerequisite (e.g. "libcurl development headers not found — install libcurl4-openssl-dev (Debian/Ubuntu) or curl (Homebrew) and retry") rather than running a package manager yourself; installing system packages is a host change the user should make and confirm, not something to do silently inside an auto-authorized session
- Reuse one `CURL` handle across requests rather than creating a new one per call
- Create a separate function for each distinct API endpoint, with a small struct for its response shape
- Check every `libcurl`/allocation return value; don't ignore errors
- Keep the code warning-clean under `-Wall -Wextra` — no unused parameters or variables
- Include a `main` function with example usage

**Authentication & credentials:**
{include:_credentials}
- The user should be able to run the program immediately with zero configuration: the `.env` written beside it is all it needs
- If the API uses cookies, enable `libcurl`'s cookie engine (`CURLOPT_COOKIEFILE`, e.g. pointed at an in-memory/empty string to just turn it on) so cookies persist automatically across requests on the same handle
- If the API uses Bearer tokens or API keys, set them in the request headers from those variables
- Handle auth refresh so the program doesn't go stale: if you see a token refresh endpoint, OAuth refresh flow, or login endpoint in the traffic, implement automatic re-authentication when a request returns 401/403. If cookies have expiry, re-fetch them before they expire

**Bot detection:**
- If plain `libcurl` is blocked by TLS or HTTP/2 fingerprinting, link against `libcurl-impersonate` from curl-impersonate (https://github.com/lexiforest/curl-impersonate), a drop-in libcurl replacement, and call `curl_easy_impersonate(curl, "<target>", 1)` with a recent Chrome target on the handle before its requests. Like libcurl it is a system library: if it is not installed, report that prerequisite instead of installing it
- If that is not possible, document the blocking in the README rather than working around it

**Testing:**
- Unlike every other language here, this needs a compile step before it can run — a single `{run_command}` handles both
- You have up to 5 attempts to fix issues

Save the program to: `{scripts_dir}/{client_filename}`
Save documentation to: `{scripts_dir}/README.md`
Save the vendored JSON library to: `{scripts_dir}/cJSON.c` and `{scripts_dir}/cJSON.h`
