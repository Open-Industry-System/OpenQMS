# backend/app/services/recommendation_service.py
import hashlib
import json
import logging
import re
import uuid as _uuid
from dataclasses import dataclass, field
from typing import Literal

from sqlalchemy import delete, func, select, text
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.i18n import output_language_directive, request_language, with_output_language
from app.core.deps import RequestScope
from app.graph.repository import FMEAGraphRepository
from app.models.fmea import FMEADocument
from app.models.recommendation_cache import RecommendationCache
from app.models.user import User
from app.schemas.recommendation import (
    RecommendRequest,
    RecommendResponse,
    SuggestionItem,
    SuggestionList,
)
from app.services.agent import provider_adapter
from app.services.agent.provider_adapter import ProviderNotConfiguredError

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# _NullGraphRepo — for scenarios that do not need graph queries (e.g. cache invalidation)
# ---------------------------------------------------------------------------

class _NullGraphRepo(FMEAGraphRepository):
    """Only for scenarios such as cache invalidation that do not need graph queries."""
    async def get_impact_chain(self, *a, **kw): return {"nodes": [], "edges": []}
    async def get_cause_chain(self, *a, **kw): return {"nodes": [], "edges": []}
    async def find_similar_nodes(self, *a, **kw): return []
    async def get_cross_fmea_stats(self, *a, **kw): return {}
    async def get_global_stats(self): return {}
    async def analyze_change_impact(self, *a, **kw):
        from app.schemas.change_impact import ChangeImpactResult, ImpactSummary
        return ChangeImpactResult(affected_nodes=[], summary=ImpactSummary(
            total_affected=0, failure_modes_affected=0, controls_affected=0,
            ap_upgraded_count=0, max_hop_distance=0,
        ))
    async def find_similar_nodes_advanced(self, *a, **kw): return []


# ---------------------------------------------------------------------------
# Rule Engine (migrated from frontend/src/utils/dfmeaRules.ts)
# ---------------------------------------------------------------------------

@dataclass
class RuleSuggestion:
    name: str
    confidence: float = 0.7
    source: Literal["rule"] = "rule"
    explanation: str = ""


@dataclass
class RuleResult:
    suggestions: list[RuleSuggestion] = field(default_factory=list)
    quality: Literal["specific", "generic"] = "specific"


Bi = tuple[str, str]  # (German, English)


def _pick(text: Bi) -> str:
    """Pick the German or English variant for the current request language (English by default)."""
    return text[0] if request_language.get() == "de" else text[1]


# DFMEA function keywords (German and English stems, matched case-insensitively) -> typical failure modes.
VERB_PATTERNS: list[tuple[tuple[str, ...], list[Bi]]] = [
    (("erfass", "acquir", "captur"), [("Erfassung nicht möglich", "Cannot acquire"), ("Erfassung fällt aus", "Acquisition failure"), ("Erfassung ungenau", "Insufficient acquisition accuracy"), ("Erfassung verzögert", "Acquisition delayed")]),
    (("sammel", "collect"), [("Sammeln nicht möglich", "Cannot collect"), ("Sammeln fällt aus", "Collection failure"), ("Sammlung unvollständig", "Incomplete collection"), ("Sammeln verzögert", "Collection delayed")]),
    (("abruf", "beschaff", "obtain", "retriev"), [("Abruf nicht möglich", "Cannot obtain"), ("Abruf fällt aus", "Retrieval failure"), ("Abruf unvollständig", "Incomplete retrieval"), ("Abruf verzögert", "Retrieval delayed")]),
    (("übertrag", "transmit", "transfer"), [("Übertragung nicht möglich", "Cannot transmit"), ("Übertragung fällt aus", "Transmission failure"), ("Übertragung verfälscht", "Transmission distorted"), ("Übertragung verzögert", "Transmission delayed")]),
    (("send", "senden"), [("Senden nicht möglich", "Cannot send"), ("Senden fällt aus", "Sending failure"), ("Senden verfälscht", "Sending distorted"), ("Senden verzögert", "Sending delayed")]),
    (("weiterleit", "deliver", "relay"), [("Weiterleitung nicht möglich", "Cannot relay"), ("Weiterleitung fällt aus", "Relay failure"), ("Weiterleitung verfälscht", "Relay distorted"), ("Weiterleitung verzögert", "Relay delayed")]),
    (("steuer", "control"), [("Steuerung nicht möglich", "Cannot control"), ("Steuerung fällt aus", "Control failure"), ("Steuerung ungenau", "Insufficient control accuracy"), ("Steuerung reagiert langsam", "Slow control response")]),
    (("regel", "regulat", "adjust"), [("Regelung nicht möglich", "Cannot regulate"), ("Regelung fällt aus", "Regulation failure"), ("Regelung ungenau", "Insufficient regulation accuracy"), ("Regelung reagiert langsam", "Slow regulation response")]),
    (("prüf", "detect", "erkenn", "messen", "mess", "measur"), [("Erkennung nicht möglich", "Cannot detect"), ("Erkennung fällt aus", "Detection failure"), ("Erkennung ungenau", "Insufficient detection accuracy"), ("Fehlerkennung", "False detection")]),
    (("überwach", "monitor"), [("Überwachung nicht möglich", "Cannot monitor"), ("Überwachung fällt aus", "Monitoring failure"), ("Überwachung ungenau", "Insufficient monitoring accuracy"), ("Fehlalarm der Überwachung", "False monitoring alarm")]),
    (("identifiz", "identif", "recogni"), [("Identifikation nicht möglich", "Cannot identify"), ("Identifikation fällt aus", "Identification failure"), ("Identifikation ungenau", "Insufficient identification accuracy"), ("Falsche Identifikation", "Misidentification")]),
    (("schütz", "schutz", "protect"), [("Schutz fällt aus", "Protection failure"), ("Schutz nicht möglich", "Cannot protect"), ("Schutz unzureichend", "Insufficient protection"), ("Schutz löst fälschlich aus", "Protection false trip")]),
    (("isolier", "trenn", "isolat"), [("Trennung fällt aus", "Isolation failure"), ("Trennung nicht möglich", "Cannot isolate"), ("Trennung unzureichend", "Insufficient isolation"), ("Trennung löst fälschlich aus", "Isolation false trip")]),
    (("anzeig", "display", "indicat"), [("Anzeige nicht möglich", "Cannot display"), ("Anzeige fällt aus", "Display failure"), ("Anzeige fehlerhaft", "Display error"), ("Anzeige verzögert", "Display delayed")]),
    (("rückmeld", "feedback"), [("Rückmeldung nicht möglich", "Cannot give feedback"), ("Rückmeldung fällt aus", "Feedback failure"), ("Rückmeldung fehlerhaft", "Feedback error"), ("Rückmeldung verzögert", "Feedback delayed")]),
    (("speicher", "store", "storage", "save", "aufzeichn", "record"), [("Speichern nicht möglich", "Cannot store"), ("Speicher fällt aus", "Storage failure"), ("Datenverlust", "Data loss"), ("Speicherkapazität unzureichend", "Insufficient storage capacity")]),
    (("versorg", "suppl", "power"), [("Versorgung nicht möglich", "Cannot supply power"), ("Versorgung fällt aus", "Power supply failure"), ("Versorgung unzureichend", "Insufficient power supply"), ("Versorgung instabil", "Unstable power supply")]),
    (("antrieb", "antreib", "driv", "actuat"), [("Antrieb nicht möglich", "Cannot drive"), ("Antrieb fällt aus", "Drive failure"), ("Antriebskraft unzureichend", "Insufficient drive force"), ("Antrieb instabil", "Unstable drive")]),
    (("verbind", "connect", "füg", "join"), [("Verbindung fällt aus", "Connection failure"), ("Verbindung nicht möglich", "Cannot connect"), ("Verbindung gelockert", "Loose connection"), ("Schlechter Kontakt", "Poor contact")]),
    (("befestig", "fix", "fasten"), [("Befestigung fällt aus", "Fastening failure"), ("Befestigung nicht möglich", "Cannot fasten"), ("Befestigung gelockert", "Loose fastening"), ("Befestigung mangelhaft", "Poor fastening")]),
    (("dicht", "seal", "abschließ", "enclos"), [("Abdichtung fällt aus", "Seal failure"), ("Abdichtung nicht möglich", "Cannot seal"), ("Abdichtung mangelhaft", "Poor sealing"), ("Leckage", "Leakage")]),
]

# Failure mode keywords (German/English, case-insensitive substring) -> typical effects and causes.
FAILURE_CHAIN_MAP: list[tuple[tuple[str, ...], dict[str, list[Bi]]]] = [
    (("erfassung nicht möglich", "cannot acquire"), {
        "effects": [("Fehlende Systemdaten", "Missing system data"), ("Falsche Steuerentscheidung", "Wrong control decision"), ("Funktionsminderung", "Degraded function")],
        "causes": [("Sensordefekt", "Sensor failure"), ("Signalstörung", "Signal interference"), ("Leitungsunterbrechung", "Open wiring"), ("Oxidierte Schnittstelle", "Oxidized interface")],
    }),
    (("erfassung ungenau", "insufficient acquisition accuracy"), {
        "effects": [("Regelabweichung", "Control deviation"), ("Leistungsabfall des Systems", "System performance degradation"), ("Fehlalarm", "False alarm")],
        "causes": [("Sensoralterung", "Sensor aging"), ("Kalibrierdrift", "Calibration drift"), ("Temperatureinfluss", "Temperature influence"), ("Elektromagnetische Störung", "Electromagnetic interference")],
    }),
    (("steuerung nicht möglich", "cannot control"), {
        "effects": [("System außer Kontrolle", "System out of control"), ("Anlagenschaden", "Equipment damage"), ("Sicherheitsrisiko", "Safety risk")],
        "causes": [("Aktuatordefekt", "Actuator failure"), ("Fehler im Regelalgorithmus", "Control algorithm defect"), ("Rückmeldesignal verloren", "Feedback signal lost"), ("Störung der Stromversorgung", "Power supply fault")],
    }),
    (("abdichtung fällt aus", "seal failure"), {
        "effects": [("Medienaustritt", "Media leakage"), ("Umweltbelastung", "Environmental contamination"), ("Korrosion der Anlage", "Equipment corrosion"), ("Sicherheitsrisiko", "Safety risk")],
        "causes": [("Alterung der Dichtung", "Seal aging"), ("Fehlerhafte Montage", "Improper installation"), ("Falsche Werkstoffwahl", "Wrong material selection"), ("Temperatur überschritten", "Temperature exceeded")],
    }),
    (("verbindung fällt aus", "connection failure"), {
        "effects": [("Stromkreis unterbrochen", "Open circuit"), ("Signalunterbrechung", "Signal interruption"), ("Funktionsverlust", "Function loss"), ("Systemstillstand", "System shutdown")],
        "causes": [("Schlechter Kontakt", "Poor contact"), ("Lötfehler", "Soldering defect"), ("Schwingungsermüdung", "Vibration fatigue"), ("Korrosion", "Corrosion")],
    }),
]

# PFMEA process keywords -> failure modes (same data as frontend/src/utils/pfmeaRules.ts).
PFMEA_VERB_PATTERNS: list[tuple[tuple[str, ...], list[Bi]]] = [
    (("löt", "schweiß", "solder", "weld"), [("Kalte Lötstelle", "Cold solder joint"), ("Lötbrücke", "Solder bridge"), ("Zu wenig Lot", "Insufficient solder"), ("Lunker in der Lötstelle", "Voids in solder joint")]),
    (("montage", "montier", "assembl"), [("Montageversatz", "Assembly misalignment"), ("Teil fehlt", "Missing part"), ("Falsches Teil verbaut", "Wrong part assembled"), ("Montage zu fest/zu lose", "Assembly too tight/too loose")]),
    (("spritzg", "inject", "molding", "moulding"), [("Unvollständige Füllung", "Short shot"), ("Gratbildung", "Flash"), ("Einfallstellen", "Sink marks"), ("Lufteinschlüsse", "Air bubbles")]),
    (("lackier", "beschicht", "paint", "coat"), [("Ungleichmäßige Beschichtung", "Uneven coating"), ("Fehlende Beschichtung", "Missing coating"), ("Schichtdicke zu hoch/zu niedrig", "Coating too thick/too thin"), ("Farbabweichung", "Color deviation")]),
    (("einpress", "press-fit", "press fit", "pressing"), [("Einpresstiefe nicht erreicht", "Press-fit depth not reached"), ("Überlast beim Einpressen", "Press-fit overload"), ("Schräg eingepresst", "Press-fit misaligned"), ("Einpressmoment instabil", "Unstable press-fit torque")]),
    (("bestück", "placement", "mount", "smt"), [("Bestückversatz", "Placement offset"), ("Bauteil fehlt", "Missing component"), ("Bauteil verpolt", "Reversed component"), ("Bestückdruck auffällig", "Abnormal placement pressure")]),
]

PFMEA_FAILURE_CHAIN_MAP: list[tuple[tuple[str, ...], dict[str, list[Bi]]]] = [
    (("bestückversatz", "placement offset"), {
        "effects": [("Funktionsverlust der Steuerplatine", "Control board function loss"), ("Gerät startet nicht", "Unit fails to start"), ("Kundenrücksendung", "Customer return")],
        "causes": [("Pipettenverschleiß", "Worn placement nozzle"), ("Bestückdruck zu niedrig eingestellt", "Placement pressure set too low"), ("Kalibrierdrift der Anlage", "Equipment calibration drift"), ("Bauteilversatz im Anlieferzustand", "Incoming component offset")],
    }),
    (("einpresstiefe nicht erreicht", "press-fit depth not reached"), {
        "effects": [("Lockere Verbindung", "Loose connection"), ("Störgeräusch", "Abnormal noise"), ("Sporadischer Funktionsausfall", "Intermittent function failure")],
        "causes": [("Pressenhub nicht kalibriert", "Press stroke not calibrated"), ("Drift des Drucksensors", "Pressure sensor drift"), ("Maßabweichung am Zukaufteil", "Incoming dimension out of tolerance"), ("Arbeitsanweisung nicht eingehalten", "SOP not followed")],
    }),
    (("kalte lötstelle", "cold solder joint"), {
        "effects": [("Stromkreis unterbrochen", "Open circuit"), ("Signalunterbrechung", "Signal interruption"), ("Funktionsverlust", "Function loss")],
        "causes": [("Löttemperatur zu niedrig", "Soldering temperature too low"), ("Lotpaste zu wenig aktiv", "Insufficient solder paste activity"), ("Bestückdruck zu gering", "Insufficient placement pressure"), ("Luftfeuchtigkeit zu hoch", "Ambient humidity too high")],
    }),
]

PFMEA_4M_CAUSE_HINTS: dict[str, list[Bi]] = {
    "Man": [("Arbeitsanweisung nicht eingehalten", "SOP not followed"), ("Unzureichende Schulung", "Insufficient training"), ("Ermüdung/Unachtsamkeit", "Fatigue/carelessness"), ("Personalwechsel nicht freigegeben", "Operator change not verified")],
    "Machine": [("Kalibrierdrift der Anlage", "Equipment calibration drift"), ("Anlagenverschleiß", "Equipment wear"), ("Parameterdrift der Anlage", "Equipment parameter drift"), ("Fehlende vorbeugende Instandhaltung", "Missing preventive maintenance")],
    "Material": [("Maßabweichung am Zukaufteil", "Incoming dimension out of tolerance"), ("Falscher Werkstoff angeliefert", "Wrong incoming material"), ("Hilfsstoff abgelaufen", "Expired auxiliary material"), ("Chargen uneinheitlich", "Inconsistent batches")],
    "Environment": [("Temperatur/Feuchte außerhalb des Bereichs", "Temperature/humidity out of range"), ("Staub/Sauberkeit unzureichend", "Insufficient cleanliness/dust"), ("Elektrostatik (ESD)", "Electrostatic discharge (ESD)"), ("Unzureichende Beleuchtung", "Insufficient lighting")],
}

DEFAULT_EFFECTS: list[Bi] = [("Funktionsminderung", "Degraded function"), ("Leistungsabfall des Systems", "System performance degradation")]
DEFAULT_CAUSES: list[Bi] = [("Alterung von Bauteilen", "Component aging"), ("Umgebungseinflüsse", "Environmental factors"), ("Fertigungsfehler", "Manufacturing defect")]

# Keyword groups used by the measure rules (German/English stems, case-insensitive).
_SENSING_RE = re.compile(r"erfass|prüf|erkenn|überwach|identif|acqui|detect|monitor|sens", re.I)
_SEALING_RE = re.compile(r"dicht|leck|seal|leak|enclos", re.I)
_JOINT_RE = re.compile(r"verbind|füg|befestig|kontakt|connect|join|fasten|contact", re.I)


def _match_keywords(text: str, patterns):
    low = (text or "").lower()
    for keywords, value in patterns:
        hit = next((k for k in keywords if k in low), None)
        if hit:
            return hit, value
    return None, None


class RuleEngine:
    """FMEA recommendation rule engine, migrated from dfmeaRules.ts."""

    def evaluate(self, trigger_type: str, context: dict) -> RuleResult:
        dispatch = {
            "failure_mode": self._generate_failure_modes,
            "failure_effect": self._suggest_failure_effect,
            "failure_cause": self._suggest_failure_cause,
            "measure": self._suggest_measures,
            "optimization": self._suggest_optimization,
            "prevention_control": self._suggest_prevention_control,
            "detection_control": self._suggest_detection_control,
        }
        handler = dispatch.get(trigger_type)
        if not handler:
            return RuleResult(suggestions=[], quality="generic")
        return handler(context)

    def _get_verb_patterns(self, fmea_type: str):
        return PFMEA_VERB_PATTERNS if fmea_type == "PFMEA" else VERB_PATTERNS

    def _get_failure_chain_map(self, fmea_type: str):
        return PFMEA_FAILURE_CHAIN_MAP if fmea_type == "PFMEA" else FAILURE_CHAIN_MAP

    def _generate_failure_modes(self, context: dict) -> RuleResult:
        func_desc = context.get("function_description", "") or context.get("input_text", "")
        if not func_desc:
            return RuleResult(suggestions=[], quality="generic")

        fmea_type = context.get("fmea_type", "DFMEA")
        verb, modes = _match_keywords(func_desc, self._get_verb_patterns(fmea_type))
        if modes:
            return RuleResult(
                suggestions=[RuleSuggestion(name=_pick(m), confidence=0.7, explanation=f"Keyword '{verb}' matched") for m in modes],
                quality="specific",
            )

        fallback = [
            (f"{func_desc} fällt aus", f"{func_desc} fails"),
            (f"{func_desc} nicht möglich", f"Cannot {func_desc}"),
            (f"{func_desc} ungenau", f"{func_desc} insufficiently accurate"),
            (f"{func_desc} verzögert", f"{func_desc} delayed"),
        ]
        return RuleResult(
            suggestions=[RuleSuggestion(name=_pick(m), confidence=0.4, explanation="Generic negation pattern") for m in fallback],
            quality="generic",
        )

    def _suggest_failure_effect(self, context: dict) -> RuleResult:
        fm = context.get("failure_mode", "")
        fmea_type = context.get("fmea_type", "DFMEA")
        key, chain = _match_keywords(fm, self._get_failure_chain_map(fmea_type))
        if chain:
            return RuleResult(
                suggestions=[RuleSuggestion(name=_pick(e), confidence=0.7, explanation=f"Linked failure mode '{key}'") for e in chain["effects"]],
                quality="specific",
            )
        return RuleResult(
            suggestions=[RuleSuggestion(name=_pick(e), confidence=0.3, explanation="Generic default") for e in DEFAULT_EFFECTS],
            quality="generic",
        )

    def _suggest_failure_cause(self, context: dict) -> RuleResult:
        fm = context.get("failure_mode", "")
        fmea_type = context.get("fmea_type", "DFMEA")
        key, chain = _match_keywords(fm, self._get_failure_chain_map(fmea_type))
        if chain:
            return RuleResult(
                suggestions=[RuleSuggestion(name=_pick(c), confidence=0.7, explanation=f"Linked failure mode '{key}'") for c in chain["causes"]],
                quality="specific",
            )
        if fmea_type == "PFMEA":
            # PFMEA: without a chain match fall back to 4M-organized cause hints
            suggestions: list[RuleSuggestion] = []
            for category, causes in PFMEA_4M_CAUSE_HINTS.items():
                suggestions.extend(
                    RuleSuggestion(name=_pick(c), confidence=0.4, explanation=f"4M-{category} cause hint")
                    for c in causes
                )
            return RuleResult(suggestions=suggestions, quality="generic")
        return RuleResult(
            suggestions=[RuleSuggestion(name=_pick(c), confidence=0.3, explanation="Generic default") for c in DEFAULT_CAUSES],
            quality="generic",
        )

    def _measure_lists(self, context: dict) -> tuple[list[str], list[str], Literal["specific", "generic"]]:
        """Build (prevention, detection, quality) from AP and keywords.
        Shared by the measure / prevention_control / detection_control triggers."""
        fm = context.get("failure_mode", "")
        ap = context.get("ap", "L")
        prevention: list[Bi] = []
        detection: list[Bi] = []

        if ap == "H":
            prevention.extend([("Redundante Auslegung (Zweikanal/Backup)", "Redundant design (dual channel/backup)"),
                               ("Bauteile höherer Zuverlässigkeitsklasse wählen", "Use components of a higher reliability grade"),
                               ("Derating-Auslegung", "Derating design"), ("Fail-Safe-Auslegung", "Fail-safe design")])
            detection.extend([("Online-Echtzeitüberwachung", "Online real-time monitoring"), ("Eigendiagnosefunktion", "Self-diagnosis function"),
                              ("100 % Funktionsprüfung vor Auslieferung", "100% functional test before shipment")])
        elif ap == "M":
            prevention.extend([("Auslegungsparameter optimieren", "Optimize design parameters"), ("Poka-Yoke-Struktur ergänzen", "Add error-proofing structure"),
                               ("Bewährte Prozesse einsetzen", "Use proven processes")])
            detection.extend([("Periodische Funktionsprüfung", "Periodic functional test"), ("Prozessrundgang", "Process patrol inspection"),
                              ("Wareneingangsprüfung", "Incoming inspection")])
        else:
            prevention.extend([("Standardisierte Auslegung", "Standardized design"), ("Material freigegebener Lieferanten verwenden", "Use material from approved suppliers")])
            detection.extend([("Routineprüfung", "Routine inspection"), ("Kundenrückmeldungen verfolgen", "Track customer feedback")])

        if _SENSING_RE.search(fm):
            prevention.extend([("Redundante Sensoranordnung", "Redundant sensor arrangement"), ("Signalfilterung auslegen", "Signal filter design")])
            detection.extend([("Plausibilisierung der Sensorsignale", "Sensor signal plausibility check"), ("Kalibrierintervall verkürzen", "Shorten the calibration interval")])
        if _SEALING_RE.search(fm):
            prevention.extend([("Doppelte Dichtungsstruktur", "Double sealing structure"), ("Dichtungsnut optimieren", "Optimize the seal groove design")])
            detection.extend([("Dichtheitsprüfung", "Leak tightness test"), ("Leckageüberwachung", "Leakage monitoring")])
        if _JOINT_RE.search(fm):
            prevention.extend([("Verliersicherung konstruktiv vorsehen", "Anti-loosening design"), ("Vergoldung/Versilberung", "Gold/silver plating")])
            detection.extend([("Kontaktwiderstandsprüfung", "Contact resistance test"), ("Absicherung durch Schwingprüfung", "Vibration test verification")])

        specific = bool(fm) and bool(_SENSING_RE.search(fm) or _SEALING_RE.search(fm) or _JOINT_RE.search(fm))
        quality: Literal["specific", "generic"] = "specific" if specific else "generic"
        return [_pick(p) for p in prevention], [_pick(d) for d in detection], quality

    def _suggest_measures(self, context: dict) -> RuleResult:
        prevention, detection, quality = self._measure_lists(context)
        suggestions = (
            [RuleSuggestion(name=p, confidence=0.6, explanation="preventive") for p in prevention]
            + [RuleSuggestion(name=d, confidence=0.6, explanation="detection") for d in detection]
        )
        return RuleResult(suggestions=suggestions, quality=quality)

    def _suggest_prevention_control(self, context: dict) -> RuleResult:
        prevention, _detection, quality = self._measure_lists(context)
        suggestions = [RuleSuggestion(name=p, confidence=0.6, explanation="preventive") for p in prevention]
        return RuleResult(suggestions=suggestions, quality=quality)

    def _suggest_detection_control(self, context: dict) -> RuleResult:
        _prevention, detection, quality = self._measure_lists(context)
        suggestions = [RuleSuggestion(name=d, confidence=0.6, explanation="detection") for d in detection]
        return RuleResult(suggestions=suggestions, quality=quality)

    def _suggest_optimization(self, context: dict) -> RuleResult:
        s = context.get("severity", 0)
        o = context.get("occurrence", 0)
        d = context.get("detection", 0)
        ap = context.get("ap", "")

        if not ap and s and o and d:
            from app.state_machines.fmea_state import compute_ap
            ap = compute_ap(s, o, d)

        hints: list[Bi] = []
        if ap == "H":
            hints = [("Optimierungsmaßnahmen sind erforderlich", "Optimization actions are required"), ("Konstruktionsänderung zur Senkung von S oder O empfohlen", "Design change recommended to reduce S or O"), ("Redundanz ergänzen oder Entdeckung verbessern", "Add redundancy or improve detection")]
        elif ap == "M":
            hints = [("Optimierungsmaßnahmen empfohlen", "Optimization actions recommended"), ("Entdeckung verbessern oder Auftreten senken", "Improve detection or reduce occurrence")]
        else:
            hints = [("Aktuelles Risiko akzeptabel", "Current risk is acceptable"), ("Bestehende Maßnahmen beibehalten, weiter überwachen", "Keep existing controls and continue monitoring")]

        return RuleResult(
            suggestions=[RuleSuggestion(name=_pick(h), confidence=0.6, explanation=f"AP={ap}") for h in hints],
            quality="generic",
        )


# ---------------------------------------------------------------------------
# Prompt Templates
# ---------------------------------------------------------------------------

PROMPT_TEMPLATES = {
    "failure_mode": """You are a senior quality engineer and an expert in the AIAG-VDA FMEA methodology.

[Task] Recommend 3-5 "failure modes (FM)" for the function/process below.
[FM definition] The way a function fails to perform as intended. Use technical terms; types include: loss of function, degraded function, intermittent function, partial loss of function, unintended function, exceeding function, delayed function.
[Direction constraint] An FM describes "how the function fails", not the "consequence (effect)" and not "why it fails (cause)".

[Current context]
- FMEA type: {fmea_type} (DFMEA=design, PFMEA=process)
- Product line: {product_line}
- Process step/structure element: {process_step}
- Function description: {function_description}

[Similar historical cases]
{historical_patterns}

[Example (function = acquire cell voltage)]
Failure modes: insufficient acquisition accuracy / intermittent acquisition interruption / drifting acquired values / cannot acquire

[Requirements] Specific, actionable and directly related to the current function; use the historical cases as reference but do not copy unrelated ones.
Return JSON:
{{"suggestions": [{{"name": "failure mode description", "confidence": 0.0-1.0, "explanation": "why this is a plausible failure mode"}}]}}""",
    "failure_effect": """You are a senior quality engineer and an expert in the AIAG-VDA FMEA methodology.

[Task] Recommend 3-5 "failure effects (FE)" for the failure mode below.
[FE definition] The [consequence] of the failure mode: the impact on the next higher integration level, the end user and regulations -- i.e. "what the user/downstream notices and experiences". May include safety impact. One FM can have several FEs.
[Direction constraint] An FE must be a [consequence] of the failure, not the failure itself, not a function and certainly not a failure [cause].
- Correct (effects): seal leakage causes media escape, reduced weld strength leads to fracture, wrong control decision
- Wrong (these are causes, never output them): seal aging, sensor failure, insufficient torque, calibration drift

[Current context]
- FMEA type: {fmea_type}
- Process step/structure element: {process_step}
- Failure mode: {failure_mode}
- Function description: {function_description}

[Example (failure mode = weld porosity)]
Failure effects: reduced load capacity of the weld / media leakage causing a safety risk / shorter fatigue life / stress concentration causing crack growth

[Requirements] Concrete consequences of this failure mode; avoid vague phrases such as "degraded function" or "reduced performance".
Return JSON:
{{"suggestions": [{{"name": "failure effect description", "confidence": 0.0-1.0, "explanation": "why this is a consequence of the failure mode"}}]}}""",
    "failure_cause": """You are a senior quality engineer and an expert in the AIAG-VDA FMEA methodology.

[Task] Recommend 3-5 "failure causes (FC)" for the failure mode below.
[FC definition] The root reason [why the failure mode occurs]. Sources: inadequate function/performance design, system interactions, changes over time (fatigue/wear/corrosion/aging), external environment, manufacturing/assembly process, user misuse, piece-to-piece variation, software issues.
[Direction constraint] An FC must be the [origin] of the failure, not the failure itself, not a function and certainly not a failure [consequence/effect].
- Correct (causes): seal aging, sensor calibration drift, insufficient welding current, torque out of tolerance
- Wrong (these are effects, never output them): media leakage, system shutdown, safety risk, loss of function

[Current context]
- FMEA type: {fmea_type}
- Process step/structure element: {process_step}
- Failure mode: {failure_mode}
- Function description: {function_description}

[Example (failure mode = weld porosity)]
Failure causes: insufficient welding current / shielding gas flow too low / oil on the base material not cleaned / welding speed too high

[Requirements] Concrete, traceable origins of this failure mode that allow prevention/detection actions; avoid vague phrases such as "environmental factors" or "manufacturing defect".
Return JSON:
{{"suggestions": [{{"name": "failure cause description", "confidence": 0.0-1.0, "explanation": "why this triggers the failure mode"}}]}}""",
    "measure": """You are a senior quality engineer and an expert in the AIAG-VDA FMEA methodology.

[Task] Recommend 3-5 "actions" for the failure mode below and distinguish prevention controls (P) from detection controls (D).
[Prevention control (P)] Design/process means that prevent the failure mode or failure cause from occurring (prevent "occurrence" or the "cause").
[Detection control (D)] Inspection/test means that detect the failure mode or failure cause before delivery (detect what "has occurred").
[Direction constraint] Actions must be executable, verifiable and directly related to this failure mode.

[Current context]
- FMEA type: {fmea_type}
- Process step/structure element: {process_step}
- Failure mode: {failure_mode}
- AP (action priority): {ap}

[Example (failure mode = weld porosity, AP=H)]
P: online monitoring and closed-loop control of welding parameters (current/gas flow) / automatic check of base material cleanliness before welding
D: 100% X-ray inspection after welding / online leak test of the weld

[Requirements] Prefix every name with "P:" or "D:" to mark the type; the explanation states why it addresses this failure.
Return JSON:
{{"suggestions": [{{"name": "P: action description or D: action description", "confidence": 0.0-1.0, "explanation": "why it addresses this failure mode and why it is prevention/detection"}}]}}""",
    "prevention_control": """You are a senior quality engineer and an expert in the AIAG-VDA FMEA methodology.

[Task] Recommend 3-5 "prevention controls (P)" for the failure mode below.
[Prevention control (P)] Design/process means that prevent the failure mode or failure cause from occurring (prevent "occurrence" or the "cause").
[Direction constraint] Actions must be executable, verifiable and directly related to this failure mode; only prevention controls, no detection controls.

[Current context]
- FMEA type: {fmea_type}
- Process step/structure element: {process_step}
- Failure mode: {failure_mode}
- AP (action priority): {ap}

[Example (failure mode = weld porosity, AP=H)]
online monitoring and closed-loop control of welding parameters (current/gas flow) / automatic check of base material cleanliness before welding

[Requirements] The name is the plain action description without prefix; the explanation states why it addresses this failure and why it is prevention.
Return JSON:
{{"suggestions": [{{"name": "action description", "confidence": 0.0-1.0, "explanation": "why it addresses this failure mode and why it is a prevention control"}}]}}""",
    "detection_control": """You are a senior quality engineer and an expert in the AIAG-VDA FMEA methodology.

[Task] Recommend 3-5 "detection controls (D)" for the failure mode below.
[Detection control (D)] Inspection/test means that detect the failure mode or failure cause before delivery (detect what "has occurred").
[Direction constraint] Actions must be executable, verifiable and directly related to this failure mode; only detection controls, no prevention controls.

[Current context]
- FMEA type: {fmea_type}
- Process step/structure element: {process_step}
- Failure mode: {failure_mode}
- AP (action priority): {ap}

[Example (failure mode = weld porosity, AP=H)]
100% X-ray inspection after welding / online leak test of the weld

[Requirements] The name is the plain action description without prefix; the explanation states why it addresses this failure and why it is detection.
Return JSON:
{{"suggestions": [{{"name": "action description", "confidence": 0.0-1.0, "explanation": "why it addresses this failure mode and why it is a detection control"}}]}}""",
    "optimization": """You are a senior quality engineer and an expert in the AIAG-VDA FMEA methodology.

[Task] Recommend 3-5 "optimization actions" for the high-risk failure mode below to reduce the risk.
[Optimization action] A concrete, executable improvement that achieves a measurable improvement of at least one of S (severity), O (occurrence), D (detection), or clarifies responsibility and deadline.
[Direction constraint] Actions must be concrete, assignable and trackable; avoid vague phrases such as "strengthen management" or "raise awareness".

[Current context]
- FMEA type: {fmea_type}
- Process step/structure element: {process_step}
- Failure mode: {failure_mode}
- S (severity)={severity}  O (occurrence)={occurrence}  D (detection)={detection}

[Example (failure mode = weld porosity, S=8 O=5 D=6)]
Optimization actions: adaptive closed-loop control of welding parameters to reduce O / add a 100% X-ray inspection station after welding to improve D / switch to a filler material less prone to porosity to reduce O

[Requirements] Every explanation states which of S/O/D is improved and in which direction.
Return JSON:
{{"suggestions": [{{"name": "optimization action description", "confidence": 0.0-1.0, "explanation": "which of S/O/D improves and how"}}]}}""",
    "dfmea_tool": """You are a senior DFMEA (design FMEA) engineer and an expert in the AIAG-VDA methodology.

[Task] Recommend 3-5 suitable "analysis tools/methods" for the DFMEA analysis below.
[Tool definition] Methods and diagrams for structure/function/interface/failure analysis, e.g. boundary diagram, P-diagram (parameter diagram), interface matrix, function analysis, fault tree analysis (FTA).
[Direction constraint] Recommend concrete, executable method or diagram names, not generic "quality tools".

[Current context]
- FMEA title: {fmea_title}
- Product line: {product_line_code}
- Analysis task: {task}
- Team: {team}

[Similar historical cases]
{historical_patterns}

[Example] Analysis tools: boundary diagram / P-diagram (parameter diagram) / interface matrix / function analysis / fault tree analysis (FTA)

[Requirements] Directly related to the current task/product and useful for the structure and function analysis.
Return JSON:
{{"suggestions": [{{"name": "tool/method name", "confidence": 0.0-1.0, "explanation": "why it suits the current DFMEA analysis"}}]}}""",
    "dfmea_trend": """You are a senior DFMEA (design FMEA) engineer and an expert in the AIAG-VDA methodology.

[Task] Recommend 3-5 "trend data/information sources" for the DFMEA analysis below.
[Trend definition] Input information and historical data sources that guide this analysis, e.g. previous FMEAs, after-sales/field failure data, customer complaints, CAPA records, recall/regulatory data.
[Direction constraint] Recommend concrete data source categories for collecting analysis input.

[Current context]
- FMEA title: {fmea_title}
- Product line: {product_line_code}
- Analysis task: {task}
- Team: {team}

[Similar historical cases]
{historical_patterns}

[Example] Trend data: previous FMEAs / after-sales field failure data / customer complaints / CAPA records / recall and regulatory data

[Requirements] Data sources related to the current product line/task that guide risk identification.
Return JSON:
{{"suggestions": [{{"name": "trend data/information source", "confidence": 0.0-1.0, "explanation": "why this data source is valuable for this analysis"}}]}}""",
    "pfmea_tool": """You are a senior PFMEA (process FMEA) engineer and an expert in the AIAG-VDA methodology.

[Task] Recommend 3-5 suitable "analysis tools/methods" for the PFMEA analysis below.
[Tool definition] Methods and diagrams for process structure/function/failure analysis, e.g. process flow diagram, process parameter diagram (P-diagram), fishbone diagram (4M analysis), PFMEA template, process FMECA.
[Direction constraint] Recommend concrete, executable method or diagram names, not generic "quality tools".

[Current context]
- FMEA title: {fmea_title}
- Product line: {product_line}
- Analysis task: {task}
- Team: {team}

[Similar historical cases]
{historical_patterns}

[Example] Analysis tools: process flow diagram / process parameter diagram (P-diagram) / fishbone diagram (4M analysis) / PFMEA template / process FMECA

[Requirements] Directly related to the current process/task and useful for the structure and function analysis.
Return JSON:
{{"suggestions": [{{"name": "tool/method name", "confidence": 0.0-1.0, "explanation": "why it suits the current PFMEA analysis"}}]}}""",
    "pfmea_trend": """You are a senior PFMEA (process FMEA) engineer and an expert in the AIAG-VDA methodology.

[Task] Recommend 3-5 "trend data/information sources" for the PFMEA analysis below.
[Trend definition] Input information and historical data sources that guide this analysis, e.g. previous PFMEAs, process SPC data, nonconformance reports (NCR), customer complaints, CAPA records, rework/scrap records.
[Direction constraint] Recommend concrete data source categories for collecting analysis input.

[Current context]
- FMEA title: {fmea_title}
- Product line: {product_line}
- Analysis task: {task}
- Team: {team}

[Similar historical cases]
{historical_patterns}

[Example] Trend data: previous PFMEAs / process SPC data / nonconformance reports (NCR) / customer complaints / CAPA records / rework and scrap records

[Requirements] Data sources related to the current product line/process that guide risk identification.
Return JSON:
{{"suggestions": [{{"name": "trend data/information source", "confidence": 0.0-1.0, "explanation": "why this data source is valuable for this analysis"}}]}}""",
}


# ---------------------------------------------------------------------------
# Recommendation Service
# ---------------------------------------------------------------------------

class RecommendationService:
    def __init__(self, db: AsyncSession, graph_repo: FMEAGraphRepository,
                 llm_timeout: int | None = None, embedding: object | None = None):
        self.db = db
        self.graph_repo = graph_repo
        self.rules = RuleEngine()
        self.embedding = embedding
        # FMEA prompts on OpenAI-compatible gateways can take ~9s; keep a
        # safe lower bound so configured providers don't look unavailable.
        self.llm_timeout = max(llm_timeout or settings.LLM_TIMEOUT, 15)

    async def recommend(
        self, fmea_id: _uuid.UUID, request: RecommendRequest, user: User,
        request_scope: RequestScope, tenant_schema: str,
    ) -> RecommendResponse:
        from app.core.permissions import Module, PermissionLevel, get_user_permission

        fmea = await self._get_fmea_or_404(fmea_id)
        try:
            pc = await provider_adapter.build_client(self.db)
        except ProviderNotConfiguredError:
            pc = None

        # permission check + forced scope downgrade
        requested_scope = getattr(request, "scope", "global")
        has_kg_permission = await get_user_permission(user, Module.KNOWLEDGE_GRAPH, self.db) >= PermissionLevel.VIEW
        effective_scope = "current_product_line" if (not has_kg_permission and requested_scope in ("global", "current_product_type")) else requested_scope
        include_graph = getattr(request, "include_graph", True)

        # resolve effective_scope into a concrete list of product line codes (None = global, no filter)
        from app.services.recommendation_scope import resolve_product_line_codes
        product_line_codes = await resolve_product_line_codes(
            effective_scope, fmea.product_line_code, self.db, request_scope
        )

        # 1. Check cache(cache key includes scope and include_graph)
        context_hash = self._compute_context_hash({
            **request.context,
            "scope": effective_scope,
            "include_graph": include_graph,
        })
        cache_result = await self._get_cached(
            fmea_id, request.trigger_type, context_hash, effective_scope, pc is not None
        )
        if cache_result:
            cached_response, cached_with_llm = cache_result
            if pc is not None and not cached_with_llm:
                pass  # fall through to re-evaluate with LLM
            else:
                # Cached RecommendResponse predates source_executions/context_execution/
                # generation_execution; schema defaults ([]) keep the contract intact.
                return cached_response

        # 2. Rule engine(sync, ~1ms)
        # pass fmea_type so PFMEA uses the PFMEA rule mappings
        rule_context = {**request.context, "fmea_type": fmea.fmea_type}
        rule_result = self.rules.evaluate(request.trigger_type, rule_context)
        rule_suggestions = [
            SuggestionItem(name=s.name, confidence=s.confidence, source="rule", explanation=s.explanation)
            for s in rule_result.suggestions
        ]

        # 3. Graph similarity query
        graph_suggestions: list[SuggestionItem] = []
        if include_graph:
            try:
                graph_matches = await self._query_graph_similarity(
                    fmea, request.trigger_type, request.context, product_line_codes
                )
                graph_suggestions = self._graph_matches_to_suggestions(
                    graph_matches, fmea.product_line_code
                )
            except Exception as e:
                logger.warning("Graph similarity query failed: %s", e)

        # 4. Merge & deduplicate
        all_suggestions = self._merge_and_deduplicate(rule_suggestions, graph_suggestions)

        # 4b. Required-retriever observability + external knowledge retrievers.
        # The graph row is built here; semantic_search + lessons_learned rows come
        # from run_retrievers (P1.3). Never raises — degradations are status rows.
        from app.schemas.recommendation import (
            ContextExecution, GenerationExecution, SourceExecution,
            compute_recommendation_id,
        )
        from app.services.retriever_executions import run_retrievers

        anchor = (
            request.context.get("function_description")
            or request.context.get("input_text")
            or request.context.get("failure_mode")
            or ""
        )

        source_executions: list[SourceExecution] = []
        if include_graph:
            source_executions.append(SourceExecution(
                source="graph",
                status="success" if graph_suggestions else "empty",
                hit_count=len(graph_suggestions),
            ))
        else:
            source_executions.append(SourceExecution(source="graph", status="unavailable"))

        retriever_execs, retriever_items = await run_retrievers(
            self.db, self.embedding,
            query_text=anchor, user_product_lines=product_line_codes,
            fmea_id=fmea.fmea_id, fmea_type=fmea.fmea_type,
            product_line_code=fmea.product_line_code, user=user,
        )
        source_executions.extend(retriever_execs)
        all_suggestions = self._merge_and_deduplicate(all_suggestions, retriever_items)

        # 5. Determine if LLM is needed
        need_llm = self._need_llm(
            llm_available=pc is not None,
            has_specific=any(s.confidence >= 0.6 for s in all_suggestions),
            suggestion_count=len(all_suggestions),
            rule_quality=rule_result.quality,
        )

        generation_execution = GenerationExecution(
            llm="unavailable" if pc is None else "success"
        )
        context_execution = ContextExecution(current_product_structure="assembled")

        if need_llm:
            llm_status = "llm_failed"  # default; overwritten on success
            try:
                import asyncio
                llm_context = await self._assemble_context(fmea, request)
                context_execution.current_product_structure = "assembled" if llm_context else "unavailable"
                if graph_suggestions:
                    llm_context["similar_history"] = [
                        {"name": s.name, "from": s.source_document_no}
                        for s in graph_suggestions[:5]
                    ]
                prompt = self._build_prompt(request.trigger_type, llm_context)
                llm_result = await asyncio.wait_for(
                    provider_adapter.complete_json(pc, prompt, {}),
                    timeout=self.llm_timeout,
                )
                validated = SuggestionList.model_validate(llm_result)
                llm_items = [
                    SuggestionItem(
                        name=s.name, confidence=s.confidence, source="llm", explanation=s.explanation
                    )
                    for s in validated.suggestions
                ]
                all_suggestions = self._merge_and_deduplicate(all_suggestions, llm_items)
                source = "graph_enriched" if graph_suggestions else "hybrid"
                llm_status = "success"
            except Exception as e:
                source = "graph" if graph_suggestions else "rule_fallback"
                generation_execution.llm = "error"
                logger.warning("LLM failed, using rule+graph results: %s: %r", type(e).__name__, e)
            # Audit sits OUTSIDE the try/except so audit errors never masquerade
            # as LLM failures. Wrap in its own guard so an audit hiccup never
            # breaks the recommend response (audit is observability, not business logic).
            try:
                await self._write_recommend_audit(
                    fmea_id, request.trigger_type, context_hash,
                    user, fmea.factory_id, tenant_schema,
                    status=llm_status, source=source, suggestion_count=len(all_suggestions),
                )
            except Exception as audit_err:
                logger.warning("recommend audit write failed: %s: %r", type(audit_err).__name__, audit_err)
        else:
            source = "graph" if graph_suggestions else "rule"

        # Stamp a deterministic content-hash recommendation_id on every suggestion
        # (adoption-audit dedupe key; suggestions are transient, not persisted).
        for s in all_suggestions:
            if not s.recommendation_id:
                s.recommendation_id = compute_recommendation_id(
                    request.trigger_type, anchor, s.name, s.source,
                )

        response = RecommendResponse(
            suggestions=all_suggestions[:10],
            source=source,
            cached=False,
            llm_available=pc is not None,
            graph_match_count=len(graph_suggestions),
            effective_scope=effective_scope,
            source_executions=source_executions,
            context_execution=context_execution,
            generation_execution=generation_execution,
        )

        if source != "rule_fallback":
            await self._cache_result(fmea_id, request.trigger_type, context_hash, fmea, response, pc is not None)
        return response

    # -- Graph similarity methods --

    async def _query_graph_similarity(
        self, fmea: FMEADocument, trigger_type: str, context: dict, product_line_codes: list[str] | None
    ) -> list[dict]:
        query_text = ""
        if trigger_type == "failure_mode":
            query_text = context.get("function_description") or context.get("input_text") or ""
        else:
            query_text = context.get("failure_mode") or ""

        if not query_text or len(query_text) < 2:
            return []

        fm_matches = await self.graph_repo.find_similar_nodes_advanced(
            node_type="FailureMode",
            query_text=query_text,
            product_line_codes=product_line_codes,
            limit=20,
            min_similarity=0.3,
        )

        if trigger_type == "failure_mode":
            return fm_matches

        recommendations = []
        for match in fm_matches:
            neighbors = await self._extract_neighbors_from_match(match, trigger_type)
            for n in neighbors:
                recommendations.append({
                    "node_id": n.get("id", ""),
                    "name": n.get("name", ""),
                    "type": n.get("type", ""),
                    "fmea_id": match["fmea_id"],
                    "document_no": match["document_no"],
                    "product_line_code": match["product_line_code"],
                    "product_line_name": match.get("product_line_name", match["product_line_code"]),
                    "similarity_score": match["similarity_score"],
                    "match_reason": f"{match['match_reason']}_neighbor",
                    "parent_node_name": match["name"],
                })
        return recommendations

    async def _extract_neighbors_from_match(self, match: dict, trigger_type: str) -> list[dict]:
        fmea_id = _uuid.UUID(match["fmea_id"])
        graph_data = await self._get_graph_data_by_fmea_id(fmea_id)
        if not graph_data:
            return []

        nodes = graph_data.get("nodes", [])
        edges = graph_data.get("edges", [])
        node_map = {n["id"]: n for n in nodes}
        fm_id = match["node_id"]

        if trigger_type == "failure_effect":
            return [
                node_map[e["target"]] for e in edges
                if e.get("type") == "EFFECT_OF" and e.get("source") == fm_id
                and e.get("target") in node_map
            ]

        elif trigger_type == "failure_cause":
            return [
                node_map[e["source"]] for e in edges
                if e.get("type") == "CAUSE_OF" and e.get("target") == fm_id
                and e.get("source") in node_map
            ]

        elif trigger_type == "measure":
            ctrl_ids = set()
            for e in edges:
                if e.get("type") in ("PREVENTED_BY", "DETECTED_BY") and e.get("source") == fm_id:
                    ctrl_ids.add(e.get("target"))
            cause_ids = {
                e.get("source") for e in edges
                if e.get("type") == "CAUSE_OF" and e.get("target") == fm_id
            }
            for e in edges:
                if e.get("type") in ("PREVENTED_BY", "DETECTED_BY") and e.get("source") in cause_ids:
                    ctrl_ids.add(e.get("target"))
            return [node_map[cid] for cid in ctrl_ids if cid in node_map]

        elif trigger_type == "optimization":
            opt_ids = set()
            for e in edges:
                if e.get("type") == "OPTIMIZED_BY" and e.get("source") == fm_id:
                    opt_ids.add(e.get("target"))
            cause_ids = {
                e.get("source") for e in edges
                if e.get("type") == "CAUSE_OF" and e.get("target") == fm_id
            }
            for e in edges:
                if e.get("type") == "OPTIMIZED_BY" and e.get("source") in cause_ids:
                    opt_ids.add(e.get("target"))
            return [node_map[oid] for oid in opt_ids if oid in node_map]

        elif trigger_type == "prevention_control":
            ctrl_ids = set()
            for e in edges:
                if e.get("type") == "PREVENTED_BY" and e.get("source") == fm_id:
                    ctrl_ids.add(e.get("target"))
            cause_ids = {
                e.get("source") for e in edges
                if e.get("type") == "CAUSE_OF" and e.get("target") == fm_id
            }
            for e in edges:
                if e.get("type") == "PREVENTED_BY" and e.get("source") in cause_ids:
                    ctrl_ids.add(e.get("target"))
            return [node_map[cid] for cid in ctrl_ids if cid in node_map]

        elif trigger_type == "detection_control":
            ctrl_ids = set()
            for e in edges:
                if e.get("type") == "DETECTED_BY" and e.get("source") == fm_id:
                    ctrl_ids.add(e.get("target"))
            cause_ids = {
                e.get("source") for e in edges
                if e.get("type") == "CAUSE_OF" and e.get("target") == fm_id
            }
            for e in edges:
                if e.get("type") == "DETECTED_BY" and e.get("source") in cause_ids:
                    ctrl_ids.add(e.get("target"))
            return [node_map[cid] for cid in ctrl_ids if cid in node_map]

        return []

    async def _get_graph_data_by_fmea_id(self, fmea_id: _uuid.UUID) -> dict | None:
        from sqlalchemy import select as sa_select
        result = await self.db.execute(
            sa_select(FMEADocument.graph_data).where(FMEADocument.fmea_id == fmea_id)
        )
        row = result.scalar_one_or_none()
        return row if row else None

    def _graph_matches_to_suggestions(
        self, matches: list[dict], current_product_line_code: str
    ) -> list[SuggestionItem]:
        suggestions = []
        for m in matches:
            confidence = 0.5 + (m.get("similarity_score", 0) * 0.5)
            if m.get("parent_node_name"):
                explanation = f"from similar failure mode '{m['parent_node_name']}': {m.get('type', 'node')}"
            else:
                explanation = f"Similar historical node ({m.get('match_reason', '')})"

            suggestions.append(SuggestionItem(
                name=m["name"],
                confidence=round(confidence, 2),
                source="graph",
                explanation=explanation,
                source_fmea_id=m.get("fmea_id"),
                source_document_no=m.get("document_no"),
                source_product_line_code=m.get("product_line_code"),
                source_product_line_name=m.get("product_line_name", m.get("product_line_code")),
                source_node_type=m.get("type"),
                source_node_id=m.get("node_id"),
                similarity_score=m.get("similarity_score"),
                match_reason=m.get("match_reason"),
            ))
        return suggestions

    def _merge_and_deduplicate(
        self,
        items_a: list[SuggestionItem],
        items_b: list[SuggestionItem],
    ) -> list[SuggestionItem]:
        seen: dict[str, SuggestionItem] = {}
        for item in items_a:
            key = item.name.strip()
            seen[key] = item
        for item in items_b:
            key = item.name.strip()
            existing = seen.get(key)
            if existing is None or item.confidence > existing.confidence or item.confidence == existing.confidence and item.source == "graph" and existing.source != "graph":
                seen[key] = item
        return sorted(seen.values(), key=lambda x: x.confidence, reverse=True)

    @staticmethod
    def _need_llm(
        llm_available: bool,
        has_specific: bool,
        suggestion_count: int,
        rule_quality: str,
    ) -> bool:
        """Decide whether the LLM should supplement suggestions.

        Call the LLM when: the LLM is available and (the rule result is generic, i.e. not specific to the failure mode,
        or there are neither high-confidence suggestions nor enough suggestions).
        rule_quality is the real signal for "specific to the current failure mode"——measure/optimization
        rule results often give AP-graded generic templates (confidence 0.6 but quality generic); they should not
        block the LLM from giving targeted suggestions.
        """
        return llm_available and (
            rule_quality == "generic" or (not has_specific and suggestion_count < 3)
        )

    # -- Helpers --

    async def _get_fmea_or_404(self, fmea_id: _uuid.UUID) -> FMEADocument:
        from fastapi import HTTPException
        stmt = select(FMEADocument).where(FMEADocument.fmea_id == fmea_id)
        result = await self.db.execute(stmt)
        fmea = result.scalar_one_or_none()
        if not fmea:
            raise HTTPException(status_code=404, detail="FMEA not found")
        return fmea

    def _compute_context_hash(self, context: dict) -> str:
        raw = json.dumps(context, sort_keys=True, ensure_ascii=False)
        return hashlib.sha256(raw.encode()).hexdigest()

    async def _write_recommend_audit(
        self, fmea_id: _uuid.UUID, trigger_type: str, context_hash: str,
        user: User, factory_id: _uuid.UUID, tenant_schema: str,
        status: str, source: str, suggestion_count: int,
    ) -> None:
        """Write an llm_recommend audit row (two-state: success / llm_failed).

        Only called on the need_llm=True path. Unconfigured (pc is None) is NOT
        audited — it silently rule-degrades. write_audit_raw flushes only; the
        route's await db.commit() is the single commit point.
        """
        from app.services.agent import audit as agent_audit
        correlation_id = _uuid.uuid5(
            _uuid.NAMESPACE_URL, f"fmea_recommend:{fmea_id}:{trigger_type}:{context_hash}"
        )
        await agent_audit.write_audit_raw(
            self.db,
            user_id=user.user_id,
            factory_id=factory_id,
            tenant_schema=tenant_schema,
            table_name="fmea_documents",
            record_id=fmea_id,
            action="llm_recommend",
            correlation_id=correlation_id,
            new_values={
                "status": status,
                "trigger_type": trigger_type,
                "source": source,
                "suggestion_count": suggestion_count,
            },
        )

    async def _get_cached(
        self, fmea_id: _uuid.UUID, trigger_type: str, context_hash: str,
        effective_scope: str, llm_available: bool,
    ) -> tuple[RecommendResponse, bool] | None:
        stmt = (
            select(RecommendationCache)
            .where(RecommendationCache.fmea_id == fmea_id)
            .where(RecommendationCache.trigger_type == trigger_type)
            .where(RecommendationCache.context_hash == context_hash)
            .where(RecommendationCache.expires_at > func.now())
        )
        result = await self.db.execute(stmt)
        row = result.scalar_one_or_none()
        if row:
            suggestions = row.suggestions
            graph_count = sum(1 for s in suggestions if s.get("source") == "graph")
            response = RecommendResponse(
                suggestions=suggestions,
                source=row.source,
                cached=True,
                llm_available=llm_available,
                graph_match_count=graph_count,
                effective_scope=effective_scope,
            )
            return (response, row.llm_available)
        return None

    async def _cache_result(
        self, fmea_id: _uuid.UUID, trigger_type: str, context_hash: str,
        fmea: FMEADocument, response: RecommendResponse, llm_available: bool,
    ) -> None:
        stmt = (
            pg_insert(RecommendationCache)
            .values(
                fmea_id=fmea_id,
                trigger_type=trigger_type,
                context_hash=context_hash,
                product_line_code=fmea.product_line_code,
                fmea_type=fmea.fmea_type,
                factory_id=fmea.factory_id,
                expires_at=func.now() + text("INTERVAL '24 hours'"),
                suggestions=[s.model_dump() for s in response.suggestions],
                source=response.source,
                llm_available=llm_available,
            )
            .on_conflict_do_update(
                index_elements=["fmea_id", "trigger_type", "context_hash"],
                index_where=text("fmea_id IS NOT NULL"),
                set_={
                    "suggestions": [s.model_dump() for s in response.suggestions],
                    "source": response.source,
                    "llm_available": llm_available,
                    "product_line_code": fmea.product_line_code,
                    "fmea_type": fmea.fmea_type,
                    "created_at": func.now(),
                    "expires_at": func.now() + text("INTERVAL '24 hours'"),
                },
            )
        )
        await self.db.execute(stmt)

    async def invalidate_cache_for_fmea(self, fmea_id: _uuid.UUID) -> None:
        await self.db.execute(
            delete(RecommendationCache).where(RecommendationCache.fmea_id == fmea_id)
        )

    async def _assemble_context(self, fmea: FMEADocument, request: RecommendRequest) -> dict:
        historical = await self._get_similar_fmeas(fmea)
        return {
            "fmea_type": fmea.fmea_type,
            "product_line": fmea.product_line_code,
            "current_context": request.context,
            "historical_patterns": self._extract_patterns(historical),
        }

    async def _get_similar_fmeas(self, fmea: FMEADocument, limit: int = 5) -> list[FMEADocument]:
        stmt = (
            select(FMEADocument)
            .where(FMEADocument.fmea_type == fmea.fmea_type)
            .where(FMEADocument.product_line_code == fmea.product_line_code)
            .where(FMEADocument.status == "approved")
            .where(FMEADocument.fmea_id != fmea.fmea_id)
            .order_by(FMEADocument.updated_at.desc())
            .limit(limit)
        )
        result = await self.db.execute(stmt)
        return list(result.scalars().all())

    def _extract_patterns(self, fmeas: list[FMEADocument]) -> list[dict]:
        patterns = []
        for fmea in fmeas:
            nodes = fmea.graph_data.get("nodes", [])
            edges = fmea.graph_data.get("edges", [])
            for node in nodes:
                if node.get("type") == "FailureMode":
                    effects = [n["name"] for n in nodes if n["type"] == "FailureEffect"
                               and any(e["source"] == node["id"] and e["target"] == n["id"] for e in edges if e["type"] == "EFFECT_OF")]
                    causes = [n["name"] for n in nodes if n["type"] == "FailureCause"
                              and any(e["source"] == n["id"] and e["target"] == node["id"] for e in edges if e["type"] == "CAUSE_OF")]
                    patterns.append({"failure_mode": node["name"], "effects": effects, "causes": causes, "source_doc": fmea.document_no})
        return patterns

    def _build_prompt(self, trigger_type: str, context: dict) -> str:
        template = PROMPT_TEMPLATES.get(trigger_type, "")

        class _SafeDict(dict):
            """format_map helper: missing keys render as empty string instead
            of raising KeyError (which would silently send an unfilled prompt)."""

            def __missing__(self, key):
                return ""

        safe = _SafeDict()
        safe.update({k: v for k, v in context.get("current_context", {}).items()})
        safe.update({k: v for k, v in context.items() if k != "current_context"})
        safe["historical_patterns"] = json.dumps(context.get("historical_patterns", []), ensure_ascii=False)
        prompt = template.format_map(safe)
        # i18n: one canonical English template per trigger. The output-language
        # directive decides the answer language: context["language"] (frontend
        # i18n.language via RecommendRequest.context) wins over the request's
        # Accept-Language.
        language = (context.get("language") or "").lower()[:2]
        if language in ("de", "en"):
            return prompt + output_language_directive(language)
        return with_output_language(prompt)
