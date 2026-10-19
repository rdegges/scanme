"""Local demo kit: a lived-in booth day for showing scanme end to end.

`make demo-seed` creates fictional teammates, the demo event, and a backlog of fictional leads;
`make demo-teammates` keeps those teammates capturing live. Everything goes through the real /v1
API (signed in with the developer bypass), so stats, the leaderboard, uploads, and extraction
behave exactly as they do for the app. Dev-only: both commands refuse unless ENVIRONMENT is
development or test, and whenever MARKETO_PROVIDER is live.
"""
