"""Read-only reminder state for confirmed institution commission contracts."""
from datetime import date


def expiry_notices(register, today):
    notices = []
    for target, school in register.items():
        if target[0] not in {"school", "provider", "authority"}:
            continue
        periods = set()
        for start, end in school.get("periods", ()):
            try:
                began, expires = date.fromisoformat(start), date.fromisoformat(end)
            except (TypeError, ValueError):
                continue
            if began <= expires:
                periods.add((began, expires))
        begun = [end for start, end in periods if start <= today]
        if not begun:
            continue
        expires = max(begun)
        if any(today < start and 0 <= (start - expires).days <= 1 and end > expires
               for start, end in periods):
            continue
        days = (expires - today).days
        if days > 90:
            continue
        threshold = 0 if days < 0 else next(limit for limit in (7, 30, 90) if days <= limit)
        notices.append({"target": target, "school": school["name"], "expires": expires.isoformat(),
                        "days": days, "threshold": threshold})
    return sorted(notices, key=lambda row: (row["expires"], row["school"], row["target"]))


def claim_notices(register, read_school):
    notices = []
    for target, school in register.items():
        if target[0] in {"school", "authority"}:
            students = read_school(target, school)["claimable"]
            if students:
                notices.append({"target": target, "school": school["name"], "students": students})
    return sorted(notices, key=lambda row: (row["school"].casefold(), row["target"]))
