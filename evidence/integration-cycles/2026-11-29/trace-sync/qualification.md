# Qualification record: Sew trace sync

## Exact integration-based source

- Source commit: `17fdae18bf471c976dd9c21b83e3a85e97651a82`
- Source tree: `c182fab70100675b9e7f8cb7cf2533b748cc5228`
- Integration base: `a894acc2705cf67217f1228f02d138d9bab37663`
- Integration base tree: `9b0bb3386ce34b14be5c16711e5f70ac779e69bd`
- Command: `GITLIBS=/tmp/prf-local-gitlibs bb backstop:fast`
- Result recorded for the exact source tree: passed; lint reported zero errors and 112 warnings.

## Staging resolution and queue result

- Resolved staging candidate: `7c1fd85a739a0aa41c48e2bdce2a1caa5217a8b3`
- Parents: pre-queue staging `daad62d7cbbc93391a10f9aaf9ca828e8fc033af` and reviewed source `17fdae18bf471c976dd9c21b83e3a85e97651a82`.
- The candidate resolved the manifest and verifier overlap while retaining the staging tree and its `deps.edn`. Its change relative to the pre-queue staging tip is limited to `etc/trace-solidity-manifest.edn` and `scripts/trace-solidity-verify`.
- Command: `GITLIBS=/tmp/prf-local-gitlibs bb backstop:fast` on the resolved staging tree. Result: passed; lint reported zero errors and 127 warnings.
- JJQ item 180: landed at staging result `d533fef6` (`psmwxqmrmumo`) on 2026-11-29 23:09:59 UTC after the queue check completed successfully.

This record summarizes command results observed in the working session; it is not a signed execution receipt. The independent review also noted that Sew-005 remains unverified and unqualified because its source regeneration failed exporter conformance.
