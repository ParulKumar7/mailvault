"""Account-level rules that protect mail from attachment stripping."""

from email.utils import getaddresses, parseaddr
import re


FIELDS = ("senders", "domains", "subjects", "labels")
DEFAULT_SENSITIVE = re.compile(
    r"\b(?:bank statement|credit card statement|tax return|tax notice|pay slip|payslip|"
    r"payroll statement|payment receipt|invoice|legal notice|court order|subpoena|"
    r"settlement agreement|contract|signed agreement|power of attorney)\b",
    re.IGNORECASE,
)


class ProtectedMessage(ValueError):
    """The selected Gmail message matches an exclusion."""


def _clean(name, value):
    value = value.strip()
    if name == "labels":
        return value
    value = value.casefold()
    if name == "senders" and "<" in value:
        value = parseaddr(value)[1]
    elif name == "domains":
        value = value.rpartition("@")[2].lstrip("*.").rstrip(".")
    return value


def normalize_rules(data):
    if set(data) - set(FIELDS):
        raise ValueError("Unknown exclusion field.")
    rules = {}
    for name in FIELDS:
        values = data.get(name, [])
        if (not isinstance(values, list) or len(values) > 250
                or any(not isinstance(value, str) or len(value) > 320 for value in values)):
            raise ValueError("Each exclusion field must contain at most 250 short text entries.")
        rules[name] = sorted({entry for entry in (_clean(name, value) for value in values) if entry})
    return rules


def protection_reason(sender_headers, subject, filenames, label_ids, rules):
    """Why a message is protected (text), or None. Shared by Gmail-API and archived-MIME callers."""
    addresses = {address.casefold() for _, address in getaddresses(list(sender_headers), strict=False) if address}
    domains = {address.rpartition("@")[2] for address in addresses if "@" in address}
    subject = subject.casefold()
    if any(DEFAULT_SENSITIVE.search(text.replace("_", " ").replace("-", " "))
           for text in [subject, *filenames]):
        return "A legal or financial subject or attachment name matched a default protection rule."
    if (addresses.intersection(rules["senders"])
            or any(domain == rule or domain.endswith("." + rule)
                   for domain in domains for rule in rules["domains"])
            or any(phrase in subject for phrase in rules["subjects"])
            or set(label_ids).intersection(rules["labels"])):
        return "This message matches an account exclusion rule."
    return None


def protect(message, label_ids, rules):
    reason = protection_reason(
        [str(message.get("From", "")), str(message.get("Sender", ""))], str(message.get("Subject", "")),
        [part.get_filename() or "" for part in message.walk()], label_ids, rules)
    if reason:
        raise ProtectedMessage(reason)
