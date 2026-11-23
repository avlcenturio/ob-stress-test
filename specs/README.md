# Specifications used by the Schema conformance test

## E2E mode: UK Open Banking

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

## Integration mode: Ozone Connect

| Folder | Specification | Release |
|---|---|---|
| `ozone-connect/obie/` | Ozone Connect, UK OBIE account information (`oc-obie-api-spec-ais-2025.50.yaml`) | 2025.50 |
| `ozone-connect/obie/` | Ozone Connect, UK OBIE payment initiation (`oc-obie-api-spec-pis-2025.29.0.yaml`) | 2025.29.0 |

The Ozone Connect specifications that ship with Ozone release 2026.22.5 for UK OBIE. One correction, marked with a
comment in the file: the account subtype code list in the AIS specification has a typo upstream (`PrePaidCardSavings`),
which would make the valid value `Savings` fail; it is split into `PrePaidCard` and `Savings`, as the field's own
description lists them. Second correction: the transaction `status` code list has `PNDG` where the description and UK OBIE
v4.0 say `PDNG`; both are accepted.

