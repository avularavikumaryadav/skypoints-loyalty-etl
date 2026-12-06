"""Business configuration shared by parsers, validators and the warehouse loader."""

# Canonical country codes. Source systems mix ISO-2 (AU), ISO-3 (IND, USA, CAN) and ad-hoc (PHIL) codes,
# so every alias is mapped to ONE canonical code plus the suffix used in the per-country table name.
COUNTRY_REF: dict[str, tuple[str, str]] = {
    "IND": ("IND", "INDIA"), "INDIA": ("IND", "INDIA"),
    "USA": ("USA", "USA"), "US": ("USA", "USA"), "UNITED STATES": ("USA", "USA"),
    "AU": ("AU", "AUSTRALIA"), "AUS": ("AU", "AUSTRALIA"), "AUSTRALIA": ("AU", "AUSTRALIA"),
    "CAN": ("CAN", "CANADA"), "CA": ("CAN", "CANADA"), "CANADA": ("CAN", "CANADA"),
    "PHIL": ("PHIL", "PHILIPPINES"), "PHL": ("PHIL", "PHILIPPINES"), "PH": ("PHIL", "PHILIPPINES"),
}

VALID_TIERS = {"SLV", "GLD", "PLT"}
VALID_ACTIVE = {"A", "I"}
VALID_REDEMPTION_STATUS = {"COMPLETED", "PENDING", "CANCELLED", "REVERSED"}

STALE_AFTER_DAYS = 90          # Stale_Member when days since last flight > 90
MAX_AGE = 120

# Field limits from the design document.
MAX_LEN = {"member_name": 255, "member_id": 18, "tier_code": 5, "agent_name": 255,
           "state": 5, "country": 5, "is_active": 1}
