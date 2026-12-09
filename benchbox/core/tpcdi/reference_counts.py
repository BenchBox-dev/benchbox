from __future__ import annotations

from typing import TypedDict


class SourceReference(TypedDict):
    report_sha256: str
    row_counts: dict[str, int]


REFERENCE_ROW_COUNTS: dict[int, dict[str, int]] = {
    3: {
        "AccountIncremental": 0,
        "Audit": 1402,
        "BatchDate": 3,
        "CashTransactionIncremental": 0,
        "CustomerIncremental": 0,
        "DImessages": 190243,
        "DailyMarketIncremental": 0,
        "DimAccount": 16211,
        "DimBroker": 4293,
        "DimCompany": 1500,
        "DimCustomer": 6481,
        "DimDate": 25933,
        "DimSecurity": 3147,
        "DimTime": 86400,
        "DimTrade": 391406,
        "FactCashBalances": 330844,
        "FactHoldings": 362768,
        "FactMarketHistory": 1286344,
        "FactWatches": 724068,
        "FinWire": 102476,
        "Financial": 98576,
        "HoldingIncremental": 0,
        "Industry": 102,
        "Prospect": 15018,
        "ProspectIncremental": 0,
        "StatusType": 6,
        "TaxRate": 320,
        "TradeIncremental": 0,
        "TradeType": 5,
        "WatchIncremental": 0,
    },
    5: {
        "AccountIncremental": 0,
        "Audit": 1402,
        "BatchDate": 3,
        "CashTransactionIncremental": 0,
        "CustomerIncremental": 0,
        "DImessages": 236944,
        "DailyMarketIncremental": 0,
        "DimAccount": 27486,
        "DimBroker": 7144,
        "DimCompany": 2500,
        "DimCustomer": 10879,
        "DimDate": 25933,
        "DimSecurity": 4732,
        "DimTime": 86400,
        "DimTrade": 651124,
        "FactCashBalances": 550003,
        "FactHoldings": 603591,
        "FactMarketHistory": 2428824,
        "FactWatches": 1206601,
        "FinWire": 204561,
        "Financial": 198061,
        "HoldingIncremental": 0,
        "Industry": 102,
        "Prospect": 25029,
        "ProspectIncremental": 0,
        "StatusType": 6,
        "TaxRate": 320,
        "TradeIncremental": 0,
        "TradeType": 5,
        "WatchIncremental": 0,
    },
}

DIGEN_SOURCE_REFERENCES: dict[int, SourceReference] = {
    3: {
        "report_sha256": "bd6c3292471e5b16612add8117272c8cf160ef22009e2fa74d23f1bda2cabc5d",
        "row_counts": {"rh": 4539962, "ri1": 19900, "ri2": 19855},
    },
    5: {
        "report_sha256": "473a7b6ebf037b6fb4c790e5cb09a080b791220ae4533430ecb6354da6e528b8",
        "row_counts": {"rh": 7804509, "ri1": 33380, "ri2": 33455},
    },
}

NATIVE_SOURCE_REFERENCES: dict[int, SourceReference] = {
    3: {
        "report_sha256": "61c7be53a5958d90e2fd8631c6e1fdfcc5e7f51da2c5214337315069d98e3632",
        "row_counts": DIGEN_SOURCE_REFERENCES[3]["row_counts"],
    },
    5: {
        "report_sha256": "a49079dd49f34ae6ac416217a8caba4d9710f5e56da3c464921cd4e3461c7117",
        "row_counts": DIGEN_SOURCE_REFERENCES[5]["row_counts"],
    },
}

REFERENCE_SOURCES: dict[str, dict[int, SourceReference]] = {
    "digen": DIGEN_SOURCE_REFERENCES,
    "benchbox-datagen": NATIVE_SOURCE_REFERENCES,
}

NATIVE_SOURCE_MANIFEST_SHA256: dict[str, dict[int, str]] = {
    "0.3.0": {3: "87faecb8faac0c02b1ecdebae600766dc6949cc6551c83cc2988fc26ce9bf572"},
}


class DownsampleReference(TypedDict):
    seed: int
    manifest_hash: str
    row_counts: dict[str, int]


DOWNSAMPLE_REFERENCES: dict[str, dict[str, dict[float, DownsampleReference]]] = {
    "0.3.0": {
        "6": {
            0.01: {
                "seed": 20261201,
                "manifest_hash": "18349e4e95bc0ef28266ca4b5c852c8c5932b3c30759d053f03bb5642449692c",
                "row_counts": {"rh": 888131, "ri1": 1327, "ri2": 1324},
            },
            0.1: {
                "seed": 20261201,
                "manifest_hash": "e4ad2914743c2a0b960146338e8fff7562d81c8e8c4ac3a5a494df3d5b57b844",
                "row_counts": {"rh": 1530350, "ri1": 2587, "ri2": 2599},
            },
            1.0: {
                "seed": 20261201,
                "manifest_hash": "9675e0702d76b27cb8191f33a052472466d52068205ec110a2f5edc504ac5d67",
                "row_counts": {"rh": 2214462, "ri1": 8391, "ri2": 8353},
            },
        },
    },
}
