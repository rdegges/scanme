"""Fictional demo data. Every person, company, and address here is invented.

Email domains are under the reserved `.example` TLD (RFC 2606), so nothing is ever deliverable.
Kept import-free so the badge generator can read it without the app's dependencies.
"""

EVENT_NAME = "Acme Cloud at HarborConf 2026"
EVENT_TIMEZONE = "America/Los_Angeles"
EVENT = {
    "location": "Moscone West, San Francisco (Booth 214)",
    "description": (
        "Acme Cloud's booth at HarborConf 2026. Badge-scan every conversation, flag the hot ones, "
        "and answer the qualifiers before the next visitor walks up."
    ),
    "campaign_name": "2026-10 HarborConf Booth",
}

# (email, full name, role). The names are deliberately booth puns so nobody mistakes the
# leaderboard for real colleagues.
TEAMMATES = [
    ("riley.booth@booth-crew.example", "Riley Booth", "admin"),
    ("casey.lanyard@booth-crew.example", "Casey Lanyard", "member"),
    ("morgan.swag@booth-crew.example", "Morgan Swag", "member"),
    ("jordan.keynote@booth-crew.example", "Jordan Keynote", "admin"),
    ("quinn.badgely@booth-crew.example", "Quinn Badgely", "member"),
]
# Backlog leads per teammate, in TEAMMATES order: uneven, so the leaderboard has a story.
BACKLOG_SHARES = [11, 9, 8, 7, 5]

PRODUCTS = [
    "Code scanning",
    "Dependency scanning",
    "Container scanning",
    "Infrastructure as code",
    "Risk dashboard",
    "AI security",
]
TIMELINES = ["Now (0-3 months)", "This half (3-6 months)", "This year (6-12 months)", "Researching"]
DECISION_ROLES = ["Decision maker", "Influencer", "Evaluator", "End user"]
FOLLOW_UPS = ["Book a demo", "Send pricing", "Send a trial invite", "Newsletter only", "None"]

QUESTIONS = [
    {
        "key": "product_interest",
        "label": "Product interest",
        "field_type": "multi_select",
        "options": PRODUCTS,
        "required": False,
        "sort_order": 0,
    },
    {
        "key": "buying_timeline",
        "label": "Buying timeline",
        "field_type": "single_select",
        "options": TIMELINES,
        "required": True,
        "sort_order": 1,
    },
    {
        "key": "decision_role",
        "label": "Role in the decision",
        "field_type": "single_select",
        "options": DECISION_ROLES,
        "required": False,
        "sort_order": 2,
    },
    {
        "key": "follow_up",
        "label": "Follow-up requested",
        "field_type": "single_select",
        "options": FOLLOW_UPS,
        "required": False,
        "sort_order": 3,
    },
]

# Attendee pools for manual entries (backlog and simulator). Badge people below are kept out of
# these pools so a photo capture never folds into a manual lead.
FIRST_NAMES = [
    "Avery", "Blake", "Camila", "Dario", "Elena", "Farid", "Greta", "Hiro", "Imani", "Jonas",
    "Keiko", "Luca", "Mira", "Nikhil", "Odette", "Paolo", "Rosa", "Soren", "Talia", "Viktor",
]
LAST_NAMES = [
    "Abernathy", "Brightwater", "Castellan", "Dunmore", "Ellery", "Fairbanks", "Galloway",
    "Hollis", "Ingram", "Jessop", "Kestrel", "Lindqvist", "Marchetti", "Northcott", "Okonkwo",
    "Pemberton", "Quayle", "Rourke", "Sandoval", "Thorne",
]
# (company, email domain)
COMPANIES = [
    ("Bluefin Logistics", "bluefin-logistics.example"),
    ("Cobalt Ledger", "cobalt-ledger.example"),
    ("Driftwood Health", "driftwood-health.example"),
    ("Emberline Games", "emberline.example"),
    ("Foxglove Insurance", "foxglove-ins.example"),
    ("Granite Peak Bank", "granitepeak.example"),
    ("Harborview Retail", "harborview.example"),
    ("Ironbark Systems", "ironbark.example"),
    ("Juniper Mobility", "juniper-mobility.example"),
    ("Kitewing Travel", "kitewing.example"),
    ("Lumen Grid Energy", "lumengrid.example"),
    ("Moonrise Media", "moonrise-media.example"),
    ("Nettlefield Pharma", "nettlefield.example"),
    ("Oakhurst Analytics", "oakhurst.example"),
    ("Pinecrest Telecom", "pinecrest-tel.example"),
]
TITLES = [
    "AppSec Engineer", "Staff Software Engineer", "Director of Platform Engineering",
    "CISO", "DevOps Lead", "Security Architect", "VP Engineering", "Cloud Security Manager",
    "Head of Developer Experience", "Principal SRE", "Product Security Lead", "Engineering Manager",
]
NOTES = [
    "Runs GitHub Actions for ~400 devs; wants SCA checks on every PR.",
    "Current SAST renewal is up in Q1. Unhappy with false positives.",
    "Asked how we secure code from AI coding assistants.",
    "Scans ~2k container images on EKS. Wants base image upgrade advice.",
    "Wants a demo for the AppSec team next week.",
    "Came from the keynote; interested in AI-BOM and model risk.",
    "Terraform heavy. Drift and misconfig on AWS are the pain.",
    "Already a free-tier user, team of 12, hitting test limits.",
    "Needs SBOM exports for a customer audit by December.",
    "Evaluating ASPM tools; asked for a risk dashboard walkthrough.",
    "Compliance push (SOC 2). Wants reporting for auditors.",
    "Monorepo with Java and Go. Asked about scan times.",
    "Security champion program lead; wants training content too.",
    "Asked about IDE plugins for JetBrains.",
    "Interested in fix PRs; dev teams ignore ticket backlogs.",
]

# Simulator badges: generated by app/demo/generate_badges.py into app/demo/badges/. Most print an
# email; the ones that do not exercise the "no email on the badge" path.
# (file, first, last, title, company, email or None, role band)
BADGES = [
    ("badge_01.jpg", "Priya", "Raman", "Staff Security Engineer", "Lattice Freight",
     "priya.raman@lattice-freight.example", "ATTENDEE"),
    ("badge_02.jpg", "Tomasz", "Wierzbicki", "Platform Lead", "Northwind Robotics",
     "tomasz.w@northwind-robotics.example", "ATTENDEE"),
    ("badge_03.jpg", "Adaeze", "Okafor", "Director of AppSec", "Quillon Payments",
     "adaeze.okafor@quillon.example", "SPEAKER"),
    ("badge_04.jpg", "Benedikt", "Haller", "DevOps Engineer", "Alpenglow Cloud",
     "b.haller@alpenglow-cloud.example", "ATTENDEE"),
    ("badge_05.jpg", "Sofia", "Marquez", "CISO", "Tidewater Credit Union",
     "sofia.marquez@tidewater-cu.example", "VIP"),
    ("badge_06.jpg", "Kenji", "Watanabe", "Principal Engineer", "Sakura Mobility",
     "kenji.watanabe@sakura-mobility.example", "ATTENDEE"),
    ("badge_07.jpg", "Grace", "Oyelaran", "Security Architect", "Brightpath Learning",
     None, "ATTENDEE"),
    ("badge_08.jpg", "Mateo", "Lindgren", "VP Engineering", "Copperleaf Health",
     "mateo.lindgren@copperleaf.example", "SPEAKER"),
    ("badge_09.jpg", "Hannah", "Achterberg", "Cloud Security Manager", "Dunewood Energy",
     "hannah.a@dunewood.example", "ATTENDEE"),
    ("badge_10.jpg", "Rafael", "Quintero", "Engineering Manager", "Saltmarsh Studios",
     None, "ATTENDEE"),
    ("badge_11.jpg", "Ingrid", "Solheim", "Product Security Lead", "Fjordline Shipping",
     "ingrid.solheim@fjordline.example", "PRESS"),
    ("badge_12.jpg", "Darnell", "Whitaker", "SRE Manager", "Redwood Ledger",
     None, "ATTENDEE"),
]
