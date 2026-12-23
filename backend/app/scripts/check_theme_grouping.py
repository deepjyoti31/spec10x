"""
Measure how well the configured model finds duplicate themes.

    python -m app.scripts.check_theme_grouping

Runs the same prompt the app uses on example themes with known answers, using
your Google credentials. One model call, nothing is stored. Run it after changing
GEMINI_MODEL or the prompt. Exits with 1 if any themes were wrongly grouped:
missing a duplicate costs little, but a wrong merge hides a customer problem.
"""

from __future__ import annotations

import sys
from itertools import combinations

from app.services.theme_grouping import ThemeGroup, ThemeSample, propose_groups

# Themes with the same label are the same problem. The unlabeled ones are close
# to another theme in wording or subject, but are not the same.
EXAMPLES: list[tuple[str | None, str, list[str]]] = [
    ("price", "Pricing Concerns", ["We had to justify the cost to finance twice.", "The price jumped at renewal."]),
    ("price", "Too Expensive", ["For a team of five this is just too much money.", "I can't defend that bill."]),
    (None, "Billing Errors", ["We were charged twice in March.", "The invoice had the wrong VAT number."]),
    ("login", "Login Problems", ["I get kicked out every morning.", "It keeps rejecting my password."]),
    ("login", "Authentication Issues", ["Signing in fails about once a day.", "The sign-in page just loops."]),
    (None, "Missing Single Sign-On", ["IT won't approve it without Okta support."]),
    ("speed", "Slow Performance", ["Everything takes ten seconds to load."]),
    ("speed", "Laggy Dashboard", ["I click and wait, click and wait.", "The home page crawls."]),
    (None, "Mobile Crashes", ["The app closes itself when I open a photo."]),
    ("search", "Search Functionality", ["I typed the exact title and got nothing."]),
    ("search", "Cannot Find Things", ["I know the note exists, I just can't get to it by searching."]),
    ("setup", "Onboarding Friction", ["It took us three weeks to get the first project running."]),
    ("setup", "Confusing First Setup", ["We had no idea what to do after signing up."]),
    (None, "Offboarding Employees", ["Removing someone who left takes a support ticket."]),
    ("export", "Report Export", ["I can't get the report into Excel."]),
    ("export", "Getting Data Out", ["There is no way to download my own numbers."]),
    (None, "Report Import", ["Uploading last year's reports fails on row one."]),
    (None, "Notification Overload", ["I get forty emails a day from it."]),
    (None, "Missing Notifications", ["Nobody told me the task was assigned to me."]),
    (None, "Support Response Time", ["It took four days to hear back from anyone."]),
    (None, "Unclear Documentation", ["The API page doesn't say which fields are required."]),
    (None, "User Permissions", ["Everyone can delete everything, which scares me."]),
    (None, "Dark Mode", ["My eyes hurt working on it at night."]),
]


def score(groups: list[ThemeGroup]) -> tuple[set, set, set]:
    """(found, missed, wrong) pairs of positions in EXAMPLES."""
    expected = {
        (a, b)
        for a, b in combinations(range(len(EXAMPLES)), 2)
        if EXAMPLES[a][0] is not None and EXAMPLES[a][0] == EXAMPLES[b][0]
    }
    proposed = {
        pair for group in groups for pair in combinations(sorted(group.members), 2)
    }
    return proposed & expected, expected - proposed, proposed - expected


def main() -> int:
    groups = propose_groups([ThemeSample(name, quotes) for _, name, quotes in EXAMPLES])
    found, missed, wrong = score(groups)
    for title, pairs in (("Found", found), ("Missed", missed), ("Wrongly grouped", wrong)):
        for a, b in sorted(pairs):
            print(f"{title}: {EXAMPLES[a][1]} + {EXAMPLES[b][1]}")
    print(
        f"{len(found)} of {len(found) + len(missed)} duplicates found, "
        f"{len(wrong)} wrongly grouped."
    )
    return 1 if wrong else 0


if __name__ == "__main__":
    sys.exit(main())
