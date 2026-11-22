# Specifications used by the Schema conformance test

Official UK Open Banking Read/Write API specifications, copied unchanged from Open Banking Limited's repository
[OpenBankingUK/read-write-api-specs](https://github.com/OpenBankingUK/read-write-api-specs) (`dist/openapi/`).

| Folder | Release (git tag) | Used for tenant profiles on |
|---|---|---|
| `obie/3.1.11/` | `v3.1.11` | UK Open Banking v3.1 |
| `obie/4.0.1-Update-1/` | `v4.0.1-Update-1` | UK Open Banking v4.0 |

Files: `account-info-openapi.yaml` (AIS), `payment-initiation-openapi.yaml` (PIS),
`confirmation-funds-openapi.yaml` (CoF).

Published by Open Banking Limited under its [open licence](https://www.openbanking.org.uk/open-licence).
To update, download the files from the new tag into a new folder and change `SPEC_RELEASES` in `attest_schema.py`.
