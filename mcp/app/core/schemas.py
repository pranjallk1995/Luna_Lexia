"""Pydantic schemas for the details Luna Lexia extracts from each document type.

Each schema doubles as the Ollama structured-output format for its type, so
field descriptions are written for the model. Every field is optional: a value
that is not printed on the document must stay null rather than be guessed.
Validators accept the formats Indian financial documents commonly print
(``1,23,456.00``, ``31/03/2025``, ``FY 2024-2025``) and normalize them.
"""

import re
from dataclasses import dataclass
from datetime import date, datetime
from functools import partial
from typing import Annotated, Any, ClassVar, Literal

from pydantic import AliasChoices, BaseModel, BeforeValidator, ConfigDict, Field, model_validator

DATE_FORMATS = (
    "%Y-%m-%d",
    "%d/%m/%Y",
    "%d-%m-%Y",
    "%d.%m.%Y",
    "%d/%m/%y",
    "%d-%m-%y",
    "%d %b %Y",
    "%d-%b-%Y",
    "%d %B %Y",
    "%d-%B-%Y",
    "%d-%b-%y",
    "%d/%b/%Y",
    "%d/%B/%Y",
    "%d/%b/%y",
    "%d.%b.%Y",
    "%d %b %y",
    "%d %B, %Y",
    "%d %b, %Y",
    "%b %d, %Y",
    "%B %d, %Y",
    "%Y/%m/%d",
)
MONTH_FORMATS = ("%Y-%m", "%m/%Y", "%m-%Y", "%b %Y", "%B %Y", "%b-%Y", "%B-%Y", "%b-%y", "%b %y")
# The date inside a longer printed value: "12/Sep/2025 08:02AM", "2025-09-12T08:02:00".
ISO_DATE = re.compile(r"\d{4}-\d{1,2}-\d{1,2}")
DAY_FIRST_DATE = re.compile(r"\d{1,2}[\s/.-]+(?:\d{1,2}|[A-Za-z]{3,9})[\s/.,-]+\d{2,4}\b")
# Field descriptions some document types share.
TAX_SHEETS_ONLY = "Tax computation sheets"
# "date & time", "date and time", or "date/time" after a label, or just "date".
AND_TIME = r"(?:\s*(?:[&/]|and)\s*time)?"
PASSBOOKS_ONLY = "Passbooks only"


def date_in_text(text: str) -> str | None:
    """The first date printed in ``text``, ISO or day first."""
    found = [match for match in (ISO_DATE.search(text), DAY_FIRST_DATE.search(text)) if match]
    return min(found, key=lambda match: match.start())[0] if found else None
# A time printed after a date: " 08:02AM", "T08:02:00", ", 5:23 PM IST".
TRAILING_TIME = re.compile(
    r"(?:[T\s,]+|\s*-\s*)\d{1,2}[:.]\d{2}(?:[:.]\d{2}(?:\.\d+)?)?\s*(?:[AaPp]\.?[Mm]\.?)?"
    r"(?:\s*(?:IST|UTC|GMT|Z|[+-]\d{2}:?\d{2}))?$"
)
MAX_TEXT_LENGTH = 300
# Dates outside this range are misreadings (e.g. "3103-03-20" for 31/03/2025).
PLAUSIBLE_YEARS = range(1900, 2101)
# Summary rows that models sometimes list among line items; sums skip them.
SUMMARY_ROW = re.compile(r"\b(total|gross|net)\b", re.IGNORECASE)
# Field-name suffixes whose values have a fixed official format, checked by review rules.
IDENTIFIER_PATTERNS = {
    "pan": (re.compile(r"[A-Z]{5}\d{4}[A-Z]"), "PAN"),
    "tan": (re.compile(r"[A-Z]{4}\d{5}[A-Z]"), "TAN"),
    "gstin": (re.compile(r"\d{2}[A-Z]{5}\d{4}[A-Z][1-9A-Z]Z[0-9A-Z]"), "GSTIN"),
    "ifsc": (re.compile(r"[A-Z]{4}0[A-Z0-9]{6}"), "IFSC"),
}


def clean_text(value: Any) -> str | None:
    """Collapse whitespace, bound length, and treat blanks as missing."""
    if value is None:
        return None
    text = re.sub(r"\s+", " ", str(value)).strip()
    if not text or text.casefold() in {"null", "none", "n/a", "na", "-"}:
        return None
    return text[:MAX_TEXT_LENGTH]


def parse_amount(value: Any) -> float | None:
    """Read ``1,23,456.00``, ``Rs. 500``, ``(1,200)``, or ``1,234.00 Dr`` as a number."""
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return float(value)
    text = str(value).strip()
    negative = text.startswith("(") and text.endswith(")")
    text = re.sub(r"(?i)\b(rs|inr|usd|cr|dr)\b\.?|[₹$,\s()]", "", text)
    try:
        amount = float(text)
    except ValueError:
        return None
    return -amount if negative else amount


def tighten_separators(text: str) -> str:
    """'12 / 03 / 2024' as '12/03/2024': no spaces around a date's separators."""
    for separator in "/.-":
        text = separator.join(part.strip() for part in text.split(separator))
    return text


def parse_date(value: Any) -> date | None:
    """Parse common date spellings (day before month, as Indian documents print them).

    A date printed with its time ("12/Sep/2025 08:02AM") is read without the time.
    An unreadable or implausible date is dropped, not guessed.
    """
    if value is None:
        return None
    if isinstance(value, datetime):
        value = value.date()
    if isinstance(value, date):
        return value if value.year in PLAUSIBLE_YEARS else None
    text = re.sub(r"\s+", " ", str(value)).strip().rstrip(".")
    candidates = [text]
    if (untimed := TRAILING_TIME.sub("", text)) != text:
        candidates.append(tighten_separators(untimed))
    for candidate in candidates:
        for date_format in DATE_FORMATS:
            try:
                parsed = datetime.strptime(candidate, date_format).date()
            except ValueError:
                continue
            return parsed if parsed.year in PLAUSIBLE_YEARS else None
    return None


def parse_month(value: Any) -> str | None:
    """Normalize a pay period such as ``March 2025`` or ``03/2025`` to ``2025-03``."""
    if value is None:
        return None
    if isinstance(value, date):
        return f"{value.year:04d}-{value.month:02d}"
    text = re.sub(r"\s+", " ", str(value)).strip()
    for month_format in MONTH_FORMATS:
        try:
            parsed = datetime.strptime(text, month_format)
        except ValueError:
            continue
        return f"{parsed.year:04d}-{parsed.month:02d}"
    parsed_date = parse_date(text)
    return f"{parsed_date.year:04d}-{parsed_date.month:02d}" if parsed_date else None


def parse_partial_date(value: Any) -> str | None:
    """Keep a date at the precision printed: ``2025``, ``2025-09``, or ``2025-09-18``."""
    if value is None:
        return None
    text = re.sub(r"\s+", " ", str(value)).strip()
    if re.fullmatch(r"(19|20)\d{2}", text):
        return text
    if full := parse_date(text):
        return full.isoformat()
    return parse_month(text)


def parse_year_range(value: Any) -> str | None:
    """Normalize ``FY 2024-2025``, ``2024–25``, or ``2024/25`` to ``2024-25``."""
    if value is None:
        return None
    match = re.search(r"(20\d{2})\s*[-–—/]\s*(\d{2,4})", str(value))
    if not match:
        return None
    start = int(match[1])
    return f"{start}-{(start + 1) % 100:02d}"


def parse_identifier(value: Any) -> str | None:
    """Uppercase an ID such as a PAN, TAN, GSTIN, or IFSC and drop inner spaces."""
    text = clean_text(value)
    return re.sub(r"\s+", "", text).upper() if text else None


def parse_last_digits(value: Any) -> str | None:
    """Keep only the last four digits of an account or card number."""
    text = clean_text(value)
    digits = re.sub(r"\D", "", text or "")
    return digits[-4:] if len(digits) >= 4 else None


def pick_choice(options: tuple[str, ...], value: Any) -> str | None:
    """Match ``"Long Term"`` to ``long`` or ``"Form 26AS"`` to ``form_26as``; else null.

    An unrecognized choice becomes null instead of failing the whole extraction.
    """
    if value is None:
        return None
    text = re.sub(r"[\s-]+", "_", str(value).strip().casefold())
    if text in options:
        return text
    return next((option for option in options if text.startswith(option)), None)


def one_of(*options: str) -> Any:
    """A nullable literal whose input is matched leniently by ``pick_choice``."""
    return Annotated[Literal[options] | None, BeforeValidator(partial(pick_choice, options))]


Text = Annotated[str | None, BeforeValidator(clean_text)]
Identifier = Annotated[str | None, BeforeValidator(parse_identifier)]
LastDigits = Annotated[str | None, BeforeValidator(parse_last_digits)]
Money = Annotated[float | None, BeforeValidator(parse_amount)]
Number = Annotated[float | None, BeforeValidator(parse_amount)]
Day = Annotated[date | None, BeforeValidator(parse_date)]
Month = Annotated[str | None, BeforeValidator(parse_month)]
PartialDay = Annotated[str | None, BeforeValidator(parse_partial_date)]
YearRange = Annotated[str | None, BeforeValidator(parse_year_range)]
Regime = one_of("old", "new")


def financial_year_for(day: date) -> str:
    """Return the Indian financial year (April to March) containing ``day``."""
    start = day.year if day.month >= 4 else day.year - 1
    return f"{start}-{(start + 1) % 100:02d}"


def previous_year_range(year_range: str) -> str:
    """Turn an assessment year into its financial year (``2025-26`` -> ``2024-25``)."""
    start = int(year_range[:4]) - 1
    return f"{start}-{(start + 1) % 100:02d}"


def close(actual: float, expected: float) -> bool:
    """Whether two printed amounts agree within rounding (2 units, or 0.01% of large sums)."""
    return abs(actual - expected) <= max(2.0, abs(expected) * 0.0001)


def amount_total(items: list[Any], field: str) -> float | None:
    """Sum ``field`` over nested rows, skipping total rows; None when no row has a value."""
    values = [
        getattr(item, field)
        for item in items
        if getattr(item, field) is not None
        and not SUMMARY_ROW.search(str(getattr(item, "label", None) or getattr(item, "description", None) or ""))
    ]
    return sum(values) if values else None


def money(value: float) -> str:
    return f"{value:,.2f}"


def full_number(name: str, description: str) -> Any:
    """A last-four-digits field that the model fills with the full printed number.

    Models shorten numbers unreliably, so the schema shown to the model asks
    for ``name`` as printed and the validator keeps its last four digits; the
    stored field keeps its ``*_last4`` name.
    """
    return Field(
        None,
        validation_alias=AliasChoices(name, f"{name.removesuffix('_number')}_last4", f"{name}_last4"),
        description=f"{description}, copied in full as printed; only its last four digits are kept",
    )


def field_label(name: str) -> str:
    return name.replace("_", " ").capitalize()


@dataclass(frozen=True)
class KeyFacts:
    """Facts derived from any extraction, stored as indexed columns for filtering."""

    financial_year: str | None = None
    document_date: date | None = None
    issuer: str | None = None
    amount: float | None = None


class Item(BaseModel):
    """A nested row inside an extraction; unknown keys from the model are dropped."""

    model_config = ConfigDict(extra="ignore")


class LineItem(Item):
    label: Text = Field(None, description="The line's printed name")
    amount: Money = None


class LabeledDate(Item):
    label: Text = None
    date: Day = None


class ExtractedDetails(BaseModel):
    """Base class: names the fields that yield the indexed key facts, and checks rules.

    ``financial_year`` comes from the document's own financial year, else its
    assessment year minus one, else the reference date's April-March year;
    types that are not financial records (identity, education, careers) set
    ``TRACKS_FINANCIAL_YEAR`` to False so their dates do not imply one.
    ``review_flags`` applies business rules a correct extraction satisfies; a
    failure does not reject the data but marks it for a human to review.
    """

    model_config = ConfigDict(extra="ignore")

    ISSUER_FIELD: ClassVar[str | None] = None
    DATE_FIELDS: ClassVar[tuple[str, ...]] = ()
    AMOUNT_FIELD: ClassVar[str | None] = None
    # Whether a missing key amount is a review flag, or just absent for many such documents.
    AMOUNT_REQUIRED: ClassVar[bool] = True
    TRACKS_FINANCIAL_YEAR: ClassVar[bool] = True
    # The list field holding a statement's table rows (transactions, trades); long
    # tables fill it in batches, since one reply cannot hold every row.
    ROWS_FIELD: ClassVar[str | None] = None
    # Whether a row named "total" is data (a lab's "Protein, Total") rather than a sum to skip.
    TOTALS_ARE_ROWS: ClassVar[bool] = False
    # A table header that marks the tables holding the rows; None = any table with enough numeric rows.
    RESULT_TABLE: ClassVar[re.Pattern[str] | None] = None
    # The label each date field is printed under; when the model leaves the field null,
    # the date printed after its label in the parsed text fills it (see fill_printed_dates).
    PRINTED_DATES: ClassVar[dict[str, re.Pattern[str]]] = {}

    def fill_printed_dates(self, text: str | None) -> list[str]:
        """Fill null date fields from the text printed after their label; return the fields filled.

        Docling often splits a label from its value ("Collection Date\\n\\n: 12/Sep/2025"),
        so a colon, pipe, or blank lines may sit between them. The first match that
        reads as a date wins.
        """
        filled = []
        for name, label in self.PRINTED_DATES.items():
            if getattr(self, name, None):
                continue
            for match in re.finditer(label.pattern + r"[\s:|\-]*(?P<value>[^\n|]{6,40})", text or "", label.flags):
                printed = date_in_text(match["value"])
                if printed and (day := parse_date(printed)):
                    setattr(self, name, day)
                    filled.append(name)
                    break
        return filled

    def reference_date(self) -> date | None:
        return next(
            (getattr(self, name) for name in self.DATE_FIELDS if getattr(self, name, None)), None
        )

    def key_facts(self) -> KeyFacts:
        reference = self.reference_date()
        financial_year = getattr(self, "financial_year", None)
        assessment_year = getattr(self, "assessment_year", None)
        if not financial_year and assessment_year:
            financial_year = previous_year_range(assessment_year)
        if not financial_year and reference and self.TRACKS_FINANCIAL_YEAR:
            financial_year = financial_year_for(reference)
        return KeyFacts(
            financial_year=financial_year,
            document_date=reference,
            issuer=getattr(self, self.ISSUER_FIELD) if self.ISSUER_FIELD else None,
            amount=getattr(self, self.AMOUNT_FIELD) if self.AMOUNT_FIELD else None,
        )

    def review_flags(self) -> list[str]:
        """Return a readable message for every business rule the details break."""
        flags = []
        if self.AMOUNT_FIELD and self.AMOUNT_REQUIRED and getattr(self, self.AMOUNT_FIELD) is None:
            flags.append(f"{field_label(self.AMOUNT_FIELD)} was not found.")
        fields = type(self).model_fields
        for name in fields:
            if name.endswith("_from") and f"{name[:-5]}_to" in fields:
                start, end = getattr(self, name), getattr(self, f"{name[:-5]}_to")
                if start and end and start > end:
                    flags.append(f"{field_label(name)} ({start}) is after {name[:-5].replace('_', ' ')} to ({end}).")
        flags.extend(self.identifier_problems())
        financial_year = getattr(self, "financial_year", None)
        assessment_year = getattr(self, "assessment_year", None)
        if financial_year and assessment_year and previous_year_range(assessment_year) != financial_year:
            flags.append(
                f"Assessment year {assessment_year} does not follow financial year {financial_year}."
            )
        return flags + self.rules()

    def identifier_problems(self) -> list[str]:
        """A message for every PAN, TAN, GSTIN, or IFSC that does not have its official format.

        Masked values (``XXXXX1234X``, ``*****``) are accepted as printed.
        """
        problems = []
        for name in type(self).model_fields:
            value = getattr(self, name)
            if not isinstance(value, str) or "*" in value or "XXXX" in value:
                continue
            for suffix, (pattern, label) in IDENTIFIER_PATTERNS.items():
                if (name == suffix or name.endswith(f"_{suffix}")) and not pattern.fullmatch(value):
                    problems.append(f"{field_label(name)} {value!r} is not a valid {label}.")
        return problems

    def rules(self) -> list[str]:
        """Type-specific business rules; subclasses override."""
        return []


class Payslip(ExtractedDetails):
    ISSUER_FIELD = "employer_name"
    DATE_FIELDS = ("pay_date",)
    AMOUNT_FIELD = "net_pay"

    employer_name: Text = None
    employee_name: Text = None
    employee_id: Text = None
    designation: Text = None
    pan: Identifier = Field(None, description="Employee PAN, as printed (may be masked)")
    uan: Identifier = Field(None, description="Provident fund Universal Account Number")
    pay_period: Month = Field(None, description="Month the salary is for, as YYYY-MM")
    pay_date: Day = None
    paid_days: Number = None
    currency: Identifier = Field(None, description="ISO currency code, e.g. INR")
    earnings: list[LineItem] = Field(
        default_factory=list,
        description="Each earning line, e.g. Basic, HRA, Special Allowance; not the gross total",
    )
    deductions: list[LineItem] = Field(
        default_factory=list,
        description="Each deduction line, e.g. Provident Fund, Income Tax; not the total",
    )
    basic_salary: Money = None
    house_rent_allowance: Money = None
    gross_earnings: Money = None
    total_deductions: Money = None
    net_pay: Money = Field(None, description="Take-home amount credited to the bank")
    income_tax_tds: Money = Field(None, description="Income tax deducted this month")
    employee_provident_fund: Money = None
    professional_tax: Money = None
    bank_name: Text = None
    bank_account_last4: LastDigits = full_number("bank_account_number", "Salary bank account number")

    def reference_date(self) -> date | None:
        if self.pay_date:
            return self.pay_date
        if self.pay_period:
            year, month = (int(part) for part in self.pay_period.split("-"))
            return date(year, month, 1)
        return None

    def rules(self) -> list[str]:
        flags = []
        gross, deductions, net = self.gross_earnings, self.total_deductions, self.net_pay
        if None not in (gross, deductions, net) and not close(gross - deductions, net):
            flags.append(
                f"Gross earnings minus total deductions ({money(gross - deductions)}) "
                f"does not equal net pay ({money(net)})."
            )
        earned = amount_total(self.earnings, "amount")
        if earned is not None and gross is not None and not close(earned, gross):
            flags.append(f"Earning lines add up to {money(earned)}, not gross earnings {money(gross)}.")
        deducted = amount_total(self.deductions, "amount")
        if deducted is not None and deductions is not None and not close(deducted, deductions):
            flags.append(
                f"Deduction lines add up to {money(deducted)}, not total deductions {money(deductions)}."
            )
        if gross is not None and net is not None and net > gross:
            flags.append("Net pay is larger than gross earnings.")
        return flags


class TDSQuarter(Item):
    quarter: Text = Field(None, description="Q1, Q2, Q3, or Q4")
    receipt_number: Text = None
    amount_paid: Money = Field(None, description="Salary paid or credited in the quarter")
    tax_deducted: Money = None
    tax_deposited: Money = None


class SectionDeduction(Item):
    section: Text = Field(None, description="Section, e.g. 80C, 80CCD(1B), 80D, 80G")
    gross_amount: Money = None
    deductible_amount: Money = None


class Form16(ExtractedDetails):
    ISSUER_FIELD = "employer_name"
    DATE_FIELDS = ("period_to", "certificate_date")
    AMOUNT_FIELD = "total_tax_deducted"

    certificate_number: Text = None
    certificate_date: Day = None
    employer_name: Text = None
    employer_tan: Identifier = None
    employer_pan: Identifier = None
    employee_name: Text = None
    employee_pan: Identifier = None
    assessment_year: YearRange = Field(None, description="Assessment year, e.g. 2025-26")
    financial_year: YearRange = Field(None, description="Financial year, e.g. 2024-25")
    period_from: Day = None
    period_to: Day = None
    tax_regime: Regime = Field(None, description="old or new (section 115BAC) tax regime")
    quarterly_tds: list[TDSQuarter] = Field(default_factory=list, description="Part A quarterly summary")
    total_tax_deducted: Money = None
    total_tax_deposited: Money = None
    gross_salary: Money = Field(None, description="Part B gross salary, section 17(1)+17(2)+17(3)")
    salary_section_17_1: Money = None
    perquisites_section_17_2: Money = None
    profits_in_lieu_section_17_3: Money = None
    exemptions_section_10: Money = Field(None, description="Total allowances exempt under section 10")
    hra_exemption: Money = None
    leave_travel_exemption: Money = None
    standard_deduction: Money = None
    professional_tax: Money = None
    income_chargeable_under_salaries: Money = None
    house_property_income_reported: Money = None
    other_income_reported: Money = None
    gross_total_income: Money = None
    chapter_via_deductions: list[SectionDeduction] = Field(default_factory=list)
    total_chapter_via_deductions: Money = None
    total_taxable_income: Money = None
    tax_on_total_income: Money = None
    rebate_87a: Money = None
    surcharge: Money = None
    health_education_cess: Money = None
    relief_section_89: Money = None
    net_tax_payable: Money = None

    def rules(self) -> list[str]:
        flags = []
        if not self.employee_pan:
            flags.append("Employee PAN was not found; it is needed to file the return.")
        quarterly = amount_total(self.quarterly_tds, "tax_deducted")
        total = self.total_tax_deducted
        if quarterly is not None and total is not None and not close(quarterly, total):
            flags.append(f"Quarterly TDS adds up to {money(quarterly)}, not the total {money(total)}.")
        flags += self.income_flags()
        deductions = amount_total(self.chapter_via_deductions, "deductible_amount")
        stated = self.total_chapter_via_deductions
        if deductions is not None and stated is not None and not close(deductions, stated):
            flags.append(
                f"Chapter VI-A deductions add up to {money(deductions)}, not the stated {money(stated)}."
            )
        income, taxable = self.gross_total_income, self.total_taxable_income
        if None not in (income, stated, taxable) and not close(income - stated, taxable):
            flags.append(
                f"Gross total income minus deductions ({money(income - stated)}) does not equal "
                f"total taxable income ({money(taxable)})."
            )
        return flags

    def income_flags(self) -> list[str]:
        """Salary income and net tax, each against the figures it is worked out from."""
        flags = []
        gross, salary_income = self.gross_salary, self.income_chargeable_under_salaries
        if None not in (gross, self.standard_deduction, salary_income):
            expected = (
                gross
                - (self.exemptions_section_10 or 0)
                - self.standard_deduction
                - (self.professional_tax or 0)
            )
            if not close(expected, salary_income):
                flags.append(
                    f"Gross salary less exemptions, standard deduction, and professional tax "
                    f"({money(expected)}) does not equal income under salaries ({money(salary_income)})."
                )
        if None not in (self.tax_on_total_income, self.net_tax_payable):
            expected = (
                self.tax_on_total_income
                - (self.rebate_87a or 0)
                + (self.surcharge or 0)
                + (self.health_education_cess or 0)
                - (self.relief_section_89 or 0)
            )
            if not close(expected, self.net_tax_payable):
                flags.append(
                    f"Tax less rebate plus surcharge and cess, less relief ({money(expected)}), "
                    f"does not equal net tax payable ({money(self.net_tax_payable)})."
                )
        return flags


class TDSEntry(Item):
    deductor_name: Text = None
    deductor_tan: Identifier = None
    section: Text = Field(None, description="TDS section, e.g. 192, 194A, 194J")
    amount_paid: Money = None
    tax_deducted: Money = None
    tax_deposited: Money = None


class TaxStatement(ExtractedDetails):
    ROWS_FIELD = "tds_entries"
    DATE_FIELDS = ("statement_date",)
    AMOUNT_FIELD = "total_tds"

    statement_kind: one_of("form_26as", "ais", "tis", "tax_computation") = Field(
        None,
        description=(
            "form_26as, ais (Annual Information Statement), tis, or tax_computation "
            "(an employer's or advisor's yearly tax computation sheet)"
        ),
    )
    taxpayer_name: Text = None
    pan: Identifier = None
    assessment_year: YearRange = None
    financial_year: YearRange = None
    statement_date: Day = None
    tds_entries: list[TDSEntry] = Field(default_factory=list, max_length=100)
    total_tds: Money = None
    total_tcs: Money = None
    advance_tax_paid: Money = None
    self_assessment_tax_paid: Money = None
    refund_received: Money = None
    salary_reported: Money = None
    interest_income_reported: Money = None
    dividend_income_reported: Money = None
    securities_sale_reported: Money = None
    gross_total_income: Money = Field(None, description=TAX_SHEETS_ONLY)
    total_deductions: Money = Field(None, description=TAX_SHEETS_ONLY)
    taxable_income: Money = Field(None, description=TAX_SHEETS_ONLY)
    tax_payable: Money = Field(None, description=TAX_SHEETS_ONLY)

    def rules(self) -> list[str]:
        entries = amount_total(self.tds_entries, "tax_deducted")
        if entries is not None and self.total_tds is not None and not close(entries, self.total_tds):
            return [f"TDS entries add up to {money(entries)}, not the total {money(self.total_tds)}."]
        return []


class ITRAcknowledgement(ExtractedDetails):
    DATE_FIELDS = ("filing_date",)
    AMOUNT_FIELD = "total_income"

    itr_form: Text = Field(None, description="ITR-1, ITR-2, ITR-3, ITR-4...")
    assessment_year: YearRange = None
    taxpayer_name: Text = None
    pan: Identifier = None
    acknowledgement_number: Text = None
    filing_date: Day = None
    filing_section: Text = Field(None, description="e.g. 139(1) original, 139(5) revised")
    tax_regime: Regime = None
    gross_total_income: Money = None
    total_deductions: Money = None
    total_income: Money = None
    net_tax_payable: Money = None
    taxes_paid: Money = None
    refund_due: Money = None
    tax_payable_balance: Money = None

    def rules(self) -> list[str]:
        if (self.refund_due or 0) > 0 and (self.tax_payable_balance or 0) > 0:
            return ["Both a refund and a balance tax payable are shown."]
        return []


class BankTransaction(Item):
    date: Day = None
    description: Text = None
    reference: Text = None
    debit: Money = None
    credit: Money = None
    balance: Money = None


class BankStatement(ExtractedDetails):
    ROWS_FIELD = "transactions"
    ISSUER_FIELD = "bank_name"
    DATE_FIELDS = ("statement_to", "statement_from")
    AMOUNT_FIELD = "closing_balance"

    bank_name: Text = None
    account_holder: Text = None
    account_number_last4: LastDigits = full_number("account_number", "Account number")
    account_type: Text = Field(None, description="savings, current, salary, NRE...")
    branch: Text = None
    ifsc: Identifier = None
    currency: Identifier = None
    statement_from: Day = None
    statement_to: Day = None
    opening_balance: Money = None
    closing_balance: Money = None
    total_credits: Money = None
    total_debits: Money = None
    interest_credited: Money = None
    transactions: list[BankTransaction] = Field(
        default_factory=list, max_length=100, description="Up to the first 100 transactions"
    )

    def rules(self) -> list[str]:
        flags = []
        values = (self.opening_balance, self.total_credits, self.total_debits, self.closing_balance)
        if None not in values:
            opening, money_in, money_out, closing = values
            if not close(opening + money_in - money_out, closing):
                flags.append(
                    f"Opening balance plus credits minus debits ({money(opening + money_in - money_out)}) "
                    f"does not equal the closing balance ({money(closing)})."
                )
        mismatched = self.unbalanced_rows()
        if mismatched:
            flags.append(
                f"{mismatched} transaction(s) do not match the running balance; "
                "a debit and a credit may be swapped."
            )
        if self.statement_from and self.statement_to:
            outside = [
                item.date
                for item in self.transactions
                if item.date and not self.statement_from <= item.date <= self.statement_to
            ]
            if outside:
                flags.append(f"{len(outside)} transaction(s) fall outside the statement period.")
        return flags

    def unbalanced_rows(self) -> int:
        """How many transactions do not lead from the balance before them to their own."""
        previous, mismatched = self.opening_balance, 0
        for item in self.transactions:
            moved = item.debit or item.credit
            if previous is not None and item.balance is not None and moved:
                mismatched += not close(previous - (item.debit or 0) + (item.credit or 0), item.balance)
            previous = item.balance
        return mismatched


class CardTransaction(Item):
    date: Day = None
    description: Text = None
    amount: Money = None
    kind: one_of("debit", "credit") = None


class CreditCardStatement(ExtractedDetails):
    ROWS_FIELD = "transactions"
    ISSUER_FIELD = "issuer"
    DATE_FIELDS = ("statement_date", "billing_period_to")
    AMOUNT_FIELD = "total_amount_due"

    issuer: Text = Field(None, description="Card-issuing bank")
    card_name: Text = None
    card_holder: Text = None
    card_last4: LastDigits = full_number("card_number", "Card number (often masked)")
    statement_date: Day = None
    payment_due_date: Day = None
    billing_period_from: Day = None
    billing_period_to: Day = None
    currency: Identifier = None
    total_amount_due: Money = None
    minimum_amount_due: Money = None
    previous_balance: Money = None
    payments_and_credits: Money = None
    purchases_and_debits: Money = None
    finance_charges: Money = None
    credit_limit: Money = None
    available_credit_limit: Money = None
    reward_points_balance: Number = None
    transactions: list[CardTransaction] = Field(
        default_factory=list, max_length=100, description="Up to the first 100 transactions"
    )

    def rules(self) -> list[str]:
        flags = []
        minimum, total = self.minimum_amount_due, self.total_amount_due
        if minimum is not None and total is not None and minimum > total + 1:
            flags.append("Minimum amount due is larger than the total amount due.")
        if self.statement_date and self.payment_due_date and self.payment_due_date < self.statement_date:
            flags.append("Payment due date is before the statement date.")
        return flags


class InvoiceItem(Item):
    description: Text = None
    quantity: Number = None
    unit_price: Money = None
    amount: Money = None


class Invoice(ExtractedDetails):
    ROWS_FIELD = "line_items"
    ISSUER_FIELD = "vendor_name"
    DATE_FIELDS = ("invoice_date", "billing_period_to")
    AMOUNT_FIELD = "total_amount"

    vendor_name: Text = None
    vendor_gstin: Identifier = None
    invoice_number: Text = None
    invoice_date: Day = None
    due_date: Day = None
    buyer_name: Text = None
    buyer_gstin: Identifier = None
    category: Text = Field(
        None,
        description=(
            "One of: electronics, groceries, food, utilities, telecom, medical, education, "
            "travel, fuel, rent, insurance, subscription, shopping, services, other"
        ),
    )
    account_or_consumer_number: Text = Field(None, description="For utility and telecom bills")
    billing_period_from: Day = None
    billing_period_to: Day = None
    line_items: list[InvoiceItem] = Field(default_factory=list, max_length=100)
    subtotal: Money = None
    discount: Money = None
    cgst: Money = None
    sgst: Money = None
    igst: Money = None
    total_tax: Money = None
    total_amount: Money = Field(None, description="Grand total payable")
    amount_paid: Money = None
    payment_status: one_of("paid", "unpaid", "partially_paid") = None
    payment_method: Text = None
    currency: Identifier = None

    def rules(self) -> list[str]:
        flags = []
        gst = [value for value in (self.cgst, self.sgst, self.igst) if value is not None]
        if gst and self.total_tax is not None and not close(sum(gst), self.total_tax):
            flags.append(f"CGST, SGST, and IGST add up to {money(sum(gst))}, not total tax {money(self.total_tax)}.")
        tax = self.total_tax
        if tax is None and gst:
            tax = sum(gst)
        if None not in (self.subtotal, tax, self.total_amount):
            expected = self.subtotal - (self.discount or 0) + tax
            if not close(expected, self.total_amount):
                flags.append(
                    f"Subtotal less discount plus tax ({money(expected)}) does not equal "
                    f"the total ({money(self.total_amount)})."
                )
        items = amount_total(self.line_items, "amount")
        if items is not None and self.subtotal is not None and not close(items, self.subtotal):
            flags.append(f"Line items add up to {money(items)}, not the subtotal {money(self.subtotal)}.")
        return flags


class RentReceipt(ExtractedDetails):
    ISSUER_FIELD = "landlord_name"
    DATE_FIELDS = ("receipt_date", "rent_period_to", "rent_period_from")
    AMOUNT_FIELD = "amount_received"

    landlord_name: Text = None
    landlord_pan: Identifier = None
    tenant_name: Text = None
    property_address: Text = None
    receipt_number: Text = None
    receipt_date: Day = None
    rent_period_from: Day = None
    rent_period_to: Day = None
    monthly_rent: Money = None
    amount_received: Money = None
    payment_mode: Text = None
    financial_year: YearRange = None

    # Rent above this per year needs the landlord's PAN for an HRA claim.
    LANDLORD_PAN_ANNUAL_RENT: ClassVar[float] = 100_000

    def rules(self) -> list[str]:
        if self.monthly_rent and self.monthly_rent * 12 > self.LANDLORD_PAN_ANNUAL_RENT and not self.landlord_pan:
            return ["Annual rent exceeds 1,00,000, so an HRA claim needs the landlord's PAN, which was not found."]
        return []


class InvestmentProof(ExtractedDetails):
    ISSUER_FIELD = "provider_name"
    DATE_FIELDS = ("payment_date", "period_to", "period_from")
    AMOUNT_FIELD = "amount_paid"

    proof_kind: one_of(
        "life_insurance",
        "health_insurance",
        "elss",
        "ppf",
        "nps",
        "epf_vpf",
        "sukanya_samriddhi",
        "nsc",
        "tax_saving_fd",
        "tuition_fees",
        "donation",
        "other",
    ) = None
    tax_section: Text = Field(None, description="Deduction section, e.g. 80C, 80CCD(1B), 80D, 80G")
    provider_name: Text = Field(None, description="Insurer, fund house, bank, school, or charity")
    policy_or_account_number: Text = None
    holder_name: Text = None
    insured_or_beneficiaries: Text = None
    payment_date: Day = None
    period_from: Day = None
    period_to: Day = None
    financial_year: YearRange = None
    amount_paid: Money = None
    eligible_deduction: Money = Field(None, description="Only if printed on the document")
    sum_assured: Money = None
    payment_mode: Text = None


class LoanStatement(ExtractedDetails):
    ISSUER_FIELD = "lender_name"
    DATE_FIELDS = ("certificate_date", "agreement_date", "repayment_from", "period_to")
    AMOUNT_FIELD = "emi_amount"

    lender_name: Text = None
    borrower_names: Text = None
    loan_account_number: Text = None
    loan_type: one_of("home", "education", "vehicle", "personal", "gold", "other") = None
    property_address: Text = Field(None, description="Home loans only")
    agreement_date: Day = Field(None, description="Agreement or sanction date")
    certificate_date: Day = Field(None, description="Interest certificate or statement date")
    period_from: Day = Field(None, description="Start of the statement or certificate period only")
    period_to: Day = Field(None, description="End of the statement or certificate period only")
    financial_year: YearRange = None
    sanctioned_amount: Money = None
    disbursed_amount: Money = None
    interest_rate_percent: Number = None
    emi_amount: Money = None
    tenure_months: Number = None
    repayment_from: Day = Field(None, description="First EMI date")
    repayment_to: Day = Field(None, description="Last EMI date")
    principal_repaid: Money = Field(None, description="Principal repaid in the period")
    interest_paid: Money = Field(None, description="Interest paid in the period")
    pre_emi_interest: Money = None
    outstanding_principal: Money = None

    def rules(self) -> list[str]:
        principal = self.sanctioned_amount or self.disbursed_amount
        if self.emi_amount and self.tenure_months and principal:
            if self.emi_amount * self.tenure_months < principal - 1:
                return [
                    f"{int(self.tenure_months)} EMIs of {money(self.emi_amount)} repay less than "
                    f"the loan amount of {money(principal)}."
                ]
        return []


class CapitalGainEntry(Item):
    security_name: Text = None
    isin: Identifier = None
    asset_class: one_of("equity_mutual_fund", "debt_mutual_fund", "equity", "other") = None
    term: one_of("short", "long") = None
    units: Number = None
    purchase_date: Day = None
    sale_date: Day = None
    purchase_value: Money = None
    sale_value: Money = None
    gain: Money = Field(None, description="Negative for a loss")


class CapitalGainsStatement(ExtractedDetails):
    ROWS_FIELD = "entries"
    ISSUER_FIELD = "provider_name"
    DATE_FIELDS = ("statement_to",)
    AMOUNT_FIELD = "total_gain"

    provider_name: Text = Field(None, description="Broker, AMC, CAMS, or KFintech")
    investor_name: Text = None
    pan: Identifier = None
    financial_year: YearRange = None
    statement_from: Day = None
    statement_to: Day = None
    total_sale_value: Money = None
    short_term_gain: Money = None
    long_term_gain: Money = None
    total_gain: Money = None
    entries: list[CapitalGainEntry] = Field(default_factory=list, max_length=100)

    def rules(self) -> list[str]:
        flags = []
        short, long, total = self.short_term_gain, self.long_term_gain, self.total_gain
        if None not in (short, long, total) and not close(short + long, total):
            flags.append(f"Short- and long-term gains add up to {money(short + long)}, not the total {money(total)}.")
        # Statements often print only the short- and long-term totals.
        expected = total
        if expected is None and None not in (short, long):
            expected = short + long
        gains = amount_total(self.entries, "gain")
        if self.entries and expected is not None and not close(gains or 0.0, expected):
            flags.append(
                f"The gains of the {len(self.entries)} transactions add up to {money(gains or 0.0)}, "
                f"not the total {money(expected)}; some rows may be missing or misread."
            )
        return flags


class IdentityDocument(ExtractedDetails):
    ISSUER_FIELD = "issuing_authority"
    DATE_FIELDS = ("issue_date",)
    TRACKS_FINANCIAL_YEAR = False

    id_kind: one_of("pan", "aadhaar", "passport", "driving_licence", "voter_id", "other") = None
    holder_name: Text = None
    id_number: Identifier = None
    date_of_birth: Day = None
    guardian_name: Text = Field(None, description="Father's or guardian's name, if printed")
    address: Text = None
    issue_date: Day = None
    expiry_date: Day = None
    issuing_authority: Text = None

    def rules(self) -> list[str]:
        if self.expiry_date and self.expiry_date < date.today():
            return [f"This document expired on {self.expiry_date}."]
        return []


class OtherDocument(ExtractedDetails):
    ISSUER_FIELD = "issuer"
    DATE_FIELDS = ("document_date",)

    issuer: Text = None
    recipient: Text = None
    document_date: Day = None
    reference_number: Text = None
    financial_year: YearRange = None
    key_amounts: list[LineItem] = Field(default_factory=list, max_length=30)
    key_dates: list[LabeledDate] = Field(default_factory=list, max_length=30)


class SalaryComponent(Item):
    label: Text = Field(None, description="Component name, e.g. Basic, HRA, Employer PF, Variable pay")
    annual_amount: Money = None


class OfferLetter(ExtractedDetails):
    ISSUER_FIELD = "employer_name"
    DATE_FIELDS = ("offer_date", "joining_date")
    AMOUNT_FIELD = "annual_ctc"

    employer_name: Text = None
    candidate_name: Text = None
    designation: Text = None
    department: Text = None
    work_location: Text = None
    employment_type: one_of("full_time", "contract", "internship", "other") = None
    offer_date: Day = None
    joining_date: Day = None
    acceptance_deadline: Day = None
    currency: Identifier = None
    annual_ctc: Money = Field(None, description="Total annual cost to company")
    annual_fixed_pay: Money = None
    annual_variable_pay: Money = None
    joining_bonus: Money = None
    retention_bonus: Money = None
    stock_grant: Text = Field(None, description="ESOP or RSU grant as printed")
    components: list[SalaryComponent] = Field(
        default_factory=list, max_length=40, description="Annual CTC breakdown, excluding totals"
    )
    probation_months: Number = None
    notice_period_days: Number = None

    def rules(self) -> list[str]:
        flags = []
        parts = amount_total(self.components, "annual_amount")
        if parts is not None and self.annual_ctc is not None and not close(parts, self.annual_ctc):
            flags.append(f"CTC components add up to {money(parts)}, not the annual CTC {money(self.annual_ctc)}.")
        if self.offer_date and self.joining_date and self.joining_date < self.offer_date:
            flags.append("The joining date is before the offer date.")
        return flags


class EmploymentLetter(ExtractedDetails):
    ISSUER_FIELD = "employer_name"
    DATE_FIELDS = ("letter_date", "employment_to")
    AMOUNT_FIELD = "revised_annual_ctc"
    AMOUNT_REQUIRED = False
    TRACKS_FINANCIAL_YEAR = False

    letter_kind: one_of(
        "appointment",
        "experience",
        "relieving",
        "service_certificate",
        "resignation",
        "promotion",
        "increment",
        "confirmation",
        "other",
    ) = None
    employer_name: Text = None
    employee_name: Text = None
    employee_id: Text = None
    designation: Text = None
    department: Text = None
    letter_date: Day = None
    employment_from: Day = Field(None, description="Date of joining")
    employment_to: Day = Field(None, description="Last working day or relieving date")
    reason: Text = Field(None, description="Reason for leaving, promotion, or change, if printed")
    revised_annual_ctc: Money = Field(None, description="Promotion or increment letters only")
    effective_date: Day = None
    signatory: Text = Field(None, description="Name and title of the signing officer")


class Resume(ExtractedDetails):
    DATE_FIELDS = ("resume_date",)
    TRACKS_FINANCIAL_YEAR = False

    class Role(Item):
        employer: Text = None
        title: Text = None
        location: Text = None
        start: Month = Field(None, description="Start month, as printed")
        end: Text = Field(None, description="End month as printed, or Present")

    class Education(Item):
        institution: Text = None
        degree: Text = None
        field_of_study: Text = None
        graduation_year: Number = None
        grade: Text = Field(None, description="CGPA or percentage as printed")

    full_name: Text = None
    email: Text = None
    phone: Text = None
    location: Text = None
    headline: Text = Field(None, description="Title or one-line summary at the top")
    total_experience_years: Number = None
    current_employer: Text = None
    current_title: Text = None
    resume_date: PartialDay = Field(None, description="Date, month, or year the resume shows")
    skills: list[str] = Field(default_factory=list, max_length=60)
    experience: list[Role] = Field(default_factory=list, max_length=20)
    education: list[Education] = Field(default_factory=list, max_length=10)
    certifications: list[str] = Field(default_factory=list, max_length=20)
    links: list[str] = Field(default_factory=list, max_length=10, description="LinkedIn, GitHub, portfolio")

    def reference_date(self) -> date | None:
        """Only a full resume date is a document date; a month or a year is not."""
        return parse_date(self.resume_date) if self.resume_date and len(self.resume_date) == 10 else None


class EducationalCertificate(ExtractedDetails):
    ISSUER_FIELD = "institution"
    DATE_FIELDS = ("issue_date",)
    TRACKS_FINANCIAL_YEAR = False

    certificate_kind: one_of(
        "degree",
        "provisional_degree",
        "marksheet",
        "transcript",
        "passing_certificate",
        "school_certificate",
        "leaving_certificate",
        "admit_card",
        "score_card",
        "other",
    ) = Field(
        None,
        description=(
            "degree: the degree certificate itself; marksheet: statement of marks for one "
            "semester or exam; transcript: all semesters; passing_certificate; "
            "school_certificate: SSC or HSC board certificate; leaving_certificate; "
            "admit_card: hall ticket; score_card: entrance exam result"
        ),
    )
    holder_name: Text = None
    institution: Text = Field(None, description="College, school, or exam body")
    board_or_university: Text = None
    program: Text = Field(None, description="Degree, class, or exam, e.g. M.Tech, B.E., SSC, HSC, GATE")
    specialization: Text = None
    term: Text = Field(None, description="Semester or year, e.g. Sem VIII")
    roll_or_seat_number: Text = None
    registration_number: Text = None
    exam_month_year: Text = None
    result: Text = Field(None, description="Pass, class, division, or rank as printed")
    cgpa: Number = None
    cgpa_scale: Number = Field(None, description="Maximum CGPA, usually 10")
    percentage: Number = None
    score: Text = Field(None, description="Score or rank on an entrance exam score card")
    issue_date: Day = None

    def rules(self) -> list[str]:
        flags = []
        if self.certificate_kind == "degree" and self.term:
            flags.append(f"A degree certificate has no semester ({self.term}); this may be a marksheet.")
        if self.percentage is not None and not 0 <= self.percentage <= 100:
            flags.append(f"Percentage {self.percentage} is outside 0-100.")
        if self.cgpa is not None and self.cgpa > (self.cgpa_scale or 10):
            flags.append(f"CGPA {self.cgpa} is above the {self.cgpa_scale or 10} scale.")
        return flags


class Recognition(ExtractedDetails):
    ISSUER_FIELD = "organization"
    DATE_FIELDS = ("date",)
    TRACKS_FINANCIAL_YEAR = False

    recognition_kind: one_of(
        "award", "recommendation", "appreciation", "course_certificate", "membership", "other"
    ) = None
    title: Text = Field(None, description="Award or certificate name")
    recipient: Text = None
    organization: Text = Field(None, description="Company or institution that issued it")
    author: Text = Field(None, description="Person who wrote a recommendation, with their role")
    date: Day = None
    period: Text = Field(None, description="Quarter or year it covers, e.g. Q2 2022")
    summary: Text = Field(None, description="What it recognizes, in one sentence")


class RentalAgreement(ExtractedDetails):
    ISSUER_FIELD = "landlord_name"
    DATE_FIELDS = ("agreement_date", "agreement_from")
    AMOUNT_FIELD = "monthly_rent"

    landlord_name: Text = None
    landlord_pan: Identifier = None
    tenant_names: Text = None
    property_address: Text = None
    agreement_date: Day = None
    agreement_from: Day = None
    agreement_to: Day = None
    lock_in_months: Number = None
    monthly_rent: Money = None
    maintenance_charges: Money = None
    security_deposit: Money = None
    annual_escalation_percent: Number = None
    notice_period_days: Number = None
    registered: one_of("yes", "no") = Field(None, description="Registered or notarized with stamp duty")
    stamp_duty_paid: Money = None

    LANDLORD_PAN_ANNUAL_RENT: ClassVar[float] = 100_000

    def rules(self) -> list[str]:
        if self.monthly_rent and self.monthly_rent * 12 > self.LANDLORD_PAN_ANNUAL_RENT and not self.landlord_pan:
            return ["Annual rent exceeds 1,00,000, so an HRA claim needs the landlord's PAN, which was not found."]
        return []


class InsurancePolicy(ExtractedDetails):
    ISSUER_FIELD = "insurer"
    DATE_FIELDS = ("issue_date", "policy_from")
    AMOUNT_FIELD = "total_premium"

    policy_kind: one_of("health", "term_life", "life", "motor", "home", "travel", "other") = Field(
        None, description="motor covers cars and two-wheelers; term_life and life are life cover"
    )
    insurer: Text = None
    policy_number: Text = None
    policyholder: Text = None
    insured_members: Text = Field(None, description="People or vehicle covered")
    nominee: Text = None
    plan_name: Text = None
    issue_date: Day = None
    policy_from: Day = None
    policy_to: Day = None
    sum_insured: Money = Field(None, description="Sum insured or sum assured")
    insured_declared_value: Money = Field(None, description="IDV, motor policies only")
    vehicle_registration_number: Identifier = Field(None, description="Motor policies only")
    vehicle_make_model: Text = Field(None, description="Motor policies only")
    base_premium: Money = Field(None, description="Net premium before GST (all covers combined)")
    gst: Money = None
    total_premium: Money = Field(None, description="Premium including GST")
    premium_frequency: one_of("single", "monthly", "quarterly", "half_yearly", "yearly") = None
    tax_section: Text = Field(None, description="80D or 80C if the policy mentions one")

    @model_validator(mode="after")
    def vehicle_policies_are_motor(self) -> "InsurancePolicy":
        """A policy that names an insured vehicle is a motor policy, whatever kind was read."""
        if self.vehicle_registration_number and self.policy_kind != "motor":
            self.policy_kind = "motor"
        return self

    def rules(self) -> list[str]:
        flags = []
        if None not in (self.base_premium, self.gst, self.total_premium):
            if not close(self.base_premium + self.gst, self.total_premium):
                flags.append(
                    f"Premium plus GST ({money(self.base_premium + self.gst)}) does not equal "
                    f"the total premium ({money(self.total_premium)})."
                )
        if self.policy_to and self.policy_to < date.today():
            flags.append(f"This policy ended on {self.policy_to}.")
        return flags


class VehicleRegistration(ExtractedDetails):
    ISSUER_FIELD = "registering_authority"
    DATE_FIELDS = ("registration_date",)
    TRACKS_FINANCIAL_YEAR = False

    registration_number: Identifier = None
    owner_name: Text = None
    vehicle_class: Text = Field(None, description="e.g. motor cycle, LMV")
    maker: Text = None
    model: Text = None
    fuel_type: Text = None
    colour: Text = None
    chassis_number: Identifier = None
    engine_or_motor_number: Identifier = None
    registration_date: Day = None
    valid_until: Day = Field(None, description="Registration or fitness validity")
    registering_authority: Text = Field(None, description="RTO")
    financier: Text = Field(None, description="Hypothecation or lender, if printed")

    def rules(self) -> list[str]:
        if self.valid_until and self.valid_until < date.today():
            return [f"This registration expired on {self.valid_until}."]
        return []


class BankAccountProof(ExtractedDetails):
    ISSUER_FIELD = "bank_name"
    DATE_FIELDS = ("issue_date",)
    TRACKS_FINANCIAL_YEAR = False

    proof_kind: one_of("cancelled_cheque", "cheque_book", "passbook", "bank_letter", "other") = Field(
        None, description="cancelled_cheque: a cheque leaf marked CANCELLED"
    )
    bank_name: Text = None
    account_holder: Text = None
    account_number_last4: LastDigits = full_number("account_number", "Account number")
    account_type: Text = None
    ifsc: Identifier = None
    micr: Identifier = None
    branch: Text = None
    issue_date: Day = None


class Nominee(Item):
    name: Text = None
    relationship: Text = None
    share_percent: Number = None


class ProvidentFundDocument(ExtractedDetails):
    """Nominations and UAN cards carry no balance, so only passbooks need one."""

    ISSUER_FIELD = "establishment_name"
    DATE_FIELDS = ("document_date", "date_of_joining")
    AMOUNT_FIELD = "total_balance"
    AMOUNT_REQUIRED = False
    TRACKS_FINANCIAL_YEAR = False

    document_kind: one_of(
        "uan_card", "form_11", "form_2_nomination", "eps_form", "gratuity_form_f", "passbook", "other"
    ) = Field(None, description="UAN card, Form 11 declaration, Form 2 or gratuity Form F nomination, passbook")
    member_name: Text = None
    uan: Identifier = None
    pf_account_number: Identifier = None
    establishment_name: Text = Field(None, description="Employer or establishment")
    date_of_joining: Day = None
    document_date: Day = None
    previous_pf_account: Identifier = None
    financial_year: YearRange = Field(None, description=PASSBOOKS_ONLY)
    nominees: list[Nominee] = Field(default_factory=list, max_length=10)
    employee_share_balance: Money = Field(None, description=PASSBOOKS_ONLY)
    employer_share_balance: Money = Field(None, description=PASSBOOKS_ONLY)
    pension_balance: Money = Field(None, description=PASSBOOKS_ONLY)
    total_balance: Money = Field(None, description=PASSBOOKS_ONLY)

    def rules(self) -> list[str]:
        shares = [nominee.share_percent for nominee in self.nominees if nominee.share_percent is not None]
        if shares and not close(sum(shares), 100):
            return [f"Nominee shares add up to {sum(shares):g}%, not 100%."]
        return []

    def review_flags(self) -> list[str]:
        flags = super().review_flags()
        if self.document_kind == "passbook" and self.total_balance is None:
            flags.append("Total balance was not found.")
        return flags


class LegalDocument(ExtractedDetails):
    ISSUER_FIELD = "sender"
    DATE_FIELDS = ("document_date",)
    AMOUNT_FIELD = "amount_claimed"
    AMOUNT_REQUIRED = False
    TRACKS_FINANCIAL_YEAR = False

    legal_kind: one_of(
        "legal_notice", "nda", "agreement", "affidavit", "power_of_attorney", "court_order", "complaint", "other"
    ) = None
    title: Text = None
    sender: Text = Field(None, description="Sender, issuing party, or first party")
    recipient: Text = Field(None, description="Addressee or second party")
    advocate: Text = Field(None, description="Advocate or law firm, if any")
    document_date: Day = None
    reference_number: Text = None
    subject: Text = None
    demands: Text = Field(None, description="What the document requires, in one sentence")
    response_deadline: Day = None
    amount_claimed: Money = None
    effective_from: Day = None
    effective_to: Day = None


class MedicalRecord(ExtractedDetails):
    ISSUER_FIELD = "provider"
    DATE_FIELDS = ("record_date",)
    AMOUNT_FIELD = "amount_paid"
    AMOUNT_REQUIRED = False
    TRACKS_FINANCIAL_YEAR = False

    record_kind: one_of(
        "medical_report", "fitness_certificate", "prescription", "lab_report", "discharge_summary", "other"
    ) = None
    patient_name: Text = None
    provider: Text = Field(None, description="Hospital, clinic, or lab")
    doctor: Text = None
    record_date: Day = None
    purpose: Text = Field(None, description="e.g. pre-employment check, consultation")
    findings: Text = Field(None, description="Diagnosis or conclusion in one sentence")
    fit_for_work: one_of("yes", "no") = None
    amount_paid: Money = Field(None, description="Bills only; preventive check-ups count for 80D")


BLOOD_PRESSURE = re.compile(r"(\d{2,3})\s*/\s*(\d{2,3})")
# A prescription's doses through the day: "0-0-0-1" (morning, noon, evening, night), "1-0-1".
DOSE_SCHEDULE = re.compile(r"\b(?:\d(?:\.\d)?|½)(?:\s*-\s*(?:\d(?:\.\d)?|½)){1,3}\b")


class Medication(Item):
    """One medicine a doctor ordered, as the prescription prints it."""

    name: Text = Field(None, description="Medicine as printed, e.g. AMLODIPINE-TABLET-5MG")
    generic_name: Text = Field(None, description="The drug itself, e.g. Amlodipine")
    strength: Text = Field(None, description="e.g. 5 mg")
    form: Text = Field(None, description="Tablet, capsule, syrup, injection, ...")
    dose_schedule: Text = Field(None, description="Doses through the day as printed, e.g. 0-0-0-1 or 1-0-1")
    frequency: Text = Field(None, description="e.g. Once daily, Twice daily, SOS")
    timing: Text = Field(None, description="When to take it, e.g. at bed time, after food")
    route: Text = Field(None, description="e.g. orally")
    duration: Text = Field(None, description="e.g. 5 days, 3 months, till review")
    start_date: Day = None
    instructions: Text = Field(None, description="Anything else printed for this medicine")

    @model_validator(mode="after")
    def bare_schedule(self) -> "Medication":
        """Keep only the doses ("0-0-0-1") when the model copied the whole instruction line."""
        if self.dose_schedule and (match := DOSE_SCHEDULE.search(self.dose_schedule)):
            self.dose_schedule = re.sub(r"\s+", "", match[0])
        return self


class ConsultationSummary(ExtractedDetails):
    """A doctor's consultation: an outpatient or follow-up visit summary, or a prescription.

    Keeps the doctor and visit, what was found (complaints, diagnoses, vitals), what was
    ordered (medicines, tests), and when to come back. The patient's phone number and
    home address are deliberately not extracted.
    """

    ISSUER_FIELD = "hospital"
    DATE_FIELDS = ("consultation_date",)
    AMOUNT_FIELD = "amount_paid"
    AMOUNT_REQUIRED = False
    TRACKS_FINANCIAL_YEAR = False

    hospital: Text = Field(None, description="Hospital or clinic")
    doctor: Text = Field(None, description="Consultant's name as printed, e.g. Dr. Asha Rao")
    specialty: Text = Field(None, description="Department or specialty, e.g. Cardiology, Dermatology")
    consultation_date: Day = None
    consultation_type: Text = Field(None, description="As printed, e.g. OP, New; Revisit; Teleconsultation")
    patient_name: Text = None
    patient_id: Text = Field(None, description="MRN, UHID, or patient ID")
    patient_age: Text = Field(None, description="Age as printed, e.g. 45 Years")
    patient_gender: one_of("male", "female", "other") = None
    complaints: list[str] = Field(default_factory=list, max_length=20, description="Chief complaints and presenting problems")
    diagnoses: list[str] = Field(default_factory=list, max_length=20, description="Diagnoses or conditions, e.g. hypertension")
    history: Text = Field(None, description="Past, family, or social history in one sentence, e.g. Father has diabetes")
    heart_rate_bpm: Number = None
    blood_pressure: Text = Field(None, description="As printed, e.g. 120/80 mmHg")
    systolic_bp: Number = Field(None, description="The upper number of the blood pressure")
    diastolic_bp: Number = Field(None, description="The lower number of the blood pressure")
    temperature_f: Number = Field(None, description="Body temperature in degrees Fahrenheit")
    respiratory_rate: Number = Field(None, description="Breaths per minute")
    spo2_percent: Number = None
    height_cm: Number = None
    weight_kg: Number = None
    bmi: Number = None
    medications: list[Medication] = Field(default_factory=list, max_length=30)
    tests_ordered: list[str] = Field(
        default_factory=list, max_length=30, description="Investigations ordered at this visit; empty when it says none were"
    )
    follow_up_tests: list[str] = Field(
        default_factory=list,
        max_length=30,
        description="Tests to bring to the next visit, as listed under Follow-up Investigation, e.g. "
        "KIDNEY FUNCTION TEST (UREA, CREATININE)",
    )
    advice: Text = Field(None, description="Diet, lifestyle, or other advice in one sentence")
    follow_up_after: Text = Field(None, description="When to come back as printed, e.g. after 1 Month")
    follow_up_date: Day = Field(None, description="Only a follow-up date printed as a date; not the consultation date")
    amount_paid: Money = Field(None, description="Consultation fee, only if printed")

    @model_validator(mode="after")
    def read_blood_pressure(self) -> "ConsultationSummary":
        """Fill the two blood pressure numbers from the printed reading when they are missing."""
        if self.blood_pressure and (match := BLOOD_PRESSURE.search(self.blood_pressure)):
            self.systolic_bp = self.systolic_bp or float(match[1])
            self.diastolic_bp = self.diastolic_bp or float(match[2])
        if self.follow_up_date and self.follow_up_date == self.consultation_date:
            self.follow_up_date = None  # the visit's own date, copied into the follow-up
        return self

    def rules(self) -> list[str]:
        flags = []
        if None not in (self.systolic_bp, self.diastolic_bp) and self.systolic_bp <= self.diastolic_bp:
            flags.append(f"Blood pressure {self.systolic_bp:g}/{self.diastolic_bp:g} has the lower number first.")
        if None not in (self.height_cm, self.weight_kg, self.bmi) and self.height_cm > 0:
            expected = self.weight_kg / (self.height_cm / 100) ** 2
            if abs(expected - self.bmi) > 0.5:
                flags.append(f"BMI {self.bmi:g} does not match weight and height (about {expected:.1f}).")
        if self.consultation_date and self.follow_up_date and self.follow_up_date < self.consultation_date:
            flags.append(f"The follow-up date ({self.follow_up_date}) is before the consultation ({self.consultation_date}).")
        if self.spo2_percent is not None and not 50 <= self.spo2_percent <= 100:
            flags.append(f"SpO2 {self.spo2_percent:g}% is not a plausible reading.")
        return flags


def test_key(name: str | None) -> str:
    """A test name without case, spacing, punctuation, or a plural "s": "Red Blood Cells" is "red blood cell"."""
    return re.sub(r"[^0-9a-z]+", "", (name or "").casefold()).removesuffix("s")


# A lab result printed as a number, possibly with its unit after it ("14 g/dL", "4.00").
PRINTED_NUMBER = re.compile(r"\s*([-+]?(?:\d{1,3}(?:,\d{2,3})+|\d+)(?:\.\d+)?)")
# What may follow it: nothing, a unit or word (not a comparison), or a power of ten ("4.5 10^6/uL").
AFTER_NUMBER = re.compile(r"(?:\s*[^\d\s<>=≤≥:]|\s+\d+\^).*")


def printed_number(text: str) -> float | None:
    """The number a lab result prints, with any unit after it; None for a range, a comparison, or words."""
    number = PRINTED_NUMBER.match(text)
    if not number:
        return None
    rest = text[number.end():].rstrip("\n")
    if rest and not AFTER_NUMBER.fullmatch(rest):
        return None
    return float(number[1].replace(",", ""))
# A date in a result column: the summary's "18 Apr 26" beside a section name.
PRINTED_DATE = re.compile(r"^\s*\d{1,2}[\s/.-]+[A-Za-z]{3,9}[\s/.-]+\d{2,4}\s*$")
# Reference intervals printed plainly, without categories such as "Desirable:".
UPPER_LIMIT = re.compile(r"^\s*(?:<=|≤|=<|<|up\s*to|below)\s*(\d+(?:\.\d+)?)\s*[^\d:]*$", re.IGNORECASE)
LOWER_LIMIT = re.compile(r"^\s*(?:>=|≥|=>|>|above)\s*(\d+(?:\.\d+)?)\s*[^\d:]*$", re.IGNORECASE)
TRAILING_LIMIT = re.compile(r"^\s*(\d+(?:\.\d+)?)\s*(or\s+below|or\s+less|or\s+above|or\s+more)\s*$", re.IGNORECASE)
INTERVAL = re.compile(r"^\s*(\d+(?:\.\d+)?)\s*(?:-|–|—|to)\s*(\d+(?:\.\d+)?)\s*[^\d:]*$", re.IGNORECASE)
# A reference printed as risk categories ("Desirable: < 200 Borderline: 200-239 High: >= 240").
RISK_CATEGORIES = re.compile(r"desirable|borderline|optimal|\brisk\b|\bhigh\s*:|very\s+high", re.IGNORECASE)
# The healthy category among them, and its interval: "Low (desirable): < 200", "Low risk>=40", "Normal: <150".
HEALTHY_CATEGORY = re.compile(
    r"(?<!above )(?<!above)\b(?:desirable|normal|optimal|low\s*risk)\b\)?\s*:?\s*"
    r"(?P<interval>(?:<=|>=|=<|=>|>/=|</=|<|>|≤|≥)?\s*\d+(?:\.\d+)?(?:\s*(?:-|–|—|to)\s*\d+(?:\.\d+)?)?)",
    re.IGNORECASE,
)
# A package name that is only an order or visit number: "PO10000143292-196".
ORDER_PREFIX = re.compile(r"(?:po|order|visit|ref)(?:\s*(?:no\.?|number|id))?(?:\s*[:#.-])?\s*", re.IGNORECASE)
ORDER_CODE = re.compile(r"[A-Z]{0,4}[\d/_#.-]{4}[A-Z\d/_#.-]*", re.IGNORECASE)


def is_order_number(text: str) -> bool:
    if ORDER_CODE.fullmatch(text):
        return True
    prefix = ORDER_PREFIX.match(text)
    return bool(prefix and ORDER_CODE.fullmatch(text[prefix.end():]))
# Acronyms that name one test however a lab spells it out: "SGOT (Aspartate Aminotransferase)".
ACRONYM = re.compile(r"\b[A-Z][A-Z0-9]{2,}\b")
# The panel a test belongs to: by the section it is printed under, else by its own name.
PANELS = (
    ("Urine Routine & Microscopy", r"urine|urinalysis", r"colou?r|appearance|specific gravity|\bph\b|ketone|urobilinogen|leucocyte esterase|nitrite|ascorbic|pus cell|epithelial|yeast|bacteria|\bcasts?\b|crystals?|amorphous"),
    ("Diabetes Profile", r"diabet|sugar|glucose|hba1c", r"hba1c|glycosylated|glycated|glucose|\beag\b"),
    ("Complete Blood Count", r"blood count|\bcbc\b|ha?emogram", r"ha?emoglobin\b|\brbc\b|\bhct\b|ha?ematocrit|\bmcvs?\b|\bmch\b|\bmchc\b|\brdw|leu[ck]ocyte count|neutrophil|lymphocyte|monocyte|eosinophil|basophil|platelet|\bmpv\b|\bpdw\b"),
    ("Inflammatory markers", r"inflamma", r"sedimentation|\besr\b|c-reactive|\bcrp\b"),
    ("Lipid Profile", r"lipid", r"cholesterol|triglyceride|\bhdl\b|\bldl\b|\bvldl\b|apolipoprotein|lp\(a\)"),
    ("Liver Function", r"liver|hepatic|\blft\b", r"bilirubin|protein|albumin|globulin|a/g ratio|sgot|sgpt|\bast\b|\balt\b|transaminase|aminotransferase|alkaline phosphatase|\bggt\b|glutamyl"),
    ("Kidney Function", r"kidney|renal|\bkft\b|\brft\b", r"\burea\b|\bbun\b|creatinine|uric acid|sodium|potassium|chloride|\begfr\b"),
    ("Iron Studies", r"\biron\b", r"\biron\b|\btibc\b|\buibc\b|transferrin|ferritin"),
    ("Thyroid Profile", r"thyroid", r"thyroid|\btsh\b|\bt3\b|\bt4\b"),
    ("Vitamins & Minerals", r"vitamin|mineral|bone", r"vitamin|\bb12\b|folate|folic|calcium|magnesium|phosphorus"),
    ("Hormones", r"hormone|reproductive|fertility", r"follicle|\bfsh\b|luteini|\blh\b|prolactin|testosterone|estradiol|oestradiol|\bshbg\b|progesterone|cortisol"),
)


# Tests a urine dipstick reports in words.
DIPSTICK = re.compile(r"glucose|protein|bilirubin|blood|ketone|urobilinogen|nitrite|leu[ck]ocyte", re.IGNORECASE)
# A result that only bounds the value: "< 24", "> 1000".
BOUNDED = re.compile(r"^\s*(<=|>=|<|>|≤|≥)")
LAB_FLAGS = {"h": "high", "hi": "high", "l": "low", "lo": "low", "a": "abnormal", "*": "abnormal", "n": "normal"}


def parse_flag(value: Any) -> str | None:
    """Read a lab's printed flag: H, L, High, Low, Abnormal, or Normal."""
    text = re.sub(r"[\s.()]+", "", str(value or "")).casefold()
    return LAB_FLAGS.get(text) or pick_choice(("low", "high", "normal", "abnormal"), text or None)


def printed_panel(panel: str | None, test_name: str | None, package: str | None) -> str:
    """The section a result is printed under, unless the model named the test or the whole package as it."""
    printed = (panel or "").strip()
    if printed and (test_key(printed) == test_key(test_name) or (package and test_key(printed) in test_key(package))):
        return ""
    return printed


def lab_panel(
    panel: str | None, test_name: str | None, package: str | None = None, unit: str | None = None, text_result: bool = False
) -> str | None:
    """One name per panel across labs and reports, so results group and trend the same way.

    A count per microscope field (/hpf), or a dipstick's text result for glucose or
    protein, is urine; otherwise the test's own name decides, then the section it is
    printed under (a "hormone panel" may hold a thyroid test).
    """
    printed = printed_panel(panel, test_name, package)
    if re.search(r"/\s*[hl]pf\b", unit or "", re.IGNORECASE) or (text_result and DIPSTICK.search(test_name or "")):
        return PANELS[0][0]
    by_test = next((canonical for canonical, _, by_name in PANELS if re.search(by_name, test_name or "", re.IGNORECASE)), None)
    if by_test:
        return by_test
    if not printed:
        return None
    by_section = (canonical for canonical, by_panel, _ in PANELS if re.search(by_panel, printed, re.IGNORECASE))
    return next(by_section, printed)


def printed_limits(text: str | None) -> tuple[float | None, float | None] | None:
    """The limits of a plainly printed interval ("13.0 - 17.0", "<= 199.9", "99 or below"); None otherwise."""
    if not text:
        return None
    if match := INTERVAL.match(text):
        return float(match[1]), float(match[2])
    if match := UPPER_LIMIT.match(text):
        return None, float(match[1])
    if match := LOWER_LIMIT.match(text):
        return float(match[1]), None
    if match := TRAILING_LIMIT.match(text):
        return (None, float(match[1])) if match[2].lower().endswith(("below", "less")) else (float(match[1]), None)
    return None


def category_limits(text: str | None) -> tuple[float | None, float | None] | None:
    """The limits of the healthy category in a reference printed as risk categories.

    "Desirable: <100 Above desirable: 100 - 129 ..." is (None, 100); "High risk <40
    Low risk>=40" is (40, None). (None, None) when the categories name no healthy
    one, and None when the reference is not printed as risk categories at all.
    """
    if not text or not RISK_CATEGORIES.search(text):
        return None
    if match := HEALTHY_CATEGORY.search(text):
        interval = match["interval"].replace(">/=", ">=").replace("</=", "<=").replace("=>", ">=")
        if limits := printed_limits(interval):
            return limits
    return None, None


def parse_package_name(value: Any) -> str | None:
    """A test package's name; an order or visit number in its place is dropped."""
    text = clean_text(value)
    return None if text and is_order_number(text) else text


class LabResult(Item):
    """One test on a lab report; the report's doctor summary and its detailed pages repeat many."""

    panel: Text = Field(
        None,
        description="Section heading row the test is printed under, e.g. Lipid Profile, Kidney Function Test; "
        "not the package name",
    )
    test_name: Text = Field(None, description="Test or parameter name as printed, e.g. Cholesterol - LDL")
    value: Number = Field(
        None, description="Numeric result as printed, e.g. 142 or 4.00; null when not a number or printed with < or >"
    )
    value_text: Text = Field(
        None, description="The result when it is not a plain number, e.g. Negative, Yellow, Clear, or < 24 with its sign"
    )
    unit: Text = Field(None, description="Unit as printed, e.g. mg/dL, %, 10^3/µL, Ratio")
    reference_range: Text = Field(
        None, description="Bio. Ref. Interval as printed, e.g. 13.0 - 17.0, <= 199.9, Negative, Desirable: < 200"
    )
    reference_low: Number = Field(None, description="Lower limit of the reference interval, only if printed")
    reference_high: Number = Field(None, description="Upper limit of the reference interval, only if printed")
    flag: Annotated[Literal["low", "high", "normal", "abnormal"] | None, BeforeValidator(parse_flag)] = Field(
        None, description="Only a flag the report prints beside the result (L, H, Low, High, Abnormal); else null"
    )
    method: Text = Field(None, description="Test method, e.g. Enzymatic, CMIA, Calculated")
    previous_value: Number = Field(None, description="An earlier result printed beside this one, e.g. a trends column")
    previous_date: Day = Field(None, description="Date of that earlier result")

    def out_of_range(self) -> bool | None:
        """Whether the value lies outside its printed numeric interval; None when either is missing."""
        if self.value is None or (self.reference_low is None and self.reference_high is None):
            return None
        return (self.reference_low is not None and self.value < self.reference_low) or (
            self.reference_high is not None and self.value > self.reference_high
        )


def read_value(result: "LabResult") -> None:
    """A number printed in the result text wins over the model's, which may be rescaled."""
    if result.value_text and (number := printed_number(result.value_text)) is not None:
        result.value, result.value_text = number, None
    elif result.value_text and BOUNDED.match(result.value_text):
        result.value = None  # "< 24" is not 24.
    elif result.value is not None:
        result.value_text = None  # Beside a number, the text is only its unit or a label.


def fill_in(twin: "LabResult", result: "LabResult") -> None:
    """Fill the row kept for a test with what its copy elsewhere in the report adds."""
    ranged = twin.reference_range is not None or twin.reference_low is not None or twin.reference_high is not None
    for name in LabResult.model_fields:
        if ranged and name in ("reference_low", "reference_high"):
            continue  # The interval stays the one printed with the row kept.
        if getattr(twin, name) is None and getattr(result, name) is not None:
            setattr(twin, name, getattr(result, name))


class HealthReport(ExtractedDetails):
    """A diagnostic lab's test report, such as a full-body check-up with its blood and urine panels.

    Luna Vita reads these to show each result against its reference range and its
    trend across reports. The same test is often printed twice, in a doctor summary
    and on its detailed page; the duplicates are merged into one row.
    """

    ROWS_FIELD = "results"
    TOTALS_ARE_ROWS = True
    RESULT_TABLE = re.compile(r"\b(test|investigation|parameter)s?\b.*\b(result|value|observed)", re.IGNORECASE)
    ISSUER_FIELD = "lab_name"
    DATE_FIELDS = ("collection_date", "report_date")
    TRACKS_FINANCIAL_YEAR = False
    # Results trend by the day the sample was taken, so a report must have one.
    PRINTED_DATES = {
        "collection_date": re.compile(
            rf"\b(?:sample\s+)?(?:collection\s+(?:date{AND_TIME}|on|time)|collected\s+(?:on|date|at)"
            r"|date\s+of\s+(?:sample\s+)?collection|sample\s+date)\b",
            re.IGNORECASE,
        ),
        "report_date": re.compile(rf"\b(?:report(?:ed)?\s+(?:on|date{AND_TIME})|date\s+of\s+report)\b", re.IGNORECASE),
    }
    MISSING_COLLECTION_FLAG: ClassVar[str] = (
        "The sample collection date was not found; set collection_date so the results join their trends."
    )

    lab_name: Text = Field(None, description="Diagnostic lab or provider, e.g. Thyrocare, Dr Lal PathLabs")
    patient_name: Text = None
    patient_age: Text = Field(None, description="Age as printed, e.g. 31 Yrs or 31Y 3M 17D")
    patient_gender: one_of("male", "female", "other") = None
    patient_id: Text = Field(None, description="Patient, lab visit, or sample ID")
    referred_by: Text = Field(None, description="Referring doctor, if printed")
    package_name: Annotated[str | None, BeforeValidator(parse_package_name)] = Field(
        None,
        description="Test package or panels ordered, e.g. Comprehensive Full Body Checkup; not a PO, order, "
        "or visit number",
    )
    sample_types: Text = Field(None, description="Samples taken, e.g. Whole blood EDTA, Serum, Urine")
    collection_date: Day = Field(
        None,
        description="Required: the sample collection date, printed beside Collection Date, Collected On, or "
        "Sample Collected, e.g. 12/Sep/2025 08:02AM; copy it as printed",
    )
    report_date: Day = Field(None, description="Date the report was issued")
    report_status: one_of("final", "partial", "provisional") = None
    results: list[LabResult] = Field(
        default_factory=list,
        max_length=250,
        description="Every test with its result, one entry per test; not section headings, and not "
        "interpretation or guideline tables (risk groups, diagnosis criteria)",
    )
    pending_tests: list[str] = Field(
        default_factory=list,
        max_length=30,
        description="Only tests the report marks as pending or to follow, without a result; else empty",
    )

    def tidy(self, result: "LabResult") -> bool:
        """Make one result read as printed; False for a row that is not a result (a heading, a date)."""
        if not result.test_name:
            return False
        dated = bool(result.value_text) and bool(PRINTED_DATE.match(result.value_text) or parse_date(result.value_text))
        if dated or (result.value is None and not result.value_text):
            return False  # A section heading, or the date column of a summary.
        if result.unit:
            result.unit = result.unit.replace("Âµ", "µ").replace("Â", "")
        read_value(result)
        if result.value is None and not result.reference_range and not result.unit:
            return False  # A section row with a note, such as "Urine Routine: Automated".
        if limits := printed_limits(result.reference_range) or category_limits(result.reference_range):
            # Risk categories give the healthy one's limits, never the model's pick of boundaries.
            result.reference_low, result.reference_high = limits
        elif None not in (result.reference_low, result.reference_high) and result.reference_low > result.reference_high:
            result.reference_low = result.reference_high = None  # Read from a table of categories.
        result.panel = lab_panel(result.panel, result.test_name, self.package_name, result.unit, result.value is None)
        return True

    @model_validator(mode="after")
    def clean_results(self) -> "HealthReport":
        """Make each result read as printed, then keep one row per test.

        A number printed in the result text wins over the model's (which may be
        rescaled); a plain printed interval sets the limits; a flag the printed
        interval contradicts is the model's, not the lab's, and is cleared; section
        and date rows are dropped; and the doctor summary's copy of a test merges
        into its detailed row, matched by name or by an acronym both spell (SGOT).
        """
        cleaned = [result for result in self.results if self.tidy(result)]
        merged: list[LabResult] = []
        for result in cleaned:
            twin = next((kept for kept in merged if self.same_test(kept, result)), None)
            if twin is None:
                merged.append(result)
            else:
                fill_in(twin, result)
        for result in merged:
            outside = result.out_of_range()
            if outside is not None and result.flag in ("low", "high", "normal") and (result.flag == "normal") == outside:
                result.flag = None  # The printed interval contradicts it: the model's flag, not the lab's.
        self.results = merged
        # A test with a result is not pending, though the model may list every ordered test.
        reported = {test_key(result.test_name) for result in merged}
        self.pending_tests = [test for test in self.pending_tests if test_key(test) not in reported]
        return self

    @staticmethod
    def same_test(first: LabResult, second: LabResult) -> bool:
        if first.value != second.value or (first.value is None and test_key(first.value_text) != test_key(second.value_text)):
            return False
        first_key, second_key = test_key(first.test_name), test_key(second.test_name)
        if first_key == second_key:
            return True
        shorter, longer = sorted((first_key, second_key), key=len)
        if len(shorter) >= 8 and longer.startswith(shorter) and test_key(first.unit) == test_key(second.unit):
            return True  # One copy's name was cut short: "Thyroid Stimulating Hormone -".
        shared = set(ACRONYM.findall(first.test_name or "")) & set(ACRONYM.findall(second.test_name or ""))
        return bool(shared) and test_key(first.unit) == test_key(second.unit)

    def rules(self) -> list[str]:
        flags = []
        if not self.results:
            flags.append("No test results were found.")
        if not self.collection_date:
            flags.append(self.MISSING_COLLECTION_FLAG)
        if self.collection_date and self.report_date and self.report_date < self.collection_date:
            flags.append(f"The report date ({self.report_date}) is before the sample collection ({self.collection_date}).")
        return flags


@dataclass(frozen=True)
class DocumentType:
    """One recognizable kind of document and the schema its details follow."""

    key: str
    label: str
    tag: str | None
    description: str
    schema: type[ExtractedDetails]

    def describe(self) -> dict[str, Any]:
        """A JSON-ready description for clients deciding which fields to read."""
        return {
            "doc_type": self.key,
            "label": self.label,
            "description": self.description,
            "fields": self.schema.model_json_schema(mode="serialization"),
        }


DOCUMENT_TYPES: dict[str, DocumentType] = {
    document_type.key: document_type
    for document_type in (
        DocumentType(
            "payslip",
            "Payslip",
            "payslip",
            "Monthly salary slip or pay statement issued by an employer.",
            Payslip,
        ),
        DocumentType(
            "form_16",
            "Form 16",
            "form 16",
            "Form 16 TDS certificate for salary (Part A and/or Part B) issued by an employer.",
            Form16,
        ),
        DocumentType(
            "tax_statement",
            "Tax statement",
            "tax statement",
            "Form 26AS, Annual Information Statement (AIS), Taxpayer Information Summary (TIS), "
            "or a yearly income-tax computation sheet.",
            TaxStatement,
        ),
        DocumentType(
            "itr_acknowledgement",
            "ITR acknowledgement",
            "itr",
            "Income tax return acknowledgement (ITR-V) or a filed return summary.",
            ITRAcknowledgement,
        ),
        DocumentType(
            "bank_statement",
            "Bank statement",
            "bank statement",
            "Savings or current account statement or passbook pages listing dated transactions "
            "and balances; a cheque or account confirmation without transactions is a "
            "bank_account_proof.",
            BankStatement,
        ),
        DocumentType(
            "credit_card_statement",
            "Credit card statement",
            "credit card statement",
            "Monthly credit card bill with amount due and card transactions.",
            CreditCardStatement,
        ),
        DocumentType(
            "invoice",
            "Invoice or bill",
            "invoice",
            "Purchase invoice, receipt, utility or telecom bill, or other bill of sale.",
            Invoice,
        ),
        DocumentType(
            "rent_receipt",
            "Rent receipt",
            "rent receipt",
            "Monthly rent receipt signed by a landlord (HRA proof); a lease is a rental_agreement.",
            RentReceipt,
        ),
        DocumentType(
            "investment_proof",
            "Investment or deduction proof",
            "tax proof",
            "Payment proof for a tax deduction: insurance premium receipt, ELSS, PPF, NPS, "
            "tuition fees, donation receipt, and similar; a policy schedule is an insurance_policy.",
            InvestmentProof,
        ),
        DocumentType(
            "loan_statement",
            "Loan statement",
            "loan",
            "Loan agreement, sanction letter, repayment schedule, account statement, or interest "
            "certificate (home, education, vehicle, personal).",
            LoanStatement,
        ),
        DocumentType(
            "capital_gains_statement",
            "Capital gains statement",
            "capital gains",
            "Capital gains or tax P&L statement from a broker, AMC, CAMS, or KFintech.",
            CapitalGainsStatement,
        ),
        DocumentType(
            "identity_document",
            "Identity document",
            "identity",
            "PAN card, Aadhaar, passport, driving licence, or voter ID; a vehicle RC is a "
            "vehicle_registration.",
            IdentityDocument,
        ),
        DocumentType(
            "offer_letter",
            "Offer letter",
            "offer letter",
            "Job offer from an employer with designation, joining date, and CTC breakdown.",
            OfferLetter,
        ),
        DocumentType(
            "employment_letter",
            "Employment letter",
            "employment",
            "Appointment, experience, relieving, service certificate, resignation, promotion, "
            "or increment letter about a job.",
            EmploymentLetter,
        ),
        DocumentType(
            "resume",
            "Resume",
            "resume",
            "Resume or CV listing a person's experience, education, and skills.",
            Resume,
        ),
        DocumentType(
            "educational_certificate",
            "Educational certificate",
            "education",
            "Degree, marksheet, transcript, school or board certificate, leaving certificate, "
            "exam admit card, or score card.",
            EducationalCertificate,
        ),
        DocumentType(
            "recognition",
            "Recognition",
            "recognition",
            "Award, appreciation, recommendation letter, or course or training certificate.",
            Recognition,
        ),
        DocumentType(
            "rental_agreement",
            "Rental agreement",
            "rental agreement",
            "Lease or leave-and-licence agreement between a landlord and tenants.",
            RentalAgreement,
        ),
        DocumentType(
            "insurance_policy",
            "Insurance policy",
            "insurance",
            "Insurance policy document or schedule: health, life, motor, home, or travel.",
            InsurancePolicy,
        ),
        DocumentType(
            "vehicle_registration",
            "Vehicle registration",
            "vehicle",
            "Vehicle registration certificate (RC) or other vehicle ownership record.",
            VehicleRegistration,
        ),
        DocumentType(
            "bank_account_proof",
            "Bank account proof",
            "bank account",
            "Cancelled cheque, cheque leaf or cheque book, passbook front page, or bank letter "
            "confirming an account's number and IFSC, with no transaction list.",
            BankAccountProof,
        ),
        DocumentType(
            "provident_fund_document",
            "Provident fund document",
            "provident fund",
            "EPFO UAN card, PF Form 11 or Form 2, EPS or gratuity nomination form, or PF passbook.",
            ProvidentFundDocument,
        ),
        DocumentType(
            "legal_document",
            "Legal document",
            "legal",
            "Legal notice, NDA, contract, affidavit, power of attorney, court order, or complaint.",
            LegalDocument,
        ),
        DocumentType(
            "health_report",
            "Health report",
            "health report",
            "Diagnostic lab test report listing test results with units and reference ranges: "
            "blood tests, full-body check-ups, lipid, thyroid, liver, kidney, vitamin, hormone, "
            "or urine panels.",
            HealthReport,
        ),
        DocumentType(
            "consultation_summary",
            "Consultation summary",
            "consultation",
            "A doctor's consultation: outpatient or follow-up visit summary, or a prescription, with "
            "the doctor, complaints or diagnoses, vitals, medicines ordered, tests, and follow-up.",
            ConsultationSummary,
        ),
        DocumentType(
            "medical_record",
            "Medical record",
            "medical",
            "Medical or fitness certificate, discharge summary, or hospital bill; a lab report of "
            "test results is a health_report, and a doctor's visit summary or prescription a "
            "consultation_summary.",
            MedicalRecord,
        ),
        DocumentType(
            "other",
            "Other document",
            None,
            "Anything else, such as onboarding or verification forms and cover letters.",
            OtherDocument,
        ),
    )
}

DocTypeName = Literal[tuple(DOCUMENT_TYPES)]  # type: ignore[valid-type]

# Bump when a schema changes so start_reanalysis re-extracts documents stored under an older one.
SCHEMA_VERSION = 4


def document_type(key: str) -> DocumentType:
    """Return the registered type for ``key`` or explain the valid choices."""
    try:
        return DOCUMENT_TYPES[key]
    except KeyError:
        raise ValueError(
            f"Unknown doc_type {key!r}; use one of: {', '.join(DOCUMENT_TYPES)}."
        ) from None
