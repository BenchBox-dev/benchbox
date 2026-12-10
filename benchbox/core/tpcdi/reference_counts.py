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
    10: {
        "AccountIncremental": 0,
        "Audit": 1402,
        "BatchDate": 3,
        "CashTransactionIncremental": 0,
        "CustomerIncremental": 0,
        "DImessages": 222019,
        "DailyMarketIncremental": 0,
        "DimAccount": 56531,
        "DimBroker": 14239,
        "DimCompany": 5000,
        "DimCustomer": 21923,
        "DimDate": 25933,
        "DimSecurity": 8658,
        "DimTime": 86400,
        "DimTrade": 1302248,
        "FactCashBalances": 1088273,
        "FactHoldings": 1206578,
        "FactMarketHistory": 5285024,
        "FactWatches": 2412745,
        "FinWire": 470025,
        "Financial": 457025,
        "HoldingIncremental": 0,
        "Industry": 102,
        "Prospect": 50059,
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
    10: {
        "report_sha256": "74a0561f6900daa9d978e815fb251fa4b93070fc505e77c4fe42123b85288a24",
        "row_counts": {"rh": 15980433, "ri1": 67451, "ri2": 67381},
    },
    100: {
        "report_sha256": "ab123e03a7447dd0df630fb55b0003afb74d7e92c1cf5becf9c44cfe42e869d4",
        "row_counts": {"rh": 160873381, "ri1": 677582, "ri2": 677508},
    },
}

REFERENCE_SOURCES: dict[str, dict[int, SourceReference]] = {
    "digen": DIGEN_SOURCE_REFERENCES,
    "benchbox-datagen": NATIVE_SOURCE_REFERENCES,
}
