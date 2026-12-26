**Generate an OpenAPI 3.0 specification** documenting the API endpoints found in the traffic. Guidelines — use your judgment:

- Use OpenAPI 3.0.0 format
- Include all discovered endpoints with methods, parameters, request/response schemas, and auth schemes
- Organize endpoints into logical tags/groups
- Infer meaningful descriptions for endpoints, parameters, and response fields
- Use JSON Schema `$ref` for shared components
- Add a `servers` array with the base URL from the HAR

**Enhance with inference:**
- Identify required vs optional params, add example values from captured requests
- Document error responses and rate limiting headers if observed
- Describe multi-step auth flows if present

**Supplementary docs:**
- Generate a README.md covering: API overview, auth method, base URL, common use cases, rate limiting, special headers
- End the README with a "Permission and rate limits" receipt for the user to fill in before first run, with blank fields for: permission basis (own site, written permission, public data, or official API); terms and robots.txt checked on (date) for the paths the client calls; rate limit per minute and max requests per run, backing off on 429 and honouring Retry-After; stop conditions (401, 403 and 429 mean stop, not work around); an honest user agent naming the client plus a contact URL; write methods off by default or behind an explicit approval flag; personal data fields collected, if any, and their retention period. Leave every field blank for the user rather than guessing an answer

Save the OpenAPI spec to: `{scripts_dir}/openapi.json`
Save the README to: `{scripts_dir}/README.md`
Optionally create: `{scripts_dir}/examples.md` with curl examples