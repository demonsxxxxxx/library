"""Wire identifiers for revision text and verified Word cell evidence."""

CELL_ID_PATTERN = r"cell-[1-9][0-9]{0,8}-[1-9][0-9]{0,5}-[1-9][0-9]{0,5}"
WORD_EVIDENCE_ID_PATTERN = rf"^(?:map-[1-9][0-9]{{0,8}}|{CELL_ID_PATTERN})$"
