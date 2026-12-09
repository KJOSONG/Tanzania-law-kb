"""官方免拦截数据源抓取与业务相关性分层模块（OSG DSpace 9.1 / TRA / 本机独立 PDF）。"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

import httpx
from bs4 import BeautifulSoup

from tanzania_law_kb.catalog import extract_year, normalize_act, normalize_chapter, normalize_gn

OSG_SEARCH_API = "https://elibrary.osg.go.tz/server/api/discover/search/objects"
OSG_ITEM_BUNDLES_API = "https://elibrary.osg.go.tz/server/api/core/items/{uuid}/bundles"
TRA_LAWS_URL = "https://www.tra.go.tz/index.php/laws"

# 核心业务领域关键词（命中则归入 core 层，生成 Gemini 3.8 中文翻译与合规摘要；其余归入 non_core 仅做英文入库 + FTS5/向量）
CORE_BUSINESS_KEYWORDS = (
    "mining", "mineral", "local content", "extractive", "explosive",
    "employment", "labour", "labor", "occupational health", "osha", "non-citizen",
    "workers' compensation", "worker's compensation", "social security", "nssf", "wcf",
    "income tax", "value added tax", "vat", "tax administration", "finance act",
    "excise", "customs", "revenue authority",
    "environmental management", "water resources", "forest", "petroleum", "energy", "electricity",
    "investment", "special economic", "export processing", "companies", "business licensing",
    "business names", "arbitration", "fair competition", "data protection",
    "land act", "village land", "land acquisition", "urban planning",
    "immigration", "citizenship", "passport", "anti-money laundering", "corruption",
    "weights and measures", "public finance", "interpretation of laws",
)

CORE_CHAPTERS = {
    "Chapter 1", "Chapter 15", "Chapter 38", "Chapter 44", "Chapter 45", "Chapter 50",
    "Chapter 54", "Chapter 101", "Chapter 113", "Chapter 114", "Chapter 118",
    "Chapter 123", "Chapter 131", "Chapter 147", "Chapter 148", "Chapter 191",
    "Chapter 208", "Chapter 212", "Chapter 213", "Chapter 263", "Chapter 272",
    "Chapter 285", "Chapter 297", "Chapter 300", "Chapter 323", "Chapter 329",
    "Chapter 331", "Chapter 332", "Chapter 340", "Chapter 348", "Chapter 355",
    "Chapter 366", "Chapter 373", "Chapter 392", "Chapter 399", "Chapter 403",
    "Chapter 414", "Chapter 420", "Chapter 423", "Chapter 436", "Chapter 447",
}

# 15 部核心业务主法 + 2025 修订条例（OSG / TRA / VelmaLaw 实测 HTTP 200 PDF 直链）
CORE_OFFICIAL_PDFS: list[dict[str, Any]] = [
    {
        "slug": "osg/cap-123-mining-act-re2023-as2025",
        "title_en": "Mining Act (R.E. 2023 A.S. 2025)",
        "title_zh": "矿业法 (Cap.123 R.E.2023 A.S.2025 合并定本)",
        "chapter_no": "Chapter 123",
        "pdf_url": "https://elibrary.osg.go.tz/server/api/core/bitstreams/21be95f0-9b09-4b4d-8979-a94f512586a4/content",
        "category": "一、核心矿业法规体系",
        "priority": 1,
    },
    {
        "slug": "osg/gn-253-2025-mining-mineral-rights",
        "title_en": "Mining (Mineral Rights) (Amendment) Regulations, 2025",
        "title_zh": "矿业(矿权)修订条例 GN 253/2025",
        "gn_no": "GN No. 253 of 2025",
        "pdf_url": "https://elibrary.osg.go.tz/server/api/core/bitstreams/412cbd66-2c77-4e6e-a805-83b2a2c1de19/content",
        "category": "一、核心矿业法规体系",
        "priority": 2,
    },
    {
        "slug": "osg/gn-150-2025-mining-value-addition",
        "title_en": "Mining (Value Addition) (Amendment) Regulations, 2025",
        "title_zh": "矿业(增值加工)修订条例 GN 150/2025",
        "gn_no": "GN No. 150 of 2025",
        "pdf_url": "https://elibrary.osg.go.tz/server/api/core/bitstreams/de120de0-5c48-4268-bf93-854a557f7121/content",
        "category": "一、核心矿业法规体系",
        "priority": 3,
    },
    {
        "slug": "velma/gn-563-2025-mining-local-content",
        "title_en": "Mining (Local Content) (Amendment) Regulations, 2025",
        "title_zh": "矿业(本地成分)修订条例 GN 563/2025",
        "gn_no": "GN No. 563 of 2025",
        "pdf_url": "https://velmalaw.co.tz/wp-content/uploads/2025/09/VELMA-law-Website-Mining-Local-Content-Amendment-Regulations-2025.pdf",
        "category": "一、核心矿业法规体系",
        "priority": 4,
    },
    {
        "slug": "osg/cap-366-elra",
        "title_en": "Employment and Labour Relations Act (Cap. 366)",
        "title_zh": "就业和劳动关系法 (ELRA Cap.366)",
        "chapter_no": "Chapter 366",
        "pdf_url": "https://elibrary.osg.go.tz/server/api/core/bitstreams/3230b9fe-5935-4654-b5e2-117e8e7f8c2c/content",
        "category": "二、劳动与就业法规",
        "priority": 5,
    },
    {
        "slug": "osg/cap-297-osha-re2023",
        "title_en": "Occupational Health and Safety Act (R.E. 2023)",
        "title_zh": "职业健康与安全法 (OSHA Cap.297 R.E.2023)",
        "chapter_no": "Chapter 297",
        "pdf_url": "https://elibrary.osg.go.tz/server/api/core/bitstreams/ece82fc2-cd97-43e4-bb38-eacc6d4ee3fc/content",
        "category": "二、劳动与就业法规",
        "priority": 6,
    },
    {
        "slug": "osg/cap-436-non-citizens-re2023-as2025",
        "title_en": "Non-Citizens (Employment Regulation) Act (R.E. 2023 A.S. 2025)",
        "title_zh": "非公民(就业监管)法 (Cap.436 R.E.2023 A.S.2025)",
        "chapter_no": "Chapter 436",
        "pdf_url": "https://elibrary.osg.go.tz/server/api/core/bitstreams/54c53cfa-607b-42f2-b1e1-b91f3e772564/content",
        "category": "二、劳动与就业法规",
        "priority": 7,
    },
    {
        "slug": "osg/cap-332-income-tax-re2023-as2025",
        "title_en": "Income Tax Act (R.E. 2023 A.S. 2025)",
        "title_zh": "所得税法 (Cap.332 R.E.2023 A.S.2025)",
        "chapter_no": "Chapter 332",
        "pdf_url": "https://elibrary.osg.go.tz/server/api/core/bitstreams/d8e39776-4616-4386-bd1c-8ce8eb2caa3c/content",
        "category": "四、税务法规",
        "priority": 8,
    },
    {
        "slug": "osg/cap-148-vat-re2023-as2025",
        "title_en": "Value Added Tax Act (R.E. 2023 A.S. 2025)",
        "title_zh": "增值税法 (Cap.148 R.E.2023 A.S.2025)",
        "chapter_no": "Chapter 148",
        "pdf_url": "https://elibrary.osg.go.tz/server/api/core/bitstreams/2fd3df3b-cdd5-40da-a5a5-46b90261cfd4/content",
        "category": "四、税务法规",
        "priority": 9,
    },
    {
        "slug": "tra/tax-administration-act",
        "title_en": "Tax Administration Act",
        "title_zh": "税收管理法",
        "chapter_no": "Chapter 438",
        "pdf_url": "https://www.tra.go.tz/images/uploads/acts/Tax_Administration_Act.pdf",
        "category": "四、税务法规",
        "priority": 10,
    },
    {
        "slug": "tra/finance-act-2026",
        "title_en": "The Finance Act, 2026",
        "title_zh": "2026年财政法",
        "year": 2026,
        "pdf_url": "https://www.tra.go.tz/images/uploads/acts/THE_FINANCE_ACT%2C_2026.pdf",
        "category": "四、税务法规",
        "priority": 11,
    },
    {
        "slug": "osg/cap-191-ema-re2023",
        "title_en": "Environmental Management Act (R.E. 2023)",
        "title_zh": "环境管理法 (EMA Cap.191 R.E.2023)",
        "chapter_no": "Chapter 191",
        "pdf_url": "https://elibrary.osg.go.tz/server/api/core/bitstreams/17a8e629-cba5-4a50-8c45-b45d3c3b0c0d/content",
        "category": "六、环境与安全法规",
        "priority": 12,
    },
    {
        "slug": "osg/act-5-2025-ema-amendment",
        "title_en": "Environmental Management (Amendment) Act, 2025",
        "title_zh": "环境管理(修订)法 Act No.5/2025",
        "act_no": "Act No. 5 of 2025",
        "year": 2025,
        "pdf_url": "https://elibrary.osg.go.tz/server/api/core/bitstreams/ac747284-c209-4a7a-b729-be01f49226a9/content",
        "category": "六、环境与安全法规",
        "priority": 13,
    },
    {
        "slug": "osg/cap-38-investment-sez-re2023-as2025",
        "title_en": "Tanzania Investment and Special Economic Zones Act, 2025",
        "title_zh": "投资与经济特区法 (Cap.38 R.E.2023)",
        "chapter_no": "Chapter 38",
        "pdf_url": "https://www.tiseza.go.tz/uploads/documents/en-1775024006-THE%20INVESTMENT%20AND%20SPECIAL%20ECONOMIC%20ZONES%20ACT%202025.pdf",
        "category": "三、商业与投资法规",
        "priority": 14,
    },
    {
        "slug": "osg/cap-113-land-act-re2023-as2025",
        "title_en": "Land Act (R.E. 2023 A.S. 2025)",
        "title_zh": "土地法 (Cap.113 R.E.2023 A.S.2025)",
        "chapter_no": "Chapter 113",
        "pdf_url": "https://elibrary.osg.go.tz/server/api/core/bitstreams/f0254150-82b3-429e-8a62-4385f561a99a/content",
        "category": "五、土地与自然资源法规",
        "priority": 15,
    },
    {
        "slug": "osg/cap-114-village-land-re2023",
        "title_en": "Village Land Act (R.E. 2023)",
        "title_zh": "乡村土地法 (Cap.114 R.E.2023)",
        "chapter_no": "Chapter 114",
        "pdf_url": "https://elibrary.osg.go.tz/server/api/core/bitstreams/be79054f-2906-4c4e-ac46-cc357fa3eb13/content",
        "category": "五、土地与自然资源法规",
        "priority": 16,
    },
    {
        "slug": "osg/cap-323-forest-act-re2023",
        "title_en": "Forest Act (R.E. 2023)",
        "title_zh": "森林法 (Cap.323 R.E.2023)",
        "chapter_no": "Chapter 323",
        "pdf_url": "https://elibrary.osg.go.tz/server/api/core/bitstreams/a85abfc7-09a2-4950-b860-e0f1c8d846a8/content",
        "category": "六、环境与安全法规",
        "priority": 17,
    },
    {
        "slug": "osg/cap-212-companies-act-re2023",
        "title_en": "Companies Act (R.E. 2023)",
        "title_zh": "公司法 (Cap.212 R.E.2023)",
        "chapter_no": "Chapter 212",
        "pdf_url": "https://elibrary.osg.go.tz/server/api/core/bitstreams/efb290c1-f5d8-4bb0-b203-6f39825e5fc0/content",
        "category": "三、商业与投资法规",
        "priority": 18,
    },
    {
        "slug": "osg/cap-54-immigration-re2023",
        "title_en": "Immigration Act (R.E. 2023)",
        "title_zh": "移民法 (Cap.54 R.E.2023)",
        "chapter_no": "Chapter 54",
        "pdf_url": "https://elibrary.osg.go.tz/server/api/core/bitstreams/b97cece2-cede-4099-9903-a6fe8fd7decd/content",
        "category": "七、移民与工作许可法规",
        "priority": 19,
    },
    {
        "slug": "osg/cap-50-nssf-re2023-as2025",
        "title_en": "National Social Security Fund Act (R.E. 2023 A.S. 2025)",
        "title_zh": "国家社保基金法 (NSSF Cap.50 R.E.2023 A.S.2025)",
        "chapter_no": "Chapter 50",
        "pdf_url": "https://elibrary.osg.go.tz/server/api/core/bitstreams/160db0e5-e7ad-48e8-ab03-14d725828a7a/content",
        "category": "二、劳动与就业法规",
        "priority": 20,
    },
    {
        "slug": "osg/cap-263-wcf-re2023-as2025",
        "title_en": "Workers Compensation Act (R.E. 2023 A.S. 2025)",
        "title_zh": "工人赔偿法 (WCF Cap.263 R.E.2023 A.S.2025)",
        "chapter_no": "Chapter 263",
        "pdf_url": "https://elibrary.osg.go.tz/server/api/core/bitstreams/38c8d834-01df-4c88-af32-993c3791e64a/content",
        "category": "二、劳动与就业法规",
        "priority": 21,
    },
]

# 本地补充 PDF 清单占位（相关官方补库法规已通过官方源入库）
LOCAL_REMAINING_PDFS: list[dict[str, Any]] = []

# 33 条核心业务领域缺失 GN 实施条例（经官方源实测 HTTP 200 + %PDF，含 T1/T2 分层）
SUPPLEMENT_CORE_GNS: list[dict[str, Any]] = [
    # --- 矿业（Cap. 123，16 条） ---
    {
        "slug": "tumemadini/gn-1-2018-mining-mineral-rights",
        "title_en": "Mining (Mineral Rights) Regulations, 2018",
        "title_zh": "矿业(矿业权)条例 (GN 1/2018)",
        "chapter_no": "Chapter 123",
        "gn_no": "GN No. 1 of 2018",
        "year": 2018,
        "tier": "T1",
        "category": "一、核心矿业法规体系",
        "pdf_url": "https://www.tumemadini.go.tz/media/uploads/regulations/2025/01/14/The-Mining-Mineral-Rights-Regulations-2018-GN-01-1.pdf",
    },
    {
        "slug": "tumemadini/gn-2-2018-minerals-concentrates-trading",
        "title_en": "Mining (Minerals and Mineral Concentrates Trading) Regulations, 2018",
        "title_zh": "矿业(矿产与精矿贸易)条例 (GN 2/2018)",
        "chapter_no": "Chapter 123",
        "gn_no": "GN No. 2 of 2018",
        "year": 2018,
        "tier": "T1",
        "category": "一、核心矿业法规体系",
        "pdf_url": "https://www.tumemadini.go.tz/media/uploads/regulations/2025/01/14/The-Mining-Minerals-2018-GN-02-1.pdf",
    },
    {
        "slug": "tumemadini/gn-3-2018-mining-local-content",
        "title_en": "Mining (Local Content) Regulations, 2018",
        "title_zh": "矿业(本地成分)条例 (GN 3/2018)",
        "chapter_no": "Chapter 123",
        "gn_no": "GN No. 3 of 2018",
        "year": 2018,
        "tier": "T1",
        "category": "一、核心矿业法规体系",
        "pdf_url": "https://www.tumemadini.go.tz/media/uploads/regulations/2025/01/14/The-Mining-Local-Content-Regulations-2018-GN-03-1.pdf",
    },
    {
        "slug": "tumemadini/gn-5-2018-mineral-beneficiation",
        "title_en": "Mining (Mineral Beneficiation) Regulations, 2018",
        "title_zh": "矿业(选矿富集)条例 (GN 5/2018)",
        "chapter_no": "Chapter 123",
        "gn_no": "GN No. 5 of 2018",
        "year": 2018,
        "tier": "T1",
        "category": "一、核心矿业法规体系",
        "pdf_url": "https://www.tumemadini.go.tz/media/uploads/regulations/2025/01/14/MINERAL-BENEFICIATION-REGULATIONS-1.pdf",
    },
    {
        "slug": "tumemadini/mining-safety-occupational-health-env-2010",
        "title_en": "Mining (Safety, Occupational Health and Environmental Protection) Regulations",
        "title_zh": "矿业(安全、职业健康与环境保护)条例",
        "chapter_no": "Chapter 123",
        "year": 2010,
        "tier": "T1",
        "category": "一、核心矿业法规体系",
        "pdf_url": "https://www.tumemadini.go.tz/media/uploads/regulations/2025/01/14/The-Mining-Safety-occupational-Health-and-Environmental-P_NCge8nf.pdf",
    },
    {
        "slug": "tumemadini/gn-138-2019-minerals-trading-amendment",
        "title_en": "Mining (Minerals and Mineral Concentrates Trading) (Amendment) Regulations, 2019",
        "title_zh": "矿业(矿产与精矿贸易)(修订)条例 (GN 138/2019)",
        "chapter_no": "Chapter 123",
        "gn_no": "GN No. 138 of 2019",
        "year": 2019,
        "tier": "T1",
        "category": "一、核心矿业法规体系",
        "pdf_url": "https://www.tumemadini.go.tz/media/uploads/regulations/2025/01/14/The-Mining-Minerals-and-Mineral-Concentrates-Trading-2019-GN138-1.pdf",
    },
    {
        "slug": "tumemadini/mining-value-addition-regulations-2020",
        "title_en": "Mining (Value Addition) Regulations, 2020",
        "title_zh": "矿业(增值加工)条例 (2020)",
        "chapter_no": "Chapter 123",
        "year": 2020,
        "tier": "T1",
        "category": "一、核心矿业法规体系",
        "pdf_url": "https://www.tumemadini.go.tz/media/uploads/regulations/2025/01/14/The-Mining-Value-Addition-Regulations-2020-1.pdf",
    },
    {
        "slug": "tumemadini/gn-409-2023-mining-csr",
        "title_en": "Mining (Corporate Social Responsibility) Regulations, 2023",
        "title_zh": "矿业(企业社会责任)条例 (GN 409/2023)",
        "chapter_no": "Chapter 123",
        "gn_no": "GN No. 409 of 2023",
        "year": 2023,
        "tier": "T1",
        "category": "一、核心矿业法规体系",
        "pdf_url": "https://www.tumemadini.go.tz/media/uploads/regulations/2025/01/14/THE-CORPORATE-SOCIAL-RESPONSIBILITY-REGULATIONS-2023-1.pdf",
    },
    {
        "slug": "tumemadini/gn-692-2025-mining-csr-amendment",
        "title_en": "Mining (Corporate Social Responsibility) (Amendment) Regulations, 2025",
        "title_zh": "矿业(企业社会责任)(修订)条例 (GN 692/2025)",
        "chapter_no": "Chapter 123",
        "gn_no": "GN No. 692 of 2025",
        "year": 2025,
        "tier": "T2",
        "category": "一、核心矿业法规体系",
        "pdf_url": "https://www.tumemadini.go.tz/media/uploads/regulations/2026/08/14/CSR_AMENDMENTS_GN_NO._692_OF_2025_19_DECEMBER_2025.pdf",
    },
    {
        "slug": "tumemadini/gn-323-2021-mining-disputes-resolution",
        "title_en": "Mining (Disputes Resolution) Rules, 2021",
        "title_zh": "矿业(争议解决)规则 (GN 323/2021)",
        "chapter_no": "Chapter 123",
        "gn_no": "GN No. 323 of 2021",
        "year": 2021,
        "tier": "T2",
        "category": "一、核心矿业法规体系",
        "pdf_url": "https://www.tumemadini.go.tz/media/uploads/regulations/2025/01/14/The-Mining-Disputes-Resolutions-Rules-2021.pdf",
    },
    {
        "slug": "tumemadini/mining-env-protection-small-scale-2010",
        "title_en": "Mining (Environmental Protection for Small Scale Mining) Regulations, 2010",
        "title_zh": "矿业(小规模采矿环境保护)条例 (2010)",
        "chapter_no": "Chapter 123",
        "year": 2010,
        "tier": "T2",
        "category": "一、核心矿业法规体系",
        "pdf_url": "https://www.tumemadini.go.tz/media/uploads/regulations/2025/01/14/The-Mining-Environmental-Protections-for-small-scale-Mini_eJ6baI6.pdf",
    },
    {
        "slug": "tumemadini/gn-419-2022-mineral-rights-amendment",
        "title_en": "Mining (Mineral Rights) (Amendment) Regulations, 2022",
        "title_zh": "矿业(矿业权)(修订)条例 (GN 419/2022)",
        "chapter_no": "Chapter 123",
        "gn_no": "GN No. 419 of 2022",
        "year": 2022,
        "tier": "T2",
        "category": "一、核心矿业法规体系",
        "pdf_url": "https://www.tumemadini.go.tz/media/uploads/regulations/2025/01/14/The-Mining-Mineral-Rights-Amendment-Regulations-2022-GN-419-1.pdf",
    },
    {
        "slug": "tumemadini/gn-479-2022-local-content-amendment",
        "title_en": "Mining (Local Content) (Amendment) Regulations, 2022",
        "title_zh": "矿业(本地成分)(修订)条例 (GN 479/2022)",
        "chapter_no": "Chapter 123",
        "gn_no": "GN No. 479 of 2022",
        "year": 2022,
        "tier": "T2",
        "category": "一、核心矿业法规体系",
        "pdf_url": "https://www.tumemadini.go.tz/media/uploads/regulations/2025/01/14/The-Mining-Local-Content-Amendment-Regulations-2022-GN-479-1.pdf",
    },
    {
        "slug": "tumemadini/mining-diamond-trading-2019",
        "title_en": "Mining (Diamond Trading) Regulations, 2019",
        "title_zh": "矿业(钻石贸易)条例 (2019)",
        "chapter_no": "Chapter 123",
        "year": 2019,
        "tier": "T2",
        "category": "一、核心矿业法规体系",
        "pdf_url": "https://www.tumemadini.go.tz/media/uploads/regulations/2025/01/14/THE-MINING-DIAMOND-TRADING-REGULATIONS-2019-1.pdf",
    },
    {
        "slug": "tumemadini/gn-304-2018-integrity-pledge",
        "title_en": "Mining (Integrity Pledge) Regulations, 2018",
        "title_zh": "矿业(廉洁承诺)条例 (GN 304/2018)",
        "chapter_no": "Chapter 123",
        "gn_no": "GN No. 304 of 2018",
        "year": 2018,
        "tier": "T2",
        "category": "一、核心矿业法规体系",
        "pdf_url": "https://www.tumemadini.go.tz/media/uploads/regulations/2025/01/14/THE-MINING-INTERGRITY-PLEDGE-REGULATIONS-2_raOKW9J.-304-OF-2018-1.pdf",
    },
    {
        "slug": "tumemadini/gn-58-2022-government-minerals-warehouse",
        "title_en": "Mining (Government Minerals Warehouse) Regulations, 2022",
        "title_zh": "矿业(国家矿产仓库)条例 (GN 58/2022)",
        "chapter_no": "Chapter 123",
        "gn_no": "GN No. 58 of 2022",
        "year": 2022,
        "tier": "T2",
        "category": "一、核心矿业法规体系",
        "pdf_url": "https://www.tumemadini.go.tz/media/uploads/regulations/2025/01/14/Subsidiary-legislation-The-Mining-Government-Minerals-War_QluKQgv.pdf",
    },
    # --- 劳动（Cap. 366 / 300，2 条） ---
    {
        "slug": "osg/gn-47-2017-elra-general-regulations",
        "title_en": "Employment and Labour Relations (General) Regulations, 2016",
        "title_zh": "就业与劳动关系(通用)条例 (GN 47/2017)",
        "chapter_no": "Chapter 366",
        "gn_no": "GN No. 47 of 2017",
        "year": 2017,
        "tier": "T1",
        "category": "二、劳动与就业法规",
        "pdf_url": "https://elibrary.osg.go.tz/server/api/core/bitstreams/9cb0042d-bdca-42e6-b41e-75f38e58777e/content",
    },
    {
        "slug": "osg/gn-45-2017-labour-institutions-general",
        "title_en": "Labour Institutions (General) Regulations, 2016",
        "title_zh": "劳动机构(通用)条例 (GN 45/2017)",
        "chapter_no": "Chapter 300",
        "gn_no": "GN No. 45 of 2017",
        "year": 2017,
        "tier": "T1",
        "category": "二、劳动与就业法规",
        "pdf_url": "https://elibrary.osg.go.tz/server/api/core/bitstreams/aca1403c-1945-46fa-ad0b-fb81555567e6/content",
        "fallback_pdf_url": "https://www.kazi.go.tz/uploads/documents/en-1599782417-1489142915-GN%2045%20THE%20LABOUR%20INSTITUTIONS%20(GENERAL)%20REGULATIONS,%202016.pdf",
    },
    # --- 税务（Cap. 438 / 332 / 148，5 条） ---
    {
        "slug": "tra/gn-101-2016-tax-administration-general",
        "title_en": "Tax Administration (General) Regulations, 2016",
        "title_zh": "税收管理(通用)条例 (GN 101/2016)",
        "chapter_no": "Chapter 438",
        "gn_no": "GN No. 101 of 2016",
        "year": 2016,
        "tier": "T1",
        "category": "四、税务法规",
        "pdf_url": "https://www.trat.go.tz/uploads/documents/en-1691743987-en-1662107221-tax%20administration%20general%20regulations.pdf",
    },
    {
        "slug": "tra/gn-166-2018-transfer-pricing",
        "title_en": "Tax Administration (Transfer Pricing) Regulations, 2018",
        "title_zh": "税收管理(转让定价)条例 (GN 166/2018)",
        "chapter_no": "Chapter 438",
        "gn_no": "GN No. 166 of 2018",
        "year": 2018,
        "tier": "T1",
        "category": "四、税务法规",
        "pdf_url": "https://www.tra.go.tz/images/uploads/regulations/TAX_ADMINISTRATION_(TRANSFER_PRICING)_REGULATION,_2018.pdf",
    },
    {
        "slug": "tra/gn-352l-2025-income-tax-amendment",
        "title_en": "Income Tax (Amendment) Regulations, 2025",
        "title_zh": "所得税(修订)条例 (GN 352L/2025)",
        "chapter_no": "Chapter 332",
        "gn_no": "GN No. 352L of 2025",
        "year": 2025,
        "tier": "T1",
        "category": "四、税务法规",
        "pdf_url": "https://www.tra.go.tz/images/uploads/regulations/Subsidiary_legislation_%28The_Income_Tax_%28Amendment%29_Regulations%2C_2025%29.pdf",
    },
    {
        "slug": "tra/vat-exemptions-monitoring-2018",
        "title_en": "Value Added Tax (Exemptions Monitoring Procedures) Regulations, 2018",
        "title_zh": "增值税(免税监管程序)条例 (2018)",
        "chapter_no": "Chapter 148",
        "year": 2018,
        "tier": "T1",
        "category": "四、税务法规",
        "pdf_url": "https://www.tra.go.tz/images/uploads/regulations/THE_VALUE_ADDED_TAX_EXEMPTIONS_MONITORING_PROCEDURES_REGULATIONS_2018.pdf",
    },
    {
        "slug": "tra/gn-36-2020-small-vendors-registration",
        "title_en": "Tax Administration (Registration of Small Vendors and Service Providers) Regulations, 2020",
        "title_zh": "税收管理(小微商户与服务商登记)条例 (GN 36/2020)",
        "chapter_no": "Chapter 438",
        "gn_no": "GN No. 36 of 2020",
        "year": 2020,
        "tier": "T2",
        "category": "四、税务法规",
        "pdf_url": "https://www.tra.go.tz/images/uploads/regulations/TAX_ADMINISTRATION_%28REGISTRATION_OF_SMALL_VENDORS_AND_SERVICE_PROVIDERS%29_REGULATIONS_2020.pdf",
    },
    # --- 环评（Cap. 191，9 条） ---
    {
        "slug": "nemc/gn-1580-2026-fees-charges-amendment",
        "title_en": "Environment Management (Fees and Charges) (Amendment) Regulations, 2026",
        "title_zh": "环境管理(收费与规费)(修订)条例 (GN 1580/2026)",
        "chapter_no": "Chapter 191",
        "gn_no": "GN No. 1580 of 2026",
        "year": 2026,
        "tier": "T1",
        "category": "六、环境与安全法规",
        "pdf_url": "https://www.nemc.or.tz/uploads/publications/6a8efdc4245f1.pdf",
    },
    {
        "slug": "akn/tz/act/gn/2005/349",
        "title_en": "Environmental Impact Assessment and Audit Regulations, 2005",
        "title_zh": "环境影响评价与审计条例 (GN 349/2005)",
        "chapter_no": "Chapter 191",
        "gn_no": "GN No. 349 of 2005",
        "year": 2005,
        "tier": "T1",
        "category": "六、环境与安全法规",
        "pdf_url": "https://faolex.fao.org/docs/pdf/tan71740.pdf",
    },
    {
        "slug": "nemc/gn-267-2021-environmental-experts",
        "title_en": "Environmental Management (Registration and Practice of Environmental Experts) Regulations, 2021",
        "title_zh": "环境管理(环评专家注册与执业)条例 (GN 267/2021)",
        "chapter_no": "Chapter 191",
        "gn_no": "GN No. 267 of 2021",
        "year": 2021,
        "tier": "T1",
        "category": "六、环境与安全法规",
        "pdf_url": "https://www.nemc.or.tz/uploads/publications/sw-1696846053-Registration%20and%20Practice%20Env.%20Experts%20REGULATIONS,%202021.pdf",
    },
    {
        "slug": "nemc/gn-387-2021-fees-and-charges",
        "title_en": "Environmental Management (Fees and Charges) Regulations, 2021",
        "title_zh": "环境管理(收费与规费)条例 (GN 387/2021)",
        "chapter_no": "Chapter 191",
        "gn_no": "GN No. 387 of 2021",
        "year": 2021,
        "tier": "T1",
        "category": "六、环境与安全法规",
        "pdf_url": "https://www.nemc.or.tz/uploads/publications/sw-1645446807-FEES%20AND%20CHARGES_REGULATIONS,%202021.pdf",
    },
    {
        "slug": "nemc/gn-389-2021-hazardous-waste",
        "title_en": "Environmental Management (Hazardous Waste Control and Management) Regulations, 2021",
        "title_zh": "环境管理(危险废物控制与管理)条例 (GN 389/2021)",
        "chapter_no": "Chapter 191",
        "gn_no": "GN No. 389 of 2021",
        "year": 2021,
        "tier": "T1",
        "category": "六、环境与安全法规",
        "pdf_url": "https://www.nemc.or.tz/uploads/publications/sw-1645446901-HAZARDOUS%20WASTES_REGULATIONS%202021.pdf",
    },
    {
        "slug": "nemc/gn-32-2015-noise-vibrations",
        "title_en": "Environmental Management (Standards for the Control of Noise and Vibrations Pollution) Regulations, 2015",
        "title_zh": "环境管理(噪声与振动污染控制标准)条例 (GN 32/2015)",
        "chapter_no": "Chapter 191",
        "gn_no": "GN No. 32 of 2015",
        "year": 2015,
        "tier": "T2",
        "category": "六、环境与安全法规",
        "pdf_url": "https://www.nemc.or.tz/uploads/publications/sw-1645447070-NOISE%20POLLUTION%20REGULATIONS_2015.pdf",
    },
    {
        "slug": "nemc/gn-388-2021-e-waste",
        "title_en": "Environmental Management (Control and Management of E-Waste) Regulations, 2021",
        "title_zh": "环境管理(电子废物控制与管理)条例 (GN 388/2021)",
        "chapter_no": "Chapter 191",
        "gn_no": "GN No. 388 of 2021",
        "year": 2021,
        "tier": "T2",
        "category": "六、环境与安全法规",
        "pdf_url": "https://www.nemc.or.tz/uploads/publications/sw-1645446706-e_WASTES%20REGULATIONS_2021.pdf",
    },
    {
        "slug": "nemc/air-quality-standards-2007",
        "title_en": "Environmental Management (Air Quality Standards) Regulations, 2007",
        "title_zh": "环境管理(空气质量标准)条例 (2007)",
        "chapter_no": "Chapter 191",
        "year": 2007,
        "tier": "T2",
        "category": "六、环境与安全法规",
        "pdf_url": "https://www.nemc.or.tz/uploads/publications/sw-1645446559-Air_Quality_Standards_Regulations_2007.pdf",
    },
    {
        "slug": "nemc/water-quality-standards-2007",
        "title_en": "Environmental Management (Water Quality Standards) Regulations, 2007",
        "title_zh": "环境管理(水质标准)条例 (2007)",
        "chapter_no": "Chapter 191",
        "year": 2007,
        "tier": "T2",
        "category": "六、环境与安全法规",
        "pdf_url": "https://www.nemc.or.tz/uploads/publications/sw-1660810388-The%20Environmental%20Management%20(water%20Quality%20Standards)Regulations,%202007%20.pdf",
    },
    {
        "slug": "nemc/soil-quality-standards-2007",
        "title_en": "Environmental Management (Soil Quality Standards) Regulations, 2007",
        "title_zh": "环境管理(土壤质量标准)条例 (2007)",
        "chapter_no": "Chapter 191",
        "year": 2007,
        "tier": "T2",
        "category": "六、环境与安全法规",
        "pdf_url": "https://www.nemc.or.tz/uploads/publications/sw-1660810278-The%20Environmental%20Management%20(Soil%20Quality%20Standards)Regulations,%202007%20.pdf",
    },
    # --- 土地规划与公司商业（Cap. 355 / 212，2 条） ---
    {
        "slug": "lands/gn-91-2018-urban-planning-use-groups",
        "title_en": "Urban Planning (Use Groups and Use Classes) Regulations, 2018",
        "title_zh": "城市规划(用地分类与用途组别)条例 (GN 91/2018)",
        "chapter_no": "Chapter 355",
        "gn_no": "GN No. 91 of 2018",
        "year": 2018,
        "tier": "T2",
        "category": "五、土地与自然资源法规",
        "pdf_url": "https://www.lands.go.tz/uploads/documents/sw-1682061038-GN.%2091%20USE%20GROUPS%20AND%20USE%20CLASSES.pdf",
    },
    {
        "slug": "brela/gn-82-2026-companies-forms-amendment",
        "title_en": "Companies (Forms) (Amendment) Rules, 2026",
        "title_zh": "公司(表格)(修订)规则 (GN 82/2026)",
        "chapter_no": "Chapter 212",
        "gn_no": "GN No. 82 of 2026",
        "year": 2026,
        "tier": "T1",
        "category": "三、商业与投资法规",
        "pdf_url": "https://www.brela.go.tz/uploads/documents/sw-1775728778-NEW%20COMPANIES%20FORMS,%202026.pdf",
    },
]

# 第二批：29 条来自总检察署官网 (oagmis.oag.go.tz) 免拦截官方直链
SUPPLEMENT_OAGMIS_GNS: list[dict[str, Any]] = [
    # --- 投资（Cap. 38，4 条） ---
    {
        "slug": "oagmis/gn-466-2025-investment-sez-regulations",
        "title_en": "Kanuni za Uwekezaji na Maeneo Maalumu ya Kiuchumi za Mwaka 2025",
        "title_zh": "投资与经济特区条例 (GN 466/2025 斯语定本)",
        "chapter_no": "Chapter 38",
        "gn_no": "GN No. 466 of 2025",
        "year": 2025,
        "tier": "T1",
        "category": "三、商业与投资法规",
        "pdf_url": "https://oagmis.oag.go.tz/portal/legislation/4556/download",
    },
    {
        "slug": "oagmis/gn-477-2023-tanzania-investment-regulations",
        "title_en": "The Tanzania Investment Regulations, 2023",
        "title_zh": "坦桑尼亚投资条例 (GN 477/2023)",
        "chapter_no": "Chapter 38",
        "gn_no": "GN No. 477 of 2023",
        "year": 2023,
        "tier": "T1",
        "category": "三、商业与投资法规",
        "pdf_url": "https://oagmis.oag.go.tz/portal/legislation/1938/download",
    },
    {
        "slug": "oagmis/gn-83-2024-tanzania-investment-amendment",
        "title_en": "The Tanzania Investment (Amendment) Regulations, 2024",
        "title_zh": "坦桑尼亚投资(修订)条例 (GN 83/2024)",
        "chapter_no": "Chapter 38",
        "gn_no": "GN No. 83 of 2024",
        "year": 2024,
        "tier": "T2",
        "category": "三、商业与投资法规",
        "pdf_url": "https://oagmis.oag.go.tz/portal/legislation/2954/download",
    },
    {
        "slug": "oagmis/gn-471-2024-tanzania-investment-amendment-2",
        "title_en": "The Tanzania Investment (Amendment) Regulations, 2024",
        "title_zh": "坦桑尼亚投资(修订)条例 (GN 471/2024)",
        "chapter_no": "Chapter 38",
        "gn_no": "GN No. 471 of 2024",
        "year": 2024,
        "tier": "T2",
        "category": "三、商业与投资法规",
        "pdf_url": "https://oagmis.oag.go.tz/portal/legislation/3305/download",
    },
    # --- 移民（Cap. 54，7 条） ---
    {
        "slug": "oagmis/gn-246-2016-immigration-amendment",
        "title_en": "The Immigration (Amendment) Regulations, 2016",
        "title_zh": "移民(修订)条例 (GN 246/2016)",
        "chapter_no": "Chapter 54",
        "gn_no": "GN No. 246 of 2016",
        "year": 2016,
        "tier": "T1",
        "category": "七、移民与工作许可法规",
        "pdf_url": "https://oagmis.oag.go.tz/portal/legislation/3080/download",
    },
    {
        "slug": "oagmis/gn-247-2016-immigration-visa",
        "title_en": "The Immigration (Visa) Regulations, 2016",
        "title_zh": "移民(签证)条例 (GN 247/2016)",
        "chapter_no": "Chapter 54",
        "gn_no": "GN No. 247 of 2016",
        "year": 2016,
        "tier": "T1",
        "category": "七、移民与工作许可法规",
        "pdf_url": "https://oagmis.oag.go.tz/portal/legislation/3081/download",
    },
    {
        "slug": "oagmis/gn-428-2023-immigration-amendment",
        "title_en": "The Immigration (Amendment) Regulations, 2023",
        "title_zh": "移民(修订)条例 (GN 428/2023)",
        "chapter_no": "Chapter 54",
        "gn_no": "GN No. 428 of 2023",
        "year": 2023,
        "tier": "T1",
        "category": "七、移民与工作许可法规",
        "pdf_url": "https://oagmis.oag.go.tz/portal/legislation/2491/download",
    },
    {
        "slug": "oagmis/gn-605-2025-immigration-visa-amendment",
        "title_en": "The Immigration (Visa) (Amendment) Regulations, 2025",
        "title_zh": "移民(签证)(修订)条例 (GN 605/2025)",
        "chapter_no": "Chapter 54",
        "gn_no": "GN No. 605 of 2025",
        "year": 2025,
        "tier": "T1",
        "category": "七、移民与工作许可法规",
        "pdf_url": "https://oagmis.oag.go.tz/portal/legislation/4567/download",
    },
    {
        "slug": "oagmis/gn-138-2022-immigration-rights-privileges",
        "title_en": "The Immigration (Rights and Privileges) Regulations, 2022",
        "title_zh": "移民(权利与特权)条例 (GN 138/2022)",
        "chapter_no": "Chapter 54",
        "gn_no": "GN No. 138 of 2022",
        "year": 2022,
        "tier": "T2",
        "category": "七、移民与工作许可法规",
        "pdf_url": "https://oagmis.oag.go.tz/portal/legislation/769/download",
    },
    {
        "slug": "oagmis/gn-121-2024-immigration-amendment",
        "title_en": "The Immigration (Amendment) Regulations, 2024",
        "title_zh": "移民(修订)条例 (GN 121/2024)",
        "chapter_no": "Chapter 54",
        "gn_no": "GN No. 121 of 2024",
        "year": 2024,
        "tier": "T2",
        "category": "七、移民与工作许可法规",
        "pdf_url": "https://oagmis.oag.go.tz/portal/legislation/2992/download",
    },
    {
        "slug": "oagmis/gn-675-2024-immigration-visa-amendment",
        "title_en": "The Immigration (Visa) (Amendment) Regulations, 2024",
        "title_zh": "移民(签证)(修订)条例 (GN 675/2024)",
        "chapter_no": "Chapter 54",
        "gn_no": "GN No. 675 of 2024",
        "year": 2024,
        "tier": "T2",
        "category": "七、移民与工作许可法规",
        "pdf_url": "https://oagmis.oag.go.tz/portal/legislation/3492/download",
    },
    # --- 非公民雇佣（Cap. 436，3 条） ---
    {
        "slug": "oagmis/gn-331-2016-non-citizen-employment",
        "title_en": "The Non-Citizen (Employment Regulation) Regulations, 2016",
        "title_zh": "非公民(就业监管)条例 (GN 331/2016)",
        "chapter_no": "Chapter 436",
        "gn_no": "GN No. 331 of 2016",
        "year": 2016,
        "tier": "T1",
        "category": "七、移民与工作许可法规",
        "pdf_url": "https://oagmis.oag.go.tz/portal/legislation/3105/download",
    },
    {
        "slug": "oagmis/gn-487a-2025-prohibition-business-non-citizens",
        "title_en": "The Business Licensing (Prohibition of Business Activities for Non-Citizens) Order, 2025",
        "title_zh": "商业许可(禁止非公民从事特定商业活动)令 (GN 487A/2025)",
        "chapter_no": "Chapter 101",
        "gn_no": "GN No. 487A of 2025",
        "year": 2025,
        "tier": "T1",
        "category": "七、移民与工作许可法规",
        "pdf_url": "https://oagmis.oag.go.tz/portal/legislation/4549/download",
    },
    {
        "slug": "oagmis/gn-138-2026-non-citizens-fourth-schedule",
        "title_en": "The Non-Citizens (Employment Regulation) (Amendment of the Fourth Schedule) Order, 2026",
        "title_zh": "非公民(就业监管)(第四附表修订)令 (GN 138/2026)",
        "chapter_no": "Chapter 436",
        "gn_no": "GN No. 138 of 2026",
        "year": 2026,
        "tier": "T2",
        "category": "七、移民与工作许可法规",
        "pdf_url": "https://oagmis.oag.go.tz/portal/legislation/4622/download",
    },
    # --- 公司商业（Cap. 212，4 条） ---
    {
        "slug": "oagmis/gn-478-2023-companies-beneficial-ownership",
        "title_en": "The Companies (Beneficial Ownership) Regulations, 2023",
        "title_zh": "公司(实益所有权)条例 (GN 478/2023)",
        "chapter_no": "Chapter 212",
        "gn_no": "GN No. 478 of 2023",
        "year": 2023,
        "tier": "T1",
        "category": "三、商业与投资法规",
        "pdf_url": "https://oagmis.oag.go.tz/portal/legislation/4152/download",
    },
    {
        "slug": "oagmis/gn-485-2023-companies-retention-disposal",
        "title_en": "The Companies (Retention and Disposal of Company Documents) Regulations, 2023",
        "title_zh": "公司(公司文件保存与处置)条例 (GN 485/2023)",
        "chapter_no": "Chapter 212",
        "gn_no": "GN No. 485 of 2023",
        "year": 2023,
        "tier": "T2",
        "category": "三、商业与投资法规",
        "pdf_url": "https://oagmis.oag.go.tz/portal/legislation/4159/download",
    },
    {
        "slug": "oagmis/gn-386-2021-companies-forms-amendments",
        "title_en": "The Companies (Forms) (Amendments) Rules, 2021",
        "title_zh": "公司(表格)(修订)规则 (GN 386/2021)",
        "chapter_no": "Chapter 212",
        "gn_no": "GN No. 386 of 2021",
        "year": 2021,
        "tier": "T2",
        "category": "三、商业与投资法规",
        "pdf_url": "https://oagmis.oag.go.tz/portal/legislation/161/download",
    },
    {
        "slug": "oagmis/gn-158m-2026-companies-fees-amendment",
        "title_en": "The Companies (Fees Payable to the Registrar) (Amendment) Regulations, 2026",
        "title_zh": "公司(注册官规费)(修订)条例 (GN 158M/2026)",
        "chapter_no": "Chapter 212",
        "gn_no": "GN No. 158M of 2026",
        "year": 2026,
        "tier": "T2",
        "category": "三、商业与投资法规",
        "pdf_url": "https://oagmis.oag.go.tz/portal/legislation/4654/download",
    },
    # --- 土地（Cap. 113 / 334 / 116 / 216，5 条） ---
    {
        "slug": "oagmis/gn-142-2022-land-mortgage-amendment",
        "title_en": "The Land (Procedure for Mortgage of Land) (Amendment) Regulations, 2022",
        "title_zh": "土地(土地抵押程序)(修订)条例 (GN 142/2022)",
        "chapter_no": "Chapter 113",
        "gn_no": "GN No. 142 of 2022",
        "year": 2022,
        "tier": "T1",
        "category": "五、土地与自然资源法规",
        "pdf_url": "https://oagmis.oag.go.tz/portal/legislation/773/download",
    },
    {
        "slug": "oagmis/gn-448c-2023-land-fees-amendment",
        "title_en": "The Land (Fees) (Amendment) Regulations, 2023",
        "title_zh": "土地(规费)(修订)条例 (GN 448C/2023)",
        "chapter_no": "Chapter 113",
        "gn_no": "GN No. 448C of 2023",
        "year": 2023,
        "tier": "T1",
        "category": "五、土地与自然资源法规",
        "pdf_url": "https://oagmis.oag.go.tz/portal/legislation/1312/download",
    },
    {
        "slug": "oagmis/gn-448d-2023-land-registration-amendment",
        "title_en": "The Land Registration (Amendment) Rules, 2023",
        "title_zh": "土地登记(修订)规则 (GN 448D/2023)",
        "chapter_no": "Chapter 334",
        "gn_no": "GN No. 448D of 2023",
        "year": 2023,
        "tier": "T2",
        "category": "五、土地与自然资源法规",
        "pdf_url": "https://oagmis.oag.go.tz/portal/legislation/1313/download",
    },
    {
        "slug": "oagmis/gn-114-2020-land-use-planning",
        "title_en": "The Land Use Planning Regulations, 2020",
        "title_zh": "土地利用规划条例 (GN 114/2020)",
        "chapter_no": "Chapter 116",
        "gn_no": "GN No. 114 of 2020",
        "year": 2020,
        "tier": "T2",
        "category": "五、土地与自然资源法规",
        "pdf_url": "https://oagmis.oag.go.tz/portal/legislation/400/download",
    },
    {
        "slug": "oagmis/gn-171-2023-land-disputes-courts",
        "title_en": "The Land Disputes Courts (District Land and Housing Tribunal) (Amendment) Regulations, 2023",
        "title_zh": "土地争议法庭(地区土地与住房法庭)(修订)条例 (GN 171/2023)",
        "chapter_no": "Chapter 216",
        "gn_no": "GN No. 171 of 2023",
        "year": 2023,
        "tier": "T2",
        "category": "五、土地与自然资源法规",
        "pdf_url": "https://oagmis.oag.go.tz/portal/legislation/1329/download",
    },
    # --- 职业安全 OSHA（Cap. 297，3 条） ---
    {
        "slug": "oagmis/gn-280-2016-osha-notification",
        "title_en": "The Occupational Safety and Health (Notification of Occupational Diseases, Injuries and Dangerous Occurrences) Rules, 2016",
        "title_zh": "职业安全与健康(职业病、工伤及危险事故通报)规则 (GN 280/2016)",
        "chapter_no": "Chapter 297",
        "gn_no": "GN No. 280 of 2016",
        "year": 2016,
        "tier": "T1",
        "category": "二、劳动与就业法规",
        "pdf_url": "https://oagmis.oag.go.tz/portal/legislation/3095/download",
    },
    {
        "slug": "oagmis/gn-999-2020-osha-general-admin-amendment",
        "title_en": "The Occupational Health And Safety (General Administrative) (Amendment) Rules, 2020",
        "title_zh": "职业健康与安全(一般行政管理)(修订)规则 (GN 999/2020)",
        "chapter_no": "Chapter 297",
        "gn_no": "GN No. 999 of 2020",
        "year": 2020,
        "tier": "T1",
        "category": "二、劳动与就业法规",
        "pdf_url": "https://oagmis.oag.go.tz/portal/legislation/668/download",
    },
    {
        "slug": "oagmis/gn-352h-2025-osha-general-admin-amendment",
        "title_en": "The Occupational Safety and Health (General Administrative) (Amendment) Rules, 2025",
        "title_zh": "职业安全与健康(一般行政管理)(修订)规则 (GN 352H/2025)",
        "chapter_no": "Chapter 297",
        "gn_no": "GN No. 352H of 2025",
        "year": 2025,
        "tier": "T1",
        "category": "二、劳动与就业法规",
        "pdf_url": "https://oagmis.oag.go.tz/portal/legislation/4539/download",
    },
    # --- 环评 EIA（Cap. 191，3 条） ---
    {
        "slug": "oagmis/gn-957-2024-eia-audit-amendment",
        "title_en": "The Environmental Impact Assessment and Audit (Amendment) Regulations, 2024",
        "title_zh": "环境影响评价与审计(修订)条例 (GN 957/2024)",
        "chapter_no": "Chapter 191",
        "gn_no": "GN No. 957 of 2024",
        "year": 2024,
        "tier": "T1",
        "category": "六、环境与安全法规",
        "pdf_url": "https://oagmis.oag.go.tz/portal/legislation/3910/download",
    },
    {
        "slug": "oagmis/gn-369-2024-environmental-performance-bond",
        "title_en": "The Environmental Management (Environmental Performance Bond) Regulations, 2024",
        "title_zh": "环境管理(环境履约保证金)条例 (GN 369/2024)",
        "chapter_no": "Chapter 191",
        "gn_no": "GN No. 369 of 2024",
        "year": 2024,
        "tier": "T1",
        "category": "六、环境与安全法规",
        "pdf_url": "https://oagmis.oag.go.tz/portal/legislation/3204/download",
    },
    {
        "slug": "oagmis/gn-158o-2026-env-fees-amendment",
        "title_en": "The Environmental Management (Fees and Charges) (Amendment) Regulations, 2026",
        "title_zh": "环境管理(收费与规费)(修订)条例 (GN 158O/2026)",
        "chapter_no": "Chapter 191",
        "gn_no": "GN No. 158O of 2026",
        "year": 2026,
        "tier": "T2",
        "category": "六、环境与安全法规",
        "pdf_url": "https://oagmis.oag.go.tz/portal/legislation/4656/download",
    },
]

SUPPLEMENT_ALL_GNS: list[dict[str, Any]] = SUPPLEMENT_CORE_GNS + SUPPLEMENT_OAGMIS_GNS


def classify_business_tier(
    title_en: str,
    category: str | None = None,
    chapter_no: str | None = None,
    is_pilot: int = 0,
) -> str:
    """判定法规属于业务核心(core，需中文摘要+翻译)还是非核心(non_core，仅英文原文+向量检索)。"""
    if is_pilot:
        return "core"
    if chapter_no and chapter_no in CORE_CHAPTERS:
        return "core"
    haystack = f"{title_en} {category or ''}".lower()
    if any(kw in haystack for kw in CORE_BUSINESS_KEYWORDS):
        return "core"
    return "non_core"


def fetch_osg_catalog_page(
    client: httpx.Client,
    page: int = 0,
    size: int = 50,
    resolve_bitstreams: bool = False,
) -> tuple[list[dict[str, Any]], int]:
    """从 OSG DSpace 9.1 开放 REST API 拉取一页官方馆藏记录。"""
    resp = client.get(OSG_SEARCH_API, params={"page": page, "size": size})
    resp.raise_for_status()
    data = resp.json()
    sr = data.get("_embedded", {}).get("searchResult", {})
    total_elements = int(sr.get("page", {}).get("totalElements", 0))
    objs = sr.get("_embedded", {}).get("objects", [])

    items: list[dict[str, Any]] = []
    for obj in objs:
        idx = obj.get("_embedded", {}).get("indexableObject", {})
        uuid = idx.get("uuid")
        title_en = (idx.get("name") or "").strip()
        if not uuid or not title_en:
            continue

        chapter_no = normalize_chapter(title_en)
        act_no = normalize_act(title_en)
        gn_no = normalize_gn(title_en)
        year = extract_year(title_en)
        pdf_url = None

        if resolve_bitstreams:
            try:
                bun_resp = client.get(OSG_ITEM_BUNDLES_API.format(uuid=uuid))
                if bun_resp.status_code == 200:
                    for bun in bun_resp.json().get("_embedded", {}).get("bundles", []):
                        if bun.get("name") == "ORIGINAL":
                            bs_href = bun.get("_links", {}).get("bitstreams", {}).get("href")
                            if bs_href:
                                bs_resp = client.get(bs_href)
                                if bs_resp.status_code == 200:
                                    for bit in bs_resp.json().get("_embedded", {}).get("bitstreams", []):
                                        c_href = bit.get("_links", {}).get("content", {}).get("href")
                                        if c_href:
                                            pdf_url = c_href
                                            break
                            break
            except httpx.HTTPError:
                pass

        items.append(
            {
                "slug": f"osg/item/{uuid}",
                "title_en": title_en,
                "category": "OSG 电子图书馆官方馆藏",
                "chapter_no": chapter_no,
                "act_no": act_no,
                "gn_no": gn_no,
                "year": year,
                "pdf_url": pdf_url,
                "source_origin": "osg_api",
                "is_pilot": 0,
                "priority": 60,
            }
        )
    return items, total_elements


def fetch_tra_tax_pdfs(client: httpx.Client) -> list[dict[str, Any]]:
    """抓取 TRA 税务局公开税法 PDF 列表。"""
    resp = client.get(TRA_LAWS_URL)
    resp.raise_for_status()
    soup = BeautifulSoup(resp.text, "html.parser")
    seen: set[str] = set()
    items: list[dict[str, Any]] = []
    for a in soup.select('a[href$=".pdf"], a[href*=".pdf"]'):
        href = (a.get("href") or "").strip()
        if not href:
            continue
        url = href if href.startswith("http") else f"https://www.tra.go.tz{href}"
        if url in seen:
            continue
        seen.add(url)
        title = a.get_text(" ", strip=True) or Path(href).stem.replace("_", " ")
        slug_safe = re.sub(r"[^a-z0-9]+", "-", Path(href).stem.lower()).strip("-")[:60]
        items.append(
            {
                "slug": f"tra/{slug_safe}",
                "title_en": title,
                "category": "四、税务法规",
                "chapter_no": normalize_chapter(title),
                "act_no": normalize_act(title),
                "year": extract_year(title),
                "pdf_url": url,
                "source_origin": "tra_laws",
                "is_pilot": 0,
                "priority": 25,
            }
        )
    return items
