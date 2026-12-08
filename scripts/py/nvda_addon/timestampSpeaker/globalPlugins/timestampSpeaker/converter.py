# Timestamp recognition and rendering kept separate from NVDA integration so it
# can be tested without loading NVDA.

from datetime import datetime
import re


_WEEKDAYS = (
	"Monday",
	"Tuesday",
	"Wednesday",
	"Thursday",
	"Friday",
	"Saturday",
	"Sunday",
)

_MONTHS = (
	"",
	"January",
	"February",
	"March",
	"April",
	"May",
	"June",
	"July",
	"August",
	"September",
	"October",
	"November",
	"December",
)

_ZONE_PATTERN = r"(?P<zone>[Zz]|[+-]\d{2}:?\d{2})?"
_MERIDIEM_PATTERN = r"(?:\s*(?P<meridiem>[AaPp][Mm]))?"


# Four-digit compact year, such as 20260907195618 or 20260907-195618.
_COMPACT_FOUR_DIGIT_YEAR = re.compile(
	r"(?<!\d)"
	r"(?P<year>\d{4})(?P<month>\d{2})(?P<day>\d{2})"
	r"(?:[Tt _-])?"
	r"(?P<hour>\d{2})(?P<minute>\d{2})(?P<second>\d{2})"
	+ _ZONE_PATTERN
	+ r"(?!\d)"
)

# The explicitly requested yymmddHHMMSS form and its common separated form.
_COMPACT_TWO_DIGIT_YEAR = re.compile(
	r"(?<!\d)"
	r"(?P<year2>\d{2})(?P<month>\d{2})(?P<day>\d{2})"
	r"(?:[Tt _-])?"
	r"(?P<hour>\d{2})(?P<minute>\d{2})(?P<second>\d{2})"
	+ _ZONE_PATTERN
	+ r"(?!\d)"
)

# A separated date followed by compact time, such as 2026-09-07_195618.
_SEPARATED_DATE_COMPACT_TIME = re.compile(
	r"(?<!\d)"
	r"(?P<year>\d{4})(?P<dateSeparator>[-/._])"
	r"(?P<month>\d{1,2})(?P=dateSeparator)(?P<day>\d{1,2})"
	r"(?:[Tt _-]+)"
	r"(?P<hour>\d{2})(?P<minute>\d{2})(?P<second>\d{2})"
	+ _ZONE_PATTERN
	+ r"(?!\d)"
)

# Year-first numeric forms, including the requested yyyy-mm-dd_HH-MM-SS and
# common ISO/log variants such as yyyy/mm/dd HH:mm:ss.
_YEAR_FIRST_SEPARATED = re.compile(
	r"(?<!\d)"
	r"(?P<year>\d{4})(?P<dateSeparator>[-/._])"
	r"(?P<month>\d{1,2})(?P=dateSeparator)(?P<day>\d{1,2})"
	r"(?:[Tt _-]+)"
	r"(?P<hour>\d{1,2})(?P<timeSeparator>[:._-])"
	r"(?P<minute>\d{2})(?P=timeSeparator)(?P<second>\d{2})"
	r"(?:[.,]\d{1,9})?"
	+ _MERIDIEM_PATTERN
	+ _ZONE_PATTERN
	+ r"(?!\d)"
)

# Year-last forms are accepted only when their month/day order is unambiguous:
# 12/31/2026 is month-first and 31/12/2026 is day-first. 09/07/2026 is left
# untouched because silently guessing would announce the wrong date for many
# users.
_YEAR_LAST_UNAMBIGUOUS = re.compile(
	r"(?<!\d)"
	r"(?P<first>\d{1,2})(?P<dateSeparator>[-/.])"
	r"(?P<secondDate>\d{1,2})(?P=dateSeparator)(?P<year>\d{4})"
	r"(?:[Tt _-]+)"
	r"(?P<hour>\d{1,2})(?P<timeSeparator>[:._-])"
	r"(?P<minute>\d{2})(?P=timeSeparator)(?P<second>\d{2})"
	r"(?:[.,]\d{1,9})?"
	+ _MERIDIEM_PATTERN
	+ _ZONE_PATTERN
	+ r"(?!\d)"
)


# Date-only recognition follows complete timestamps so a timestamp with an
# invalid time is left intact instead of having only its date verbalised.
_COMPACT_DATE_ONLY = re.compile(
	r"(?<!\d)(?P<year>\d{4})(?P<month>\d{2})(?P<day>\d{2})(?!\d)"
)

_SEPARATED_DATE_ONLY = re.compile(
	r"(?<!\d)"
	r"(?P<year>\d{4})(?P<dateSeparator>[-/._])"
	r"(?P<month>\d{1,2})(?P=dateSeparator)(?P<day>\d{1,2})"
	r"(?!\d)"
)


def _expandTwoDigitYear(year):
	"""Use Python's conventional 1969/2068 pivot for two-digit years."""
	return 2000 + year if year <= 68 else 1900 + year


def _normaliseHour(hour, meridiem):
	if not meridiem:
		return hour
	if not 1 <= hour <= 12:
		raise ValueError("A 12-hour time must use an hour from 1 through 12")
	if meridiem.lower() == "am":
		return 0 if hour == 12 else hour
	return 12 if hour == 12 else hour + 12


def _formatZone(zone):
	if not zone:
		return ""
	if zone.lower() == "z":
		return " UTC"
	sign = "plus" if zone[0] == "+" else "minus"
	digits = zone[1:].replace(":", "")
	return f" UTC {sign} {digits[:2]}:{digits[2:]}"


def _formatTimestamp(year, month, day, hour, minute, second, zone=None):
	value = datetime(year, month, day, hour, minute, second)
	spokenHour = value.hour % 12 or 12
	meridiem = "AM" if value.hour < 12 else "PM"
	return (
		f"{_WEEKDAYS[value.weekday()]}, {spokenHour}:{value.minute:02d} {meridiem}, "
		f"{_MONTHS[value.month]} {value.day}, {value.year}"
		f"{_formatZone(zone)}"
	)


def _replaceDateOnly(match):
	try:
		value = datetime(
			int(match.group("year")),
			int(match.group("month")),
			int(match.group("day")),
		)
		return (
			f"{_WEEKDAYS[value.weekday()]}, "
			f"{_MONTHS[value.month]} {value.day}, {value.year}"
		)
	except ValueError:
		return match.group(0)


def _replaceStandard(match):
	try:
		yearText = match.groupdict().get("year")
		year = int(yearText) if yearText is not None else _expandTwoDigitYear(int(match.group("year2")))
		hour = _normaliseHour(
			int(match.group("hour")),
			match.groupdict().get("meridiem"),
		)
		return _formatTimestamp(
			year,
			int(match.group("month")),
			int(match.group("day")),
			hour,
			int(match.group("minute")),
			int(match.group("second")),
			match.groupdict().get("zone"),
		)
	except (TypeError, ValueError):
		return match.group(0)


def _replaceYearLast(match):
	first = int(match.group("first"))
	secondDate = int(match.group("secondDate"))
	if first > 12 and secondDate <= 12:
		day, month = first, secondDate
	elif secondDate > 12 and first <= 12:
		month, day = first, secondDate
	else:
		return match.group(0)
	try:
		hour = _normaliseHour(
			int(match.group("hour")),
			match.groupdict().get("meridiem"),
		)
		return _formatTimestamp(
			int(match.group("year")),
			month,
			day,
			hour,
			int(match.group("minute")),
			int(match.group("second")),
			match.groupdict().get("zone"),
		)
	except (TypeError, ValueError):
		return match.group(0)


def convertTimestamps(text):
	"""Verbalise valid dates and timestamps, preserving invalid full matches."""
	patterns = (
		(_COMPACT_FOUR_DIGIT_YEAR, _replaceStandard),
		(_COMPACT_TWO_DIGIT_YEAR, _replaceStandard),
		(_SEPARATED_DATE_COMPACT_TIME, _replaceStandard),
		(_YEAR_FIRST_SEPARATED, _replaceStandard),
		(_YEAR_LAST_UNAMBIGUOUS, _replaceYearLast),
		(_COMPACT_DATE_ONLY, _replaceDateOnly),
		(_SEPARATED_DATE_ONLY, _replaceDateOnly),
	)
	# Process the original text once, with the longest match at each position
	# taking precedence. Even invalid full timestamps consume their complete
	# span, preventing a later date-only match from changing just their prefix.
	matches = [
		(match, replace)
		for pattern, replace in patterns
		for match in pattern.finditer(text)
	]
	matches.sort(key=lambda item: (item[0].start(), -len(item[0].group(0))))
	parts = []
	position = 0
	for match, replace in matches:
		if match.start() < position:
			continue
		parts.append(text[position:match.start()])
		parts.append(replace(match))
		position = match.end()
	parts.append(text[position:])
	return "".join(parts)
