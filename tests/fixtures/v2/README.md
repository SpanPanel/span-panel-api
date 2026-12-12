# v2 API Test Fixtures

Captured from a live SPAN Panel running firmware `spanos2/r202603/05`. Serial numbers are masked (last 4 chars replaced with `XXXX`).

## Files

| File                | Source                     | Notes                                          |
| ------------------- | -------------------------- | ---------------------------------------------- |
| `status.json`       | `GET /api/v2/status`       | v2 status probe response. Serial masked.       |
| `homie_schema.json` | `GET /api/v2/homie/schema` | Flat-firmware schema document. Serials masked. |

`homie_schema.json` is read through `reference_payloads.bootstrap.homie_schema()`. It shipped as package data of `span-panel-api-schema-0` until that adapter was retired in 3.11.0. Its provenance, schema hash and node-type table live in
[`tests/reference_payloads/README.md`](../../reference_payloads/README.md), beside the loader.
