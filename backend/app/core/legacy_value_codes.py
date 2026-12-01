"""Data rewrite: legacy Chinese stored values -> neutral English codes.

Shared by the public migration ``20261125_neutral_codes`` and the tenant
delta ``tv015_neutral_codes``. All statements use unqualified table names, so
they run against whatever schema the migration's search_path points at.

Legacy values are written as ``\\u`` escapes: they are the exact strings that
older releases stored, kept only so that existing rows can be found.
"""
from collections.abc import Callable

# (table, column, {legacy value: code}) -- plain string columns.
VALUE_CODES: list[tuple[str, str, dict[str, str]]] = [
    ("customer_complaints", "severity", {
        "\u81f4\u547d": "fatal", "\u4e25\u91cd": "serious", "\u4e00\u822c": "general", "\u8f7b\u5fae": "minor"}),
    ("capa_eightd", "severity", {
        "\u81f4\u547d": "fatal", "\u4e25\u91cd": "serious", "\u4e00\u822c": "general", "\u8f7b\u5fae": "minor"}),
    ("audit_plans", "customer_type", {"\u5176\u4ed6": "other"}),
    ("attribute_measurements", "known_standard", {"\u5408\u683c": "pass", "\u4e0d\u5408\u683c": "fail"}),
    ("attribute_measurements", "appraiser_decision", {"\u5408\u683c": "pass", "\u4e0d\u5408\u683c": "fail"}),
    ("gauges", "department", {"\u5b9e\u9a8c\u5ba4": "laboratory"}),
    ("quality_goals", "period", {"\u6708\u5ea6": "monthly", "\u5b63\u5ea6": "quarterly", "\u5e74\u5ea6": "yearly"}),
]

# MSA study conclusions are display texts produced by the engines (English source,
# German via the response catalog).
MSA_CONCLUSIONS = {"\u53ef\u63a5\u53d7": "Acceptable", "\u6761\u4ef6\u63a5\u53d7": "Conditionally acceptable", "\u4e0d\u53ef\u63a5\u53d7": "Not acceptable"}
MSA_CONCLUSION_TABLES = ["grr_results", "bias_results", "linearity_results", "stability_results", "attribute_results"]

# PPAP element names: "<name> (<English name>)"; the leading name becomes German.
PPAP_ELEMENT_NAMES = {
    "\u8bbe\u8ba1\u8bb0\u5f55": "Konstruktionsunterlagen", "\u5de5\u7a0b\u53d8\u66f4\u6587\u4ef6": "Dokumente zu technischen Änderungen",
    "\u5ba2\u6237\u5de5\u7a0b\u6279\u51c6": "Technische Freigabe durch den Kunden", "\u8bbe\u8ba1 FMEA": "Konstruktions-FMEA",
    "\u8fc7\u7a0b\u6d41\u7a0b\u56fe": "Prozessablaufdiagramme", "\u8fc7\u7a0b FMEA": "Prozess-FMEA", "\u63a7\u5236\u8ba1\u5212": "Produktionslenkungsplan",
    "\u6d4b\u91cf\u7cfb\u7edf\u5206\u6790": "Messsystemanalyse", "\u5c3a\u5bf8\u7ed3\u679c": "Maßergebnisse", "\u6750\u6599/\u6027\u80fd\u8bd5\u9a8c\u7ed3\u679c": "Werkstoff-/Funktionsprüfergebnisse",
    "\u521d\u59cb\u8fc7\u7a0b\u7814\u7a76": "Erste Prozessuntersuchungen", "\u5408\u683c\u5b9e\u9a8c\u5ba4\u6587\u4ef6": "Dokumentation qualifiziertes Labor",
    "\u5916\u89c2\u6279\u51c6\u62a5\u544a": "Bericht Freigabe Erscheinungsbild", "\u6837\u4ef6": "Musterteile", "\u68c0\u5177": "Prüfmittel",
    "\u5ba2\u6237\u7279\u6b8a\u8981\u6c42": "Kundenspezifische Anforderungen", "\u96f6\u4ef6\u63d0\u4ea4\u4fdd\u8bc1\u4e66": "Teilevorlagebestätigung",
    "\u6563\u88c5\u6750\u6599\u8981\u6c42\u68c0\u67e5\u8868": "Checkliste Schüttgutanforderungen",
}

# Audit checklist item results inside JSONB arrays ("result" key).
# "basically conform" was only used by demo data and has no own code.
AUDIT_RESULT_CODES = {
    "\u7b26\u5408": "conform", "\u57fa\u672c\u7b26\u5408": "conform",
    "\u4e0d\u7b26\u5408": "nonconform", "\u4e0d\u9002\u7528": "not_applicable",
}
AUDIT_RESULT_COLUMNS = [("audit_plans", "checklist"), ("audit_checklist_templates", "items")]

# CAPA D5 suggestion categories inside JSONB ("category" key).
D5_CATEGORY_CODES = {
    "\u9884\u9632\u63aa\u65bd": "preventive", "\u63a2\u6d4b\u63aa\u65bd": "detection", "\u68c0\u6d4b\u63aa\u65bd": "detection",
    "\u7ea0\u6b63\u63aa\u65bd": "corrective",
}
D5_CATEGORY_COLUMNS = [("recommendation_cache", "suggestions"), ("capa_ai_adoption", "item_ref")]

# Legacy wizard placeholder control names inside FMEA graphs ("name" key).
FMEA_PLACEHOLDER_NAMES = {"\u9884\u9632\u63aa\u65bd": "Prevention measure", "\u63a2\u6d4b\u63aa\u65bd": "Detection measure"}

# Display texts inserted by older migrations / demo connectors -> German.
ROLE_NAMES = {
    "admin": ("\u7cfb\u7edf\u7ba1\u7406\u5458", "Systemadministrator"),
    "manager": ("\u8d28\u91cf\u7ecf\u7406", "Qualitätsmanager"),
    "viewer": ("\u53ea\u8bfb\u7528\u6237", "Nur-Lese-Benutzer"),
    "customer_qe": ("\u5ba2\u6237\u8d28\u91cf\u5de5\u7a0b\u5e08", "Kundenqualitätsingenieur"),
    "supplier_qe": ("\u4f9b\u5e94\u5546\u8d28\u91cf\u5de5\u7a0b\u5e08", "Lieferantenqualitätsingenieur"),
    "field_qe": ("\u73b0\u573a\u8d28\u91cf\u5de5\u7a0b\u5e08", "Fertigungsqualitätsingenieur"),
    "planning_qe": ("\u524d\u671f\u7b56\u5212\u8d28\u91cf\u5de5\u7a0b\u5e08", "Qualitätsingenieur Vorausplanung"),
}
DEFAULT_FACTORY_NAME = ("\u9ed8\u8ba4\u5de5\u5382", "Standardwerk")
AQL_CONFIG_DESCRIPTIONS = {
    "consecutive_accepted_for_reduce_1": ("\u653e\u5bbd\u4e00\u7ea7\u6240\u9700\u8fde\u7eed\u5408\u683c\u6279\u6b21", "Aufeinanderfolgend angenommene Lose für eine Stufe Lockerung"),
    "consecutive_accepted_for_reduce_2": ("\u653e\u5bbd\u4e24\u7ea7\u6240\u9700\u8fde\u7eed\u5408\u683c\u6279\u6b21", "Aufeinanderfolgend angenommene Lose für zwei Stufen Lockerung"),
    "consecutive_rejected_for_tighten_1": ("\u52a0\u4e25\u4e00\u7ea7\u6240\u9700\u8fde\u7eed\u4e0d\u5408\u683c\u6279\u6b21", "Aufeinanderfolgend zurückgewiesene Lose für eine Stufe Verschärfung"),
    "consecutive_rejected_for_tighten_2": ("\u52a0\u4e25\u4e24\u7ea7\u6240\u9700\u8fde\u7eed\u4e0d\u5408\u683c\u6279\u6b21", "Aufeinanderfolgend zurückgewiesene Lose für zwei Stufen Verschärfung"),
    "ppm_threshold_high": ("PPM\u52a0\u4e25\u9608\u503c (parts per million)", "PPM-Schwelle für Verschärfung (parts per million)"),
    "ppm_threshold_low": ("PPM\u653e\u5bbd\u9608\u503c (parts per million)", "PPM-Schwelle für Lockerung (parts per million)"),
    "recommendation_expiry_days": ("\u5efa\u8bae\u8fc7\u671f\u5929\u6570", "Gültigkeit einer Empfehlung in Tagen"),
    "max_aql_default": ("\u9ed8\u8ba4\u6700\u5927AQL", "Standard-Maximal-AQL"),
    "min_aql_default": ("\u9ed8\u8ba4\u6700\u5c0fAQL", "Standard-Minimal-AQL"),
    "safety_defect_freeze_days": ("\u5b89\u5168\u7f3a\u9677\u51bb\u7ed3\u5929\u6570", "Sperrtage nach Sicherheitsfehler"),
    "default_inspection_level": ("\u9ed8\u8ba4\u68c0\u9a8c\u6c34\u5e73", "Standard-Prüfniveau"),
    "default_aql_fallback": ("\u7269\u6599\u9ed8\u8ba4AQL\u4e3aNULL\u65f6\u7684\u56de\u9000\u503c", "Rückfallwert, wenn die Material-Standard-AQL NULL ist"),
}
SAFETY_KEYWORDS = {"\u5b89\u5168": "Sicherheit", "\u5b89\u5168\u7279\u6027": "sicherheitsrelevant"}
LEGACY_REVIEW_SKILL_CONTENT = """## 8D \u62a5\u544a PPT \u5ba1\u67e5\u6807\u51c6

\u5ba1\u67e5 PPT \u5185\u5bb9\u662f\u5426\u7b26\u5408 8D \u62a5\u544a\u8981\u6c42\uff1a
1. \u5c01\u9762\u9f50\u5168\uff088D \u5355\u53f7\u3001\u6807\u9898\u3001\u4e25\u91cd\u5ea6\u3001\u4ea7\u54c1\u7ebf\u3001\u53d1\u8d77\u4eba\u3001\u72b6\u6001\u3001\u65e5\u671f\uff09
2. D1-D8 \u5404\u9875\u975e\u7a7a\uff0c\u5185\u5bb9\u6765\u81ea\u843d\u5e93\u6570\u636e
3. D4 \u6839\u56e0\u5206\u6790\u542b\u9a8c\u8bc1\u8bb0\u5f55\uff08method/result/is_verified + \u8bc1\u636e\u9644\u4ef6\u5f15\u7528\uff09
4. D7 \u9884\u9632\u590d\u53d1\u542b node-action \u5904\u7f6e\u8bb0\u5f55
5. \u8054\u52a8\u9644\u5f55\u542b\u5173\u8054 FMEA \u8282\u70b9\u8be6\u60c5 + SCAR/\u4f9b\u5e94\u5546\u98ce\u9669\u9884\u8b66\u5355\u53f7\u4e0e\u72b6\u6001
6. \u751f\u6210\u4fe1\u606f\u9875\u542b\u7248\u672c\u4e0e\u5ba1\u67e5\u72b6\u6001
\u8fd4\u56de JSON: {passed: bool, issues: [str], suggestions: [str]}
"""
REVIEW_SKILL_CONTENT = """## Prüfkriterien für die 8D-Berichts-PPT

Prüfen, ob der PPT-Inhalt die Anforderungen an einen 8D-Bericht erfüllt:
1. Deckblatt vollständig (8D-Nummer, Titel, Schweregrad, Produktlinie, Ersteller, Status, Datum)
2. Seiten D1-D8 nicht leer, Inhalte stammen aus gespeicherten Daten
3. D4-Ursachenanalyse enthält Verifizierungsnachweise (method/result/is_verified + Verweise auf Nachweisanhänge)
4. D7 Wiederholungsvermeidung enthält node-action-Entscheidungen
5. Verknüpfungsanhang enthält Details der verknüpften FMEA-Knoten + SCAR-/Lieferantenrisiko-Warnungsnummern und Status
6. Seite mit Generierungsinformationen enthält Version und Prüfstatus
Rückgabe JSON: {passed: bool, issues: [str], suggestions: [str]}
"""
PLM_DEMO_TEXTS = {
    "DC-DC\u8f6c\u6362\u5668\u603b\u6210": "DC-DC-Wandler-Baugruppe",
    "\u94dd\u5408\u91d1": "Aluminiumlegierung",
    "\u8f93\u516524V/\u8f93\u51fa12V, 100W": "Eingang 24V/Ausgang 12V, 100W",
    "\u4e3b\u63a7PCBA\u677f": "Hauptsteuer-PCBA",
    "\u4e3b\u529f\u7387\u677f, 4\u5c42PCB": "Hauptleistungsplatine, 4-lagige Leiterplatte",
    "\u4e0a\u58f3\u4f53": "Gehäuseoberteil",
    "\u538b\u94f8\u4ef6, \u8868\u9762\u9633\u6781\u6c27\u5316": "Druckgussteil, Oberfläche eloxiert",
    "\u6563\u70ed\u5668": "Kühlkörper",
    "\u6324\u538b\u578b\u6750, \u9ed1\u8272\u9633\u6781\u6c27\u5316": "Strangpressprofil, schwarz eloxiert",
    "100uF\u9676\u74f7\u7535\u5bb9": "Keramikkondensator 100uF",
    "X7R\u9676\u74f7": "X7R-Keramik",
    "100uF/50V, 1210\u5c01\u88c5": "100uF/50V, Bauform 1210",
    "\u6563\u70ed\u5668\u6750\u6599\u5347\u7ea7": "Materialumstellung Kühlkörper",
    "\u5c06\u6563\u70ed\u5668\u6750\u6599\u4eceAL6063\u5347\u7ea7\u4e3aAL6061\u4ee5\u63d0\u9ad8\u6563\u70ed\u6548\u7387": "Kühlkörpermaterial von AL6063 auf AL6061 umstellen, um die Wärmeableitung zu verbessern",
    "\u6563\u70ed\u6548\u7387\u63d0\u534715%": "Wärmeableitung um 15% verbessert",
    "\u9676\u74f7\u7535\u5bb9\u5bb9\u503c\u8c03\u6574": "Kapazitätsanpassung Keramikkondensator",
    "\u5c06\u4e3b\u63a7\u677f\u4e0a100uF\u7535\u5bb9\u66ff\u6362\u4e3a120uF\u4ee5\u964d\u4f4e\u7eb9\u6ce2": "100uF-Kondensator auf der Hauptsteuerplatine durch 120uF ersetzen, um die Welligkeit zu senken",
    "\u8f93\u51fa\u7eb9\u6ce2\u964d\u4f4e20%": "Ausgangswelligkeit um 20% reduziert",
}
PLM_TEXT_COLUMNS = [("plm_parts", "name"), ("plm_parts", "material"), ("plm_parts", "specification"),
                    ("plm_change_orders", "title"), ("plm_change_orders", "description")]
SPC_ALARM_COMMENTS = {
    "fmea_recommendations": ("\u7f13\u5b58\u7684FMEA\u63a8\u8350\u5217\u8868", "Cached FMEA recommendation list"),
    "confirmed_fmea_id": ("\u7528\u6237\u786e\u8ba4\u7684FMEA\u6587\u6863ID", "FMEA document ID confirmed by the user"),
    "confirmed_fmea_node_id": ("\u7528\u6237\u786e\u8ba4\u7684FMEA\u8282\u70b9ID\uff08\u5982 fm_1\uff09\uff0c\u4e0e confirmed_fmea_id \u6210\u5bf9\u4f7f\u7528",
                               "FMEA node ID confirmed by the user (e.g. fm_1), used together with confirmed_fmea_id"),
}

SEVERITY_CHECK = ("customer_complaints", "ck_customer_complaints_severity", "severity IN ({})")
CUSTOMER_TYPE_CHECK = ("audit_plans", "chk_customer_type",
                       "customer_type IS NULL OR customer_type IN ('OEM', 'Tier 1', 'Tier 2', {})")
SEVERITY_LEGACY = ["\u81f4\u547d", "\u4e25\u91cd", "\u4e00\u822c", "\u8f7b\u5fae"]
SEVERITY_CODES = ["fatal", "serious", "general", "minor"]


def _q(value: str) -> str:
    return "'" + value.replace("'", "''") + "'"


def _jsonb_key_rewrite(table: str, column: str, key: str, old: str, new: str) -> str:
    # jsonb::text renders every pair as "key": "value", so this matches exact values only.
    pattern = f'"{key}": "{old}"'
    target = f'"{key}": "{new}"'
    return (f"UPDATE {table} SET {column} = replace({column}::text, {_q(pattern)}, {_q(target)})::jsonb "
            f"WHERE {column}::text LIKE {_q('%' + pattern + '%')}")


def _check(spec: tuple[str, str, str], values: list[str]) -> list[str]:
    table, name, template = spec
    return [f"ALTER TABLE {table} DROP CONSTRAINT IF EXISTS {name}",
            f"ALTER TABLE {table} ADD CONSTRAINT {name} CHECK ({template.format(', '.join(map(_q, values)))})"]


def upgrade_statements() -> list[str]:
    sql: list[str] = []
    sql += [f"ALTER TABLE {SEVERITY_CHECK[0]} DROP CONSTRAINT IF EXISTS {SEVERITY_CHECK[1]}",
            f"ALTER TABLE {CUSTOMER_TYPE_CHECK[0]} DROP CONSTRAINT IF EXISTS {CUSTOMER_TYPE_CHECK[1]}"]
    for table, column, mapping in VALUE_CODES:
        for old, new in mapping.items():
            sql.append(f"UPDATE {table} SET {column} = {_q(new)} WHERE {column} = {_q(old)}")
    for table, column in AUDIT_RESULT_COLUMNS:
        for old, new in AUDIT_RESULT_CODES.items():
            sql.append(_jsonb_key_rewrite(table, column, "result", old, new))
    for table, column in D5_CATEGORY_COLUMNS:
        for old, new in D5_CATEGORY_CODES.items():
            sql.append(_jsonb_key_rewrite(table, column, "category", old, new))
    for old, new in FMEA_PLACEHOLDER_NAMES.items():
        sql.append(_jsonb_key_rewrite("fmea_documents", "graph_data", "name", old, new))
    sql += _check(SEVERITY_CHECK, SEVERITY_CODES)[1:]
    sql += _check(CUSTOMER_TYPE_CHECK, ["other"])[1:]
    # Display texts written by older migrations (only rows still holding the original value).
    for key, (old, new) in ROLE_NAMES.items():
        sql.append(f"UPDATE role_definitions SET name_zh = {_q(new)} WHERE role_key = {_q(key)} AND name_zh = {_q(old)}")
    sql.append(f"UPDATE factories SET name = {_q(DEFAULT_FACTORY_NAME[1])} WHERE name = {_q(DEFAULT_FACTORY_NAME[0])}")
    for key, (old, new) in AQL_CONFIG_DESCRIPTIONS.items():
        sql.append(f"UPDATE iqc_aql_configs SET description = {_q(new)} WHERE config_key = {_q(key)} AND description = {_q(old)}")
    sql.append(f"UPDATE agent_review_skill SET content = {_q(REVIEW_SKILL_CONTENT)} "
               f"WHERE name = 'capa_ppt_review' AND content = {_q(LEGACY_REVIEW_SKILL_CONTENT)}")
    for old, new in SAFETY_KEYWORDS.items():
        sql.append(
            "UPDATE supplier_risk_configs SET thresholds = jsonb_set(thresholds, '{keywords}', "
            f"(SELECT jsonb_agg(DISTINCT CASE WHEN k = {_q(old)} THEN {_q(new)} ELSE k END) "
            "FROM jsonb_array_elements_text(thresholds->'keywords') AS k)) "
            f"WHERE jsonb_typeof(thresholds->'keywords') = 'array' AND thresholds->'keywords' ? {_q(old)}")
    for table, column in PLM_TEXT_COLUMNS:
        for old, new in PLM_DEMO_TEXTS.items():
            sql.append(f"UPDATE {table} SET {column} = {_q(new)} WHERE {column} = {_q(old)}")
    for old, new in PLM_DEMO_TEXTS.items():
        sql.append(_jsonb_key_rewrite("plm_change_orders", "proposed_changes", "reason", old, new))
    for table in MSA_CONCLUSION_TABLES:
        for old, new in MSA_CONCLUSIONS.items():
            sql.append(f"UPDATE {table} SET conclusion = {_q(new)} WHERE conclusion = {_q(old)}")
    for old, new in PPAP_ELEMENT_NAMES.items():
        sql.append(f"UPDATE supplier_ppap_elements SET element_name = {_q(new)} || substr(element_name, {len(old) + 1}) "
                   f"WHERE element_name LIKE {_q(old + ' (%')}")
    for column, (_, comment) in SPC_ALARM_COMMENTS.items():
        sql.append(f"COMMENT ON COLUMN spc_alarms.{column} IS {_q(comment)}")
    return sql


def downgrade_statements() -> list[str]:
    """Restore the legacy codes, CHECK constraints and default display texts (safety keywords stay merged)."""
    sql: list[str] = []
    sql += [f"ALTER TABLE {SEVERITY_CHECK[0]} DROP CONSTRAINT IF EXISTS {SEVERITY_CHECK[1]}",
            f"ALTER TABLE {CUSTOMER_TYPE_CHECK[0]} DROP CONSTRAINT IF EXISTS {CUSTOMER_TYPE_CHECK[1]}"]
    for table, column, mapping in VALUE_CODES:
        if table == "capa_eightd":
            continue  # capa_eightd already stored codes before this revision
        for old, new in mapping.items():
            sql.append(f"UPDATE {table} SET {column} = {_q(old)} WHERE {column} = {_q(new)}")
    for table, column in AUDIT_RESULT_COLUMNS:
        for old, new in AUDIT_RESULT_CODES.items():
            if old != "\u57fa\u672c\u7b26\u5408":
                sql.append(_jsonb_key_rewrite(table, column, "result", new, old))
    for table, column in D5_CATEGORY_COLUMNS:
        for old, new in D5_CATEGORY_CODES.items():
            if old != "\u68c0\u6d4b\u63aa\u65bd":
                sql.append(_jsonb_key_rewrite(table, column, "category", new, old))
    sql += _check(SEVERITY_CHECK, SEVERITY_LEGACY)[1:]
    sql += _check(CUSTOMER_TYPE_CHECK, ["\u5176\u4ed6"])[1:]
    # Display texts written by older migrations go back to their original values.
    for key, (old, new) in ROLE_NAMES.items():
        sql.append(f"UPDATE role_definitions SET name_zh = {_q(old)} WHERE role_key = {_q(key)} AND name_zh = {_q(new)}")
    sql.append(f"UPDATE factories SET name = {_q(DEFAULT_FACTORY_NAME[0])} WHERE name = {_q(DEFAULT_FACTORY_NAME[1])}")
    for key, (old, new) in AQL_CONFIG_DESCRIPTIONS.items():
        sql.append(f"UPDATE iqc_aql_configs SET description = {_q(old)} WHERE config_key = {_q(key)} AND description = {_q(new)}")
    sql.append(f"UPDATE agent_review_skill SET content = {_q(LEGACY_REVIEW_SKILL_CONTENT)} "
               f"WHERE name = 'capa_ppt_review' AND content = {_q(REVIEW_SKILL_CONTENT)}")
    for table, column in PLM_TEXT_COLUMNS:
        for old, new in PLM_DEMO_TEXTS.items():
            sql.append(f"UPDATE {table} SET {column} = {_q(old)} WHERE {column} = {_q(new)}")
    for old, new in PLM_DEMO_TEXTS.items():
        sql.append(_jsonb_key_rewrite("plm_change_orders", "proposed_changes", "reason", new, old))
    for table in MSA_CONCLUSION_TABLES:
        for old, new in MSA_CONCLUSIONS.items():
            sql.append(f"UPDATE {table} SET conclusion = {_q(old)} WHERE conclusion = {_q(new)}")
    for old, new in PPAP_ELEMENT_NAMES.items():
        sql.append(f"UPDATE supplier_ppap_elements SET element_name = {_q(old)} || substr(element_name, {len(new) + 1}) "
                   f"WHERE element_name LIKE {_q(new + ' (%')}")
    for column, (comment, _) in SPC_ALARM_COMMENTS.items():
        sql.append(f"COMMENT ON COLUMN spc_alarms.{column} IS {_q(comment)}")
    return sql


def run(execute: Callable[[str], object], statements: list[str]) -> None:
    for statement in statements:
        execute(statement)
