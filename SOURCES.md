# Upstream Data Sources & Licensing (`SOURCES.md`)

This document records every upstream data source, publisher, license/terms, and scope used by **`tanzania-law-kb`** (see also [`LICENSE`](LICENSE) and [`NOTICE`](NOTICE)).

## License Separation Principle

- **Project Code & Original Project Contributions** (`src/`, `tests/`, CLI, MCP server, glossary, Chinese translations, compliance summaries, and structured redline extractions): Licensed under the **Apache License, Version 2.0** ([`LICENSE`](LICENSE)).
- **Upstream Statutory Texts & Metadata**: Governed by the respective licenses and official reproduction terms of each upstream publisher listed below.

---

## 1. Consolidated Legislation & AKN/HTML Metadata (CC BY 4.0)

| Source | Exact URL | Publisher / Maintainer | License / Terms | Scope in `tanzania-law-kb` |
| --- | --- | --- | --- | --- |
| **TanzLII** | https://tanzlii.org/ <br> https://tanzlii.org/en/legislation/ | Tanzania Legal Information Institute (TanzLII), powered by **Laws.Africa** | **CC BY 4.0** ([Creative Commons Attribution 4.0 International](https://creativecommons.org/licenses/by/4.0/)) | Principal & subsidiary legislation catalog (`catalog.py`), Akoma Ntoso (AKN) / PeachJam HTML texts, PDFs, and legislative metadata (`source_origin='tanzlii_catalog'`). |
| **Laws.Africa** | https://laws.africa/ | Laws.Africa | **CC BY 4.0** ([Creative Commons Attribution 4.0 International](https://creativecommons.org/licenses/by/4.0/)) | Consolidated legislation compilations, AKN XML/HTML markup, and structured metadata distributed via TanzLII. |

> **CC BY 4.0 Attribution**: Consolidated legislation, Akoma Ntoso (AKN)/HTML texts, and legislative metadata sourced from **TanzLII** (`https://tanzlii.org/`) and **Laws.Africa** (`https://laws.africa/`) are licensed under the **Creative Commons Attribution 4.0 International License** (`https://creativecommons.org/licenses/by/4.0/`).

---

## 2. Official Tanzanian Government & Statutory Publishers

Original English and Swahili statutory texts, Revised Editions (R.E.), Annual Supplements (A.S.), and Government Notices (GN) published by ministries, departments, and agencies of the **United Republic of Tanzania** remain subject to their respective official copyright and public-domain/reproduction terms.

| Source | Exact URL | Publisher | License / Terms | Scope in `tanzania-law-kb` |
| --- | --- | --- | --- | --- |
| **OSG e-Library** | https://elibrary.osg.go.tz/ <br> https://elibrary.osg.go.tz/server/api/discover/search/objects | Office of the Solicitor General (OSG), United Republic of Tanzania | Official Government of Tanzania statutory repository; subject to official copyright & reproduction terms | DSpace 9.1 catalog & bitstream PDFs (`official_sources.py`, `source_origin='osg_api'`), including core principal acts (R.E. 2023 / A.S. 2025) and subsidiary regulations. |
| **OAGMIS** | https://oagmis.oag.go.tz/ | Office of the Attorney General (OAG), United Republic of Tanzania | Official Government of Tanzania statutory repository; subject to official copyright & OAG reproduction terms | Principal & subsidiary legislation and Government Notice (GN) PDFs (`official_sources.py`, `https://oagmis.oag.go.tz/portal/legislation/<id>/download`). |
| **TRA (Tanzania Revenue Authority)** | https://www.tra.go.tz/ <br> https://www.tra.go.tz/index.php/laws | Tanzania Revenue Authority | Official Government of Tanzania agency publication | Tax Administration Act, Finance Acts, and tax/VAT/transfer-pricing regulations (`official_sources.py`, `update_checker.py`, `source_origin='tra_laws'`). |
| **TRAT (Tax Revenue Appeals Tribunal)** | https://www.trat.go.tz/ | Tax Revenue Appeals Tribunal | Official Government of Tanzania tribunal publication | Tax Administration (General) Regulations, 2016 PDF (`official_sources.py`). |
| **Mining Commission (Tume ya Madini)** | https://www.tumemadini.go.tz/ | Mining Commission, Ministry of Minerals | Official Government of Tanzania regulatory authority | Mining (Cap. 123) subsidiary regulations and GNs (mineral rights, local content, value addition, trading, safety, CSR, disputes) (`official_sources.py`). |
| **NEMC** | https://www.nemc.or.tz/ | National Environment Management Council | Official Government of Tanzania regulatory authority | Environmental Management (Cap. 191) regulations (hazardous waste, e-waste, noise, air/water/soil quality, fees & charges) (`official_sources.py`). |
| **TISEZA** | https://www.tiseza.go.tz/ | Tanzania Investment and Special Economic Zones Authority | Official Government of Tanzania authority | Tanzania Investment and Special Economic Zones Act, 2025 (Cap. 38) English authoritative PDF (`official_sources.py`, `supplement_loader.py`). |
| **Parliament of Tanzania (Bunge)** | https://www.parliament.go.tz/ <br> https://www.parliament.go.tz/acts-list | Parliament of the United Republic of Tanzania | Official legislative publication | Newly enacted Acts and Bills metadata/PDFs for manual update checks (`update_checker.py`, `source_origin='parliament_acts'`). |
| **Ministry of Labour (`kazi.go.tz`)** | https://www.kazi.go.tz/ | Prime Minister's Office — Labour, Youth, Employment and Persons with Disability | Official Government of Tanzania ministry publication | Fallback PDF source for Labour Institutions (General) Regulations, 2016 (GN No. 45 of 2016) (`official_sources.py`). |
| **Ministry of Lands (`lands.go.tz`)** | https://www.lands.go.tz/ | Ministry of Lands, Housing and Human Settlements Development | Official Government of Tanzania ministry publication | Urban Planning (Use Groups and Use Classes) Regulations (GN No. 91) (`official_sources.py`). |
| **BRELA** | https://www.brela.go.tz/ | Business Registrations and Licensing Agency | Official Government of Tanzania agency publication | Companies Forms Amendment, 2026 (GN No. 82 of 2026) (`official_sources.py`). |

---

## 3. International Sources

| Source | Exact URL | Publisher / Origin | License / Terms | Scope |
| --- | --- | --- | --- | --- |
| **FAOLEX** | https://faolex.fao.org/ <br> https://faolex.fao.org/docs/pdf/tan71740.pdf | Food and Agriculture Organization of the United Nations (FAO) | FAOLEX Database / FAO Terms of Use | Used in `official_sources.py` for the *Environmental Management (Environmental Impact Assessment and Audit) Regulations* PDF (`tan71740.pdf`). |

---

## 4. Optional Offline Embedding Model (Not Bundled in Git)

| Component | Exact URL | Upstream Author | License | Scope |
| --- | --- | --- | --- | --- |
| **BGE-M3 ONNX INT8** | https://huggingface.co/gpahal/bge-m3-onnx-int8 | BAAI (`BAAI/bge-m3`) / `gpahal` (ONNX INT8 quantization) | MIT License | Optional local ONNX embedding model downloaded by the user for offline semantic search (`README.md`). |
