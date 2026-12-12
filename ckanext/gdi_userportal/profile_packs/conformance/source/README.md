<!--
SPDX-FileCopyrightText: 2026 Stichting Health-RI

SPDX-License-Identifier: Apache-2.0
-->

# Source of the R8 conformance rules

`healthdcat-cardinality-rules.json` is the cardinality and requirement level of every HealthDCAT-AP property per
access layer, as the HealthDCAT-AP Release 8 specification publishes it. It is committed unchanged; the
mandatory-properties file `../healthdcat_r8.json` is generated from it by `conformance_build.py`.

| | |
|---|---|
| Source | https://data.health.europa.eu/healthdcat-ap/releases/release-8/context/healthdcat-cardinality-rules.json |
| Release | HealthDCAT-AP `release-8` |
| sha256 | `5c932223380a2a0ac6bee40a70a36b914ccde7a028287df2d3fa876b762a7029` (also recorded in `../healthdcat_r8.json`) |
| Licence | The specification page says it is published under CC0 and links CC BY 4.0; it is treated here as CC BY 4.0 (the stricter one), see the `.license` file |

To update it for a new release: download the file from the release's `context/` folder, replace this one, run
`python3 -m ckanext.gdi_userportal.profile_packs.conformance_build` (it reads this file by default) and commit the
regenerated `../healthdcat_r8.json`; `test_the_committed_file_is_what_the_real_rules_produce` fails when the two
differ. Change the table above in the same commit.
